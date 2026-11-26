"""Traduction par l'API des LLM (Gemini, OpenAI), sans navigateur : pour les serveurs comme Streamlit Community Cloud,
où l'on ne peut ni ouvrir Chrome ni se connecter à un compte Google.

Même interface que llm_browser.Browser pour la pipeline : translate(moteur, prompt) -> texte de la réponse, et log(msg).
Moteurs : « gemini » (clé GEMINI_API_KEY, https://aistudio.google.com/apikey) et « gpt » (clé OPENAI_API_KEY).
Un moteur sans clé lève LLMUnavailable : la pipeline passe simplement au suivant.
"""
import re
import time

import requests

from llm_common import END_MARK, LLMRefused, LLMUnavailable

# Modèles par défaut, remplaçables dans config.toml ([llm] api_models) ou dans les secrets Streamlit.
DEFAULT_MODELS = {"gemini": "gemini-pro-latest", "gpt": "gpt-5"}
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
OPENAI_URL = "https://api.openai.com/v1/chat/completions"
RETRY_WAIT_S = (20, 60)  # attentes avant les nouveaux essais après un quota dépassé (429) ou une panne passagère (5xx)

_REFUSAL = re.compile(
    r"IA basée sur du texte|dépasse mes capacités|je ne (?:peux|suis) pas|text-based AI|"
    r"outside (?:of )?my capabilities|I can(?:no|')t help|I'm (?:not able|unable) to",
    re.I,
)


def unfence(text: str) -> str:
    """Contenu du bloc de code ```html … ``` qui contient la traduction (le navigateur lit directement ce bloc ; l'API
    renvoie le texte brut, balises de bloc comprises). Sans bloc, le texte tel quel."""
    blocks = re.findall(r"```[\w-]*[ \t]*\n(.*?)(?:```|\Z)", text, re.S)
    for block in blocks:
        if re.search(r"TITRE\s*:", block):
            return block.strip()
    return text.strip()


class ApiTranslator:
    def __init__(self, keys: dict[str, str], models: dict[str, str] | None = None, log=None, timeout_s: int = 600):
        self.keys = {k: v for k, v in keys.items() if v}
        self.models = {**DEFAULT_MODELS, **(models or {})}
        self.timeout_s = timeout_s
        self._log = log or (lambda msg: None)

    # Même usage que Browser (« with … as browser ») : rien à ouvrir ni à fermer.
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def log(self, msg: str) -> None:
        self._log(msg)

    def translate(self, engine: str, prompt: str) -> str:
        if engine not in ("gemini", "gpt"):
            raise LLMUnavailable(f"{engine}: moteur inconnu pour l'API (attendu : gemini ou gpt)")
        if not self.keys.get(engine):
            name = "GEMINI_API_KEY" if engine == "gemini" else "OPENAI_API_KEY"
            raise LLMUnavailable(f"{engine}: clé d'API absente ({name} dans les secrets)")
        model = self.models[engine]
        t0 = time.time()
        self._log(f"[{engine}] API, modèle {model} ; requête de {len(prompt)} caractères ({len(prompt.split())} mots).")
        raw = self._call(engine, model, prompt)
        self._log(f"[{engine}] réponse reçue : {len(raw)} caractères en {time.time() - t0:.0f} s.")
        if not re.search(r"TITRE\s*:", raw) and _REFUSAL.search(raw):
            raise LLMRefused(f"{engine}: le LLM a répondu sans traduire : « {' '.join(raw.split())[:200]} »")
        if END_MARK not in raw:
            self._log(f"[{engine}] marque de fin {END_MARK} absente : la réponse est peut-être tronquée.")
        return unfence(raw)

    def _call(self, engine: str, model: str, prompt: str) -> str:
        for attempt in range(len(RETRY_WAIT_S) + 1):
            try:
                r = self._post(engine, model, prompt)
            except requests.RequestException as e:
                raise LLMUnavailable(f"{engine}: API injoignable ({e.__class__.__name__}: {str(e)[:200]})") from e
            if r.status_code == 200:
                return self._text(engine, r.json())
            transient = r.status_code == 429 or r.status_code >= 500
            if transient and attempt < len(RETRY_WAIT_S):
                wait = RETRY_WAIT_S[attempt]
                self._log(f"[{engine}] HTTP {r.status_code} (quota ou surcharge) : nouvel essai dans {wait} s.")
                time.sleep(wait)
                continue
            what = "quota dépassé" if r.status_code == 429 else f"HTTP {r.status_code}"
            raise LLMUnavailable(f"{engine}: API, {what} : {r.text[:300]}")
        raise AssertionError("inatteignable")

    def _post(self, engine: str, model: str, prompt: str) -> requests.Response:
        if engine == "gemini":
            return requests.post(GEMINI_URL.format(model=model), headers={"x-goog-api-key": self.keys["gemini"]},
                                 json={"contents": [{"role": "user", "parts": [{"text": prompt}]}]},
                                 timeout=self.timeout_s)
        return requests.post(OPENAI_URL, headers={"Authorization": f"Bearer {self.keys['gpt']}"},
                             json={"model": model, "messages": [{"role": "user", "content": prompt}]},
                             timeout=self.timeout_s)

    @staticmethod
    def _text(engine: str, data: dict) -> str:
        if engine == "gemini":
            cands = data.get("candidates") or []
            if not cands:
                reason = (data.get("promptFeedback") or {}).get("blockReason", "aucune réponse")
                raise LLMRefused(f"gemini: requête refusée par l'API ({reason})")
            parts = (cands[0].get("content") or {}).get("parts") or []
            text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
            if not text.strip():
                raise LLMRefused(f"gemini: réponse vide (fin : {cands[0].get('finishReason', '?')})")
            return text
        choices = data.get("choices") or []
        text = (choices[0].get("message") or {}).get("content") if choices else None
        if not text:
            raise LLMRefused("gpt: réponse vide")
        return text
