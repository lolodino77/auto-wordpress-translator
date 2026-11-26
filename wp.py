"""Publication de brouillons sur WordPress.com (forfait gratuit) via l'API OAuth2 publique."""
import contextvars
import json
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import requests
import truststore

# Utilise le magasin de certificats de Windows : évite « CERTIFICATE_VERIFY_FAILED » quand un
# antivirus/proxy inspecte le HTTPS avec son propre certificat racine.
truststore.inject_into_ssl()

API = "https://public-api.wordpress.com"
TOKEN_FILE = Path("wp_token.json")
REDIRECT = "http://localhost:8765/callback"


def authorize_url(client_id: str, scope: str | None = None, blog: str | None = None) -> str:
    """URL d'autorisation OAuth. `scope` (séparés par des espaces) limite les droits demandés, par exemple
    « posts taxonomy » (créer/éditer des articles + étiquettes et catégories, rien d'autre) ; `blog` limite le jeton à
    un seul site. Sans scope, WordPress.com accorde son ensemble de droits par défaut (bien plus large)."""
    params = {"client_id": client_id, "redirect_uri": REDIRECT, "response_type": "code"}
    if scope:
        params["scope"] = scope
    if blog:
        params["blog"] = blog
    return f"{API}/oauth2/authorize?" + urlencode(params)


def authorize(client_id: str, client_secret: str, scope: str | None = None, blog: str | None = None) -> None:
    """À lancer UNE fois : ouvre le navigateur, récupère le code, sauvegarde le token."""
    got = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            got.update(parse_qs(urlparse(self.path).query))
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write("Autorisation reçue, vous pouvez fermer cet onglet.".encode())

        def log_message(self, *a):
            pass

    server = HTTPServer(("localhost", 8765), Handler)
    threading.Thread(target=server.handle_request, daemon=True).start()
    webbrowser.open(authorize_url(client_id, scope, blog))
    while "code" not in got:
        if "error" in got:
            raise RuntimeError(f"Autorisation refusée : {got['error']}")
        time.sleep(0.5)
    r = requests.post(
        f"{API}/oauth2/token",
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": REDIRECT,
            "grant_type": "authorization_code",
            "code": got["code"][0],
        },
        timeout=30,
    )
    r.raise_for_status()
    TOKEN_FILE.write_text(json.dumps(r.json()), encoding="utf-8")
    print("Token sauvegardé dans", TOKEN_FILE)


# Jeton saisi par l'utilisateur dans l'interface en ligne (streamlit_cloud/) : propre à sa session, en mémoire seulement.
_session_token: contextvars.ContextVar[str | None] = contextvars.ContextVar("wpcom_session_token", default=None)


def use_token(token: str | None) -> None:
    """Jeton à utiliser dans ce fil d'exécution (None : aucun, on revient à wp_token.json)."""
    _session_token.set(token or None)


def check_token(site: str, token: str) -> dict:
    """Vérifie un jeton auprès de WordPress.com, sans rien enregistrer. Retourne la description du compte."""
    r = requests.get(f"{API}/rest/v1.1/me", headers={"Authorization": f"Bearer {token}"}, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"Jeton refusé par WordPress.com : HTTP {r.status_code} {r.text[:300]}")
    return r.json()


def _headers() -> dict:
    token = _session_token.get() or json.loads(TOKEN_FILE.read_text(encoding="utf-8"))["access_token"]
    return {"Authorization": f"Bearer {token}"}


def list_categories(site: str) -> list[str]:
    """Noms des catégories existantes du site (la spec demande de choisir une catégorie)."""
    r = requests.get(f"{API}/rest/v1.1/sites/{site}/categories", params={"number": 100},
                     headers=_headers(), timeout=30)
    r.raise_for_status()
    return [c["name"] for c in r.json().get("categories", [])]


def create_draft(site: str, title: str, html: str, tags: list[str], categories: list[str] | None = None,
                 slug: str | None = None) -> str:
    """Crée un brouillon et retourne son URL d'édition/prévisualisation. `slug` = identifiant de l'URL de l'article."""
    data = {"title": title, "content": html, "status": "draft", "tags": ",".join(tags)}
    if categories:
        data["categories"] = ",".join(categories)
    if slug:
        data["slug"] = slug
    r = requests.post(f"{API}/rest/v1.1/sites/{site}/posts/new", headers=_headers(), data=data, timeout=60)
    r.raise_for_status()
    return r.json().get("URL", "")


if __name__ == "__main__":
    import sys

    authorize(sys.argv[1], sys.argv[2])
