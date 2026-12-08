"""Clients that turn a prompt into an 8-second clip.

PlaywrightFlowClient drives the real Flow web app in a normal Chrome/Edge window that belongs to one Google
account (a persistent profile you sign in to once). FakeFlowClient imitates Flow (with a daily limit per
account) for the demo mode and for tests.

Flow has no official automation API and its page changes, so everything the client looks for on the page
comes from selectors.py (an editable table). If a step cannot be done, a diagnostics folder with a screenshot
and the page's HTML is written, so the selectors can be fixed quickly.
"""
from __future__ import annotations

import base64
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

from .accounts import Account
from .config import data_dir


class FlowError(RuntimeError):
    """A generation failed (it may work on retry or on another account)."""


class QuotaExhausted(FlowError):
    """This account has no credits left today."""


class LoginRequired(FlowError):
    """The profile is not signed in to Google."""


class Stopped(FlowError):
    """The user pressed Stop."""


class FlowBlocked(FlowError):
    """Flow's protection against automated use refused the request ("We noticed unusual activity").
    The program does not try to get around it: the account is left alone for the rest of the day."""


class FlowClient:
    def open(self) -> None: ...

    def generate(self, prompt: str, out_path: Path) -> Path:
        raise NotImplementedError

    def close(self) -> None: ...


# ---------------------------------------------------------------------------------------------- real Flow
_JS_FETCH = """async (src) => {
  const r = await fetch(src); const b = new Uint8Array(await r.arrayBuffer()); let s = '';
  for (let i = 0; i < b.length; i += 0x8000) s += String.fromCharCode.apply(null, b.subarray(i, i + 0x8000));
  return btoa(s);
}"""


def _contains_any(text: str, phrases: list[str]) -> str | None:
    low = text.lower()
    return next((p for p in phrases if p.lower() in low), None)


def _find(page, candidates: list[str]):
    for sel in candidates:
        try:
            loc = page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible():
                return loc.first
        except Exception:
            continue
    return None


def _click_first(page, candidates: list[str]) -> bool:
    """Click the first visible alternative; False if none is on the page."""
    loc = _find(page, candidates)
    if loc is None:
        return False
    try:
        loc.click(timeout=3000)
        return True
    except Exception:
        return False


def _count_any(text: str, phrases: list[str]) -> int:
    low = text.lower()
    return sum(low.count(p.lower()) for p in phrases)


def _wait_find(page, candidates: list[str], seconds: float):
    deadline = time.time() + seconds
    while True:
        found = _find(page, candidates)
        if found is not None or time.time() >= deadline:
            return found
        page.wait_for_timeout(500)


class PlaywrightFlowClient(FlowClient):
    def __init__(self, account: Account, selectors: dict, *, timeout: int = 420, headless: bool = False,
                 channels: tuple = ("chrome", "msedge"), diagnostics_dir: Path | None = None,
                 find_timeout: float = 15, busy_polls: int = 5, vertical: bool = False, hidden: bool = False,
                 sandbox: bool = True, stop=None, log: Callable[[str], None] | None = None):
        self.account, self.sel = account, selectors
        self.timeout, self.headless, self.channels = timeout, headless, channels
        self.find_timeout, self.busy_polls = find_timeout, busy_polls
        self.vertical, self.hidden, self.sandbox, self.stop = vertical, hidden, sandbox, stop
        self.log = log or (lambda message: None)
        self._vertical_tried = self._single_tried = False  # best-effort settings are attempted once per window
        self.diagnostics_dir = diagnostics_dir or data_dir() / "diagnostics"
        self._pw = self._ctx = self._page = None

    # -- lifecycle
    def open(self) -> None:
        from playwright.sync_api import sync_playwright

        self._pw = sync_playwright().start()
        try:
            self._open_browser()
        except BaseException:  # never leave a browser window or the Playwright driver running after a failed start
            self.close()
            raise

    def _open_browser(self) -> None:
        problems = []
        for channel in ordered_channels(self.account.profile_dir, self.channels):
            try:
                kwargs = dict(user_data_dir=str(self.account.profile_dir), headless=self.headless,
                              accept_downloads=True, viewport={"width": 1366, "height": 850},
                              chromium_sandbox=self.sandbox,  # without it Playwright adds --no-sandbox (Chrome warns)
                              args=["--window-position=-3000,-3000"] if self.hidden else [])
                if channel:
                    kwargs["channel"] = channel
                self._ctx = self._pw.chromium.launch_persistent_context(**kwargs)
                break
            except Exception as exc:
                problems.append(f"{channel or 'chromium'}: {str(exc).splitlines()[0][:120]}")
        else:
            raise FlowError("Could not start Chrome or Edge (is one of them installed?): " + "; ".join(problems))
        self._page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
        if self.hidden:
            self._hide_window()
        self._page.goto(self.sel["flow_url"], wait_until="domcontentloaded", timeout=60000)
        self._page.wait_for_timeout(2500)
        if self.sel["logged_out_url_part"] in self._page.url:
            raise LoginRequired(f"Account '{self.account.name}' is not signed in: press 'Sign in' for it first.")
        if _wait_find(self._page, self.sel["prompt_box"], self.find_timeout) is None:  # maybe a project must be created
            btn = _find(self._page, self.sel["new_project"])
            if btn is not None:
                btn.click()
            if _wait_find(self._page, self.sel["prompt_box"], self.find_timeout) is None:
                self._fail("The prompt box was not found on the Flow page")

    def close(self) -> None:
        for obj, method in ((self._ctx, "close"), (self._pw, "stop")):
            try:
                if obj is not None:
                    getattr(obj, method)()
            except Exception:
                pass
        self._ctx = self._pw = self._page = None

    # -- helpers
    def _fail(self, message: str):
        folder = self.diagnostics_dir / f"{re.sub(r'[^\w.-]+', '_', self.account.name)}_{datetime.now():%Y%m%d_%H%M%S}"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            self._page.screenshot(path=str(folder / "page.png"))
            (folder / "page.html").write_text(self._page.content(), encoding="utf-8")
            (folder / "url.txt").write_text(self._page.url, encoding="utf-8")
            controls = self._page.eval_on_selector_all(
                "button,[role=button],[role=menuitem],[role=option],[role=tab],[role=combobox],textarea,[role=textbox]",
                "els => els.filter(e => e.offsetParent !== null).map(e => (e.tagName + ' | ' + (e.getAttribute('role')||'')"
                " + ' | ' + (e.innerText||e.getAttribute('aria-label')||e.placeholder||'').trim().slice(0,80)))")
            (folder / "controls.txt").write_text("\n".join(controls), encoding="utf-8")
        except Exception:
            pass
        raise FlowError(f"{message}. Diagnostics saved to: {folder}")

    def _chip_text(self) -> str:
        chip = _find(self._page, self.sel.get("model_chip", []))
        try:
            return " ".join(chip.inner_text().split()) if chip is not None else ""
        except Exception:
            return ""

    def _is_video_model(self, text: str) -> bool:
        return any(w.lower() in text.lower() for w in self.sel.get("video_model_text", ["Video"]))

    @staticmethod
    def _is_vertical(text: str) -> bool:
        return "crop_9_16" in text or "9:16" in text

    @staticmethod
    def _has_many_outputs(text: str) -> bool:
        return re.search(r"\bx[2-9]\b", text) is not None

    def _hide_window(self) -> None:
        """Move the window out of sight. It is NOT minimized: a minimized page stops painting and automated clicks
        hang while waiting for the element to be stable."""
        try:
            session = self._ctx.new_cdp_session(self._page)
            win = session.send("Browser.getWindowForTarget")
            session.send("Browser.setWindowBounds", {"windowId": win["windowId"],
                                                     "bounds": {"left": -3000, "top": -3000, "windowState": "normal"}})
        except Exception:
            pass  # cosmetic: the window simply stays visible

    def _controls(self) -> list[str]:
        script = ("els => els.filter(e => e.offsetParent !== null).map(e => (e.tagName + ' | ' + "
                  "(e.getAttribute('role')||'') + ' | ' + (e.getAttribute('aria-label')||'') + ' | ' + "
                  "(e.innerText||e.placeholder||'').trim().slice(0,80)))")
        try:
            return self._page.eval_on_selector_all(
                "button,[role=button],[role=menuitem],[role=menuitemradio],[role=menuitemcheckbox],[role=option],"
                "[role=tab],[role=radio],[role=combobox],mat-button-toggle,textarea,[role=textbox]", script)
        except Exception:
            return []

    def _dump(self, tag: str) -> None:
        """Save a screenshot, the visible controls and the open menu's text and HTML (once per client)."""
        if tag in getattr(self, "_dumped", set()):
            return
        self._dumped = getattr(self, "_dumped", set()) | {tag}
        name = re.sub(r"[^\w.-]+", "_", self.account.name)
        folder = self.diagnostics_dir / f"{name}_{datetime.now():%Y%m%d_%H%M%S}_{tag}"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            self._page.screenshot(path=str(folder / "page.png"))
            (folder / "controls.txt").write_text("\n".join(self._controls()), encoding="utf-8")
            overlay = self._page.evaluate(
                "() => { const c = document.querySelector('.cdk-overlay-container'); "
                "return c ? c.innerText + '\\n-----\\n' + c.innerHTML.slice(0, 150000) : ''; }")
            (folder / "menu.txt").write_text(overlay, encoding="utf-8")
        except Exception:
            pass

    def _open_menu(self) -> bool:
        """Open the menu behind the model chip. Never click the chip while the menu is open: its backdrop would
        swallow the click and the click would hang."""
        chip = _find(self._page, self.sel.get("model_chip", []))
        if chip is None:
            return False
        try:
            if chip.get_attribute("aria-expanded") != "true":
                chip.click(timeout=3000)
                self._page.wait_for_timeout(700)
            return True
        except Exception:
            return False

    def _close_overlays(self) -> None:
        """Close an open menu or dialog; its backdrop would swallow the next click."""
        selector = self.sel.get("overlay_open", ".cdk-overlay-backdrop-showing")
        for _ in range(3):
            try:
                if self._page.locator(selector).count() == 0:
                    return
                self._page.keyboard.press("Escape")
                self._page.wait_for_timeout(400)
            except Exception:
                return

    def _ensure_video_mode(self) -> None:
        """Make sure Flow is in a VIDEO mode before generating (images would cost credits for nothing), and, best
        effort, vertical 9:16 and ONE output per request (x2 would double the credits)."""
        if not self.sel.get("model_chip"):
            return
        self._close_overlays()
        text = self._chip_text()
        need_video = not self._is_video_model(text)
        need_vertical = self.vertical and not self._vertical_tried and not self._is_vertical(text)
        need_single = (bool(self.sel.get("to_single_steps")) and not self._single_tried
                       and self._has_many_outputs(text))
        if not (need_video or need_vertical or need_single):
            return  # everything already as wanted: the settings are not touched at all
        if not self._open_menu():
            self._fail("The model switcher was not found on the Flow page; nothing was generated")
        self._dump("model_menu")

        def run(steps_key: str) -> None:
            for step in self.sel.get(steps_key, []):
                if not _click_first(self._page, step) and self._open_menu():
                    _click_first(self._page, step)
                self._page.wait_for_timeout(500)

        if need_video:
            run("to_video_steps")
        if need_vertical:
            self._vertical_tried = True
            run("to_vertical_steps")
        if need_single:
            self._single_tried = True
            run("to_single_steps")
        self._close_overlays()
        text = self._chip_text()
        if not self._is_video_model(text):
            self._fail("Could not switch Flow to a video model (Veo); nothing was generated, no credits spent")
        if need_vertical and not self._is_vertical(text):
            self.log(f"[{self.account.name}] Could not select 9:16 in Flow: clips may be horizontal "
                     "(they are cropped to vertical when stitching).")
        if need_single and self._has_many_outputs(text):
            self.log(f"[{self.account.name}] Could not set ONE output per request in Flow ({text}): "
                     "each request may cost double credits.")

    def _page_text(self) -> str:
        try:
            return self._page.inner_text("body")
        except Exception:
            return ""

    def _video_sources(self) -> list[str]:
        script = ("els => els.map(e => e.currentSrc || e.src || (e.querySelector('source') && "
                  "e.querySelector('source').src) || '').filter(Boolean)")
        try:
            return self._page.eval_on_selector_all(self.sel["result_video"][0], script)
        except Exception:
            return []

    def _download(self, src: str, out_path: Path) -> Path:
        if src.startswith(("blob:", "data:")):
            data = base64.b64decode(self._page.evaluate(_JS_FETCH, src))
        else:
            resp = self._ctx.request.get(src)
            if not resp.ok:
                raise FlowError(f"Downloading the clip failed (HTTP {resp.status})")
            data = resp.body()
        if len(data) < 10_000:
            raise FlowError("The downloaded file is too small to be a video")
        out_path.write_bytes(data)
        return out_path

    # -- the actual work
    def generate(self, prompt: str, out_path: Path) -> Path:
        try:
            return self._generate(prompt, out_path)
        except FlowError:
            raise
        except Exception as exc:  # a Playwright timeout or crash must not take the whole run down
            lines = str(exc).splitlines()
            self._fail(f"Browser error: {(lines[0] if lines else type(exc).__name__)[:200]}")

    def _generate(self, prompt: str, out_path: Path) -> Path:
        page = self._page
        quota = _contains_any(self._page_text(), self.sel["quota_text"])
        if quota:
            raise QuotaExhausted(f"Flow says: '{quota}'")
        self._ensure_video_mode()
        self._close_overlays()
        before = set(self._video_sources())
        blocked_before = _count_any(self._page_text(), self.sel.get("blocked_text", []))  # an old error card is not news
        box = _wait_find(page, self.sel["prompt_box"], self.find_timeout) or self._fail("The prompt box disappeared")
        box.click(timeout=5000)
        box.fill(prompt, timeout=5000)
        button = _wait_find(page, self.sel["generate_button"], self.find_timeout) or self._fail(
            "The Generate button was not found")
        button.click(timeout=5000)

        deadline, busy_hits = time.time() + self.timeout, 0
        while time.time() < deadline:
            page.wait_for_timeout(2000)
            if self.stop is not None and self.stop.is_set():
                raise Stopped("Stopped by the user")
            text = self._page_text()
            if _count_any(text, self.sel.get("blocked_text", [])) > blocked_before:
                self._dump("blocked")
                raise FlowBlocked("Flow refused the request as 'unusual activity' (its protection against automated "
                                  "use). This is not bypassed: use the manual mode (prompts -> Flow -> add clips).")
            quota = _contains_any(text, self.sel["quota_text"])
            if quota:
                raise QuotaExhausted(f"Flow says: '{quota}'")
            fresh = [s for s in self._video_sources() if s not in before]
            if fresh:
                return self._download(fresh[0], Path(out_path))
            busy_hits = busy_hits + 1 if _contains_any(text, self.sel["busy_text"]) else 0
            if busy_hits >= self.busy_polls:
                self._fail("Flow reports an error or is busy")
        self._fail(f"No video appeared within {self.timeout} seconds")


def browser_candidates(platform: str = sys.platform, env=os.environ) -> list[tuple[str, Path]]:
    """Where Chrome and Edge usually live, as (channel, path), best first."""
    if platform.startswith("win"):
        roots = [r for r in (env.get("PROGRAMFILES"), env.get("PROGRAMFILES(X86)"), env.get("LOCALAPPDATA")) if r]
        return ([("chrome", Path(r) / "Google" / "Chrome" / "Application" / "chrome.exe") for r in roots]
                + [("msedge", Path(r) / "Microsoft" / "Edge" / "Application" / "msedge.exe") for r in roots])
    if platform == "darwin":
        return [("chrome", Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")),
                ("msedge", Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"))]
    found = []
    for channel, names in (("chrome", ("google-chrome", "google-chrome-stable")), ("msedge", ("microsoft-edge",))):
        for name in names:
            path = shutil.which(name)
            if path:
                found.append((channel, Path(path)))
    return found


def find_browser(preferred: str | None = None) -> tuple[str, Path] | None:
    candidates = [c for c in browser_candidates() if c[1].exists()]
    if preferred:
        candidates.sort(key=lambda c: c[0] != preferred)
    return candidates[0] if candidates else None


BROWSER_MARKER = "browser.txt"


def ordered_channels(profile_dir: Path, channels: tuple) -> tuple:
    """A profile must keep being opened by the browser that created it: the one used at sign-in goes first."""
    try:
        used = (Path(profile_dir) / BROWSER_MARKER).read_text(encoding="utf-8").strip()
    except OSError:
        return tuple(channels)
    return tuple(sorted(channels, key=lambda c: c != used))


def login_profile(account: Account, selectors: dict, *, max_wait: float = 1800,
                  log: Callable[[str], None] = print, launcher=subprocess.Popen) -> bool:
    """Open Flow in an ORDINARY Chrome/Edge window that uses this account's profile folder.

    The window is not controlled by this program: Google refuses sign-in in browsers that are driven by
    automation ('this browser or app may not be secure'). You sign in there like in any browser and close the
    window; the profile keeps you signed in, and the program uses it later."""
    found = find_browser()
    if found is None:
        log("Chrome or Edge was not found. Install Google Chrome (https://www.google.com/chrome/) and try again.")
        return False
    channel, path = found
    account.profile_dir.mkdir(parents=True, exist_ok=True)
    (account.profile_dir / BROWSER_MARKER).write_text(channel, encoding="utf-8")
    cmd = [str(path), f"--user-data-dir={account.profile_dir}", "--no-first-run", "--no-default-browser-check",
           selectors["flow_url"]]
    log(f"[{account.name}] A normal {channel} window is opening. Sign in to Google there, then CLOSE the whole window.")
    proc = launcher(cmd)
    try:
        proc.wait(timeout=max_wait)
    except subprocess.TimeoutExpired:
        log(f"[{account.name}] Still open after {max_wait:.0f} s; close the window when you are done.")
    return True


# ---------------------------------------------------------------------------------------------- demo / tests
def make_demo_clip(label: str, out_path: Path, seconds: int = 8, size: tuple = (480, 270)) -> Path:
    """A real 8-second MP4 with a tone as 'native audio' (so the stitching of audio is exercised too)."""
    from .ffmpeg_utils import PipelineError, run_ffmpeg

    w, h = size
    hue = (sum(map(ord, label)) * 37) % 360
    text = re.sub(r"[^A-Za-z0-9 ]", "", label)
    base = ["-f", "lavfi", "-i", f"color=c=0x2563eb:s={w}x{h}:r=30:d={seconds}",
            "-f", "lavfi", "-i", f"sine=frequency={300 + hue}:duration={seconds}"]
    tail = ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(out_path)]
    draw = (f"hue=h={hue}+t*20,drawtext=text='{text}':fontcolor=white:fontsize={h // 8}:x=(w-text_w)/2:"
            "y=(h-text_h)/2:box=1:boxcolor=black@0.4:boxborderw=14")
    try:
        run_ffmpeg([*base, "-vf", draw, *tail])
    except PipelineError:
        run_ffmpeg([*base, "-vf", f"hue=h={hue}+t*20", *tail])
    return Path(out_path)


class FakeFlowClient(FlowClient):
    """Imitates Flow: takes a little time, and refuses after `capacity` clips (like a daily credit limit)."""

    def __init__(self, account: Account, capacity: int = 5, delay: float = 0.2,
                 writer: Callable[[str, Path], Path] | None = None, fail_on: set | None = None, vertical: bool = False):
        self.account, self.capacity, self.delay = account, capacity, delay
        self.size = (270, 480) if vertical else (480, 270)
        self.writer, self.fail_on = writer, set(fail_on or ())
        self.generated = 0
        self.opened = False

    def open(self) -> None:
        self.opened = True

    def generate(self, prompt: str, out_path: Path) -> Path:
        if self.generated >= self.capacity:
            raise QuotaExhausted("Fake Flow: out of credits")
        m = re.search(r"Shot (\d+) of", prompt)
        label = f"Shot {m.group(1)}" if m else "Clip"
        if m and int(m.group(1)) in self.fail_on:
            self.fail_on.discard(int(m.group(1)))
            raise FlowError("Fake Flow: something went wrong")
        time.sleep(self.delay)
        self.generated += 1
        if self.writer:
            return self.writer(label, Path(out_path))
        return make_demo_clip(label, Path(out_path), size=self.size)

    def close(self) -> None:
        self.opened = False
