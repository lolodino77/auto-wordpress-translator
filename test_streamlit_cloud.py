"""Tests de la version Streamlit Community Cloud : traduction par API en flux continu (llm_api.py) et son avancement,
identifiants WordPress propres à chaque session, et absence de dépendance à Playwright. Faux réseau : aucun appel réel."""
import json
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
BIG = ("TITRE: Le grand titre\nTAGS: foi, Bible\nSLUG: grand-titre\n---\n<p>" + "mot " * 400
       + "</p>\n<!--A_VERIFIER: rien-->\n<!--FIN-->")


def sse(*chunks):
    """Réponse HTTP en flux (SSE) : un « data: … » par morceau, comme le font Gemini et OpenAI."""
    lines = []
    for c in chunks:
        lines.append(("data: " + (c if isinstance(c, str) else json.dumps(c, ensure_ascii=False))).encode("utf-8"))
        lines.append(b"")
    r = mock.Mock(status_code=200, text="")
    r.iter_lines.return_value = iter(lines)
    return r


def error(status: int, text: str = ""):
    return mock.Mock(status_code=status, text=text)


def response(status: int, data=None, text: str = ""):
    """Réponse HTTP ordinaire (non diffusée), pour les appels à WordPress."""
    r = mock.Mock(status_code=status, text=text)
    r.json.return_value = data or {}
    return r


def gem(text: str, finish: str | None = None, thought: bool = False, thoughts: int = 0):
    part = {"text": text, **({"thought": True} if thought else {})}
    cand = {"content": {"parts": [part]}, **({"finishReason": finish} if finish else {})}
    return {"candidates": [cand], **({"usageMetadata": {"thoughtsTokenCount": thoughts}} if thoughts else {})}


def pieces(text: str, n: int) -> list[str]:
    size = max(len(text) // n, 1)
    return [text[i:i + size] for i in range(0, len(text), size)]


def gemini_stream(text: str, n: int = 3, finish: str = "STOP"):
    parts = pieces(text, n)
    return sse(gem("réflexion", thought=True), *[gem(p) for p in parts[:-1]], gem(parts[-1], finish))


def openai_stream(text: str, n: int = 3, finish: str = "stop"):
    chunks = [{"choices": [{"delta": {"content": p}}]} for p in pieces(text, n)]
    return sse(*chunks, {"choices": [{"delta": {}, "finish_reason": finish}]}, "[DONE]")


class Unfence(unittest.TestCase):
    def test_takes_the_html_block_with_the_translation(self):
        raw = f"Voici la traduction :\n```html\n{ANSWER}\n```\nBonne lecture."
        self.assertEqual(llm_api.unfence(raw), ANSWER)

    def test_unclosed_block_is_kept_to_the_end(self):
        self.assertEqual(llm_api.unfence(f"```html\n{ANSWER}"), ANSWER)

    def test_without_block_text_is_unchanged(self):
        self.assertEqual(llm_api.unfence(ANSWER), ANSWER)


class ApiTranslator(unittest.TestCase):
    def setUp(self):
        llm_api._cooldown.clear()  # la mémoire des modèles refusés est partagée : chaque test repart de zéro

    def test_gemini_answer_without_thoughts_and_fences(self):
        t = llm_api.ApiTranslator({"gemini": "k"})
        with mock.patch.object(llm_api.requests, "post", return_value=gemini_stream(f"```html\n{ANSWER}\n```")) as post:
            self.assertEqual(t.translate("gemini", "prompt"), ANSWER)
        self.assertEqual(post.call_args.kwargs["headers"], {"x-goog-api-key": "k"})
        self.assertIn(llm_api.DEFAULT_MODELS["gemini"][0], post.call_args.args[0])
        self.assertIn("streamGenerateContent", post.call_args.args[0])
        self.assertTrue(post.call_args.kwargs["stream"])

    def test_model_from_config(self):
        t = llm_api.ApiTranslator({"gemini": "k"}, {"gemini": "gemini-flash-latest"})
        with mock.patch.object(llm_api.requests, "post", return_value=gemini_stream(ANSWER)) as post:
            t.translate("gemini", "prompt")
        self.assertIn("gemini-flash-latest", post.call_args.args[0])

    def test_openai_answer(self):
        t = llm_api.ApiTranslator({"gpt": "k"})
        with mock.patch.object(llm_api.requests, "post", return_value=openai_stream(ANSWER)) as post:
            self.assertEqual(t.translate("gpt", "prompt"), ANSWER)
        self.assertEqual(post.call_args.kwargs["json"]["model"], "gpt-5")
        self.assertTrue(post.call_args.kwargs["json"]["stream"])

    def test_accents_survive_the_stream(self):
        t = llm_api.ApiTranslator({"gemini": "k"})
        with mock.patch.object(llm_api.requests, "post", return_value=gemini_stream(ANSWER, n=40)):
            self.assertIn("là", t.translate("gemini", "prompt"))

    def test_missing_key_makes_the_engine_unavailable(self):
        with self.assertRaises(LLMUnavailable) as e:
            llm_api.ApiTranslator({"gemini": ""}).translate("gemini", "prompt")
        self.assertIn("GEMINI_API_KEY", str(e.exception))

    def test_quota_is_retried_then_gives_up_with_a_single_model(self):
        t = llm_api.ApiTranslator({"gemini": "k"}, {"gemini": "m1"})
        with mock.patch.object(llm_api.requests, "post", return_value=error(429, "quota")) as post, \
                mock.patch.object(llm_api.time, "sleep") as sleep:
            with self.assertRaises(LLMUnavailable) as e:
                t.translate("gemini", "prompt")
        self.assertEqual(post.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
        self.assertIn("quota", str(e.exception))

    def test_transient_error_moves_to_the_next_model_without_waiting(self):
        t = llm_api.ApiTranslator({"gemini": "k"}, {"gemini": "m1,m2"})
        with mock.patch.object(llm_api.requests, "post", side_effect=[error(503), gemini_stream(ANSWER)]) as post, \
                mock.patch.object(llm_api.time, "sleep") as sleep:
            self.assertEqual(t.translate("gemini", "prompt"), ANSWER)
        self.assertIn("m2", post.call_args.args[0])
        sleep.assert_not_called()

    # --- repli entre modèles (compte gratuit : le modèle Pro n'a aucun quota) ---------------------------------------
    def test_the_default_models_are_free_tier_flash_models_not_pro(self):
        models = llm_api.DEFAULT_MODELS["gemini"]
        self.assertGreaterEqual(len(models), 3)
        self.assertFalse(any("pro" in m for m in models))

    def test_quota_on_the_first_model_falls_back_to_the_next_one(self):
        t = llm_api.ApiTranslator({"gemini": "k"}, {"gemini": ["m1", "m2", "m3"]}, log=(logs := []).append,
                                  on_progress=(infos := []).append)
        quota = error(429, json.dumps({"error": {"code": 429, "message": "You exceeded your current quota"}}))
        with mock.patch.object(llm_api.requests, "post", side_effect=[quota, quota, gemini_stream(ANSWER)]) as post, \
                mock.patch.object(llm_api.time, "sleep") as sleep:
            self.assertEqual(t.translate("gemini", "prompt"), ANSWER)
        urls = [c.args[0] for c in post.call_args_list]
        self.assertTrue("m1" in urls[0] and "m2" in urls[1] and "m3" in urls[2])
        sleep.assert_not_called()  # on change de modèle tout de suite, sans attendre
        self.assertIn("m3", "\n".join(logs))
        self.assertTrue(any("m2" in i.get("note", "") and "m1" in i.get("note", "") for i in infos))
        self.assertEqual(infos[-1]["model"], "m3")

    def test_a_refused_model_is_skipped_for_the_next_articles(self):
        t = llm_api.ApiTranslator({"gemini": "k"}, {"gemini": "m1,m2"})
        with mock.patch.object(llm_api.requests, "post", side_effect=[error(429, "quota"), gemini_stream(ANSWER)]):
            t.translate("gemini", "prompt")
        # autre article, autre traducteur : m1 est encore « en pause », on commence directement par m2
        t2 = llm_api.ApiTranslator({"gemini": "k"}, {"gemini": "m1,m2"})
        with mock.patch.object(llm_api.requests, "post", return_value=gemini_stream(ANSWER)) as post:
            t2.translate("gemini", "prompt")
        self.assertEqual(post.call_count, 1)
        self.assertIn("m2", post.call_args.args[0])

    def test_unknown_model_is_skipped(self):
        t = llm_api.ApiTranslator({"gemini": "k"}, {"gemini": "inconnu,m2"})
        with mock.patch.object(llm_api.requests, "post", side_effect=[error(404, "not found"), gemini_stream(ANSWER)]):
            self.assertEqual(t.translate("gemini", "prompt"), ANSWER)

    def test_bad_key_stops_at_once_without_trying_the_other_models(self):
        t = llm_api.ApiTranslator({"gemini": "k"}, {"gemini": "m1,m2,m3"})
        with mock.patch.object(llm_api.requests, "post", return_value=error(400, "API key not valid")) as post:
            with self.assertRaises(LLMUnavailable):
                t.translate("gemini", "prompt")
        self.assertEqual(post.call_count, 1)

    def test_when_every_model_is_out_of_quota_the_error_names_them_all(self):
        t = llm_api.ApiTranslator({"gemini": "k"}, {"gemini": "m1,m2"})
        with mock.patch.object(llm_api.requests, "post", return_value=error(429, "quota")), \
                mock.patch.object(llm_api.time, "sleep"):
            with self.assertRaises(LLMUnavailable) as e:
                t.translate("gemini", "prompt")
        msg = str(e.exception)
        self.assertIn("m1 : quota dépassé", msg)
        self.assertIn("m2 : quota dépassé", msg)
        self.assertIn("aistudio.google.com/rate-limit", msg)

    def test_models_can_be_given_as_a_comma_separated_string_or_a_list(self):
        self.assertEqual(llm_api.as_models(" a, b ,,c "), ["a", "b", "c"])
        self.assertEqual(llm_api.as_models(["a", " b "]), ["a", "b"])
        self.assertEqual(llm_api.ApiTranslator({}, {"gemini": ""}).models["gemini"], llm_api.DEFAULT_MODELS["gemini"])

    def test_bad_key_is_not_retried(self):
        t = llm_api.ApiTranslator({"gemini": "k"})
        with mock.patch.object(llm_api.requests, "post", return_value=error(400, "API key not valid")) as post:
            with self.assertRaises(LLMUnavailable):
                t.translate("gemini", "prompt")
        self.assertEqual(post.call_count, 1)

    def test_refusal_and_blocked_prompt_are_retryable_refusals(self):
        t = llm_api.ApiTranslator({"gemini": "k"})
        with mock.patch.object(llm_api.requests, "post", return_value=gemini_stream("Je suis une IA basée sur du texte.")):
            with self.assertRaises(LLMRefused):
                t.translate("gemini", "prompt")
        with mock.patch.object(llm_api.requests, "post", return_value=sse({"promptFeedback": {"blockReason": "OTHER"}})):
            with self.assertRaises(LLMRefused):
                t.translate("gemini", "prompt")

    def test_cut_answer_is_refused_not_accepted(self):
        """Une traduction coupée (limite de longueur) ne doit jamais passer pour complète."""
        t = llm_api.ApiTranslator({"gemini": "k"})
        with mock.patch.object(llm_api.requests, "post", return_value=gemini_stream(BIG[:600], finish="MAX_TOKENS")):
            with self.assertRaises(LLMRefused):
                t.translate("gemini", "prompt")
        with mock.patch.object(llm_api.requests, "post", return_value=openai_stream(BIG[:600], finish="length")):
            with self.assertRaises(LLMRefused):
                llm_api.ApiTranslator({"gpt": "k"}).translate("gpt", "prompt")

    def test_connection_lost_in_the_middle_is_refused_and_before_any_text_unavailable(self):
        def lost_after_text():
            yield ("data: " + json.dumps(gem(BIG[:300]))).encode()
            raise llm_api.requests.ConnectionError("coupure")

        def lost_at_once():
            raise llm_api.requests.ConnectionError("coupure")
            yield b""  # pragma: no cover

        t = llm_api.ApiTranslator({"gemini": "k"})
        for stream, expected in ((lost_after_text, LLMRefused), (lost_at_once, LLMUnavailable)):
            r = mock.Mock(status_code=200, text="")
            r.iter_lines.return_value = stream()
            with mock.patch.object(llm_api.requests, "post", return_value=r):
                with self.assertRaises(expected):
                    t.translate("gemini", "prompt")

    def test_stream_without_a_finish_reason_nor_end_mark_is_refused(self):
        t = llm_api.ApiTranslator({"gemini": "k"})
        with mock.patch.object(llm_api.requests, "post", return_value=sse(gem(BIG[:300]))):
            with self.assertRaises(LLMRefused):
                t.translate("gemini", "prompt")

    # --- avancement pendant la réception ---------------------------------------------------------------------------
    def run_with_progress(self):
        infos = []
        t = llm_api.ApiTranslator({"gemini": "k"}, on_progress=infos.append)
        t.expect_words(200)  # environ 2 100 caractères attendus
        with mock.patch.object(llm_api, "PROGRESS_EVERY_S", 0), \
                mock.patch.object(llm_api.requests, "post", return_value=gemini_stream(BIG, n=6)):
            t.translate("gemini", "prompt")
        return infos

    def test_progress_goes_from_waiting_to_done_with_growing_text_and_the_title(self):
        infos = self.run_with_progress()
        self.assertEqual(infos[0]["phase"], "waiting")
        self.assertEqual(infos[-1]["phase"], "done")
        self.assertEqual(infos[-1]["fraction"], 1.0)
        streaming = [i for i in infos if i["phase"] == "streaming"]
        self.assertGreaterEqual(len(streaming), 3)
        chars = [i["chars"] for i in streaming]
        self.assertEqual(chars, sorted(chars))
        self.assertTrue(all(0 < i["fraction"] <= llm_api.MAX_FRACTION for i in streaming))
        self.assertEqual(infos[-1]["title"], "Le grand titre")
        self.assertTrue(infos[-1]["tail"].endswith("<!--FIN-->"))

    def test_progress_reports_the_attempt_number_and_the_model(self):
        infos = []
        t = llm_api.ApiTranslator({"gemini": "k"}, on_progress=infos.append)
        for _ in range(2):
            with mock.patch.object(llm_api.requests, "post", return_value=gemini_stream(ANSWER)):
                t.translate("gemini", "prompt")
        self.assertEqual({i["attempt"] for i in infos}, {1, 2})
        self.assertEqual(infos[0]["model"], llm_api.DEFAULT_MODELS["gemini"][0])

    def test_thinking_tokens_are_reported(self):
        infos = []
        t = llm_api.ApiTranslator({"gemini": "k"}, on_progress=infos.append)
        stream = sse(gem(BIG[:300], thoughts=1234), gem(BIG[300:], "STOP"))
        with mock.patch.object(llm_api, "PROGRESS_EVERY_S", 0), mock.patch.object(llm_api.requests, "post", return_value=stream):
            t.translate("gemini", "prompt")
        self.assertEqual(infos[-1]["thought_tokens"], 1234)

    def test_a_failing_progress_callback_never_breaks_the_translation(self):
        def boom(info):
            raise RuntimeError("affichage cassé")

        t = llm_api.ApiTranslator({"gemini": "k"}, on_progress=boom)
        with mock.patch.object(llm_api.requests, "post", return_value=gemini_stream(ANSWER)):
            self.assertEqual(t.translate("gemini", "prompt"), ANSWER)

    def test_the_log_gets_the_first_text_and_the_periodic_news(self):
        logs = []
        t = llm_api.ApiTranslator({"gemini": "k"}, log=logs.append)
        t.expect_words(200)
        with mock.patch.object(llm_api, "LOG_EVERY_S", 0), mock.patch.object(llm_api.requests, "post", return_value=gemini_stream(BIG, n=6)):
            t.translate("gemini", "prompt")
        text = "\n".join(logs)
        self.assertIn("premier texte reçu", text)
        self.assertIn("réception en cours", text)
        self.assertIn("réponse reçue", text)

    def test_pipeline_uses_it_like_the_browser(self):
        """translate_article accepte l'objet API à la place du navigateur et passe au moteur suivant sans clé."""
        import pipeline
        from extract import Article

        art = Article(url="https://exemple.org/a", title="A title", text="The text of the article. " * 20)
        cfg = {"llm": {"engines": ["gpt", "gemini"], "prompt": "{title}{text}{specs}{categories}{headings_info}"},
               "specs": {"dir": "spec"}}
        t = llm_api.ApiTranslator({"gemini": "k"})
        with mock.patch.object(llm_api.requests, "post", return_value=gemini_stream(ANSWER)), \
                mock.patch.object(pipeline, "load_specs", return_value="règles"):
            res = pipeline.translate_article(art, cfg, t)
        self.assertEqual((res.engine, res.title), ("gemini", "Titre"))
        self.assertGreater(t._expected_chars, 600)  # la pipeline a donné le nombre de mots de la source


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
