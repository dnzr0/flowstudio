"""Thin, dependency-free wrappers around the ffmpeg command line.

We call ffmpeg directly instead of going through MoviePy: no ImageMagick/font setup for text,
no version-specific API, and the same binary works on Windows, macOS and Linux
(`pip install imageio-ffmpeg` ships one if ffmpeg is not installed).
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path


class PipelineError(RuntimeError):
    """Something went wrong while building the video."""


@lru_cache(maxsize=1)
def find_ffmpeg() -> str:
    env = os.environ.get("FFMPEG_BINARY", "").strip()
    if env and (Path(env).exists() or shutil.which(env)):
        return env
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:  # bundled static binary: pip install imageio-ffmpeg
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        pass
    raise PipelineError(
        "ffmpeg was not found. Install it from https://ffmpeg.org or run: pip install imageio-ffmpeg"
    )


def run_ffmpeg(args: list, cwd: str | Path | None = None, timeout: int = 1800) -> None:
    cmd = [find_ffmpeg(), "-hide_banner", "-loglevel", "error", "-y", *[str(a) for a in args]]
    try:
        proc = subprocess.run(
            cmd, cwd=cwd, capture_output=True, encoding="utf-8", errors="replace", timeout=timeout
        )
    except subprocess.TimeoutExpired as exc:
        raise PipelineError(f"ffmpeg timed out after {timeout} s") from exc
    if proc.returncode != 0:
        raise PipelineError(f"ffmpeg failed: {proc.stderr.strip()[-1200:]}")


def _probe(path: str | Path) -> str:
    """ffmpeg prints stream info to stderr even when no output file is given."""
    proc = subprocess.run(
        [find_ffmpeg(), "-hide_banner", "-i", str(path)],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.stderr


def media_duration(path: str | Path) -> float:
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", _probe(path))
    if not m:
        raise PipelineError(f"Cannot read the duration of {path}")
    h, mi, s = m.groups()
    return int(h) * 3600 + int(mi) * 60 + float(s)


def video_size(path: str | Path) -> tuple[int, int]:
    m = re.search(r"Video:.*?,\s*(\d{2,5})x(\d{2,5})[\s,\[]", _probe(path))
    if not m:
        raise PipelineError(f"Cannot read the video size of {path}")
    return int(m.group(1)), int(m.group(2))


@lru_cache(maxsize=None)
def has_filter(name: str) -> bool:
    proc = subprocess.run(
        [find_ffmpeg(), "-hide_banner", "-filters"], capture_output=True, encoding="utf-8", errors="replace"
    )
    return re.search(rf"^\s*\S+\s+{re.escape(name)}\s", proc.stdout, flags=re.M) is not None


def has_audio(path: str | Path) -> bool:
    return "Audio:" in _probe(path)
