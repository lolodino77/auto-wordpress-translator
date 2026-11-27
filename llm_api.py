"""Traduction par l'API des LLM (Gemini, OpenAI), sans navigateur : pour les serveurs comme Streamlit Community Cloud,
où l'on ne peut ni ouvrir Chrome ni se connecter à un compte Google.

Même interface que llm_browser.Browser pour la pipeline : translate(moteur, prompt) -> texte de la réponse, et log(msg).
Moteurs : « gemini » (clé GEMINI_API_KEY, https://aistudio.google.com/apikey) et « gpt » (clé OPENAI_API_KEY).
Un moteur sans clé lève LLMUnavailable : la pipeline passe simplement au suivant.

La réponse est reçue EN CONTINU (streaming) : à mesure que le texte arrive, on_progress(info) est appelée (caractères reçus,
pourcentage estimé, titre déjà lu, fin du texte) et le journal reçoit des nouvelles régulières. L'interface s'en sert pour
afficher l'avancement d'un article pendant la traduction.
"""
import json
import re
import time

import requests

from llm_common import END_MARK, LLMRefused, LLMUnavailable

# Modèles essayés dans l'ordre : si l'un n'a plus de quota (429), n'existe pas pour cette clé (404) ou est en panne (5xx),
# on passe au suivant. Par défaut, des modèles Flash qui ont un niveau GRATUIT d'après la page des tarifs de Google AI Studio
# (les modèles « Pro » et « Gemini 4 Carbon / Argon / Neon » n'en ont pas : quota nul, donc erreur 429 sur un compte gratuit).
# Remplaçables dans config.toml ([llm] api_models) ou dans les secrets Streamlit (GEMINI_MODEL, séparés par des virgules).
DEFAULT_MODELS = {
    "gemini": ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite", "gemini-flash-latest"],
    "gpt": ["gpt-5"],
}
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:streamGenerateContent?alt=sse"
OPENAI_URL = "https://api.openai.com/v1/chat/completions"
RETRY_WAIT_S = (20, 60)  # attentes avant les nouveaux essais après un quota dépassé (429) ou une panne passagère (5xx)
CONNECT_TIMEOUT_S = 20
MAX_STREAM_S = 1200  # une réponse qui dure plus longtemps est abandonnée
PROGRESS_EVERY_S = 0.4  # au plus un appel de on_progress par intervalle
LOG_EVERY_S = 15  # une ligne de journal par intervalle pendant la réception
TAIL_CHARS = 400  # fin du texte reçu, donnée à on_progress
# Taille attendue de la réponse, d'après le nombre de mots de la source : le français est plus long que l'anglais
# (environ 7 caractères par mot, espaces et balises HTML comprises), plus l'en-tête (titre, étiquettes, résumé, slug).
EXPECTED_CHARS_PER_WORD = 7.6
EXPECTED_HEADER_CHARS = 600
MAX_FRACTION = 0.97  # la barre n'atteint 100 % que quand la réponse est complète

_REFUSAL = re.compile(
    r"IA basée sur du texte|dépasse mes capacités|je ne (?:peux|suis) pas|text-based AI|"
    r"outside (?:of )?my capabilities|I can(?:no|')t help|I'm (?:not able|unable) to",
    re.I,
)
_TITLE = re.compile(r"TITRE\s*:[ \t]*([^\n]+)\n")
_TRUNCATED = {"MAX_TOKENS", "length"}
# Refus propres à un modèle (quota, introuvable, interdit, panne) : on essaie le modèle suivant. Tout autre refus (clé
# invalide, requête incorrecte…) vaut pour tous les modèles : on s'arrête.
SKIPPABLE = {403, 404, 429}
# Un modèle refusé est évité un moment (partagé par toutes les sessions : même clé d'API, mêmes quotas).
COOLDOWN_S = {429: 300, 403: 3600, 404: 3600}
_cooldown: dict[tuple[str, str], float] = {}


def as_models(value) -> list[str]:
    """« a, b » ou ["a", "b"] -> ["a", "b"]."""
    items = value.split(",") if isinstance(value, str) else (value or [])
    return [str(m).strip() for m in items if str(m).strip()]


def _short(body: str) -> str:
    """Début du message d'erreur d'une réponse de l'API (une ligne)."""
    try:
        data = json.loads(body)
        err = data.get("error") if isinstance(data, dict) else None
        msg = err.get("message", "") if isinstance(err, dict) else body
    except ValueError:
        msg = body
    return " ".join(str(msg).split())[:110]


def unfence(text: str) -> str:
    """Contenu du bloc de code ```html … ``` qui contient la traduction (le navigateur lit directement ce bloc ; l'API
    renvoie le texte brut, balises de bloc comprises). Sans bloc, le texte tel quel."""
    blocks = re.findall(r"```[\w-]*[ \t]*\n(.*?)(?:```|\Z)", text, re.S)
    for block in blocks:
        if re.search(r"TITRE\s*:", block):
            return block.strip()
    return text.strip()


class ApiTranslator:
    def __init__(self, keys: dict[str, str], models: dict[str, str] | None = None, log=None, timeout_s: int = 600,
                 on_progress=None):
        self.keys = {k: v for k, v in keys.items() if v}
        self.models = {k: as_models(v) or list(DEFAULT_MODELS.get(k, []))
                       for k, v in {**DEFAULT_MODELS, **(models or {})}.items()}
        self._note = ""  # dernier changement de modèle, montré par l'interface (« X : quota dépassé → essai avec Y »)
        self.timeout_s = timeout_s
        self.on_progress = on_progress  # fonction(info: dict) appelée pendant la réception ; peut être posée après coup
        self._log = log or (lambda msg: None)
        self._expected_chars = 0
        self._attempts: dict[str, int] = {}

    # Même usage que Browser (« with … as browser ») : rien à ouvrir ni à fermer.
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def log(self, msg: str) -> None:
        self._log(msg)

    def expect_words(self, words: int) -> None:
        """Nombre de mots de la source (appelé par la pipeline) : sert à estimer le pourcentage de la réponse reçue."""
        self._expected_chars = int(words * EXPECTED_CHARS_PER_WORD) + EXPECTED_HEADER_CHARS

    def _progress(self, **info) -> None:
        if not self.on_progress:
            return
        try:
            self.on_progress(info)
        except Exception:  # l'affichage ne doit jamais faire échouer une traduction
            pass

    def translate(self, engine: str, prompt: str) -> str:
        if engine not in ("gemini", "gpt"):
            raise LLMUnavailable(f"{engine}: moteur inconnu pour l'API (attendu : gemini ou gpt)")
        if not self.keys.get(engine):
            name = "GEMINI_API_KEY" if engine == "gemini" else "OPENAI_API_KEY"
            raise LLMUnavailable(f"{engine}: clé d'API absente ({name} dans les secrets)")
        models = self.models[engine]
        self._attempts[engine] = self._attempts.get(engine, 0) + 1
        self._note = ""
        t0 = time.time()
        self._log(f"[{engine}] API, modèle(s) : {', '.join(models)} ; requête de {len(prompt)} caractères "
                  f"({len(prompt.split())} mots).")
        self._waiting(engine, models[0])
        raw = self._call(engine, prompt, t0)
        self._log(f"[{engine}] réponse reçue : {len(raw)} caractères en {time.time() - t0:.0f} s.")
        if not re.search(r"TITRE\s*:", raw) and _REFUSAL.search(raw):
            raise LLMRefused(f"{engine}: le LLM a répondu sans traduire : « {' '.join(raw.split())[:200]} »")
        if END_MARK not in raw:
            self._log(f"[{engine}] marque de fin {END_MARK} absente : la réponse est peut-être tronquée.")
        return unfence(raw)

    def _waiting(self, engine: str, model: str, phase: str = "waiting", **extra) -> None:
        self._progress(engine=engine, model=model, attempt=self._attempts[engine], phase=phase, since=time.time(),
                       chars=0, expected=self._expected_chars, fraction=0.0, title="", tail="", thought_tokens=0,
                       note=self._note, **extra)

    def _call(self, engine: str, prompt: str, t0: float) -> str:
        """Essaie les modèles dans l'ordre jusqu'à une réponse. Quota dépassé, modèle introuvable ou en panne : modèle
        suivant, tout de suite. Si TOUS sont refusés pour quota ou panne, attente puis nouveau tour (RETRY_WAIT_S)."""
        models = self.models[engine]
        reasons: dict[str, str] = {}
        for rnd in range(len(RETRY_WAIT_S) + 1):
            now = time.time()
            order = [m for m in models if _cooldown.get((engine, m), 0) <= now] or list(models)
            transient = False
            for i, model in enumerate(order):
                if i or rnd:
                    self._waiting(engine, model)
                try:
                    r = self._post(engine, model, prompt)
                except requests.RequestException as e:
                    raise LLMUnavailable(f"{engine}: API injoignable ({e.__class__.__name__}: {str(e)[:200]})") from e
                if r.status_code == 200:
                    if reasons:
                        self._log(f"[{engine}] modèle utilisé : {model}.")
                    return self._read_stream(engine, model, r, t0)
                body = r.text
                r.close()
                if r.status_code not in SKIPPABLE and r.status_code < 500:
                    raise LLMUnavailable(f"{engine}: API, HTTP {r.status_code} ({model}) : {body[:300]}")
                what = ("quota dépassé" if r.status_code == 429 else "modèle introuvable" if r.status_code == 404
                        else f"HTTP {r.status_code}")
                reasons[model] = f"{what} ({_short(body)})"
                if r.status_code in COOLDOWN_S:
                    _cooldown[(engine, model)] = time.time() + COOLDOWN_S[r.status_code]
                transient = transient or r.status_code == 429 or r.status_code >= 500
                following = order[i + 1] if i + 1 < len(order) else None
                self._note = f"{model} : {what}" + (f" → essai avec {following}" if following else "")
                self._log(f"[{engine}] {self._note}.")
            if not transient or rnd == len(RETRY_WAIT_S):
                break
            wait = RETRY_WAIT_S[rnd]
            self._log(f"[{engine}] aucun modèle disponible pour l'instant : nouvel essai dans {wait} s.")
            self._waiting(engine, order[0], phase="retry", wait=wait)
            time.sleep(wait)
        detail = " ; ".join(f"{m} : {w}" for m, w in reasons.items())
        hint = (" Les quotas gratuits se renouvellent chaque jour (minuit, heure du Pacifique) : vérifiez la clé et ses "
                "quotas sur https://aistudio.google.com/rate-limit."
                if reasons and all(w.startswith("quota") for w in reasons.values()) else "")
        raise LLMUnavailable(f"{engine}: aucun modèle utilisable — {detail}.{hint}")

    def _post(self, engine: str, model: str, prompt: str) -> requests.Response:
        timeout = (CONNECT_TIMEOUT_S, self.timeout_s)  # le 2e délai vaut entre deux morceaux de réponse
        if engine == "gemini":
            return requests.post(GEMINI_URL.format(model=model), headers={"x-goog-api-key": self.keys["gemini"]},
                                 json={"contents": [{"role": "user", "parts": [{"text": prompt}]}]},
                                 timeout=timeout, stream=True)
        return requests.post(OPENAI_URL, headers={"Authorization": f"Bearer {self.keys['gpt']}"},
                             json={"model": model, "stream": True, "messages": [{"role": "user", "content": prompt}]},
                             timeout=timeout, stream=True)

    def _read_stream(self, engine: str, model: str, r: requests.Response, t0: float) -> str:
        """Lit la réponse en continu (SSE) et renseigne l'avancement. Retourne le texte complet."""
        parts: list[str] = []
        chars = 0
        finish = None
        blocked = None
        thought_tokens = 0
        first_at = None
        last_progress = 0.0
        last_log = time.time()
        interrupted = None
        attempt = self._attempts[engine]

        def emit(phase: str) -> None:
            text = "".join(parts)
            title = _TITLE.search(text)
            fraction = min(chars / self._expected_chars, MAX_FRACTION) if self._expected_chars else 0.0
            self._progress(engine=engine, model=model, attempt=attempt, phase=phase, since=t0, first_at=first_at,
                           chars=chars, expected=self._expected_chars, fraction=1.0 if phase == "done" else fraction,
                           title=title.group(1).strip() if title else "", tail=text[-TAIL_CHARS:],
                           thought_tokens=thought_tokens, note=self._note)

        try:
            for line in r.iter_lines():
                if time.time() - t0 > MAX_STREAM_S:
                    raise LLMUnavailable(f"{engine}: réponse trop longue (plus de {MAX_STREAM_S // 60} minutes)")
                if isinstance(line, bytes):
                    line = line.decode("utf-8", "replace")
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    data = json.loads(payload)
                except ValueError:
                    continue
                delta, fin, block, thoughts = self._chunk(engine, data)
                finish = fin or finish
                blocked = block or blocked
                thought_tokens = thoughts or thought_tokens
                if delta:
                    if first_at is None:
                        first_at = time.time()
                        self._log(f"[{engine}] premier texte reçu après {first_at - t0:.0f} s"
                                  + (f" ({thought_tokens} jetons de réflexion)." if thought_tokens else "."))
                    parts.append(delta)
                    chars += len(delta)
                now = time.time()
                if delta and now - last_progress >= PROGRESS_EVERY_S:
                    last_progress = now
                    emit("streaming")
                if delta and now - last_log >= LOG_EVERY_S:
                    last_log = now
                    pct = f" (≈ {min(chars / self._expected_chars, MAX_FRACTION):.0%})" if self._expected_chars else ""
                    self._log(f"[{engine}] réception en cours : {chars} caractères{pct} après {now - t0:.0f} s.")
        except requests.RequestException as e:
            interrupted = f"{e.__class__.__name__}: {str(e)[:160]}"
        finally:
            r.close()

        text = "".join(parts)
        if interrupted and not text:
            raise LLMUnavailable(f"{engine}: connexion perdue avant la réponse ({interrupted})")
        if blocked and not text.strip():
            raise LLMRefused(f"{engine}: requête refusée par l'API ({blocked})")
        if not text.strip():
            raise LLMRefused(f"{engine}: réponse vide (fin : {finish or '?'})")
        if interrupted:
            self._log(f"[{engine}] connexion interrompue après {chars} caractères : {interrupted}.")
            raise LLMRefused(f"{engine}: réponse interrompue après {chars} caractères")
        if finish in _TRUNCATED:
            raise LLMRefused(f"{engine}: réponse coupée (limite de longueur atteinte après {chars} caractères)")
        if finish is None and END_MARK not in text:
            raise LLMRefused(f"{engine}: réponse interrompue après {chars} caractères (fin du flux sans marque de fin)")
        emit("done")
        return text

    @staticmethod
    def _chunk(engine: str, data: dict) -> tuple[str, str | None, str | None, int]:
        """Un morceau de réponse -> (texte, motif de fin, motif de blocage, jetons de réflexion)."""
        if data.get("error"):
            err = data["error"]
            msg = err.get("message", err) if isinstance(err, dict) else err
            raise LLMUnavailable(f"{engine}: erreur de l'API pendant la réponse : {str(msg)[:300]}")
        if engine == "gemini":
            usage = data.get("usageMetadata") or {}
            thoughts = int(usage.get("thoughtsTokenCount") or 0)
            cands = data.get("candidates") or []
            if not cands:
                return "", None, (data.get("promptFeedback") or {}).get("blockReason"), thoughts
            cand = cands[0]
            parts = (cand.get("content") or {}).get("parts") or []
            text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
            return text, cand.get("finishReason"), None, thoughts
        choices = data.get("choices") or []
        if not choices:
            return "", None, None, 0
        choice = choices[0]
        return (choice.get("delta") or {}).get("content") or "", choice.get("finish_reason"), None, 0
