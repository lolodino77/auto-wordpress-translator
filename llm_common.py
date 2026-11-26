"""Ce qui est commun à tous les moteurs de traduction (navigateur ou API) : erreurs et lecture de la réponse du LLM.

Ne dépend pas de Playwright : utilisable sur un serveur sans navigateur (Streamlit Community Cloud)."""
import re
from typing import NamedTuple

END_MARK = "<!--FIN-->"


class LLMUnavailable(Exception):
    """Site inutilisable (déconnecté, captcha, quota, interface changée…)."""


class LLMRefused(ValueError):
    """Le LLM a répondu sans traduire (« Je suis une IA basée sur du texte. Cela dépasse mes capacités. »…).
    Sous-classe de ValueError : la pipeline la traite comme une réponse refusée, donc nouvel essai dans une nouvelle
    conversation, puis moteur suivant."""



class Answer(NamedTuple):
    title: str
    tags: list[str]
    category: str | None  # None si le LLM n'en a pas proposé
    html: str
    to_check: list[str]  # points signalés par le LLM pour la relecture humaine
    slug: str | None = None  # identifiant (URL) proposé par le LLM, à nettoyer avec rules.make_slug
    summary: str | None = None  # résumé de la thèse de l'auteur, pour l'introduction du traducteur


def parse_answer(raw: str) -> Answer:
    """Découpe la réponse du LLM : TITRE, puis TAGS / CATEGORIE / SLUG (dans cet ordre ou non), '---', corps HTML,
    <!--A_VERIFIER:...-->."""
    raw = raw.replace(END_MARK, "").strip()
    m = re.search(r"TITRE\s*:\s*(.+?)\s*\n(.*?)\n\s*-{3,}\s*\n(.*)", raw, re.S)
    if m and re.search(r"(?m)^\s*<", m.group(2)):
        m = None  # ce « --- » est dans le corps de l'article, pas le séparateur : l'en-tête n'en a pas
    if not m:
        # ChatGPT oublie parfois la ligne « --- » : l'en-tête (TITRE, TAGS, CATEGORIE, SLUG, RESUME) se termine alors
        # à la première ligne qui n'est ni un de ces champs ni vide, et le corps commence là.
        m = re.search(r"TITRE\s*:\s*([^\n]+?)[ \t]*\n((?:[ \t]*(?:TAGS|CATEGORIE|SLUG|RESUME)[ \t]*:[^\n]*(?:\n|$)|[ \t]*\n)*)"
                      r"(?:[ \t]*-{3,}[ \t]*\n)?(.*)", raw, re.S)
    if not m or not m.group(3).strip():
        raise ValueError("Format de réponse inattendu (TITRE/TAGS/--- manquants)")
    fields = {k.upper(): v.strip() for k, v in re.findall(r"(?m)^\s*(TAGS|CATEGORIE|SLUG|RESUME)\s*:\s*(.*)$", m.group(2))}
    if not fields.get("TAGS"):
        raise ValueError("Format de réponse inattendu (TAGS manquant)")
    title, tags, category, slug, html = m.group(1), fields["TAGS"], fields.get("CATEGORIE"), fields.get("SLUG"), m.group(3).strip()
    to_check: list[str] = []
    check = re.search(r"<!--\s*A_VERIFIER\s*:(.*?)-->", html, re.S)
    if check:
        items = (re.sub(r"\s*;\s*rien\s*$", "", s.strip(), flags=re.I) for s in re.split(r"\s*;;\s*|\n", check.group(1)))
        to_check = [s for s in items if s and s.lower() != "rien"]
        html = (html[: check.start()] + html[check.end():]).strip()
    if category and category.strip().lower() in {"aucune", "aucun", "none", ""}:
        category = None
    # Garde-fou : le LLM a parfois recopié l'anglais sans traduire
    en = len(re.findall(r"\b(the|and|of|that|is)\b", html, re.I))
    fr = len(re.findall(r"\b(le|la|les|des|et|est|que|une?)\b", html, re.I))
    if en > fr:
        raise ValueError("La réponse semble ne pas être traduite en français")
    # séparateur = virgule, sauf entre deux chiffres (« Jérémie 29,11 » est UNE étiquette)
    return Answer(title, [t.strip() for t in re.split(r"(?<!\d),|,(?!\d)", tags) if t.strip()], category and category.strip(), html, to_check,
                  slug or None, fields.get("RESUME") or None)
