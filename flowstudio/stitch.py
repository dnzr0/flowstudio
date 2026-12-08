"""Stitching: every clip is normalised (same size, frame rate and audio format; silence is added if a clip has no
audio), the voiceover is mixed over Flow's own sound, the clips are joined without re-encoding, and the subtitles
are burned in with one last encode. Flow's native audio (ambience, music) is kept under the voice."""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Callable

from .ffmpeg_utils import has_audio, has_filter, run_ffmpeg, video_size


def natural_key(path: Path):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", path.name)]


def _rel(path: Path, base: Path) -> str:
    return Path(os.path.relpath(path, base)).as_posix()


def normalize_clip(src: Path, dst: Path, size: tuple[int, int], fps: int = 30, cover: bool = False,
                   seconds: float | None = None) -> None:
    """cover=True fills the frame and crops the overflow (a horizontal clip becomes vertical, sides are cut);
    cover=False fits the clip inside the frame with bars."""
    w, h = size
    fit = (f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h}" if cover
           else f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2")
    # seconds: a shorter clip freezes its last frame (and is padded with silence), a longer one is cut
    pad = f",tpad=stop_mode=clone:stop_duration={seconds}" if seconds else ""
    vf = f"{fit},setsar=1,fps={fps}{pad},format=yuv420p"
    af = "aresample=44100,aformat=channel_layouts=stereo" + (",apad" if seconds else "")
    cut = ["-t", str(seconds)] if seconds else []
    video = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18"]
    audio = ["-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2"]
    if has_audio(src):
        run_ffmpeg(["-i", src, "-vf", vf, "-af", af, *video, *audio, *cut, dst])
    else:
        run_ffmpeg(["-i", src, "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-map", "0:v:0", "-map", "1:a:0",
                    "-vf", vf, *video, *audio, *(cut or ["-shortest"]), dst])


def mix_voice(clip: Path, voice_wav: Path, dst: Path, background_volume: float = 0.35) -> None:
    """The voice on top, Flow's own sound quieter underneath."""
    graph = (f"[0:a]volume={background_volume}[bg];"
             "[bg][1:a]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[a]")
    run_ffmpeg(["-i", clip, "-i", voice_wav, "-filter_complex", graph, "-map", "0:v:0", "-map", "[a]",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-ar", "44100", dst])


def stitch(clips: list[Path], out_path: Path, work_dir: Path, total_seconds: int | None = None,
           size: tuple[int, int] | None = None, fps: int = 30, voices: list | None = None,
           subtitles: Path | None = None, cover: bool = False, log: Callable[[str], None] = lambda m: None,
           fit_seconds: float | None = None) -> Path:
    """Join the clips into one MP4. voices[i] is an optional WAV for clip i; `subtitles` an .ass file to burn in;
    total_seconds cuts the result to exactly that length."""
    if not clips:
        raise ValueError("No clips to stitch.")
    work_dir = Path(work_dir)
    norm_dir = work_dir / "normalized"
    norm_dir.mkdir(parents=True, exist_ok=True)
    w, h = size or video_size(clips[0])
    size = (w - w % 2, h - h % 2)

    parts = []
    for i, clip in enumerate(clips, 1):
        dst = norm_dir / f"clip_{i:02d}.mp4"
        normalize_clip(Path(clip), dst, size, fps, cover, fit_seconds)
        voice = voices[i - 1] if voices else None
        if voice:
            mixed = norm_dir / f"mixed_{i:02d}.mp4"
            mix_voice(dst, Path(voice), mixed)
            dst = mixed
        parts.append(dst)

    list_file = work_dir / "clips.txt"
    list_file.write_text("".join(f"file '{_rel(c, work_dir)}'\n" for c in parts), encoding="utf-8")
    burn = subtitles is not None and has_filter("ass")
    if subtitles is not None and not burn:
        log("This ffmpeg build has no 'ass' filter: subtitles were not burned in (a .srt/.ass file is kept).")
    args: list = ["-f", "concat", "-safe", "0", "-i", list_file.name]
    if burn:
        args += ["-vf", f"ass={_rel(Path(subtitles), work_dir)}", "-c:v", "libx264", "-preset", "medium", "-crf", "20",
                 "-pix_fmt", "yuv420p", "-c:a", "copy"]
    else:
        args += ["-c", "copy"]
    args += ["-movflags", "+faststart"]
    if total_seconds:
        args += ["-t", str(total_seconds)]
    args.append(_rel(Path(out_path), work_dir))
    run_ffmpeg(args, cwd=work_dir)
    return Path(out_path)
