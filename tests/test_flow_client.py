"""The Playwright driver, tested against a local page that imitates Flow (no network, no Google).

This proves the machinery: filling the prompt, clicking Generate, spotting a NEW video (not an old one),
downloading it from an http URL and from a blob URL, recognising 'out of credits', reporting a stuck page with
diagnostics, and detecting a signed-out profile. It does NOT prove that the real Flow page matches
selectors.json: that can only be checked against the real site.
"""
import json
import tempfile
import threading
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from flowstudio import flow_client
from flowstudio.accounts import Account
from flowstudio.flow_client import (
    FlowBlocked, FlowError, LoginRequired, PlaywrightFlowClient, QuotaExhausted, Stopped, browser_candidates, login_profile,
    make_demo_clip, ordered_channels,
)
from flowstudio.ffmpeg_utils import PipelineError, find_ffmpeg, media_duration
from flowstudio.selectors import DEFAULT_SELECTORS, load_selectors

try:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as _pw:
        _pw.chromium.launch().close()
    HAVE_BROWSER = True
except Exception:
    HAVE_BROWSER = False

try:
    find_ffmpeg()
except PipelineError:
    HAVE_BROWSER = False

CLIP = {}

PAGES = {
    "/flow_http": """<video src="/clip.mp4?old"></video><textarea id=p></textarea><button onclick="go()">Generate</button>
        <div id=out></div><script>function go(){setTimeout(()=>{const v=document.createElement('video');
        v.src='/clip.mp4?new'+Date.now();document.getElementById('out').appendChild(v)},600)}</script>""",
    "/flow_blob": """<textarea></textarea><button onclick="go()">Generate</button><div id=out></div>
        <script>function go(){fetch('/clip.mp4').then(r=>r.blob()).then(b=>{const v=document.createElement('video');
        v.src=URL.createObjectURL(b);document.getElementById('out').appendChild(v)})}</script>""",
    "/flow_contenteditable": """<div role="textbox" contenteditable="true" id=p></div><button onclick="go()">Generate</button>
        <div id=out></div><script>function go(){const t=document.getElementById('p').innerText;
        const v=document.createElement('video');v.src='/clip.mp4?'+encodeURIComponent(t);out.appendChild(v)}</script>""",
    "/flow_quota_after": """<textarea></textarea><button onclick="go()">Generate</button><div id=out></div>
        <script>function go(){setTimeout(()=>{out.textContent="You're out of credits for today"},500)}</script>""",
    "/flow_quota_before": """<textarea></textarea><button>Generate</button><p>You have no credits remaining. Come back tomorrow.</p>""",
    "/flow_busy": """<textarea></textarea><button onclick="go()">Generate</button><div id=out></div>
        <script>function go(){out.textContent='Something went wrong. Try again later.'}</script>""",
    "/flow_stuck": """<textarea></textarea><button>Generate</button><p>nothing ever happens here</p>""",
    "/flow_nobutton": """<textarea></textarea><p>The generate button is missing</p>""",
    "/flow_nobox": """<p>Welcome. There is no prompt box here.</p>""",
    # Flow can make pictures (Nano Banana) or videos (Veo): the chip in the prompt bar shows which. This page makes a
    # picture while the chip says Nano Banana and counts every click, so the tests can prove nothing was wasted.
    "/flow_modes": """<button id=chip onclick="chipClicks++;menu.hidden=!menu.hidden">Nano Banana 2.1 x2</button>
        <div id=menu hidden><div role=tab>Video</div>
        <div role=option onclick="chip.textContent='Veo 3.1 - Lite x1';menu.hidden=true">Veo 3.1 - Lite</div>
        <div role=radio onclick="vertical=true">9:16</div></div>
        <textarea></textarea><button onclick="go()">Generate</button><div id=out></div>
        <script>var chipClicks=0,generated=0,imagesMade=0,vertical=false;
        function go(){generated++;const isVideo=chip.textContent.includes('Veo');
        if(!isVideo)imagesMade++;const v=document.createElement(isVideo?'video':'img');
        v.src='/clip.mp4?'+Date.now();out.appendChild(v)}</script>""",
    "/flow_already_video": """<button id=chip onclick="chipClicks++">Veo 3.1 - Lite x1</button>
        <textarea></textarea><button onclick="go()">Generate</button><div id=out></div>
        <script>var chipClicks=0,generated=0;function go(){generated++;const v=document.createElement('video');
        v.src='/clip.mp4?'+Date.now();out.appendChild(v)}</script>""",
    "/flow_no_video_model": """<button id=chip onclick="menu.hidden=!menu.hidden">Nano Banana 2.1 x2</button>
        <div id=menu hidden><div role=option>Nano Banana 2.1</div></div>
        <textarea></textarea><button onclick="generated++">Generate</button><script>var generated=0</script>""",
    "/flow_no_chip": """<textarea></textarea><button onclick="generated++">Generate</button><script>var generated=0</script>""",
    # The real Flow menu (Angular Material): the chip opens a menu with a full-screen backdrop that swallows clicks, and
    # the menu STAYS open after a model is chosen. An earlier version clicked the chip again and hung for 30 s.
    "/flow_overlay": """<button id=chip aria-label="Вибрати сімейство моделей" aria-haspopup="menu" aria-expanded="false"
        onclick="setOpen(menu.hidden)">Nano Banana 2.1 x2</button>
        <div id=menu hidden style="position:fixed;top:120px;left:120px;z-index:11;background:#fff;padding:8px">
        <div role=menuitemradio onclick="chip.textContent='Veo 3.1 - Lite x1'">Veo 3.1 - Lite</div></div>
        <textarea></textarea><button onclick="go()">Generate</button><div id=out></div>
        <script>var generated=0,imagesMade=0;
        function setOpen(o){menu.hidden=!o;chip.setAttribute('aria-expanded',String(o));
        document.querySelectorAll('.cdk-overlay-backdrop').forEach(e=>e.remove());
        if(o){const b=document.createElement('div');b.className='cdk-overlay-backdrop cdk-overlay-backdrop-showing';
        b.style.cssText='position:fixed;inset:0;z-index:10';document.body.appendChild(b)}}
        document.addEventListener('keydown',e=>{if(e.key==='Escape')setOpen(false)});
        function go(){generated++;const isV=chip.textContent.includes('Veo');if(!isV)imagesMade++;
        const v=document.createElement(isV?'video':'img');v.src='/clip.mp4?'+Date.now();out.appendChild(v)}</script>""",
    # The real Flow prompt bar (taken from a screenshot and the diagnostics file): a role=textbox div, a settings chip
    # "Відео · 720p · 8 с  crop_16_9  x2" that opens a menu, and a round "arrow_forward" generate button.
    "/flow_real_ui": """<div role="textbox" contenteditable="true" id=p></div><button>add</button>
        <button id=chip aria-haspopup="menu" aria-expanded="false" onclick="chipClicks++;setOpen(menu.hidden)">Відео · 720p · 8 с <span>crop_16_9</span> x2</button>
        <button>spark_off</button><button onclick="go()">arrow_forward</button>
        <div id=menu hidden style="position:fixed;top:120px;left:120px;z-index:11;background:#fff;padding:8px">
        <div role=menuitemradio onclick="setRatio('crop_9_16')">crop_9_16</div>
        <div role=menuitemradio onclick="setRatio('crop_16_9')">crop_16_9</div>
        <div role=menuitemradio onclick="setCount('x1')">x1</div>
        <div role=menuitemradio onclick="setCount('x2')">x2</div></div><div id=out></div>
        <script>var chipClicks=0,generated=0,ratio='crop_16_9',count='x2';
        function render(){chip.innerHTML='Відео · 720p · 8 с <span>'+ratio+'</span> '+count}
        function setRatio(r){ratio=r;render()} function setCount(c){count=c;render()}
        function setOpen(o){menu.hidden=!o;chip.setAttribute('aria-expanded',String(o));
        document.querySelectorAll('.cdk-overlay-backdrop').forEach(e=>e.remove());
        if(o){const b=document.createElement('div');b.className='cdk-overlay-backdrop cdk-overlay-backdrop-showing';
        b.style.cssText='position:fixed;inset:0;z-index:10';document.body.appendChild(b)}}
        document.addEventListener('keydown',e=>{if(e.key==='Escape')setOpen(false)});
        function go(){generated++;const v=document.createElement('video');v.src='/clip.mp4?'+Date.now();out.appendChild(v)}</script>""",
    "/flow_real_ui_plain": """<div role="textbox" contenteditable="true"></div>
        <button id=chip aria-haspopup="menu" aria-expanded="false" onclick="chipClicks++;menu.hidden=!menu.hidden;
        chip.setAttribute('aria-expanded',String(!menu.hidden))">Відео · 720p · 8 с <span>crop_16_9</span> x2</button>
        <button onclick="go()">arrow_forward</button><div id=menu hidden>no options in this menu</div><div id=out></div>
        <script>var chipClicks=0,generated=0;function go(){generated++;const v=document.createElement('video');
        v.src='/clip.mp4?'+Date.now();out.appendChild(v)}</script>""",
    # Flow's protection card (seen on a real page): "Ми помітили незвичні дії ..."
    "/flow_blocked": """<textarea></textarea><button onclick="go()">Generate</button><div id=out></div>
        <script>function go(){setTimeout(()=>{out.textContent='Помилка. Ми помітили незвичні дії. Зверніть увагу, що розширення'},500)}</script>""",
    "/flow_old_error": """<p>Помилка. Ми помітили незвичні дії (це старе повідомлення від попередньої спроби)</p>
        <textarea></textarea><button onclick="go()">Generate</button><div id=out></div>
        <script>function go(){setTimeout(()=>{const v=document.createElement('video');v.src='/clip.mp4?'+Date.now();
        out.appendChild(v)},500)}</script>""",
    "/flow_covered": """<textarea></textarea><button>Generate</button>
        <div style="position:fixed;inset:0;z-index:10"></div>""",
    "/flow_loggedout": """<script>location.href='/signin'</script>""",
    "/signin": """<h1>Sign in</h1>""",
}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/clip.mp4":
            body, ctype = CLIP["bytes"], "video/mp4"
        elif path in PAGES:
            body, ctype = PAGES[path].encode(), "text/html; charset=utf-8"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@unittest.skipUnless(HAVE_BROWSER, "Playwright with a Chromium browser and ffmpeg are required")
class FlowDriver(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.tmp = Path(cls._tmp.name)
        clip = make_demo_clip("Mock", cls.tmp / "clip.mp4", seconds=2, size=(320, 180))
        CLIP["bytes"] = clip.read_bytes()
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls._tmp.cleanup()

    def client(self, page: str, **kw) -> PlaywrightFlowClient:
        # the older mock pages have no model chip: an empty list means "do not touch the model"
        sel = dict(DEFAULT_SELECTORS, flow_url=self.base + page, logged_out_url_part="/signin", model_chip=[])
        sel.update(kw.pop("sel", {}))
        account = Account("tester", self.tmp / f"profile_{page.strip('/')}")
        params = dict(channels=(None,), headless=True, timeout=20, find_timeout=2, busy_polls=1, sandbox=False,
                      diagnostics_dir=self.tmp / "diag")
        params.update(kw)
        return PlaywrightFlowClient(account, sel, **params)

    def generate(self, page: str, **kw) -> Path:
        c = self.client(page, **kw)
        try:
            c.open()
            return c.generate("A cinematic shot of a lake", self.tmp / f"out_{page.strip('/')}.mp4")
        finally:
            c.close()

    def test_downloads_a_new_video_over_http_and_ignores_the_old_one(self):
        out = self.generate("/flow_http")
        self.assertEqual(out.read_bytes(), CLIP["bytes"])
        self.assertAlmostEqual(media_duration(out), 2.0, delta=0.3)

    def test_downloads_a_blob_video(self):
        self.assertEqual(self.generate("/flow_blob").read_bytes(), CLIP["bytes"])

    def test_prompt_is_typed_into_a_contenteditable_box(self):
        c = self.client("/flow_contenteditable")
        c.open()
        try:
            c.generate("hello prompt text", self.tmp / "ce.mp4")
            self.assertTrue(any("hello%20prompt%20text" in s for s in c._video_sources()))
        finally:
            c.close()

    def test_out_of_credits_after_clicking(self):
        with self.assertRaises(QuotaExhausted):
            self.generate("/flow_quota_after")

    def test_out_of_credits_already_visible_before_clicking(self):
        with self.assertRaises(QuotaExhausted):
            self.generate("/flow_quota_before")

    def test_error_message_on_the_page_is_reported_with_diagnostics(self):
        with self.assertRaises(FlowError) as ctx:
            self.generate("/flow_busy")
        self.assertIn("Diagnostics saved to", str(ctx.exception))
        folder = Path(str(ctx.exception).split("Diagnostics saved to: ")[1])
        self.assertTrue((folder / "page.png").exists())
        self.assertIn("Something went wrong", (folder / "page.html").read_text(encoding="utf-8"))

    def test_a_page_where_nothing_happens_times_out(self):
        with self.assertRaisesRegex(FlowError, "No video appeared"):
            self.generate("/flow_stuck", timeout=3)

    def test_missing_button_and_missing_prompt_box_are_explained(self):
        with self.assertRaisesRegex(FlowError, "Generate button"):
            self.generate("/flow_nobutton")
        with self.assertRaisesRegex(FlowError, "prompt box"):
            self.generate("/flow_nobox")

    CHIP = {"model_chip": DEFAULT_SELECTORS["model_chip"]}

    def test_flow_is_switched_from_pictures_to_video_before_anything_is_generated(self):
        c = self.client("/flow_modes", sel=self.CHIP, vertical=True)
        try:
            c.open()
            out = c.generate("A funny shot", self.tmp / "modes.mp4")
            self.assertEqual(out.read_bytes(), CLIP["bytes"])
            self.assertEqual(c._page.evaluate("imagesMade"), 0)  # not a single picture was made (no credits wasted)
            self.assertEqual(c._page.evaluate("generated"), 1)
            self.assertIn("Veo", c._chip_text())
            self.assertTrue(c._page.evaluate("vertical"))  # the 9:16 option was picked as well
        finally:
            c.close()

    def test_the_real_flow_layout_video_chip_arrow_button_vertical_and_a_single_output(self):
        c = self.client("/flow_real_ui", sel=self.CHIP, vertical=True)
        try:
            c.open()
            first = c.generate("one", self.tmp / "real1.mp4")
            self.assertEqual(first.read_bytes(), CLIP["bytes"])  # the round arrow_forward button was found
            text = c._chip_text()
            self.assertIn("crop_9_16", text)  # switched from horizontal to vertical
            self.assertIn("x1", text)  # ONE output per request: x2 would double the credits
            self.assertNotIn("x2", text)
            self.assertEqual(c._page.evaluate("chipClicks"), 1)
            c.generate("two", self.tmp / "real2.mp4")
            self.assertEqual(c._page.evaluate("chipClicks"), 1)  # the settings already match: the menu is not touched
            self.assertEqual(c._page.evaluate("generated"), 2)
        finally:
            c.close()

    def test_a_video_chip_needs_no_model_switch_and_missing_options_only_produce_warnings(self):
        logs = []
        c = self.client("/flow_real_ui_plain", sel=self.CHIP, vertical=True, log=logs.append)
        try:
            c.open()
            c.generate("one", self.tmp / "plain1.mp4")  # still generates: video mode is what matters
            c.generate("two", self.tmp / "plain2.mp4")
            self.assertEqual(c._page.evaluate("generated"), 2)
            self.assertEqual(c._page.evaluate("chipClicks"), 1)  # tried once, not before every shot
        finally:
            c.close()
        self.assertTrue(any("9:16" in l for l in logs))
        self.assertTrue(any("ONE output" in l for l in logs))
        self.assertEqual(sum("9:16" in l for l in logs), 1)

    def test_flows_unusual_activity_card_is_recognised_at_once_and_not_fought(self):
        started = __import__("time").time()
        with self.assertRaises(FlowBlocked) as ctx:
            self.generate("/flow_blocked", timeout=60)
        self.assertLess(__import__("time").time() - started, 20)  # not the 60 s timeout
        self.assertIn("not bypassed", str(ctx.exception))

    def test_an_old_error_card_that_was_already_there_is_not_mistaken_for_a_new_block(self):
        self.assertEqual(self.generate("/flow_old_error").read_bytes(), CLIP["bytes"])

    def test_an_open_menu_with_a_blocking_backdrop_does_not_hang_the_driver(self):
        c = self.client("/flow_overlay", sel=self.CHIP, vertical=True)
        started = __import__("time").time()
        try:
            c.open()
            out = c.generate("A funny shot", self.tmp / "overlay.mp4")
            self.assertEqual(out.read_bytes(), CLIP["bytes"])
            self.assertEqual(c._page.evaluate("imagesMade"), 0)
            self.assertEqual(c._page.locator(".cdk-overlay-backdrop-showing").count(), 0)  # the menu was closed again
            self.assertEqual(c._page.get_attribute("#chip", "aria-expanded"), "false")
        finally:
            c.close()
        self.assertLess(__import__("time").time() - started, 25)  # not the 30 s Playwright click timeout

    def test_a_browser_error_becomes_a_flow_error_with_diagnostics_not_a_crash(self):
        with self.assertRaisesRegex(FlowError, "Browser error") as ctx:
            self.generate("/flow_covered")  # the text box is covered, so the click times out
        self.assertIn("Diagnostics saved to", str(ctx.exception))

    def test_hidden_windows_still_work(self):
        self.assertEqual(self.generate("/flow_http", hidden=True).read_bytes(), CLIP["bytes"])

    def test_a_page_that_is_already_in_video_mode_is_left_alone(self):
        c = self.client("/flow_already_video", sel=self.CHIP)
        try:
            c.open()
            c.generate("x", self.tmp / "already.mp4")
            self.assertEqual(c._page.evaluate("chipClicks"), 0)
        finally:
            c.close()

    def test_when_video_mode_cannot_be_selected_nothing_is_generated(self):
        for page, message in (("/flow_no_video_model", "switch Flow to a video model"),
                              ("/flow_no_chip", "model switcher was not found")):
            c = self.client(page, sel=self.CHIP)
            try:
                c.open()
                with self.assertRaisesRegex(FlowError, message) as ctx:
                    c.generate("x", self.tmp / "never.mp4")
                self.assertEqual(c._page.evaluate("generated"), 0)  # Generate was never pressed
                folder = Path(str(ctx.exception).split("Diagnostics saved to: ")[1])
                self.assertIn("Nano Banana", (folder / "controls.txt").read_text(encoding="utf-8")
                              if page == "/flow_no_video_model" else "Nano Banana")
                self.assertTrue((folder / "controls.txt").exists())  # what is on the page, for fixing selectors
            finally:
                c.close()

    def test_stop_interrupts_the_wait_for_a_video(self):
        stop = threading.Event()
        threading.Timer(1.0, stop.set).start()
        c = self.client("/flow_stuck", stop=stop, timeout=60)
        try:
            c.open()
            started = __import__("time").time()
            with self.assertRaises(Stopped):
                c.generate("x", self.tmp / "stopped.mp4")
            self.assertLess(__import__("time").time() - started, 15)  # not the 60 s timeout
        finally:
            c.close()

    def test_signed_out_profile_is_detected(self):
        c = self.client("/flow_loggedout")
        with self.assertRaises(LoginRequired):
            c.open()
        self.assertIsNone(c._pw)  # a failed start leaves nothing running

    def test_a_failed_start_can_be_followed_by_another_client(self):
        with self.assertRaises(FlowError):
            self.client("/flow_nobox").open()
        self.assertEqual(self.generate("/flow_http").read_bytes(), CLIP["bytes"])  # no leaked Playwright loop


class Login(unittest.TestCase):
    """Sign-in happens in an ordinary browser window: Google rejects automation-controlled browsers there."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.profile = Path(self._tmp.name) / "profile"
        self.account = Account("me@example.com", self.profile)
        self.logs = []

    def fake_launcher(self):
        calls = []

        class Process:
            def wait(self, timeout=None):
                return 0

        def launch(cmd, **kw):
            calls.append((cmd, kw))
            return Process()

        return calls, launch

    def test_the_browser_is_started_plainly_with_the_profile_and_the_flow_page(self):
        calls, launch = self.fake_launcher()
        with mock.patch.object(flow_client, "find_browser", return_value=("chrome", Path("/x/chrome"))):
            ok = login_profile(self.account, DEFAULT_SELECTORS, launcher=launch, log=self.logs.append)
        self.assertTrue(ok)
        cmd = calls[0][0]
        self.assertEqual(cmd[0], str(Path("/x/chrome")))
        self.assertIn(f"--user-data-dir={self.profile}", cmd)
        self.assertEqual(cmd[-1], DEFAULT_SELECTORS["flow_url"])
        self.assertFalse([a for a in cmd if "remote-debugging" in a or "automation" in a or "headless" in a])
        self.assertEqual((self.profile / "browser.txt").read_text(), "chrome")
        self.assertTrue(any("CLOSE" in l for l in self.logs))

    def test_missing_browser_is_explained(self):
        with mock.patch.object(flow_client, "find_browser", return_value=None):
            self.assertFalse(login_profile(self.account, DEFAULT_SELECTORS, log=self.logs.append))
        self.assertTrue(any("Chrome" in l for l in self.logs))

    def test_a_profile_keeps_being_opened_by_the_browser_that_created_it(self):
        self.profile.mkdir(parents=True)
        self.assertEqual(ordered_channels(self.profile, ("chrome", "msedge")), ("chrome", "msedge"))  # no marker yet
        (self.profile / "browser.txt").write_text("msedge")
        self.assertEqual(ordered_channels(self.profile, ("chrome", "msedge")), ("msedge", "chrome"))

    def test_where_browsers_are_looked_for_on_windows(self):
        env = {"PROGRAMFILES": r"C:\Program Files", "LOCALAPPDATA": r"C:\Users\me\AppData\Local"}
        found = browser_candidates("win32", env)
        names = [(c, p.name) for c, p in found]
        self.assertIn(("chrome", "chrome.exe"), names)
        self.assertIn(("msedge", "msedge.exe"), names)
        self.assertEqual(names[0][0], "chrome")  # Chrome is preferred over Edge


class Selectors(unittest.TestCase):
    def test_the_user_file_holds_only_overrides_and_starts_nearly_empty(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "selectors.json"
            first = load_selectors(path)
            self.assertEqual(first, DEFAULT_SELECTORS)
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertTrue(data["_overrides_only"])
            self.assertNotIn("generate_button", data)  # defaults are NOT copied, so program updates keep working
            path.write_text(json.dumps({"_overrides_only": True, "generate_button": ["#my-button"]}), encoding="utf-8")
            second = load_selectors(path)
            self.assertEqual(second["generate_button"], ["#my-button"])
            self.assertEqual(second["prompt_box"], DEFAULT_SELECTORS["prompt_box"])
            path.write_text("{broken json", encoding="utf-8")
            self.assertEqual(load_selectors(path), DEFAULT_SELECTORS)

    def test_an_old_full_copy_of_the_defaults_no_longer_hides_program_updates(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "selectors.json"
            path.write_text(json.dumps({"generate_button": ["button:has-text('Generate')"], "prompt_box": ["textarea"]}),
                            encoding="utf-8")  # what older versions wrote on first use
            merged = load_selectors(path)
            self.assertEqual(merged["generate_button"], DEFAULT_SELECTORS["generate_button"])  # the stale copy is ignored
            self.assertTrue((Path(d) / "selectors.legacy.json").exists())  # but kept for reference
            self.assertTrue(json.loads(path.read_text(encoding="utf-8"))["_overrides_only"])


if __name__ == "__main__":
    unittest.main()
