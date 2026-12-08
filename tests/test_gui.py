"""The window, tested without a display: tkinter is replaced by a small fake (the sandbox has no Tk).

This runs the real App code (layout, validation, worker thread, event queue, buttons) against stand-in widgets,
so logic errors are caught. How it LOOKS can only be judged on a real screen."""
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

from flowstudio.flow_client import make_demo_clip


class Var:
    def __init__(self, master=None, value=None):
        self._v = value

    def get(self):
        return self._v

    def set(self, v):
        self._v = v

    def trace_add(self, *a, **k):
        pass


class FakeText:
    def __init__(self, *a, **k):
        self.text = ""

    def get(self, *a):
        return self.text

    def insert(self, index, text):
        self.text += text

    def delete(self, *a):
        self.text = ""

    def see(self, *a): ...

    def configure(self, **k): ...

    def pack(self, **k): ...


class Button:
    def __init__(self, *a, **k):
        self.state = "normal"
        self.command = k.get("command")

    def configure(self, **k):
        self.state = k.get("state", self.state)

    def pack(self, **k): ...


def fake_modules():
    tk = types.ModuleType("tkinter")
    tk.StringVar = lambda master=None, value=None: Var(master, value)
    tk.BooleanVar = lambda master=None, value=False: Var(master, value)
    tk.DoubleVar = lambda master=None, value=0.0: Var(master, value)
    tk.Text = FakeText
    tk.Tk = mock.MagicMock
    tk.Toplevel = lambda *a, **k: mock.MagicMock(name="Toplevel")  # Toplevel(root) must not be read as a spec
    tk.TclError = type("TclError", (Exception,), {})
    ttk = mock.MagicMock(name="ttk")
    ttk.Button = Button
    messagebox = mock.MagicMock(name="messagebox")
    filedialog = mock.MagicMock(name="filedialog")
    tk.ttk, tk.messagebox, tk.filedialog = ttk, messagebox, filedialog
    return {"tkinter": tk, "tkinter.ttk": ttk, "tkinter.messagebox": messagebox, "tkinter.filedialog": filedialog}


class AppWindow(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        env = {"FLOWSTUDIO_HOME": str(self.tmp / "home"), "FLOWSTUDIO_OUTPUT": str(self.tmp / "out")}
        p = mock.patch.dict("os.environ", env)
        p.start()
        self.addCleanup(p.stop)
        self.modules = fake_modules()
        p2 = mock.patch.dict(sys.modules, self.modules)
        p2.start()
        self.addCleanup(p2.stop)
        sys.modules.pop("app", None)
        import app  # noqa: E402  (imported late: it needs the fake tkinter)

        self.app_module = app
        self.addCleanup(lambda: sys.modules.pop("app", None))
        self.app = app.App(mock.MagicMock())
        self.msg = self.modules["tkinter.messagebox"]

    def wait(self):
        self.app.worker.join(timeout=120)
        self.app.drain()

    def log_text(self):
        return self.app.log_widget.text

    # ---------------------------------------------------------------- tests
    def test_window_builds_with_five_account_slots_and_defaults(self):
        self.assertEqual(len(self.app.account_vars), 5)
        self.assertEqual(self.app.duration.get(), "64")
        self.assertIn("8 відрізків", self.app.info.get())  # 64 s -> 8 x 8 s

    def test_estimate_text_follows_duration_and_accounts(self):
        self.app.account_vars[0].set("a@x.com")
        self.app.account_vars[1].set("b@x.com")
        self.app.duration.set("200")
        self.app.update_info()
        text = self.app.info.get()
        self.assertIn("25 відрізків", text)
        self.assertIn("250 кредитів", text)
        self.assertIn("3 дн", text)  # 25 shots, 2 accounts x 5 clips per day = 10 per day -> 3 days
        self.app.duration.set("abc")
        self.app.update_info()
        self.assertIn("число", self.app.info.get())

    def test_demo_run_produces_clips_and_a_final_video(self):
        self.app.duration.set("16")
        self.app.demo.set(True)
        self.app.settings.video_scale = 0.15  # a small preview keeps the test fast
        self.app.start()
        self.wait()
        out = Path(self.tmp / "out")
        runs = list(out.iterdir())
        self.assertEqual(len(runs), 1)
        self.assertEqual(len(list((runs[0] / "segments").glob("*.mp4"))), 2)
        self.assertTrue((runs[0] / "final.mp4").exists())
        self.assertIn("Готово", self.app.status.get())
        self.assertEqual(self.app.progress_value.get(), 100.0)
        self.assertIn("Requested 16 s -> 2 segments", self.log_text())
        self.assertEqual(self.app.last_dir, runs[0])
        self.assertTrue(all(b.state == "normal" for b in self.app.buttons))  # buttons are usable again

    def test_style_voice_and_caption_choices_end_up_in_the_settings(self):
        labels = self.app_module
        self.assertEqual(self.app.style_var.get(), labels.STYLE_LABELS["roblox"])  # the Roblox preset is the default
        self.assertTrue(self.app.vertical_var.get() and self.app.subs_var.get())
        s = self.app.collect_settings()
        self.assertEqual((s.style, s.voiceover, s.vertical, s.subtitles), ("roblox", "gtts", True, True))
        self.app.style_var.set(labels.STYLE_LABELS["cinematic"])
        self.app.voice_var.set(labels.VOICE_LABELS["none"])
        self.app.vertical_var.set(False)
        self.app.subs_var.set(False)
        s = self.app.collect_settings()
        self.assertEqual((s.style, s.voiceover, s.vertical, s.subtitles), ("cinematic", "none", False, False))

    def test_elevenlabs_needs_its_key(self):
        self.app.settings.gemini_api_key = "key"
        self.app.account_vars[0].set("a@x.com")
        self.app.voice_var.set(self.app_module.VOICE_LABELS["elevenlabs"])
        self.app.start()
        self.assertIn("ElevenLabs", self.msg.showerror.call_args.args[1])
        self.assertIsNone(self.app.worker)

    def test_buttons_are_locked_while_working_and_a_second_start_is_ignored(self):
        gate = threading.Event()
        started = []

        def slow(*a, **k):
            started.append(1)
            gate.wait(10)
            return None

        with mock.patch.object(self.app_module, "run_new", slow):
            self.app.demo.set(True)
            self.app.start()
            self.assertTrue(all(b.state == "disabled" for b in self.app.buttons))
            self.app.start()  # pressed twice
            gate.set()
            self.wait()
        self.assertEqual(len(started), 1)

    def test_validation_messages(self):
        self.app.duration.set("abc")
        self.app.start()
        self.assertIn("числом", self.msg.showerror.call_args.args[1])
        self.app.duration.set("4")
        self.app.start()
        self.assertIn("від 8", self.msg.showerror.call_args.args[1])
        self.app.duration.set("64")
        self.app.start()  # no Gemini key and not demo
        self.assertIn("Gemini", self.msg.showerror.call_args.args[1])
        self.app.settings.gemini_api_key = "key"
        self.app.start()  # key, but no accounts
        self.assertIn("акаунт", self.msg.showerror.call_args.args[1])
        self.assertIsNone(self.app.worker)

    def test_errors_from_the_worker_are_shown_to_the_user(self):
        self.app.settings.gemini_api_key = "key"
        self.app.account_vars[0].set("a@x.com")
        with mock.patch.object(self.app_module, "run_new", side_effect=ValueError("Тестова помилка")):
            self.app.start()
            self.wait()
        self.assertIn("Тестова помилка", self.msg.showerror.call_args.args[1])
        self.assertEqual(self.app.status.get(), "Помилка")
        self.assertTrue(all(b.state == "normal" for b in self.app.buttons))
        self.assertNotIn("Traceback", self.log_text())  # expected errors get no scary traceback

    def test_a_gemini_quota_error_gets_readable_advice_and_the_full_text_goes_to_the_log(self):
        raw = ('LLMError: Gemini request failed: 429 { "error": { "code": 429, "message": "You exceeded your current '
               'quota, please check your plan and billing details. * Quota exceeded for metric: limit: 0" } }')
        self.app.demo.set(True)
        with mock.patch.object(self.app_module, "run_new", side_effect=ValueError(raw)):
            self.app.start()
            self.wait()
        shown = self.msg.showerror.call_args.args[1]
        self.assertIn("Flash-Lite", shown)
        self.assertIn("10:00", shown)
        self.assertNotIn("code", shown)  # no raw JSON in the window
        self.assertIn("Quota exceeded for metric", self.log_text())  # nothing is cut off in the log

    def test_a_busy_gemini_gets_a_short_explanation(self):
        self.assertIn("перевантажений", self.app_module.friendly_error(RuntimeError("Gemini request failed: 503 UNAVAILABLE")))
        self.assertEqual(self.app_module.friendly_error(ValueError("Тестова помилка")), "Тестова помилка")
        self.assertTrue(self.app_module.friendly_error(ValueError("x" * 2000)).endswith("…"))

    def test_unexpected_errors_also_leave_a_traceback_in_the_log(self):
        self.app.demo.set(True)
        with mock.patch.object(self.app_module, "run_new", side_effect=KeyError("boom")):
            self.app.start()
            self.wait()
        self.assertIn("Traceback", self.log_text())

    def test_prompts_only_mode_saves_prompts_without_video(self):
        self.app.duration.set("24")
        self.app.demo.set(True)
        self.app.prompts_only.set(True)
        self.app.start()
        self.wait()
        run = next(Path(self.tmp / "out").iterdir())
        self.assertTrue((run / "prompts.txt").exists())
        self.assertFalse((run / "final.mp4").exists())
        self.assertIn("промпти збережено", self.app.status.get())

    def test_settings_survive_a_restart(self):
        self.app.account_vars[2].set("third@x.com")
        self.app.duration.set("48")
        self.app.idea.insert("1.0", "A story about a lighthouse")
        self.app.style_var.set(self.app_module.STYLE_LABELS["cinematic"])
        self.app.subs_var.set(False)
        self.app.on_close()
        again = self.app_module.App(mock.MagicMock())
        self.assertEqual(again.account_vars[2].get(), "third@x.com")
        self.assertEqual(again.duration.get(), "48")
        self.assertEqual(again.idea.text, "A story about a lighthouse")
        self.assertEqual(again.style_var.get(), self.app_module.STYLE_LABELS["cinematic"])
        self.assertFalse(again.subs_var.get())

    def test_continue_and_stitch_buttons(self):
        self.app.duration.set("16")
        self.app.demo.set(True)
        self.app.start()
        self.wait()
        run = self.app.last_dir
        # Continue on a finished run: nothing to generate, the video is stitched again
        self.modules["tkinter.filedialog"].askdirectory.return_value = str(run)
        (run / "final.mp4").unlink()
        self.app.resume()
        self.wait()
        self.assertTrue((run / "final.mp4").exists())
        # Stitch an arbitrary folder of clips
        self.modules["tkinter.filedialog"].askdirectory.return_value = str(run / "segments")
        self.app.stitch_dir()
        self.wait()
        self.assertTrue((run / "segments" / "final_stitched.mp4").exists())
        # cancelled dialog does nothing
        self.modules["tkinter.filedialog"].askdirectory.return_value = ""
        before = self.app.worker
        self.app.resume()
        self.assertIs(self.app.worker, before)

    def test_manual_mode_prompts_can_be_copied_and_clips_added_back_without_any_account(self):
        self.app.duration.set("16")
        self.app.demo.set(True)
        self.app.prompts_only.set(True)
        self.app.settings.video_scale = 0.15
        self.app.start()
        self.wait()
        run = self.app.last_dir
        self.app.show_prompts()  # the last run has a plan.json: no folder dialog, the window just opens
        plan = self.app_module.App.load_plan(run)
        self.app.copy_to_clipboard(plan.segments[1].prompt)
        self.app.root.clipboard_append.assert_called_with(plan.segments[1].prompt)
        self.assertIn("Roblox-style", plan.segments[1].prompt)

        clips = [make_demo_clip(f"Hand {i}", self.tmp / f"Flow {i}.mp4", seconds=2, size=(90, 160)) for i in (1, 2)]
        self.modules["tkinter.filedialog"].askopenfilenames.return_value = [str(c) for c in clips]
        self.app.demo.set(False)  # real mode, but nothing needs Google or Gemini: the clips are already there
        self.app.voice_var.set(self.app_module.VOICE_LABELS["none"])  # captions only: no network needed
        self.app.add_clips()
        self.wait()
        self.assertTrue((run / "final.mp4").exists())
        self.assertIn("segment_01  <-  Flow 1.mp4", self.log_text())

    def test_a_blocked_run_tells_the_user_about_the_manual_mode(self):
        from flowstudio.pipeline import RunResult
        from flowstudio.scheduler import GenerationReport
        report = GenerationReport(total=2, missing=[1, 2], blocked=["a@x.com"])
        self.app._finish(RunResult(self.tmp, None, None, report))
        self.assertIn("Ручний режим", self.app.status.get())

    def test_login_needs_a_profile_name(self):
        self.app.login(0)
        self.assertIn("назву профілю", self.msg.showerror.call_args.args[1])

    def test_stop_sets_the_flag(self):
        self.app.stop()
        self.assertTrue(self.app.stop_event.is_set())


if __name__ == "__main__":
    unittest.main()
