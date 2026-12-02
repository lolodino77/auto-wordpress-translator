"""Application Streamlit Community Cloud du traducteur d'articles WordPress."""

from __future__ import annotations

import contextvars
import hmac
import json
import os
import re
import sys
import tempfile
import threading
import time
import tomllib
from collections import Counter, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import streamlit as st
import streamlit.components.v1 as components

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

import importlib  # noqa: E402
import types  # noqa: E402

# Modules du programme, dépendances d'abord. Après une mise à jour du code, le serveur recharge CE fichier mais peut garder
# en mémoire d'anciennes versions des autres (erreurs « unexpected keyword argument », anciens modèles, ancien journal…).
# Au premier passage de ce processus, puis dès qu'un de ces fichiers change, on les recharge tous.
LOCAL_MODULES = ("llm_common", "llm_api", "extract", "inputs", "specs", "bible", "rules", "templating", "pipeline",
                 "wp", "wp_selfhosted", "agent", "webapp.store")


def _module_mtimes() -> dict[str, int]:
    return {n: os.stat(m.__file__).st_mtime_ns for n in LOCAL_MODULES
            if (m := sys.modules.get(n)) is not None and getattr(m, "__file__", None)}


def reload_stale_modules() -> None:
    registry = sys.modules.setdefault("_traducteur_registry", types.ModuleType("_traducteur_registry"))
    known = getattr(registry, "mtimes", None)  # None : premier passage de ce processus
    current = _module_mtimes()  # seulement les modules déjà chargés : un processus tout neuf n'en a aucun
    if any(known is None or known.get(n) != t for n, t in current.items()):
        for name in LOCAL_MODULES:
            if name in current:
                importlib.reload(sys.modules[name])


def record_module_mtimes() -> None:
    sys.modules["_traducteur_registry"].mtimes = _module_mtimes()


reload_stale_modules()
import agent  # noqa: E402
import wp  # noqa: E402
import wp_selfhosted  # noqa: E402
from inputs import csv_jobs, label, md_jobs  # noqa: E402
from llm_api import ApiTranslator  # noqa: E402
from webapp.store import Store, StoreError  # noqa: E402

record_module_mtimes()

POST_ID = re.compile(r"[?&](?:post|p)=(\d+)")
GONE = {"trash", "missing"}
EXISTS_IN_WP = {"draft", "pending", "future", "private", "publish"}
ENGINES = {"gemini", "gpt"}
MODES = {"selfhosted", "wpcom"}
ROLE_LABEL = {
    "contributor": "Contributeur",
    "author": "Auteur",
    "editor": "Editeur",
    "administrator": "Administrateur",
}
ENGINE_LABEL = {"gemini": "Gemini", "gpt": "OpenAI"}
STEP_LABEL = {
    "load": "Lecture de l'article",
    "translate": "Traduction",
    "publish": "Création du brouillon",
    "done": "Terminé",
}
STATUS_LABEL = {"waiting": "En attente", "running": "En cours", "done": "Terminé", "error": "Erreur", "skipped": "Ignoré"}
# Part de la barre d'un article atteinte au début de chaque étape ; la traduction occupe de 6 % à 90 % (selon la quantité
# de texte déjà reçue du LLM), puis viennent la création du brouillon (93 %) et la fin (100 %).
STEP_START = {"load": 0.02, "translate": 0.06, "publish": 0.93, "done": 1.0}
TRANSLATE_SPAN = 0.84
RUN_REFRESH_S = 2  # la page Traduction se met à jour toute seule à cet intervalle tant qu'une traduction est en cours

st.set_page_config(page_title="Traducteur d'articles", page_icon="📝", layout="wide")


def secret(name: str, default: str = "") -> str:
    try:
        if name in st.secrets:
            return str(st.secrets[name]).strip()
    except Exception:
        pass
    return os.environ.get(name, default).strip()


def load_config() -> dict:
    cfg = tomllib.loads((ROOT / "config.toml").read_text(encoding="utf-8"))
    wp_cfg = cfg["wordpress"]
    wp_cfg["site"] = secret("WP_SITE") or wp_cfg["site"]
    wp_cfg["mode"] = secret("WP_MODE") or wp_cfg.get("mode", "selfhosted")
    engines = secret("LLM_ENGINES")
    if engines:
        cfg["llm"]["engines"] = [e.strip() for e in engines.split(",") if e.strip()]
    models = dict(cfg["llm"].get("api_models", {}))
    if secret("GEMINI_MODEL"):
        models["gemini"] = secret("GEMINI_MODEL")
    if secret("OPENAI_MODEL"):
        models["gpt"] = secret("OPENAI_MODEL")
    cfg["llm"]["api_models"] = models
    return cfg


def _set_toml(text: str, key: str, value) -> str:
    pattern = rf'(?m)^({re.escape(key)}[ \t]*=[ \t]*)(?:"[^"\n]*"|\[[^\]\n]*\])'
    if not re.search(pattern, text):
        raise StoreError(f"Réglage « {key} » introuvable dans config.toml.")
    return re.sub(pattern, lambda m: m.group(1) + json.dumps(value, ensure_ascii=False), text, count=1)


def save_config(site: str | None = None, mode: str | None = None, engines: list[str] | None = None) -> dict:
    path = ROOT / "config.toml"
    text = path.read_text(encoding="utf-8")
    if site is not None:
        site = site.strip().rstrip("/")
        if not site or " " in site or "." not in site:
            raise StoreError("Adresse du site invalide (exemple : parlafoi.fr).")
        text = _set_toml(text, "site", site)
    if mode is not None:
        if mode not in MODES:
            raise StoreError("Type de site inconnu.")
        text = _set_toml(text, "mode", mode)
    if engines is not None:
        engines = [e for e in engines if e in ENGINES]
        if not engines:
            raise StoreError("Choisissez au moins un moteur de traduction.")
        text = _set_toml(text, "engines", engines)
    tomllib.loads(text)
    path.write_text(text, encoding="utf-8")
    return load_config()


def check_password() -> bool:
    expected = secret("APP_PASSWORD")
    if not expected or st.session_state.get("auth_ok"):
        return True
    st.title("Traducteur d'articles")
    with st.form("login"):
        pwd = st.text_input("Mot de passe d'accès à l'application", type="password")
        submitted = st.form_submit_button("Entrer")
    if submitted:
        if hmac.compare_digest(pwd.encode(), expected.encode()):
            st.session_state.auth_ok = True
            st.rerun()
        st.error("Mot de passe incorrect.")
    return False


def session_dir() -> Path:
    sid = st.session_state.setdefault("session_id", next(tempfile._get_candidate_names()))
    path = ROOT / ".streamlit" / "session-data" / sid
    path.mkdir(parents=True, exist_ok=True)
    return path


def session_store() -> Store:
    return Store(session_dir())


def session_db_path(site: str) -> Path:
    host = re.sub(r"[^a-z0-9]+", "-", site.lower().removeprefix("https://").removeprefix("http://")).strip("-")
    return session_dir() / f"state-{host}.db"


def open_session_db(site: str):
    return agent.open_db(site, session_dir())


def apply_wp_connection(cfg: dict) -> None:
    creds = st.session_state.get("wp_creds")
    if cfg["wordpress"]["mode"] == "selfhosted":
        if creds:
            wp_selfhosted.use_credentials(*creds)
        else:
            wp_selfhosted.use_credentials(None)
    else:
        wp.use_token(creds[1] if creds else None)


def disconnect() -> None:
    st.session_state.pop("wp_creds", None)
    st.session_state.pop("wp_account", None)


def backend(cfg: dict):
    return wp_selfhosted if cfg["wordpress"]["mode"] == "selfhosted" else wp


def account_summary_selfhosted(me: dict) -> dict:
    caps = me.get("capabilities", {})
    return {
        "mode": "selfhosted",
        "configured": True,
        "connected": True,
        "username": me.get("slug"),
        "name": me.get("name") or me.get("slug"),
        "roles": me.get("roles", []),
        "can_create": bool(caps.get("edit_posts")),
        "can_publish": bool(caps.get("publish_posts")),
        "can_edit_others": bool(caps.get("edit_others_posts")),
        "can_delete_others": bool(caps.get("delete_others_posts")),
    }


def account_state(cfg: dict) -> dict:
    account = st.session_state.get("wp_account")
    if account:
        return account
    if cfg["wordpress"]["mode"] == "wpcom":
        return {"mode": "wpcom", "configured": False, "connected": False}
    return {"mode": "selfhosted", "configured": False, "connected": False}


def ensure_llm_keys() -> None:
    missing = []
    if not secret("GEMINI_API_KEY"):
        missing.append("GEMINI_API_KEY")
    if not secret("OPENAI_API_KEY"):
        missing.append("OPENAI_API_KEY")
    if len(missing) == 2:
        raise StoreError("Aucune clé d'API de traduction n'est configurée côté Streamlit Cloud (GEMINI_API_KEY ou OPENAI_API_KEY).")


def connect_form(cfg: dict) -> None:
    site = cfg["wordpress"]["site"]
    st.subheader(f"Connexion à {site}")
    st.caption("Compte WordPress de la personne qui traduit. Il n'est pas enregistré sur le serveur.")
    with st.form("wp_login"):
        user = st.text_input("Nom d'utilisateur WordPress")
        pwd = st.text_input("Mot de passe d'application", type="password")
        submitted = st.form_submit_button("Se connecter", type="primary")
    if submitted:
        if not (user.strip() and pwd.strip()):
            st.error("Renseignez le nom d'utilisateur et le mot de passe d'application.")
        elif cfg["wordpress"]["mode"] == "selfhosted":
            try:
                who = wp_selfhosted.check_credentials(site, user.strip(), pwd.strip())
                st.session_state.wp_creds = (user.strip(), pwd.strip())
                st.session_state.wp_account = account_summary_selfhosted(who)
                st.rerun()
            except Exception as e:
                st.error(str(e))
        else:
            st.error("Le mode WordPress.com n'accepte pas un nom d'utilisateur + mot de passe d'application dans cette version. Passez le site en mode auto-hébergé si c'est bien ce type de connexion attendu.")


def statuses(cfg: dict) -> dict[str, tuple[str, str]]:
    db_path = session_db_path(cfg["wordpress"]["site"])
    if not db_path.exists():
        return {}
    import sqlite3

    with sqlite3.connect(db_path) as db:
        return {k: (s, i) for k, s, i in db.execute("SELECT url, status, info FROM jobs")}


def result_post_ids(store: Store) -> set[int]:
    return {
        int(m.group(1))
        for r in store.results().values()
        if r.get("mode") == "brouillon" and (m := POST_ID.search(r.get("draft_url") or ""))
    }


def reconcile_session(cfg: dict) -> dict[str, str]:
    db = open_session_db(cfg["wordpress"]["site"])
    try:
        return agent.reconcile(db, cfg)
    finally:
        db.close()


def draft_states(cfg: dict, ids: list[int]) -> dict[int, str]:
    mod = backend(cfg)
    return mod.post_states(cfg["wordpress"]["site"], ids) if hasattr(mod, "post_states") else {}


def sync_state(cfg: dict, wait: bool = True, max_age: float = 0) -> None:
    lock = st.session_state.setdefault("sync_lock", threading.Lock())
    last_sync = st.session_state.setdefault("last_sync", 0.0)
    draft_cache = st.session_state.setdefault("draft_cache", {})
    st.session_state.setdefault("sync_error", "")
    store = session_store()

    def work() -> None:
        errors = []
        try:
            reconcile_session(cfg)
        except Exception as e:
            errors.append(str(e)[:200])
        try:
            ids = result_post_ids(store)
            if ids:
                draft_cache.update(draft_states(cfg, sorted(ids)))
        except Exception as e:
            errors.append(str(e)[:200])
        st.session_state.last_sync = time.time()
        st.session_state.sync_error = " ; ".join(errors)

    if wait:
        with lock:
            if time.time() - last_sync >= max_age:
                work()
        return
    if time.time() - last_sync < 30 or not lock.acquire(blocking=False):
        return

    def background() -> None:
        try:
            work()
        finally:
            lock.release()

    spawn(cfg, background, name="streamlit-sync")


def spawn(cfg: dict, target: Callable, *args, name: str) -> None:
    """Lance une tâche d'arrière-plan avec les identifiants WordPress de CETTE session. Un thread démarre avec un contexte
    vide : sans cette copie, il ne verrait pas le compte de l'utilisateur (création des brouillons et catégories refusées)."""
    apply_wp_connection(cfg)  # d'abord : un bouton s'exécute avant le corps du script, donc avant la 1re application
    ctx = contextvars.copy_context()
    threading.Thread(target=ctx.run, args=(target, *args), daemon=True, name=name).start()


@dataclass
class RunItem:
    key: str
    label: str
    tags: list[str]
    load: Callable
    status: str = "waiting"
    step: str = ""
    draft_url: str = ""
    error: str = ""
    started: float | None = None
    ended: float | None = None
    fraction: float = 0.0  # avancement de l'article, de 0 à 1, jamais en arrière (même si un nouvel essai repart de zéro)
    live: dict = field(default_factory=dict)  # dernières nouvelles de la réponse du LLM (voir llm_api.ApiTranslator)

    def advance(self, value: float) -> None:
        self.fraction = max(self.fraction, min(value, 1.0))

    def set_step(self, name: str) -> None:
        self.step = name
        self.advance(STEP_START.get(name, 0.0))

    def on_llm(self, info: dict) -> None:
        """Appelée par ApiTranslator à chaque morceau de réponse reçu : la barre suit la quantité de texte arrivée."""
        self.live = info
        self.advance(STEP_START["translate"] + TRANSLATE_SPAN * info.get("fraction", 0.0))

    def public(self) -> dict:
        finished = self.status in ("done", "error", "skipped")
        return {
            "key": self.key,
            "label": self.label,
            "status": self.status,
            "step": self.step,
            "draft_url": self.draft_url,
            "error": self.error,
            "seconds": round((self.ended or time.time()) - self.started) if self.started else 0,
            "fraction": 1.0 if finished else self.fraction,
            "live": dict(self.live),
        }


@dataclass
class SessionRun:
    id: str
    mode: str
    items: list[RunItem]
    status: str = "running"
    started: float = field(default_factory=time.time)
    ended: float | None = None
    stop_requested: bool = False
    message: str = ""
    logs: deque[str] = field(default_factory=lambda: deque(maxlen=1500))

    def log(self, text: str) -> None:
        self.logs.append(f"{time.strftime('%H:%M:%S')} {text}")

    def public(self) -> dict:
        counts = Counter(i.status for i in self.items)
        items = [i.public() for i in self.items]
        return {
            "fraction": sum(i["fraction"] for i in items) / max(len(items), 1),
            "id": self.id,
            "mode": self.mode,
            "status": self.status,
            "message": self.message,
            "stop_requested": self.stop_requested,
            "seconds": round((self.ended or time.time()) - self.started),
            "total": len(self.items),
            "done": counts["done"],
            "errors": counts["error"],
            "skipped": counts["skipped"],
            "items": items,
            "logs": list(self.logs)[-600:],
        }


def current_run() -> SessionRun | None:
    return st.session_state.get("run")


def _run_thread(cfg: dict, run: SessionRun) -> None:
    preview = run.mode == "apercu"
    db = open_session_db(cfg["wordpress"]["site"])
    try:
        categories = []
        if not preview:
            try:
                categories = backend(cfg).list_categories(cfg["wordpress"]["site"])
            except Exception as e:
                run.log(f"Catégories du site illisibles ({str(e)[:160]}) : aucune catégorie ne sera proposée.")
        for item in run.items:
            if run.stop_requested:
                break
            item.status = "running"
            item.started = time.time()
            run.log(f"Début : {item.label}")

            def on_step(name: str, item=item) -> None:
                item.set_step(name)
                if name != "done":
                    run.log(f"{item.label} : {STEP_LABEL.get(name, name)}")

            translator = ApiTranslator(
                {"gemini": secret("GEMINI_API_KEY"), "gpt": secret("OPENAI_API_KEY")},
                cfg["llm"].get("api_models", {}),
                log=run.log,
                on_progress=item.on_llm,
            )
            try:
                draft = agent.process(
                    item.key,
                    item.tags,
                    item.load,
                    cfg,
                    translator,
                    categories,
                    on_step=on_step,
                    preview=preview,
                )
                item.status = "done"
                item.draft_url = draft
                if not preview:
                    agent.set_status(db, item.key, "published", draft)
                run.log(f"Terminé : {item.label}" + (f" -> {draft}" if draft else " (aperçu)"))
            except Exception as e:
                item.status = "error"
                item.error = str(e)
                if not preview:
                    agent.set_status(db, item.key, "error", str(e))
                run.log(f"ÉCHEC : {item.label} : {e}")
            finally:
                item.ended = time.time()
        run.status = "stopped" if run.stop_requested and any(i.status == "waiting" for i in run.items) else "done"
    except Exception as e:
        run.status = "error"
        run.message = str(e)
        run.log(f"ERREUR : {e}")
        for item in run.items:
            if item.status in ("waiting", "running"):
                item.status = "error"
                item.error = item.error or "Non traité : " + str(e)
                item.ended = time.time()
    finally:
        run.ended = time.time()
        db.close()


def start_run(cfg: dict, mode: str, selected_keys: list[str] | None = None, force: bool = False) -> SessionRun:
    run = current_run()
    if run and run.status == "running":
        raise RuntimeError("Une traduction est déjà en cours.")
    sync_state(cfg, wait=True)
    store = session_store()
    jobs = csv_jobs(str(store.csv_path)) if store.csv_path.exists() else []
    if store.md_dir.is_dir():
        jobs += md_jobs(str(store.md_dir))
    state = statuses(cfg)
    wanted = set(selected_keys or [])
    items = []
    skipped = 0
    for key, tags, load in jobs:
        if wanted and key not in wanted:
            continue
        already = state.get(key, ("", ""))[0] == "published"
        if mode == "brouillon" and already and not force:
            skipped += 1
            continue
        if not wanted and already:
            continue
        items.append(RunItem(key=key, label=label(key), tags=tags, load=load))
    if not items:
        raise RuntimeError("Rien à traduire : " + ("ces articles ont déjà un brouillon." if skipped else "aucun article en attente."))
    run = SessionRun(id=time.strftime("%Y%m%d-%H%M%S"), mode=mode, items=items)
    st.session_state.run = run
    spawn(cfg, _run_thread, cfg, run, name="streamlit-run")
    return run


def stop_run() -> None:
    run = current_run()
    if run and run.status == "running":
        run.stop_requested = True
        run.log("Arrêt demandé : la traduction s'arrêtera après l'article en cours.")


def all_articles(cfg: dict) -> list[dict]:
    sync_state(cfg, wait=False)
    store = session_store()
    items = store.articles(statuses(cfg), store.results())
    run = current_run()
    if run and run.status == "running":
        active = {i.key: i for i in run.items if i.status in ("waiting", "running")}
        for it in items:
            if it["key"] in active:
                it["status"] = "running" if active[it["key"]].status == "running" else "queued"
    return items


def wp_status(result: dict) -> str | None:
    m = POST_ID.search(result.get("draft_url") or "") if result.get("mode") == "brouillon" else None
    if not m:
        return None
    return st.session_state.get("draft_cache", {}).get(int(m.group(1)))


def all_results(cfg: dict) -> list[dict]:
    sync_state(cfg, wait=True)
    items = []
    for rid, result in session_store().results().items():
        row = dict(result)
        row["id"] = rid
        row["wp_status"] = wp_status(result)
        items.append(row)
    return sorted(items, key=lambda r: r.get("date", ""), reverse=True)


def result_state(result: dict) -> tuple[str, str]:
    state = result.get("wp_status")
    if state == "draft":
        return "Brouillon", "Brouillon toujours présent dans WordPress"
    if state == "publish":
        return "Publié", "Le brouillon a été publié dans WordPress"
    if state == "trash":
        return "Corbeille", "Le brouillon a été mis à la corbeille dans WordPress"
    if state == "missing":
        return "Supprimé", "Le brouillon a été supprimé dans WordPress"
    if result.get("mode") == "apercu":
        return "Aperçu", "Essai sans envoi à WordPress"
    return "État non vérifié", "L'état du brouillon n'a pas pu être vérifié"


def status_summary(cfg: dict) -> dict:
    items = all_articles(cfg)
    account = account_state(cfg)
    spec_dir = ROOT / cfg.get("specs", {}).get("dir", "spec")
    templates_dir = ROOT / cfg.get("templates", {}).get("dir", "articles_templates")
    templates_ok = templates_dir.is_dir()
    return {
        "site": cfg["wordpress"]["site"],
        "mode": cfg["wordpress"].get("mode", "wpcom"),
        "engines": cfg["llm"]["engines"],
        "account": account,
        "templates": {"ok": templates_ok, "count": len(list(templates_dir.glob("*.html"))) if templates_ok else 0},
        "specs": len(list(spec_dir.glob("*.pdf"))) if spec_dir.is_dir() else 0,
        "counts": {s: sum(1 for i in items if i["status"] == s) for s in ("pending", "done", "error", "running", "queued")},
        "total": len(items),
        "running": bool(current_run() and current_run().status == "running"),
        "drafts_check_error": st.session_state.get("sync_error", ""),
    }


def source_label(article: dict) -> str:
    if article["kind"] == "md":
        return Path(article["source"]).name
    return re.sub(r"^https?://", "", article["source"]).rstrip("/")


def render_sidebar(page: str) -> str:
    st.sidebar.title("Traducteur")
    pages = [
        ("dashboard", "Tableau de bord"),
        ("articles", "Liste des articles à traduire"),
        ("running", "Traduction"),
        ("results", "Traductions faites"),
        ("settings", "Réglages"),
        ("help", "Aide"),
    ]
    for key, title in pages:
        if st.sidebar.button(title, use_container_width=True, type="primary" if key == page else "secondary"):
            st.session_state.page = key
            st.rerun()
    if st.session_state.get("wp_account") and st.sidebar.button("Se déconnecter de WordPress", use_container_width=True):
        disconnect()
        st.rerun()
    st.sidebar.caption(f"Version du code : {code_version()}")
    return st.session_state.get("page", page)


def code_version() -> str:
    """Commit Git exécuté par le serveur (ou « inconnue ») : permet de vérifier qu'une mise à jour est bien en ligne."""
    import subprocess

    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True, timeout=5)
        return out.stdout.strip() or "inconnue"
    except Exception:
        return "inconnue"


def render_dashboard(cfg: dict) -> None:
    status = status_summary(cfg)
    run = current_run()
    recent = [r for r in all_results(cfg) if r.get("mode") == "brouillon" and r.get("wp_status") not in GONE][:6]
    pending = status["counts"]["pending"] + status["counts"]["error"]
    st.title("Tableau de bord")
    st.subheader("Bienvenue dans votre traducteur d'articles")
    st.write(
        f"Un article en anglais devient un brouillon en français sur **{status['site']}**, mis en page selon les consignes de la revue. Rien n'est jamais publié sans vous."
    )
    c1, c2 = st.columns(2)
    with c1:
        st.markdown("### 1. Lancez la traduction")
        st.write("La traduction suit les consignes de la revue, puis le brouillon est créé dans WordPress.")
        if run and run.status == "running":
            if st.button("Suivre la traduction", type="primary"):
                st.session_state.page = "running"
                st.rerun()
        else:
            st.button(
                f"Traduire {pending} article{'s' if pending > 1 else ''}" if pending else "Aucun article en attente",
                type="primary",
                disabled=not pending,
                on_click=lambda: _start_run_action(cfg, "brouillon"),
            )
            if not pending and status["counts"]["done"]:
                st.caption("Les articles de la liste ont déjà leur brouillon. Pour en refaire un : ouvrez « Brouillons créés » dans la liste des articles.")
    with c2:
        st.markdown("### 2. Relisez, puis publiez")
        st.write("Relisez la traduction et cochez les points à vérifier. La publication se fait vous-même, dans WordPress.")
        if st.button("Voir les traductions"):
            st.session_state.page = "results"
            st.rerun()
    a, b, c, d = st.columns(4)
    a.metric("À traduire", status["counts"]["pending"])
    b.metric("Brouillons créés", status["counts"]["done"])
    c.metric("Erreurs", status["counts"]["error"])
    d.metric("Total", status["total"])
    if run and run.status == "running":
        st.markdown("### Traduction en cours")
        public = run.public()
        finished = public["done"] + public["errors"] + public["skipped"]
        st.progress(finished / max(public["total"], 1), text=f"{finished} sur {public['total']} terminés")
    st.markdown("### Activité récente")
    if not recent:
        st.info("Aucune traduction pour l'instant. Elles apparaîtront ici.")
    else:
        for result in recent:
            st.write(f"- {result['date']} — [{result['title']}]({result.get('draft_url') or '#'})")
    st.markdown("### Tout est prêt ?")
    account = status["account"]
    if not account.get("configured"):
        st.error("Compte WordPress non configuré.")
    elif account.get("connected"):
        roles = ", ".join(ROLE_LABEL.get(r, r) for r in account.get("roles", []))
        st.success(f"Compte WordPress : {account.get('name') or account.get('username')}" + (f" — rôle : {roles}" if roles else ""))
        if account.get("can_publish"):
            st.warning("Attention : ce compte peut publier. Préférez un compte Contributeur.")
    else:
        st.error(account.get("error") or "Le site refuse la connexion avec le compte enregistré.")
    if status["templates"]["ok"]:
        st.success(f"Modèles de mise en page : {status['templates']['count']} chargés")
    else:
        st.warning("Modèles de mise en page introuvables.")
    if status["specs"]:
        st.success(f"Consignes de traduction : {status['specs']} document(s) PDF suivi(s) à chaque traduction")
    else:
        st.warning("Aucun document de consignes trouvé dans le dossier spec.")
    gemini_key = bool(secret("GEMINI_API_KEY"))
    openai_key = bool(secret("OPENAI_API_KEY"))
    if gemini_key:
        st.success("API Gemini configurée")
    else:
        st.warning("API Gemini non configurée")
    if openai_key:
        st.success("API OpenAI configurée")
    else:
        st.warning("API OpenAI non configurée")
    if not (gemini_key or openai_key):
        st.error("Aucune clé d'API de traduction n'est configurée dans les secrets Streamlit Cloud.")
    st.info("Traduction : " + ", puis ".join(ENGINE_LABEL.get(e, e) for e in status["engines"]))


def render_articles(cfg: dict) -> None:
    items = all_articles(cfg)
    run = current_run()
    running = bool(run and run.status == "running")
    st.title("Liste des articles à traduire")
    if st.button("Ajouter des articles"):
        st.session_state.page = "articles_add"
        st.rerun()
    pending = sum(1 for a in items if a["status"] in {"pending", "error"})
    if pending and not running:
        st.info(f"{pending} article{'s' if pending > 1 else ''} attendent d'être traduits.")
        st.button("Traduire et créer les brouillons", type="primary", on_click=lambda: _start_run_action(cfg, "brouillon"))
    if running:
        st.warning("Une traduction est en cours. Suivez son avancement dans « Traduction ». Les modifications de la liste seront de nouveau possibles à la fin.")
    filter_key = st.radio(
        "Filtre",
        ["all", "pending", "active", "done", "error"],
        format_func=lambda x: {
            "all": "Tous",
            "pending": "À traduire",
            "active": "En cours",
            "done": "Brouillons créés",
            "error": "Erreurs",
        }[x],
        horizontal=True,
    )
    query = st.text_input("Rechercher", placeholder="Titre, site, étiquette…")
    shown = []
    for article in items:
        status = article["status"]
        if filter_key == "pending" and status != "pending":
            continue
        if filter_key == "active" and status not in {"queued", "running"}:
            continue
        if filter_key == "done" and status != "done":
            continue
        if filter_key == "error" and status != "error":
            continue
        hay = " ".join([article["title"], article.get("title_fr") or "", article["source"], " ".join(article["tags"])])
        if query.strip() and query.lower() not in hay.lower():
            continue
        shown.append(article)
    if st.session_state.get("page") == "articles_add":
        render_add_articles(cfg)
        return
    counts = {
        "all": len(items),
        "pending": sum(1 for a in items if a["status"] == "pending"),
        "active": sum(1 for a in items if a["status"] in {"queued", "running"}),
        "done": sum(1 for a in items if a["status"] == "done"),
        "error": sum(1 for a in items if a["status"] == "error"),
    }
    st.caption(
        " · ".join(
            [
                f"Tous ({counts['all']})",
                f"À traduire ({counts['pending']})",
                f"En cours ({counts['active']})",
                f"Brouillons créés ({counts['done']})",
                f"Erreurs ({counts['error']})",
            ]
        )
    )
    if not shown:
        st.info("Aucun article ne correspond.")
        return
    selected = []
    for article in shown:
        with st.container(border=True):
            cols = st.columns([0.05, 0.55, 0.15, 0.15, 0.10])
            checked = cols[0].checkbox("", key=f"sel-{article['key']}", disabled=running)
            if checked:
                selected.append(article)
            title = article.get("title_fr") or article["title"]
            cols[1].markdown(f"**{title}**  ")
            if article.get("title_fr"):
                cols[1].caption(f"Titre original : {article['title']}")
            cols[1].caption(source_label(article))
            cols[2].write(", ".join(article["tags"]) if article["tags"] else "—")
            cols[3].write(article["status"])
            action_col = cols[4]
            if not running and article["status"] in {"pending", "error"}:
                if action_col.button("Traduire", key=f"run-{article['key']}"):
                    _start_run_action(cfg, "brouillon", [article["key"]])
            elif not running and article["status"] == "done":
                if action_col.button("Retraduire", key=f"rerun-{article['key']}"):
                    _start_run_action(cfg, "brouillon", [article["key"]], force=True)
            if article["kind"] == "url":
                cols[1].markdown(f"[Voir l'original]({article['source']})")
            elif article["kind"] == "md":
                cols[1].write(f"Fichier : {article['source']}")
            if article.get("draft_url"):
                cols[1].markdown(f"[Ouvrir dans WordPress]({article['draft_url']})")
            if article.get("note"):
                cols[1].warning(article["note"])
            if article["status"] == "error" and article.get("error"):
                cols[1].error(article["error"])
            with st.expander("Modification rapide", expanded=False):
                tags = st.text_input("Étiquettes", value=", ".join(article["tags"]), key=f"tags-{article['key']}", disabled=running)
                illustration = st.text_input("Légende", value=article.get("illustration", ""), key=f"ill-{article['key']}", disabled=running)
                c1, c2 = st.columns(2)
                if c1.button("Enregistrer", key=f"save-{article['key']}", disabled=running):
                    try:
                        session_store().update_article(
                            article["key"],
                            [t.strip() for t in tags.split(",") if t.strip()],
                            illustration,
                        )
                        st.rerun()
                    except StoreError as e:
                        st.error(str(e))
                if c2.button("Retirer", key=f"del-{article['key']}", disabled=running):
                    try:
                        session_store().delete_article(article["key"])
                        st.rerun()
                    except StoreError as e:
                        st.error(str(e))
    if selected:
        st.markdown("### Actions groupées")
        action = st.selectbox("Action", ["translate", "remove"], format_func=lambda x: "Traduire et créer les brouillons" if x == "translate" else "Retirer de la liste")
        if st.button("Appliquer", disabled=running):
            if action == "translate":
                todo = [a["key"] for a in selected if a["status"] != "done"]
                if todo:
                    _start_run_action(cfg, "brouillon", todo)
                else:
                    _start_run_action(cfg, "brouillon", [a["key"] for a in selected], force=True)
            else:
                try:
                    for article in selected:
                        session_store().delete_article(article["key"])
                    st.rerun()
                except StoreError as e:
                    st.error(str(e))


def render_add_articles(cfg: dict) -> None:
    st.subheader("Ajouter des articles")
    tab1, tab2 = st.tabs(["Par adresses", "Par fichier .md"])
    with tab1:
        with st.form("add_urls"):
            urls = st.text_area("Adresses", placeholder="Une adresse par ligne")
            tags = st.text_input("Étiquettes")
            illustration = st.text_input("Légende d'illustration")
            submitted = st.form_submit_button("Ajouter")
        if submitted:
            try:
                result = session_store().add_urls(
                    [u.strip() for u in urls.splitlines() if u.strip()],
                    [t.strip() for t in tags.split(",") if t.strip()],
                    illustration,
                )
                if result["added"]:
                    sync_state(cfg, wait=True)
                    st.success(f"{len(result['added'])} article(s) ajouté(s).")
                    if st.button("Voir la liste", key="go-articles-after-add"):
                        st.session_state.page = "articles"
                        st.rerun()
                if result["duplicates"]:
                    st.warning("Déjà présents : " + ", ".join(result["duplicates"]))
                if result["invalid"]:
                    st.error("Invalides : " + ", ".join(result["invalid"]))
            except StoreError as e:
                st.error(str(e))
    with tab2:
        files = st.file_uploader("Fichiers Markdown", type=["md"], accept_multiple_files=True)
        if files and st.button("Importer les fichiers"):
            added = []
            errors = []
            for file in files:
                try:
                    added.append(session_store().save_md(file.name, file.getvalue()))
                except StoreError as e:
                    errors.append(str(e))
            if added:
                st.success(f"{len(added)} fichier(s) importé(s).")
            for error in errors:
                st.error(error)
    if st.button("Retour à la liste"):
        st.session_state.page = "articles"
        st.rerun()


def render_running(cfg: dict) -> None:
    run = current_run()
    st.title("Traduction")
    if not run:
        st.info("Aucune traduction n'a encore été lancée depuis l'ouverture du programme.")
        if st.button("Lancer une traduction"):
            st.session_state.page = "articles"
            st.rerun()
        return
    running = run.status == "running"
    if running:
        st.session_state["run_watch"] = run.id

    # Tant que la traduction tourne, cette partie de la page se remet à jour toute seule (sans recharger le reste) ;
    # quand elle se termine, la page entière est redessinée une fois (boutons « Voir les traductions »…).
    @st.fragment(run_every=RUN_REFRESH_S if running else None)
    def live_view() -> None:
        public = run.public()
        if public["status"] != "running" and st.session_state.get("run_watch") == run.id:
            st.session_state.pop("run_watch", None)
            st.rerun()
        head = {
            "running": "Traduction en cours…",
            "done": "Traduction terminée",
            "stopped": "Traduction arrêtée",
            "error": "Traduction interrompue",
        }[public["status"]]
        st.subheader(head)
        st.caption("Essai : rien n'est envoyé à WordPress" if public["mode"] == "apercu" else "Les brouillons sont créés dans WordPress")
        finished = public["done"] + public["errors"] + public["skipped"]
        done_fraction = public["fraction"]  # articles terminés = 100 %, article en cours = sa propre avancée
        st.progress(
            min(done_fraction, 1.0),
            text=f"{round(done_fraction * 100)} %  ·  {finished} sur {public['total']} article(s) terminé(s)  ·  "
                 f"{fmt_seconds(public['seconds'])} écoulées",
        )
        if public["status"] == "running":
            st.button(
                "Arrêter après cet article" if not public["stop_requested"] else "Arrêt après l'article en cours…",
                on_click=stop_run,
                disabled=public["stop_requested"],
            )
            st.caption(f"Cette page se met à jour toute seule (toutes les {RUN_REFRESH_S} s).")
        elif public["status"] in {"done", "stopped"}:
            c1, c2 = st.columns(2)
            if c1.button("Voir les traductions", key="running-to-results"):
                st.session_state.page = "results"
                st.rerun()
            if c2.button("Lancer une autre traduction", key="running-to-articles"):
                st.session_state.page = "articles"
                st.rerun()
        if public["status"] == "error" and public["message"]:
            st.error(public["message"])
        st.markdown("### Articles")
        for item in public["items"]:
            with st.container(border=True):
                st.write(f"**{item['label']}**")
                st.caption(f"{STATUS_LABEL.get(item['status'], item['status'])}"
                           + (f"  ·  {fmt_seconds(item['seconds'])}" if item["seconds"] else ""))
                if item["status"] == "running":
                    render_item_progress(item)
                if item["error"]:
                    st.error(item["error"])
                if item["draft_url"]:
                    st.markdown(f"[Ouvrir le brouillon dans WordPress]({item['draft_url']})")
        with st.expander("Journal détaillé", expanded=public["status"] == "running"):
            lines = public["logs"][-80:]
            st.code("\n".join(lines) if lines else "Rien pour l'instant.", language=None, wrap_lines=True)

    live_view()


def fmt_seconds(total: int | float) -> str:
    total = int(total)
    return f"{total // 60} min {total % 60:02d} s" if total >= 60 else f"{total} s"


def fmt_count(n: int) -> str:
    return f"{n:,}".replace(",", " ")


def render_item_progress(item: dict) -> None:
    """Avancement détaillé de l'article en cours : étape, barre en %, et ce que le LLM a déjà renvoyé."""
    live = item["live"]
    step = item["step"]
    st.progress(item["fraction"], text=f"{round(item['fraction'] * 100)} %  ·  {STEP_LABEL.get(step, 'Démarrage…')}")
    if step == "translate" and live.get("note"):
        st.caption(f"ℹ️ Changement de modèle : {live['note']}")
    if step == "load" or not step:
        st.caption("Téléchargement de la page et extraction du texte…")
    elif step == "publish":
        st.caption("Création du brouillon dans WordPress…")
    elif step == "translate":
        engine = ENGINE_LABEL.get(live.get("engine", ""), live.get("engine", ""))
        who = f"{engine} ({live['model']})" if live.get("model") else engine
        essai = f", essai {live['attempt']}" if live.get("attempt", 1) > 1 else ""
        phase = live.get("phase")
        if not live:
            st.caption("Préparation de la requête (lecture des règles de la revue)…")
        elif phase == "retry":
            st.caption(f"⏳ {who} : quota ou surcharge, nouvel essai dans {live.get('wait', '?')} s.")
        elif phase == "waiting":
            st.caption(f"⏳ {who} réfléchit{essai} : aucun texte reçu depuis {fmt_seconds(time.time() - live['since'])}. "
                       "Un long article peut demander plusieurs minutes avant le premier mot.")
        else:
            expected = live.get("expected") or 0
            share = f" sur environ {fmt_count(expected)} ({round(live.get('fraction', 0) * 100)} %)" if expected else ""
            st.caption(f"✍️ Réception de la traduction de {who}{essai} : {fmt_count(live.get('chars', 0))} caractères{share}.")
            if live.get("thought_tokens"):
                st.caption(f"Réflexion du modèle : {fmt_count(live['thought_tokens'])} jetons.")
            if live.get("title"):
                st.write(f"Titre traduit : **{live['title']}**")
            if live.get("tail"):
                st.code(live["tail"][-300:], language=None, wrap_lines=True)


def render_results(cfg: dict) -> None:
    items = all_results(cfg)
    st.title("Traductions faites")
    st.write("Cliquez sur un titre pour relire la traduction et cocher les points à vérifier avant de publier dans WordPress.")
    if st.session_state.get("sync_error"):
        st.warning(f"L'état des brouillons n'a pas pu être vérifié dans WordPress ({st.session_state['sync_error']}).")
    filter_key = st.radio("Filtre", ["all", "brouillon", "corbeille"], format_func=lambda x: {"all": "Toutes", "brouillon": "Brouillons dans WordPress", "corbeille": "Corbeille"}[x], horizontal=True)
    query = st.text_input("Rechercher un titre…")
    shown = []
    for result in items:
        gone = result.get("wp_status") in GONE
        if result.get("mode") == "apercu":
            continue
        if filter_key == "brouillon" and not (result.get("mode") == "brouillon" and result.get("wp_status") in EXISTS_IN_WP):
            continue
        if filter_key == "corbeille" and not gone:
            continue
        if filter_key == "all" and gone:
            continue
        if query.strip() and query.lower() not in f"{result['title']} {result['source_title']}".lower():
            continue
        shown.append(result)
    if not shown:
        st.info("Aucune traduction ne correspond.")
        return
    for result in shown:
        short, long = result_state(result)
        with st.container(border=True):
            st.markdown(f"**{result['title']}** — {short}")
            st.caption(long)
            st.write(result["source_title"])
            if result.get("warnings"):
                st.warning(f"{result['warnings']} avertissement(s)")
            else:
                st.success("Rien de spécial")
            c1, c2, c3 = st.columns(3)
            if result.get("draft_url") and result.get("wp_status") not in GONE:
                c1.markdown(f"[Ouvrir dans WordPress]({result['draft_url']})")
            if result.get("source_url"):
                c2.markdown(f"[Voir l'original]({result['source_url']})")
            if result.get("wp_status") in GONE and c3.button("Retirer définitivement de la liste", key=f"archive-{result['id']}"):
                try:
                    session_store().archive_result(result["id"])
                    st.rerun()
                except StoreError as e:
                    st.error(str(e))
            if st.button("Voir la fiche", key=f"view-{result['id']}"):
                st.session_state.result_id = result["id"]
                st.rerun()
    rid = st.session_state.get("result_id")
    if rid:
        result = session_store().result(rid)
        st.markdown("---")
        st.subheader(result["title"])
        if st.button("Fermer la fiche", key="close-result-sheet"):
            st.session_state.pop("result_id", None)
            st.rerun()
        st.download_button("Télécharger le JSON", data=json.dumps(result, ensure_ascii=False, indent=2), file_name=f"{rid}.json", mime="application/json")
        if result.get("html"):
            components.html(result["html"], height=700, scrolling=True)
        for key, title in (("warnings", "À signaler"), ("fixes", "Corrections"), ("to_check", "À vérifier"), ("manual", "Actions manuelles")):
            values = result.get(key) or []
            if values:
                st.markdown(f"### {title}")
                for value in values:
                    st.write(f"- {value}")


def render_settings(cfg: dict) -> None:
    account = account_state(cfg)
    st.title("Réglages")
    with st.form("settings"):
        site = st.text_input("Site", value=cfg["wordpress"]["site"])
        mode = st.selectbox("Type de site", ["selfhosted", "wpcom"], index=0 if cfg["wordpress"]["mode"] == "selfhosted" else 1, format_func=lambda x: "WordPress auto-hébergé" if x == "selfhosted" else "WordPress.com")
        engines = st.multiselect("Outils de traduction", ["gemini", "gpt"], default=cfg["llm"]["engines"], format_func=lambda x: ENGINE_LABEL.get(x, x))
        submitted = st.form_submit_button("Enregistrer les modifications", type="primary")
    if submitted:
        old_mode = cfg["wordpress"]["mode"]
        old_site = cfg["wordpress"]["site"]
        save_config(site=site, mode=mode, engines=engines)
        if mode != old_mode or site.rstrip("/") != old_site.rstrip("/"):
            disconnect()
        st.success("Réglages enregistrés.")
        st.rerun()
    st.markdown("### Compte utilisé pour créer les brouillons")
    st.write(
        f"Le programme se connecte à {cfg['wordpress']['site']} avec un compte dédié et un mot de passe d'application. Conseillé : un compte **Contributeur**, qui peut créer des brouillons mais jamais publier."
        if cfg["wordpress"]["mode"] == "selfhosted"
        else "Dans cette interface Streamlit, la connexion demandée reste un nom d'utilisateur WordPress et un mot de passe d'application."
    )
    if account.get("connected"):
        roles = ", ".join(ROLE_LABEL.get(r, r) for r in account.get("roles", []))
        st.success(f"Connecté en tant que {account.get('name') or account.get('username')}" + (f" — rôle : {roles}" if roles else ""))
        st.write("Peut créer des brouillons" if account.get("can_create") else "Ne peut pas créer de brouillons")
        st.write("PEUT publier (déconseillé)" if account.get("can_publish") else "Ne peut pas publier")
    elif account.get("configured"):
        st.error(account.get("error") or "Le site refuse la connexion avec le compte enregistré.")
    else:
        st.warning("Aucun compte enregistré : les brouillons ne peuvent pas encore être créés.")
    connect_form(cfg)
    if account.get("connected") and st.button("Déconnecter ce compte"):
        disconnect()
        st.rerun()
    st.markdown("### Explication sur la traduction en ligne")
    st.info("Sur Streamlit Community Cloud, la traduction passe par l'API Gemini avec OpenAI en secours, au lieu du navigateur local de la version main.")
    st.caption("L'ordre des moteurs reste celui de config.toml : le premier est essayé d'abord, le suivant prend le relais s'il est indisponible.")


def render_help() -> None:
    st.title("Aide")
    faq = [
        (
            "Comment traduire un article ?",
            "1. Ouvrez la liste des articles à traduire et ajoutez des adresses ou des fichiers .md. 2. Cliquez sur « Traduire et créer le brouillon ». 3. Retrouvez le brouillon dans « Traductions faites » puis relisez-le dans WordPress.",
        ),
        (
            "Le programme peut-il publier, modifier ou supprimer des articles sur le site ?",
            "Non. Il ne crée que des brouillons. La publication se fait toujours par vous, dans WordPress.",
        ),
        (
            "Combien de temps dure une traduction ?",
            "Environ une minute par article, parfois plus selon la longueur et l'API utilisée. Il n'y a pas de fenêtre navigateur locale à laisser ouverte dans cette version en ligne.",
        ),
        (
            "Faut-il se connecter à Gemini ?",
            "En ligne, il faut fournir les clés API côté déploiement Streamlit Cloud. Il n'y a pas de connexion navigateur Gemini dans cette version.",
        ),
        (
            "Que dois-je vérifier avant de publier ?",
            "Relisez le brouillon en entier, vérifiez la catégorie, les étiquettes, la légende et les points listés dans la fiche de relecture.",
        ),
        (
            "Un article est marqué « Erreur » : que faire ?",
            "Réessayez la traduction. Si la source bloque la lecture, copiez le texte dans un fichier .md et importez-le.",
        ),
        (
            "J'ai retraduit un article : il y a maintenant deux brouillons",
            "C'est normal : l'ancien brouillon n'est jamais supprimé automatiquement. Mettez-le à la corbeille vous-même dans WordPress.",
        ),
        (
            "Où sont rangés les fichiers ?",
            "La liste des articles, les fichiers .md importés, les fiches de relecture et les résultats sont stockés dans l'espace de travail de l'application. Sur Streamlit Community Cloud, ce stockage local peut être réinitialisé au redémarrage : il ne faut donc pas le considérer comme une sauvegarde durable.",
        ),
    ]
    for i, (question, answer) in enumerate(faq):
        with st.expander(question, expanded=i == 0):
            st.write(answer)


def _start_run_action(cfg: dict, mode: str, keys: list[str] | None = None, force: bool = False) -> None:
    try:
        if mode == "brouillon" and not st.session_state.get("wp_account"):
            raise StoreError("Configurez d'abord votre compte WordPress (menu Réglages).")
        ensure_llm_keys()
        start_run(cfg, mode, keys, force)
        st.session_state.page = "running"
    except Exception as e:
        st.session_state.flash_error = str(e)


def main() -> None:
    if not check_password():
        return
    cfg = load_config()
    apply_wp_connection(cfg)
    page = render_sidebar(st.session_state.get("page", "dashboard"))
    if st.session_state.get("flash_error"):
        st.error(st.session_state.pop("flash_error"))
    if not st.session_state.get("wp_account"):
        connect_form(cfg)
        st.stop()
    if page == "dashboard":
        render_dashboard(cfg)
    elif page in {"articles", "articles_add"}:
        render_articles(cfg)
    elif page == "running":
        render_running(cfg)
    elif page == "results":
        render_results(cfg)
    elif page == "settings":
        render_settings(cfg)
    else:
        render_help()


if __name__ == "__main__":
    main()
