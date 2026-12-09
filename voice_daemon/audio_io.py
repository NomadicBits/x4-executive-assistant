"""In-process local STT (faster-whisper) and TTS (kokoro-onnx / proxy / espeak fallback)."""

from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Optional

import numpy as np
import requests
import sounddevice as sd
import soundfile as sf

DEFAULT_MODELS_DIR = Path(
    os.environ.get("X4_VOICE_MODELS_DIR", str(Path.home() / ".local/share/x4-voice-models"))
)
WHISPER_MODEL_NAME = os.environ.get("X4_WHISPER_MODEL", "base.en")
KOKORO_VOICE = os.environ.get("X4_KOKORO_VOICE", "af_heart")
KOKORO_SPEED = float(os.environ.get("X4_KOKORO_SPEED", "1.05"))
TTS_PROXY_URL = os.environ.get("X4_TTS_PROXY_URL", "")
TTS_PROXY_VOICE = os.environ.get("X4_TTS_PROXY_VOICE", "elly")


def clean_for_speech(text: str, max_chars: int = 900) -> str:
    text = re.sub(r"```.*?```", " code omitted. ", text, flags=re.S)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"[*_#>|]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_chars]


class LocalSTT:
    """Lazy-loaded in-process faster-whisper CPU transcriber."""

    def __init__(self, model_name: str = WHISPER_MODEL_NAME):
        self.model_name = model_name
        self._model = None
        self._lock = threading.Lock()

    def warmup(self) -> None:
        with self._lock:
            if self._model is None:
                from faster_whisper import WhisperModel

                self._model = WhisperModel(self.model_name, device="cpu", compute_type="int8")

    def transcribe(self, audio: np.ndarray, sample_rate: int = 16000) -> str:
        self.warmup()
        assert self._model is not None
        # faster-whisper accepts float32 16 kHz mono numpy arrays directly
        mono = audio.reshape(-1).astype(np.float32)
        segments, _info = self._model.transcribe(
            mono,
            language="en",
            vad_filter=True,
            beam_size=1,
            initial_prompt="X4 Foundations, Argon Prime, Xenon, Paranid, Teladi, Split, Boron, Terran, Antigravity, Legion.",
        )
        return " ".join(seg.text.strip() for seg in segments).strip()


class LocalTTS:
    """In-process Kokoro ONNX TTS with optional HTTP proxy and espeak-ng fallback."""

    def __init__(
        self,
        models_dir: Path = DEFAULT_MODELS_DIR,
        voice: str = KOKORO_VOICE,
        speed: float = KOKORO_SPEED,
        proxy_url: str = TTS_PROXY_URL,
    ):
        self.models_dir = models_dir
        self.voice = voice
        self.speed = speed
        self.proxy_url = proxy_url
        self._kokoro = None
        self._load_lock = threading.Lock()
        self._play_lock = threading.Lock()
        self.muted_event = threading.Event()

    def stop_playback(self) -> None:
        sd.stop()

    def _ensure_kokoro(self):
        with self._load_lock:
            if self._kokoro is not None:
                return self._kokoro
            onnx_path = self.models_dir / "kokoro-v1.0.onnx"
            voices_path = self.models_dir / "voices-v1.0.bin"
            if onnx_path.is_file() and voices_path.is_file():
                from kokoro_onnx import Kokoro

                self._kokoro = Kokoro(str(onnx_path), str(voices_path))
                return self._kokoro
            return None

    def _play_samples(self, samples: np.ndarray, rate: int) -> None:
        with self._play_lock:
            if self.muted_event.is_set():
                return
            sd.play(samples, rate)
            sd.wait()

    def speak(self, text: str) -> None:
        cleaned = clean_for_speech(text)
        if not cleaned:
            return

        # 1. Optional remote OpenAI-compatible Voice Engine proxy (e.g. Legion :8002)
        if self.proxy_url:
            try:
                r = requests.post(
                    self.proxy_url,
                    json={
                        "model": "tts-1",
                        "input": cleaned,
                        "voice": TTS_PROXY_VOICE,
                        "response_format": "wav",
                    },
                    timeout=30,
                )
                r.raise_for_status()
                data, rate = sf.read(io.BytesIO(r.content), dtype="float32")
                self._play_samples(data, rate)
                return
            except Exception as exc:
                print(f"[tts] proxy failed ({exc}), falling back to local Kokoro", flush=True)

        # 2. Local Kokoro ONNX (CPU, natural voice, zero network hop)
        try:
            kokoro = self._ensure_kokoro()
            if kokoro is not None:
                samples, rate = kokoro.create(cleaned, voice=self.voice, speed=self.speed, lang="en-us")
                self._play_samples(np.asarray(samples, dtype=np.float32), int(rate))
                return
        except Exception as exc:
            print(f"[tts] kokoro failed ({exc}), falling back to espeak-ng", flush=True)

        # 3. Last-resort fallback: system espeak-ng
        if shutil.which("espeak-ng"):
            with self._play_lock:
                if not self.muted_event.is_set():
                    subprocess.run(["espeak-ng", cleaned], check=False)
