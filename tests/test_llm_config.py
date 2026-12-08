import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from flowstudio import llm
from flowstudio.accounts import BudgetStore, make_accounts
from flowstudio.config import ACCOUNT_SLOTS, Settings
from flowstudio.llm import GeminiClient, LLMError, is_billing_problem, is_transient


class Resp:
    def __init__(self, status=200, data=None, text=""):
        self.status_code, self._data = status, data
        self.text = text or json.dumps(data or {})

    def json(self):
        if self._data is None:
            raise ValueError("no json")
        return self._data


def ok(text='{"a": 1}'):
    return Resp(200, {"candidates": [{"content": {"parts": [{"text": text}]}}]})


class GeminiRest(unittest.TestCase):
    def test_request_shape(self):
        seen = {}

        def post(url, headers=None, json=None, timeout=None):
            seen.update(url=url, headers=headers, body=json)
            return ok()

        with mock.patch.object(llm.requests, "post", post):
            out = GeminiClient("KEY", "gemini-x").generate_json("SYSTEM", "USER")
        self.assertEqual(out, '{"a": 1}')
        self.assertEqual(seen["url"], "https://generativelanguage.googleapis.com/v1beta/models/gemini-x:generateContent")
        self.assertEqual(seen["headers"]["x-goog-api-key"], "KEY")
        self.assertEqual(seen["body"]["systemInstruction"], {"parts": [{"text": "SYSTEM"}]})
        self.assertEqual(seen["body"]["contents"], [{"role": "user", "parts": [{"text": "USER"}]}])
        self.assertEqual(seen["body"]["generationConfig"], {"responseMimeType": "application/json"})

    def test_when_a_models_quota_is_used_up_the_next_model_is_tried(self):
        urls = []

        def post(url, headers=None, json=None, timeout=None):
            urls.append(url.split("/models/")[1].split(":")[0])
            if len(urls) == 1:
                return Resp(429, text="You exceeded your current quota, please check your plan and billing details")
            if len(urls) == 2:
                return Resp(404, text="models/ghost is not found")  # a name that does not exist is skipped too
            return ok('{"b": 2}')

        with mock.patch.object(llm.requests, "post", post), mock.patch.object(llm.time, "sleep") as sleep:
            out = GeminiClient("k", "main", ["ghost", "lite"]).generate_json("s", "u")
        self.assertEqual(out, '{"b": 2}')
        self.assertEqual(urls, ["main", "ghost", "lite"])
        sleep.assert_not_called()  # a used-up quota is never waited for

    def test_every_model_out_of_quota_gives_one_clear_error_listing_them(self):
        with mock.patch.object(llm.requests, "post", lambda *a, **k: Resp(429, text="quota exceeded")):
            with self.assertRaisesRegex(LLMError, r"models tried: main, lite"):
                GeminiClient("k", "main", ["lite", "main"]).generate_json("s", "u")  # duplicates are dropped

    def test_other_errors_do_not_fall_back(self):
        calls = []
        with mock.patch.object(llm.requests, "post", lambda *a, **k: calls.append(1) or Resp(401, text="invalid key")):
            with self.assertRaisesRegex(LLMError, "invalid key"):
                GeminiClient("k", "main", ["lite"]).generate_json("s", "u")
        self.assertEqual(len(calls), 1)

    def test_busy_service_is_retried_but_no_credits_is_not(self):
        answers = [Resp(503, text="503 UNAVAILABLE high demand"), Resp(503, text="overloaded"), ok()]
        sleeps = []
        with mock.patch.object(llm.requests, "post", lambda *a, **k: answers.pop(0)), \
                mock.patch.object(llm.time, "sleep", sleeps.append):
            self.assertEqual(GeminiClient("k", "m").generate_json("s", "u"), '{"a": 1}')
        self.assertEqual(sleeps, [3, 8])
        calls = []
        def post(*a, **k):
            calls.append(1)
            return Resp(429, text="You exceeded your current quota, check your plan and billing")
        with mock.patch.object(llm.requests, "post", post), mock.patch.object(llm.time, "sleep") as sleep, \
                self.assertRaisesRegex(LLMError, "quota"):
            GeminiClient("k", "m").generate_json("s", "u")
        self.assertEqual(len(calls), 1)
        sleep.assert_not_called()

    def test_blocked_answers_and_bad_configuration(self):
        with mock.patch.object(llm.requests, "post", lambda *a, **k: Resp(200, {"candidates": []})), \
                self.assertRaisesRegex(LLMError, "no text"):
            GeminiClient("k", "m").generate_json("s", "u")
        with self.assertRaisesRegex(LLMError, "API key"):
            GeminiClient("", "m")
        with self.assertRaisesRegex(LLMError, "model"):
            GeminiClient("k", "")

    def test_classification(self):
        self.assertTrue(is_transient(RuntimeError("503 UNAVAILABLE")))
        self.assertTrue(is_transient(RuntimeError("429 Rate limit reached")))
        self.assertFalse(is_transient(RuntimeError("429 You have no credits remaining")))
        self.assertTrue(is_billing_problem(RuntimeError("no credits remaining")))
        self.assertFalse(is_transient(RuntimeError("400 bad request")))


class Config(unittest.TestCase):
    def test_settings_roundtrip_and_resilience(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "settings.json"
            s = Settings(gemini_api_key="k", accounts=["a@x.com", "", "b", "", ""], last_duration=48)
            s.save(path)
            again = Settings.load(path)
            self.assertEqual((again.gemini_api_key, again.last_duration), ("k", 48))
            self.assertEqual(again.active_accounts(), ["a@x.com", "b"])
            path.write_text(json.dumps({"gemini_api_key": "z", "unknown_future_key": 1, "accounts": ["only"]}))
            odd = Settings.load(path)
            self.assertEqual(odd.gemini_api_key, "z")
            self.assertEqual(len(odd.accounts), ACCOUNT_SLOTS)  # padded to 5 slots
            path.write_text("{broken")
            self.assertEqual(Settings.load(path), Settings())
            self.assertEqual(Settings.load(Path(d) / "missing.json"), Settings())

    def test_accounts_are_trimmed_and_deduplicated(self):
        s = Settings(accounts=[" a ", "A", "", "b", "  "])
        self.assertEqual(s.active_accounts(), ["a", "b"])
        self.assertEqual(Settings(daily_credits=50, credits_per_clip=10).clips_per_account_per_day(), 5)
        self.assertEqual(Settings(daily_credits=5, credits_per_clip=10).clips_per_account_per_day(), 1)

    def test_output_size_and_dialogue_handling(self):
        self.assertEqual(Settings().output_size(), (1080, 1920))  # vertical by default (TikTok)
        self.assertEqual(Settings(vertical=False).output_size(), (1920, 1080))
        self.assertEqual(Settings(video_scale=0.5).output_size(), (540, 960))
        w, h = Settings(video_scale=0.15).output_size()
        self.assertEqual((w % 2, h % 2), (0, 0))  # H.264 needs even sizes
        self.assertTrue(Settings(voiceover="gtts", subtitles=False).handles_dialogue())
        self.assertTrue(Settings(voiceover="none", subtitles=True).handles_dialogue())
        self.assertFalse(Settings(voiceover="none", subtitles=False).handles_dialogue())

    def test_fallback_models_are_parsed(self):
        self.assertEqual(Settings(gemini_fallbacks=" a, b ,,c ").fallback_models(), ["a", "b", "c"])
        self.assertEqual(Settings(gemini_fallbacks="").fallback_models(), [])

    def test_profile_folders_have_safe_names(self):
        with tempfile.TemporaryDirectory() as d:
            accounts = make_accounts(["me@gmail.com", "My Account!/x"], Path(d))
            self.assertEqual(accounts[0].profile_dir.name, "me@gmail.com")
            self.assertEqual(accounts[1].profile_dir.parent, Path(d))
            self.assertNotIn("/", accounts[1].profile_dir.name)


class Budget(unittest.TestCase):
    def test_counts_persist_and_reset_the_next_day(self):
        with tempfile.TemporaryDirectory() as d:
            day = ["2026-12-01"]
            store = BudgetStore(Path(d) / "b.json", today=lambda: day[0])
            store.add("A")
            store.add("A")
            store.mark_exhausted("B")
            again = BudgetStore(Path(d) / "b.json", today=lambda: day[0])  # a new program start, same day
            self.assertEqual(again.used("A"), 2)
            self.assertTrue(again.is_exhausted("B"))
            self.assertFalse(again.is_exhausted("A"))
            day[0] = "2026-12-02"
            self.assertEqual(again.used("A"), 0)
            self.assertFalse(again.is_exhausted("B"))
            again.add("A")
            again.reset("A")
            self.assertEqual(again.used("A"), 0)


if __name__ == "__main__":
    unittest.main()
