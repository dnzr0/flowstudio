"""Settings and folders. Settings live in %APPDATA%\\FlowStudio\\settings.json (Windows) or ~/.config/FlowStudio."""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

APP_NAME = "FlowStudio"
DEFAULT_GEMINI_MODEL = "gemini-3.7-flash"  # model names change fast: editable in Settings
ACCOUNT_SLOTS = 5
DEFAULT_ELEVEN_VOICES = {  # ElevenLabs premade voices; replace with voices from your own library if needed
    "girl": "cgSgspJ2msm6clMCkdW9", "boy": "TX3LPaxmHKxFdv7VOQHJ",
    "woman": "21m00Tcm4TlvDq8ikWAM", "man": "JBFqnCBsd6RMkjVDRZzb",
}


def data_dir() -> Path:
    home = os.environ.get("FLOWSTUDIO_HOME")
    if home:
        d = Path(home)
    elif os.name == "nt":
        d = Path(os.environ.get("APPDATA") or Path.home()) / APP_NAME
    else:
        d = Path.home() / ".config" / APP_NAME
    d.mkdir(parents=True, exist_ok=True)
    return d


def default_output_root() -> Path:
    return Path(os.environ.get("FLOWSTUDIO_OUTPUT") or Path.home() / "Documents" / APP_NAME)


@dataclass
class Settings:
    gemini_api_key: str = ""
    gemini_model: str = DEFAULT_GEMINI_MODEL
    # tried in order when the main model's quota is used up; names that do not exist are skipped
    gemini_fallbacks: str = "gemini-3.5-flash-lite,gemini-3.1-flash-lite"
    accounts: list = field(default_factory=lambda: [""] * ACCOUNT_SLOTS)  # profile names, one per Google account
    style: str = "roblox"          # roblox | cinematic | free
    vertical: bool = True          # 9:16 for TikTok / Shorts
    voiceover: str = "gtts"        # none | gtts | elevenlabs
    subtitles: bool = True         # lively word-by-word captions burned into the video
    hide_windows: bool = True      # keep the Chrome windows out of sight while working (off-screen, not minimized)
    video_scale: float = 1.0       # 1.0 = 1080x1920; smaller = faster preview
    subtitle_font: str = "Arial"
    elevenlabs_api_key: str = ""
    elevenlabs_model: str = "eleven_multilingual_v2"
    elevenlabs_voices: dict = field(default_factory=lambda: dict(DEFAULT_ELEVEN_VOICES))
    credits_per_clip: int = 10  # Veo 3.1 Lite, 8 s (Google's table, Nov 2026); edit if you use another model
    daily_credits: int = 50     # free Flow credits per account per day (Google, Nov 2026)
    parallel_accounts: int = 2  # how many accounts work at the same time
    pause_seconds: int = 15     # pause between two generations of one account
    generation_timeout: int = 420
    last_duration: int = 64
    last_idea: str = ""

    def clips_per_account_per_day(self) -> int:
        return max(1, self.daily_credits // max(1, self.credits_per_clip))

    def output_size(self, vertical: bool | None = None) -> tuple[int, int]:
        vertical = self.vertical if vertical is None else vertical
        w, h = (1080, 1920) if vertical else (1920, 1080)
        scale = min(1.0, max(0.1, self.video_scale))
        return max(2, round(w * scale / 2) * 2), max(2, round(h * scale / 2) * 2)  # H.264 needs even sizes

    def handles_dialogue(self) -> bool:
        """True when the program itself voices and/or captions the dialogue (the clips then carry no speech)."""
        return self.voiceover != "none" or self.subtitles

    def fallback_models(self) -> list[str]:
        return [m.strip() for m in (self.gemini_fallbacks or "").split(",") if m.strip()]

    def active_accounts(self) -> list[str]:
        seen, out = set(), []
        for name in self.accounts:
            name = (name or "").strip()
            if name and name.lower() not in seen:
                seen.add(name.lower())
                out.append(name)
        return out

    @classmethod
    def load(cls, path: Path | None = None) -> "Settings":
        path = path or data_dir() / "settings.json"
        s = cls()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return s
        known = {f.name for f in fields(cls)}
        for key, value in raw.items():
            if key in known:
                setattr(s, key, value)
        s.accounts = (list(s.accounts) + [""] * ACCOUNT_SLOTS)[:ACCOUNT_SLOTS]
        return s

    def save(self, path: Path | None = None) -> None:
        path = path or data_dir() / "settings.json"
        path.write_text(json.dumps(asdict(self), ensure_ascii=False, indent=2), encoding="utf-8")
