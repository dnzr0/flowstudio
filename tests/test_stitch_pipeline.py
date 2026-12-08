import json
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

from flowstudio.config import Settings
from flowstudio.ffmpeg_utils import PipelineError, find_ffmpeg, has_audio, media_duration, run_ffmpeg, video_size
from flowstudio import pipeline, stitch as stitch_module
from flowstudio.accounts import BudgetStore
from flowstudio.flow_client import FakeFlowClient, FlowBlocked, make_demo_clip
from flowstudio.pipeline import estimate, import_clips, resume_run, run_new, stitch_folder
from flowstudio.planner import MockLLM
from flowstudio.stitch import mix_voice, natural_key, normalize_clip, stitch
from flowstudio.subtitles import SubLine, build_ass
from flowstudio.tts import TTSProvider

try:
    find_ffmpeg()
    HAVE_FFMPEG = True
except PipelineError:
    HAVE_FFMPEG = False

needs_ffmpeg = unittest.skipUnless(HAVE_FFMPEG, "ffmpeg is not available")


def make_clip(path, seconds, size=(320, 180), audio=True):
    w, h = size
    args = ["-f", "lavfi", "-i", f"color=c=red:s={w}x{h}:r=25:d={seconds}"]
    if audio:
        args += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}", "-c:a", "aac"]
    run_ffmpeg([*args, "-c:v", "libx264", "-pix_fmt", "yuv420p", "-shortest", path])
    return Path(path)


class Estimate(unittest.TestCase):
    def test_credit_arithmetic_for_the_example_in_the_task(self):
        e = estimate(Settings(), 64, 5)  # 64 s = 8 shots; 10 credits each; 50 free credits per account per day
        self.assertEqual((e["segments"], e["credits"], e["per_account_day"]), (8, 80, 5))
        self.assertEqual((e["capacity_today"], e["accounts_needed"], e["days"]), (25, 2, 1))

    def test_long_video_with_one_account_takes_several_days(self):
        e = estimate(Settings(), 200, 1)
        self.assertEqual((e["segments"], e["days"]), (25, 5))
        self.assertIsNone(estimate(Settings(), 64, 0)["days"])

    def test_settings_change_the_numbers(self):
        s = Settings(credits_per_clip=20)  # e.g. Veo 3.1 Fast
        self.assertEqual(estimate(s, 64, 5)["per_account_day"], 2)


class Natural(unittest.TestCase):
    def test_numbers_in_names_sort_numerically(self):
        names = ["clip_10.mp4", "clip_2.mp4", "clip_1.mp4", "Clip_3.mp4"]
        self.assertEqual([p.name for p in sorted(map(Path, names), key=natural_key)],
                         ["clip_1.mp4", "clip_2.mp4", "Clip_3.mp4", "clip_10.mp4"])


@needs_ffmpeg
class Stitching(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def test_clips_of_different_size_and_audio_are_joined_into_one_with_continuous_audio(self):
        clips = [make_clip(self.tmp / "a.mp4", 2, (320, 180)),
                 make_clip(self.tmp / "b.mp4", 2, (160, 284), audio=False),  # vertical and silent
                 make_clip(self.tmp / "c.mp4", 2, (480, 270))]
        out = stitch(clips, self.tmp / "final.mp4", self.tmp / "work")
        self.assertAlmostEqual(media_duration(out), 6.0, delta=0.3)
        self.assertEqual(video_size(out), (320, 180))  # the size of the first clip
        self.assertTrue(has_audio(out))

    def test_final_video_is_cut_to_the_requested_length(self):
        clips = [make_clip(self.tmp / f"{i}.mp4", 3) for i in range(3)]
        out = stitch(clips, self.tmp / "final.mp4", self.tmp / "work", total_seconds=7)
        self.assertAlmostEqual(media_duration(out), 7.0, delta=0.4)

    def test_every_clip_is_fitted_to_exactly_the_shot_length_so_voice_and_captions_stay_in_sync(self):
        for secs, audio in ((5, True), (8, True), (10, True), (6, False)):
            clip = make_clip(self.tmp / f"f{secs}{audio}.mp4", secs, (180, 320), audio=audio)
            out = self.tmp / f"n{secs}{audio}.mp4"
            normalize_clip(clip, out, (180, 320), seconds=8.0)
            self.assertAlmostEqual(media_duration(out), 8.0, delta=0.15, msg=f"{secs}s audio={audio}")
            self.assertTrue(has_audio(out))
        joined = stitch([self.tmp / "f5True.mp4", self.tmp / "f10True.mp4"], self.tmp / "j.mp4", self.tmp / "wj",
                        size=(180, 320), fit_seconds=8.0)
        self.assertAlmostEqual(media_duration(joined), 16.0, delta=0.3)  # 5 s + 10 s clips became 8 s + 8 s

    def test_a_horizontal_clip_fills_a_vertical_frame_when_cover_is_on(self):
        clip = make_clip(self.tmp / "wide.mp4", 2, (320, 180))
        out = stitch([clip], self.tmp / "v.mp4", self.tmp / "wv", size=(180, 320), cover=True)
        self.assertEqual(video_size(out), (180, 320))

    def test_voice_is_mixed_over_the_clips_sound(self):
        clip = make_clip(self.tmp / "c.mp4", 2)
        voice = self.tmp / "voice.wav"
        with wave.open(str(voice), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(44100); w.writeframes(b"\x10\x20" * 44100 * 2)
        out = self.tmp / "mixed.mp4"
        mix_voice(clip, voice, out)
        self.assertTrue(has_audio(out))
        self.assertAlmostEqual(media_duration(out), 2.0, delta=0.3)

    def test_subtitles_are_burned_into_the_picture(self):
        clip = make_clip(self.tmp / "c.mp4", 3, (180, 320))
        ass = self.tmp / "s.ass"
        ass.write_text(build_ass([SubLine(0, 3, "Hello brave world")], (180, 320)), encoding="utf-8")
        plain = stitch([clip], self.tmp / "a.mp4", self.tmp / "wa", size=(180, 320))
        subbed = stitch([clip], self.tmp / "b.mp4", self.tmp / "wb", size=(180, 320), subtitles=ass)

        def frame(path, name):
            png = self.tmp / name
            run_ffmpeg(["-ss", "1", "-i", path, "-frames:v", "1", png])
            return png.read_bytes()

        self.assertNotEqual(frame(plain, "a.png"), frame(subbed, "b.png"))  # the captions changed the pixels
        self.assertAlmostEqual(media_duration(subbed), 3.0, delta=0.3)
        self.assertTrue(has_audio(subbed))  # and the sound survived the last encode

    def test_nothing_to_stitch(self):
        with self.assertRaises(ValueError):
            stitch([], self.tmp / "x.mp4", self.tmp)

    def test_stitch_folder_takes_any_mp4s_in_natural_order_and_skips_earlier_results(self):
        for i, secs in ((1, 1), (2, 2), (10, 3)):
            make_clip(self.tmp / f"clip_{i}.mp4", secs)
        make_clip(self.tmp / "final.mp4", 1)  # an earlier result must not be stitched into the new one
        out = stitch_folder(self.tmp)
        self.assertEqual(out.name, "final_stitched.mp4")
        self.assertAlmostEqual(media_duration(out), 6.0, delta=0.4)
        with self.assertRaises(ValueError):
            stitch_folder(self.tmp / "work")


@needs_ffmpeg
class FullRunInDemoMode(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_64_seconds_gives_8_clips_and_a_64_second_video_with_sound(self):
        steps = []
        r = run_new(Settings(video_scale=0.15), "", 64, demo=True, out_root=self.root, log=lambda m: None,
                    progress=lambda f, m: steps.append(f))
        clips = sorted((r.out_dir / "segments").glob("segment_*.mp4"))
        self.assertEqual(len(clips), 8)
        for c in clips:
            self.assertAlmostEqual(media_duration(c), 8.0, delta=0.3)
        self.assertAlmostEqual(media_duration(r.final), 64.0, delta=0.6)
        self.assertTrue(has_audio(r.final))
        self.assertEqual(steps, sorted(steps))
        self.assertEqual(steps[-1], 1.0)
        for name in ("plan.json", "prompts.txt"):
            self.assertTrue((r.out_dir / name).exists())
        self.assertEqual(len(json.loads((r.out_dir / "plan.json").read_text())["segments"]), 8)
        self.assertEqual((r.out_dir / "prompts.txt").read_text().count("=== Segment"), 8)

    def test_roblox_tiktok_preset_gives_a_vertical_video_with_captions(self):
        s = Settings(video_scale=0.15)  # defaults: Roblox style, 9:16, voiceover on, subtitles on
        r = run_new(s, "zombie apocalypse", 16, demo=True, out_root=self.root, log=lambda m: None)
        self.assertEqual(video_size(r.final), s.output_size(True))
        self.assertLess(*video_size(r.final))
        self.assertIn("Today we finally find it!", (r.out_dir / "subtitles.srt").read_text())
        for seg in r.plan.segments:
            self.assertIn("Roblox-style 3D animation", seg.prompt)
            self.assertIn("Vertical 9:16", seg.prompt)
            self.assertIn("no speech", seg.prompt)  # the voices are added by the program, not by Veo
            self.assertNotIn("says:", seg.prompt)

    def test_without_voiceover_and_captions_dialogue_stays_in_the_video_prompt(self):
        s = Settings(video_scale=0.15, voiceover="none", subtitles=False, style="free", vertical=False)
        r = run_new(s, "", 16, demo=True, out_root=self.root, log=lambda m: None)
        self.assertFalse(r.plan.voiceover)
        for seg in r.plan.segments:
            self.assertNotIn("Roblox", seg.prompt)
            self.assertNotIn("Vertical 9:16", seg.prompt)
            self.assertIn("says:", seg.prompt)
        self.assertFalse((r.out_dir / "subtitles.srt").exists())
        w, h = video_size(r.final)
        self.assertGreater(w, h)

    def test_a_real_voice_is_mixed_into_every_shot_that_has_dialogue(self):
        class Tone(TTSProvider):
            name, ext = "tone", "wav"

            def synthesize(self, text, voice, out_path):
                with wave.open(str(out_path), "wb") as w:
                    w.setnchannels(1); w.setsampwidth(2); w.setframerate(44100); w.writeframes(b"\x00\x30" * 44100)
                return Path(out_path)

        mixed = []
        original = stitch_module.mix_voice
        s = Settings(accounts=["A", "B", "", "", ""], video_scale=0.15, voiceover="gtts")
        with mock.patch.object(pipeline, "get_tts_provider", lambda settings, name=None: Tone()), \
                mock.patch.object(stitch_module, "mix_voice", lambda *a, **k: (mixed.append(a[1]), original(*a, **k))[1]):
            r = run_new(s, "", 16, demo=False, out_root=self.root, log=lambda m: None, llm=MockLLM(),
                        client_factory=lambda a: FakeFlowClient(a, capacity=9, delay=0, vertical=True),
                        budget=BudgetStore(self.root / "b.json"))
        self.assertEqual(len(mixed), 2)  # both shots had dialogue
        self.assertTrue(has_audio(r.final))
        self.assertAlmostEqual(media_duration(r.final), 16.0, delta=0.5)

    def test_requested_length_that_is_not_a_multiple_of_8_is_trimmed_exactly(self):
        r = run_new(Settings(video_scale=0.15), "a fox in the snow", 20, demo=True, out_root=self.root, log=lambda m: None)
        self.assertEqual(len(list((r.out_dir / "segments").glob("*.mp4"))), 3)  # 3 x 8 = 24 s of clips
        self.assertAlmostEqual(media_duration(r.final), 20.0, delta=0.6)  # but 20 s were asked for

    def test_prompts_only_mode_makes_no_video(self):
        r = run_new(Settings(), "", 32, demo=True, prompts_only=True, out_root=self.root, log=lambda m: None)
        self.assertIsNone(r.final)
        self.assertEqual(list((r.out_dir / "segments").glob("*.mp4")) if (r.out_dir / "segments").exists() else [], [])
        self.assertTrue((r.out_dir / "prompts.txt").exists())

    def test_not_enough_credits_today_then_continue_finishes_the_job(self):
        poor = Settings(daily_credits=10, credits_per_clip=10, accounts=["X", "Y", "Z", "", ""], video_scale=0.15)  # 1 clip per account
        logs = []
        first = run_new(poor, "", 32, demo=True, out_root=self.root, log=logs.append)  # 4 shots, 3 clips available
        self.assertIsNone(first.final)
        self.assertEqual(len(first.report.missing), 1)  # which shot is left depends on thread timing, not that one is
        self.assertTrue(any("Continue" in l for l in logs))
        self.assertEqual(len(list((first.out_dir / "segments").glob("*.mp4"))), 3)  # finished work is kept
        rich = Settings(accounts=["X", "Y", "Z", "", ""], video_scale=0.15)  # a new day (or more credits)
        second = resume_run(rich, first.out_dir, demo=True, log=lambda m: None)
        self.assertIsNotNone(second.final)
        self.assertAlmostEqual(media_duration(second.final), 32.0, delta=0.5)

    def test_resume_needs_a_flowstudio_folder_and_accounts_are_required(self):
        with self.assertRaisesRegex(ValueError, "plan.json"):
            resume_run(Settings(), self.root, demo=True)
        with self.assertRaisesRegex(ValueError, "account"):
            run_new(Settings(), "", 16, demo=False, out_root=self.root, log=lambda m: None, llm=_MockForReal())


@needs_ffmpeg
class ManualMode(unittest.TestCase):
    """Flow's protection refuses automated generation, so the program also supports driving Flow by hand:
    prompts out, clips back in, the program does voice, subtitles and stitching."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.run = run_new(Settings(video_scale=0.15), "", 24, demo=True, prompts_only=True, out_root=self.tmp,
                           log=lambda m: None).out_dir  # 3 shots, no clips yet

    def clips(self, names):
        return [make_demo_clip(n, self.tmp / f"{n}.mp4", seconds=2, size=(90, 160)) for n in names]

    def test_clips_are_placed_by_the_number_in_their_names(self):
        files = self.clips(["Flow 3", "Flow 1", "Flow 2"])
        filled, remaining = import_clips(self.run, files, log=lambda m: None)
        self.assertEqual((filled, remaining), ([1, 2, 3], []))
        for i, name in enumerate(["Flow 1", "Flow 2", "Flow 3"], 1):
            expected = (self.tmp / f"{name}.mp4").read_bytes()
            self.assertEqual((self.run / "segments" / f"segment_{i:02d}.mp4").read_bytes(), expected)

    def test_without_numbers_the_order_is_the_order_they_were_saved(self):
        import os
        files = self.clips(["alpha", "beta", "gamma"])
        for age, f in zip((300, 200, 100), reversed(files)):  # gamma is the oldest, alpha the newest
            os.utime(f, (f.stat().st_atime, f.stat().st_mtime - age))
        logs = []
        import_clips(self.run, files, log=logs.append)
        self.assertEqual((self.run / "segments" / "segment_01.mp4").read_bytes(), (self.tmp / "gamma.mp4").read_bytes())
        self.assertTrue(any("time they were saved" in l for l in logs))

    def test_partial_import_fills_only_free_slots_and_ignores_extras(self):
        import_clips(self.run, self.clips(["x 1"]), log=lambda m: None)
        logs = []
        filled, remaining = import_clips(self.run, self.clips(["y 1", "y 2", "y 3"]), log=logs.append)
        self.assertEqual((filled, remaining), ([2, 3], []))  # slot 1 was taken, the third clip had nowhere to go
        self.assertTrue(any("extra clip" in l for l in logs))
        with self.assertRaisesRegex(ValueError, "plan.json"):
            import_clips(self.tmp, [], log=lambda m: None)

    def test_with_all_clips_in_place_the_video_is_made_without_any_google_account_or_key(self):
        import_clips(self.run, self.clips(["m 1", "m 2", "m 3"]), log=lambda m: None)
        no_accounts = Settings(video_scale=0.15, voiceover="none", accounts=["", "", "", "", ""])  # captions only
        result = resume_run(no_accounts, self.run, demo=False, log=lambda m: None)
        self.assertIsNotNone(result.final)
        self.assertAlmostEqual(media_duration(result.final), 24.0, delta=0.6)  # 3 clips fitted to 8 s each
        self.assertLess(*video_size(result.final))
        self.assertTrue((self.run / "subtitles.srt").exists())

    def test_blocked_accounts_get_an_honest_explanation_and_the_manual_way_is_offered(self):
        class Blocked(FakeFlowClient):
            def generate(self, prompt, out_path):
                raise FlowBlocked("unusual activity")

        logs = []
        s = Settings(accounts=["A", "B", "", "", ""], video_scale=0.15)
        result = run_new(s, "", 16, demo=False, out_root=self.tmp, log=logs.append, llm=MockLLM(),
                         client_factory=lambda a: Blocked(a), budget=BudgetStore(self.tmp / "b.json"))
        self.assertIsNone(result.final)
        self.assertEqual(result.report.blocked, ["A", "B"])
        text = "\n".join(logs)
        self.assertIn("does not bypass", text)
        self.assertIn("Add clips", text)


class _MockForReal:
    def generate_json(self, system, user):
        from flowstudio.planner import MockLLM
        return MockLLM().generate_json(system, user)


if __name__ == "__main__":
    unittest.main()
