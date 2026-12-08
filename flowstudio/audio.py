"""Audio timeline of one 8-second shot: the dialogue lines are voiced and laid on an exactly 8.000 s track
(short lead-in, small gaps); too-long speech is sped up (at most x1.5). The same timings drive the subtitles,
so captions and voice are in sync by construction."""
from __future__ import annotations

import hashlib
import wave
from dataclasses import dataclass
from pathlib import Path

from .ffmpeg_utils import PipelineError, run_ffmpeg
from .tts import TTSProvider

SR = 44100
SHOT_SECONDS = 8.0
LEAD = 0.3
GAP = 0.3
BUDGET = 7.5      # speech must end before this second of the 8-second shot
MAX_SPEED = 1.5
VOICE_PITCH = {"girl": 1.18, "boy": 1.07, "woman": 1.0, "man": 0.86}


@dataclass
class TimedLine:
    voice: str
    text: str
    start: float  # seconds from the start of the shot
    end: float


@dataclass
class ShotAudio:
    wav_path: Path
    lines: list
    speed: float
    warnings: list


def to_wav(src: Path, dst: Path, *, pitch: float = 1.0, tempo: float = 1.0) -> None:
    filters: list[str] = []
    if abs(pitch - 1.0) > 0.005:
        filters += ["aresample=44100", f"asetrate={int(SR * pitch)}", "aresample=44100", f"atempo={1 / pitch:.5f}"]
    if abs(tempo - 1.0) > 0.005:
        filters.append(f"atempo={tempo:.5f}")
    args: list = ["-i", src]
    if filters:
        args += ["-af", ",".join(filters)]
    args += ["-ar", SR, "-ac", 1, "-sample_fmt", "s16", dst]
    run_ffmpeg(args)


def wav_duration(path: Path) -> float:
    with wave.open(str(path), "rb") as w:
        return w.getnframes() / w.getframerate()


def plan_speed(durations: list[float]) -> float:
    if not durations:
        return 1.0
    available = BUDGET - LEAD - GAP * (len(durations) - 1)
    if available <= 0.5:
        return MAX_SPEED
    return min(MAX_SPEED, max(1.0, sum(durations) / available))


def _write_wav(path: Path, pcm: bytes) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm)


def mix_timeline(items: list[tuple[Path, float]], out_path: Path, total: float) -> None:
    buf = bytearray(int(round(total * SR)) * 2)
    for wav, start in items:
        with wave.open(str(wav), "rb") as w:
            if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (SR, 1, 2):
                raise PipelineError(f"{wav} is not 44.1 kHz mono 16-bit")
            data = w.readframes(w.getnframes())
        offset = int(round(start * SR)) * 2
        if offset >= len(buf):
            continue
        chunk = data[: len(buf) - offset]
        buf[offset : offset + len(chunk)] = chunk
    _write_wav(out_path, bytes(buf))


def synthesize_shot(index: int, lines: list[tuple[str, str]], provider: TTSProvider, work_dir: Path,
                    seconds: float = SHOT_SECONDS) -> ShotAudio:
    """lines: [(voice, text), ...] -> an exactly `seconds` long WAV with the lines placed on it."""
    work_dir.mkdir(parents=True, exist_ok=True)
    warnings: list[str] = []
    wavs: list[Path] = []
    for voice, text in lines:
        key = hashlib.sha1(f"{provider.cache_id()}|{voice}|{text}".encode()).hexdigest()[:16]
        raw = work_dir / f"{key}.{provider.ext}"
        if not raw.exists() or raw.stat().st_size == 0:  # cached: re-runs do not pay for TTS twice
            provider.synthesize(text, voice, raw)
        pitch = 1.0 if provider.supports_voices else VOICE_PITCH.get(voice, 1.0)
        wav = work_dir / f"{key}_p{round(pitch * 100)}.wav"
        if not wav.exists():
            to_wav(raw, wav, pitch=pitch)
        wavs.append(wav)

    durations = [wav_duration(w) for w in wavs]
    speed = plan_speed(durations)
    if speed > 1.02:
        fast = []
        for w in wavs:
            f = w.with_name(f"{w.stem}_t{round(speed * 100)}.wav")
            to_wav(w, f, tempo=speed)
            fast.append(f)
        wavs, durations = fast, [wav_duration(f) for f in fast]
        warnings.append(f"Shot {index}: speech sped up x{speed:.2f} to fit 8 seconds.")

    starts, t = [], LEAD
    for d in durations:
        starts.append(t)
        t += d + GAP
    if durations and starts[-1] + durations[-1] > seconds + 1e-6:
        warnings.append(f"Shot {index}: the last words are cut off, shorten the dialogue.")
    out = work_dir / f"shot_{index:02d}.wav"
    mix_timeline(list(zip(wavs, starts)), out, seconds)
    timed = [TimedLine(v, txt, s, min(s + d, seconds)) for (v, txt), s, d in zip(lines, starts, durations)]
    return ShotAudio(out, timed, speed, warnings)
