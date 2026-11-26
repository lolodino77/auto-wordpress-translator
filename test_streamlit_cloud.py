"""Tests de la version Streamlit Community Cloud : traduction par API (llm_api.py), identifiants WordPress lus dans
l'environnement, et absence de dépendance à Playwright. Faux réseau : aucun appel réel."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import llm_api
from llm_common import LLMRefused, LLMUnavailable

ANSWER = "TITRE: Titre\nTAGS: foi, Bible\nSLUG: titre\n---\n<p>Le texte est là.</p>\n<!--A_VERIFIER: rien-->\n<!--FIN-->"


def response(status: int, data=None, text: str = ""):
    r = mock.Mock(status_code=status, text=text)
    r.json.return_value = data or {}
    return r


def gemini_ok(text: str):
    return response(200, {"candidates": [{"content": {"parts": [{"text": "réflexion", "thought": True},
                                                                  {"text": text}]}}]})


class Unfence(unittest.TestCase):
    def test_takes_the_html_block_with_the_translation(self):
        raw = f"Voici la traduction :\n```html\n{ANSWER}\n```\nBonne lecture."
        self.assertEqual(llm_api.unfence(raw), ANSWER)

    def test_unclosed_block_is_kept_to_the_end(self):
        self.assertEqual(llm_api.unfence(f"```html\n{ANSWER}"), ANSWER)

    def test_without_block_text_is_unchanged(self):
        self.assertEqual(llm_api.unfence(ANSWER), ANSWER)


class ApiTranslator(unittest.TestCase):
    def test_gemini_answer_without_thoughts_and_fences(self):
        t = llm_api.ApiTranslator({"gemini": "k"})
        with mock.patch.object(llm_api.requests, "post", return_value=gemini_ok(f"```html\n{ANSWER}\n```")) as post:
            self.assertEqual(t.translate("gemini", "prompt"), ANSWER)
        self.assertEqual(post.call_args.kwargs["headers"], {"x-goog-api-key": "k"})
        self.assertIn("gemini-pro-latest", post.call_args.args[0])

    def test_model_from_config(self):
        t = llm_api.ApiTranslator({"gemini": "k"}, {"gemini": "gemini-flash-latest"})
        with mock.patch.object(llm_api.requests, "post", return_value=gemini_ok(ANSWER)) as post:
            t.translate("gemini", "prompt")
        self.assertIn("gemini-flash-latest", post.call_args.args[0])

    def test_openai_answer(self):
        t = llm_api.ApiTranslator({"gpt": "k"})
        ok = response(200, {"choices": [{"message": {"content": ANSWER}}]})
        with mock.patch.object(llm_api.requests, "post", return_value=ok) as post:
            self.assertEqual(t.translate("gpt", "prompt"), ANSWER)
        self.assertEqual(post.call_args.kwargs["json"]["model"], "gpt-5")

    def test_missing_key_makes_the_engine_unavailable(self):
        with self.assertRaises(LLMUnavailable) as e:
            llm_api.ApiTranslator({"gemini": ""}).translate("gemini", "prompt")
        self.assertIn("GEMINI_API_KEY", str(e.exception))

    def test_quota_is_retried_then_gives_up(self):
        t = llm_api.ApiTranslator({"gemini": "k"})
        with mock.patch.object(llm_api.requests, "post", return_value=response(429, text="quota")) as post, \
                mock.patch.object(llm_api.time, "sleep") as sleep:
            with self.assertRaises(LLMUnavailable) as e:
                t.translate("gemini", "prompt")
        self.assertEqual(post.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
        self.assertIn("quota", str(e.exception))

    def test_transient_error_then_success(self):
        t = llm_api.ApiTranslator({"gemini": "k"})
        with mock.patch.object(llm_api.requests, "post", side_effect=[response(503), gemini_ok(ANSWER)]), \
                mock.patch.object(llm_api.time, "sleep"):
            self.assertEqual(t.translate("gemini", "prompt"), ANSWER)

    def test_bad_key_is_not_retried(self):
        t = llm_api.ApiTranslator({"gemini": "k"})
        with mock.patch.object(llm_api.requests, "post", return_value=response(400, text="API key not valid")) as post:
            with self.assertRaises(LLMUnavailable):
                t.translate("gemini", "prompt")
        self.assertEqual(post.call_count, 1)

    def test_refusal_and_blocked_prompt_are_retryable_refusals(self):
        t = llm_api.ApiTranslator({"gemini": "k"})
        with mock.patch.object(llm_api.requests, "post", return_value=gemini_ok("Je suis une IA basée sur du texte.")):
            with self.assertRaises(LLMRefused):
                t.translate("gemini", "prompt")
        with mock.patch.object(llm_api.requests, "post", return_value=response(200, {"promptFeedback": {"blockReason": "OTHER"}})):
            with self.assertRaises(LLMRefused):
                t.translate("gemini", "prompt")

    def test_pipeline_uses_it_like_the_browser(self):
        """translate_article accepte l'objet API à la place du navigateur et passe au moteur suivant sans clé."""
        import pipeline
        from extract import Article

        art = Article(url="https://exemple.org/a", title="A title", text="The text of the article. " * 20)
        cfg = {"llm": {"engines": ["gpt", "gemini"], "prompt": "{title}{text}{specs}{categories}{headings_info}"},
               "specs": {"dir": "spec"}}
        t = llm_api.ApiTranslator({"gemini": "k"})
        with mock.patch.object(llm_api.requests, "post", return_value=gemini_ok(ANSWER)), \
                mock.patch.object(pipeline, "load_specs", return_value="règles"):
            res = pipeline.translate_article(art, cfg, t)
        self.assertEqual((res.engine, res.title), ("gemini", "Titre"))


class SessionCredentials(unittest.TestCase):
    """Chaque personne a son propre compte : identifiants gardés dans sa session, jamais sur le disque ni partagés."""

    def test_selfhosted_uses_the_session_account_and_not_the_file(self):
        import wp_selfhosted

        with tempfile.TemporaryDirectory() as d, mock.patch.object(wp_selfhosted, "CRED_FILE", Path(d) / "absent.json"):
            wp_selfhosted.use_credentials("alice", "pw-alice")
            self.assertEqual(wp_selfhosted._auth(), ("alice", "pw-alice"))
            wp_selfhosted.use_credentials(None)
            with self.assertRaises(FileNotFoundError):  # pas de compte de secours : rien n'est utilisé à la place
                wp_selfhosted._auth()

    def test_selfhosted_session_does_not_leak_to_another_thread(self):
        """Deux sessions Streamlit tournent dans deux fils d'exécution distincts : l'un ne voit pas le compte de l'autre."""
        import threading
        import wp_selfhosted

        wp_selfhosted.use_credentials("alice", "pw-alice")
        seen = {}

        def other_session():
            try:
                seen["value"] = wp_selfhosted._auth()
            except Exception as e:  # noqa: BLE001
                seen["value"] = type(e).__name__

        t = threading.Thread(target=other_session)
        t.start()
        t.join()
        wp_selfhosted.use_credentials(None)
        self.assertNotEqual(seen["value"], ("alice", "pw-alice"))

    def test_selfhosted_check_does_not_write_a_file(self):
        import wp_selfhosted

        with tempfile.TemporaryDirectory() as d, mock.patch.object(wp_selfhosted, "CRED_FILE", Path(d) / "c.json"), \
                mock.patch.object(wp_selfhosted.requests, "get", return_value=response(200, {"slug": "alice"})):
            who = wp_selfhosted.check_credentials("exemple.org", "alice", "pw")
            self.assertEqual(who["slug"], "alice")
            self.assertFalse((Path(d) / "c.json").exists())

    def test_wpcom_uses_the_session_token(self):
        import wp

        with tempfile.TemporaryDirectory() as d, mock.patch.object(wp, "TOKEN_FILE", Path(d) / "absent.json"):
            wp.use_token("jeton-alice")
            self.assertEqual(wp._headers(), {"Authorization": "Bearer jeton-alice"})
            wp.use_token(None)
            with self.assertRaises(FileNotFoundError):
                wp._headers()


class NoPlaywright(unittest.TestCase):
    def test_pipeline_imports_without_playwright(self):
        """Sur Streamlit Cloud, Playwright n'est pas installé : la pipeline doit s'importer quand même."""
        code = ("import sys; sys.modules['playwright'] = None; sys.modules['playwright.sync_api'] = None; "
                "import agent, pipeline, llm_api, extract; print('ok')")
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                             cwd=Path(__file__).parent, timeout=120)
        self.assertEqual(out.stdout.strip(), "ok", out.stderr)

    def test_cloud_requirements_do_not_pull_the_browser(self):
        text = (Path(__file__).parent / "streamlit_cloud" / "requirements.txt").read_text(encoding="utf-8").lower()
        req = [line.split("#")[0].strip() for line in text.splitlines() if line.split("#")[0].strip()]
        self.assertTrue(any(r.startswith("streamlit") for r in req))
        self.assertFalse(any("playwright" in r for r in req))


if __name__ == "__main__":
    unittest.main()
