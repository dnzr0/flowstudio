"""Text-to-speech for the voiceover. Characters carry a voice label (girl / boy / woman / man).
gTTS has one voice, so audio.py gives each label its own pitch; ElevenLabs maps labels to real voices."""
from __future__ import annotations

import json
import wave
from pathlib import Path

import requests

from .ffmpeg_utils import PipelineError

TTS_PROVIDERS = ("gtts", "elevenlabs")


class TTSProvider:
    name = "base"
    ext = "mp3"
    supports_voices = False

    def cache_id(self) -> str:
        return self.name

    def synthesize(self, text: str, voice: str, out_path: Path) -> Path:
        raise NotImplementedError


class SilentTTS(TTSProvider):
    """Silence of a realistic length (about 0.38 s per word): timing for subtitles without any sound."""

    name = "silent"
    ext = "wav"

    def synthesize(self, text, voice, out_path) -> Path:
        seconds = max(0.8, 0.38 * len(text.split()))
        with wave.open(str(out_path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(44100)
            w.writeframes(b"\x00\x00" * int(seconds * 44100))
        return Path(out_path)


class GTTSProvider(TTSProvider):
    """Google Translate TTS through the gTTS package: free, no key, needs internet."""

    name = "gtts"

    def __init__(self, lang: str = "en"):
        self.lang = lang

    def cache_id(self) -> str:
        return f"gtts:{self.lang}"

    def synthesize(self, text, voice, out_path) -> Path:
        try:
            from gtts import gTTS
        except ImportError as exc:
            raise PipelineError("The 'gTTS' package is missing: pip install gTTS") from exc
        try:
            gTTS(text=text, lang=self.lang, tld="com").save(str(out_path))
        except Exception as exc:
            raise PipelineError(f"gTTS failed (it needs internet access): {exc}") from exc
        return Path(out_path)


class ElevenLabsTTS(TTSProvider):
    name = "elevenlabs"
    supports_voices = True

    def __init__(self, api_key: str, model: str, voices: dict):
        if not api_key:
            raise PipelineError("ElevenLabs API key is not set (Settings).")
        self.api_key, self.model, self.voices = api_key, model, voices

    def cache_id(self) -> str:
        return f"elevenlabs:{self.model}:{json.dumps(self.voices, sort_keys=True)}"

    def synthesize(self, text, voice, out_path) -> Path:
        url = f"https://api.elevenlabs.io/v1/text-to-speech/{self.voices[voice]}"
        try:
            r = requests.post(url, headers={"xi-api-key": self.api_key, "Content-Type": "application/json",
                                            "Accept": "audio/mpeg"},
                              params={"output_format": "mp3_44100_128"},
                              json={"text": text, "model_id": self.model}, timeout=120)
        except requests.RequestException as exc:
            raise PipelineError(f"ElevenLabs request failed: {exc}") from exc
        if r.status_code != 200:
            raise PipelineError(f"ElevenLabs error {r.status_code}: {r.text[:300]}")
        Path(out_path).write_bytes(r.content)
        return Path(out_path)


def get_tts_provider(settings, name: str | None = None) -> TTSProvider:
    name = (name or settings.voiceover).lower()
    if name == "gtts":
        return GTTSProvider()
    if name == "elevenlabs":
        return ElevenLabsTTS(settings.elevenlabs_api_key, settings.elevenlabs_model, settings.elevenlabs_voices)
    raise PipelineError(f"Unknown voiceover '{name}'. Choose one of: {', '.join(TTS_PROVIDERS)}.")
