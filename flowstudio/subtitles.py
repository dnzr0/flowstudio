"""Dynamic subtitles (pipeline stage 3).

We already know exactly what is said and when (the audio timeline from audio.py), so no speech
recognition is needed: words are timed proportionally to their length inside each line. For
frame-accurate word timing there is an optional faster-whisper alignment (WHISPER_MODEL=base).

The ASS output uses the short-video caption style: big bold white text with a black outline, three to
four words at a time, the word being spoken highlighted in yellow.
"""
from __future__ import annotations

from dataclasses import dataclass

HIGHLIGHT = "&H00D7FF&"  # ASS colours are BGR: this is #FFD700 (gold)
WHITE = "&HFFFFFF&"


@dataclass
class SubLine:
    start: float  # seconds from the start of the whole video
    end: float
    text: str
    words: list[tuple[str, float, float]] | None = None  # optional precise (word, start, end)


def proportional_words(text: str, start: float, end: float) -> list[tuple[str, float, float]]:
    words = text.split()
    if not words:
        return []
    weights = [len(w) + 1 for w in words]
    total, span = sum(weights), end - start
    out, t = [], start
    for w, wt in zip(words, weights):
        d = span * wt / total
        out.append((w, t, t + d))
        t += d
    out[-1] = (out[-1][0], out[-1][1], end)
    return out


def ass_time(t: float) -> str:
    cs = max(0, round(t * 100))
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def srt_time(t: float) -> str:
    ms = max(0, round(t * 1000))
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"


def _escape(word: str) -> str:
    return word.replace("\\", "").replace("{", "(").replace("}", ")")


def _chunks(words: list[tuple[str, float, float]], max_words: int):
    chunk: list[tuple[str, float, float]] = []
    for w in words:
        chunk.append(w)
        if len(chunk) >= max_words or w[0].rstrip().endswith((".", "!", "?")):
            yield chunk
            chunk = []
    if chunk:
        yield chunk


def build_ass(lines: list[SubLine], size: tuple[int, int], font: str = "Arial", max_words: int = 4) -> str:
    w, h = size
    short = min(w, h)
    font_size = round(short * 0.075)  # about 81 px on a 1080-wide vertical video
    outline = max(2, round(short * 0.006))
    margin_v = round(h * (0.24 if h > w else 0.08))  # vertical: keep clear of the platform UI
    margin_lr = round(w * 0.07)

    out = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {w}",
        f"PlayResY: {h}",
        "WrapStyle: 0",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, "
        "Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
        "MarginL, MarginR, MarginV, Encoding",
        f"Style: Default,{font},{font_size},&H00FFFFFF,&H000000FF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,"
        f"{outline},2,2,{margin_lr},{margin_lr},{margin_v},1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    for line in lines:
        words = line.words or proportional_words(line.text, line.start, line.end)
        for chunk in _chunks(words, max_words):
            for i, (_, ws, we) in enumerate(chunk):
                start = ws
                end = chunk[i + 1][1] if i + 1 < len(chunk) else we  # no gap between highlights
                text = " ".join(
                    f"{{\\c{HIGHLIGHT}}}{_escape(t)}{{\\c{WHITE}}}" if j == i else _escape(t)
                    for j, (t, _, _) in enumerate(chunk)
                )
                out.append(f"Dialogue: 0,{ass_time(start)},{ass_time(end)},Default,,0,0,0,,{text}")
    return "\n".join(out) + "\n"


def build_srt(lines: list[SubLine]) -> str:
    blocks = []
    for i, line in enumerate(lines, 1):
        blocks.append(f"{i}\n{srt_time(line.start)} --> {srt_time(line.end)}\n{line.text}\n")
    return "\n".join(blocks)
