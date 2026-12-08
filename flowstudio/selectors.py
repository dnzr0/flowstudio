"""Where things are on the Flow page.

Flow is a web app without an official automation API, and its layout changes. Every lookup is a LIST of candidate
selectors tried in order. The built-in table lives here; the file %APPDATA%\\FlowStudio\\selectors.json holds ONLY the
keys you want to change (it starts nearly empty), so program updates still bring their improved defaults.
"""
from __future__ import annotations

import json
from pathlib import Path

from .config import data_dir

# Taken from a real Flow page (Ukrainian UI, Dec 2026): the prompt bar has a "role=textbox" div, a settings chip whose
# text reads "Відео · 720p · 8 с  crop_16_9  x2" (mode, resolution, length, aspect-ratio icon, number of outputs) and a
# round arrow button ("arrow_forward" is the icon's text). Icons are text ligatures, so they can be matched by text.
DEFAULT_SELECTORS = {
    "flow_url": "https://flow.google.com/",
    "logged_out_url_part": "accounts.google.com",
    "new_project": ["button:has-text('New project')", "text=New project", "button:has-text('Новий проєкт')"],
    "prompt_box": ["textarea", "[role='textbox']", "[contenteditable='true']"],
    "generate_button": [
        "button:has-text('arrow_forward')", "button:has-text('Generate')", "button[aria-label*='Generate' i]",
        "button:has-text('Створити')", "button:has-text('Create')", "button[type='submit']",
    ],
    "result_video": ["video"],
    # The settings chip in the prompt bar. Its text shows the mode: "Відео ..." = video, "Nano Banana ..." = images.
    "model_chip": ["button:has-text('crop_')", "button:has-text('Відео')", "button:has-text('Video')",
                   "button:has-text('Veo')", "button:has-text('Nano Banana')", "button:has-text('Imagen')", "button:has-text('Зображення')",
                   "button[aria-label*='модел' i]", "[role='combobox']"],
    # words in the chip text that mean "this is a video mode"
    "video_model_text": ["Відео", "Video", "Veo"],
    # a menu or dialog that is open (its backdrop blocks clicks); closed with Escape before every action
    "overlay_open": ".cdk-overlay-backdrop-showing",
    # Clicks done after opening the chip's menu; each step is a list of alternatives (the first one found is clicked)
    "to_video_steps": [
        ["[role='tab']:has-text('Video')", "[role='tab']:has-text('Відео')", "mat-button-toggle:has-text('Video')",
         "mat-button-toggle:has-text('Відео')", "button:has-text('Video')", "button:has-text('Відео')",
         "text=/^(Video|Відео)$/i"],
        ["[role='menuitemradio']:has-text('Veo')", "[role='menuitem']:has-text('Veo')", "[role='option']:has-text('Veo')",
         "button.mat-mdc-menu-item:has-text('Veo')", ".mat-mdc-menu-item:has-text('Veo')", "li:has-text('Veo')",
         "text=/Veo/i"],
    ],
    # Best effort: vertical 9:16 (the chip then shows crop_9_16). Otherwise clips are cropped when stitching.
    "to_vertical_steps": [
        ["[role='menuitemradio']:has-text('crop_9_16')", "[role='radio']:has-text('crop_9_16')",
         "mat-button-toggle:has-text('crop_9_16')", "button:has-text('crop_9_16')", "text=crop_9_16",
         "[role='menuitemradio']:has-text('9:16')", "[role='radio']:has-text('9:16')", "[role='option']:has-text('9:16')",
         "button:has-text('9:16')", "text=/9:16/"],
    ],
    # Best effort: ONE output per request. "x2" means two videos per prompt, which costs double credits.
    "to_single_steps": [
        ["[role='menuitemradio']:text-is('x1')", "[role='radio']:text-is('x1')", "mat-button-toggle:text-is('x1')",
         "button:text-is('x1')", "[role='option']:text-is('x1')", "text=/^x1$/"],
    ],
    "quota_text": [
        "out of credits", "no credits", "not enough credits", "daily limit", "reached your limit",
        "come back tomorrow", "try again tomorrow", "credits will refresh", "недостатньо кредитів",
    ],
    # Flow's own protection against automated use shows a card "We noticed unusual activity" / "Ми помітили незвичні дії"
    "blocked_text": ["unusual activity", "незвичні дії", "незвичну активність", "unusual traffic"],
    "busy_text": ["peak hours", "high demand", "something went wrong", "try again later", "спробуйте пізніше"],
}

TEMPLATE = {
    "_overrides_only": True,
    "_note": "Put here ONLY the selectors you want to change (for example \"generate_button\": [\"#my-button\"]). "
             "Everything not listed here comes from the program, so updates keep working.",
}


def selectors_path() -> Path:
    return data_dir() / "selectors.json"


def _write_template(path: Path) -> None:
    try:
        path.write_text(json.dumps(TEMPLATE, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def load_selectors(path: Path | None = None) -> dict:
    """Built-in defaults, overridden key by key by the keys in the user's file.

    Older versions wrote a FULL copy of the defaults into that file; such a copy would freeze outdated values and
    hide every later fix, so it is set aside as selectors.legacy.json and replaced by an empty overrides file."""
    path = path or selectors_path()
    merged = dict(DEFAULT_SELECTORS)
    if not path.exists():
        _write_template(path)
        return merged
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return merged
    if isinstance(data, dict) and data.get("_overrides_only") is True:
        merged.update({k: v for k, v in data.items() if not k.startswith("_")})
    else:
        try:
            path.replace(path.with_name("selectors.legacy.json"))
        except OSError:
            pass
        _write_template(path)
    return merged
