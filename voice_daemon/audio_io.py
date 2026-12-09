"""In-process local STT (faster-whisper GPU/CPU) and TTS (kokoro-onnx / proxy / espeak fallback)."""

from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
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
WHISPER_MODEL_NAME = os.environ.get("X4_WHISPER_MODEL", "large-v3-turbo")
WHISPER_DEVICE = os.environ.get("X4_WHISPER_DEVICE", "auto")
WHISPER_COMPUTE_TYPE = os.environ.get("X4_WHISPER_COMPUTE", "auto")
WHISPER_BEAM_SIZE = int(os.environ.get("X4_WHISPER_BEAM_SIZE", "5"))
WHISPER_USE_VAD = os.environ.get("X4_WHISPER_VAD", "false").lower() in ("1", "true", "yes")

KOKORO_VOICE = os.environ.get("X4_KOKORO_VOICE", "af_bella")
KOKORO_SPEED = float(os.environ.get("X4_KOKORO_SPEED", "1.05"))
TTS_VOLUME = float(os.environ.get("X4_TTS_VOLUME", "1.0"))
TTS_PROXY_URL = os.environ.get("X4_TTS_PROXY_URL", "")
TTS_PROXY_VOICE = os.environ.get("X4_TTS_PROXY_VOICE", "elly")

X4_INITIAL_PROMPT = (
    "Voice commands for X4: Foundations and a Linux AI co-pilot. "
    "Terms: Argon Prime, Second Contact, Hatikvah's Choice, The Reach, True Sight, "
    "Discoverer Vanguard, Kestrel Sentinel, Hyperion, Behemoth, Magnetar, Xenon, Kha'ak, "
    "Paranid, Teladi, Split, Boron, Terran, autopilot, quest objective, mission guidance, "
    "jump gate, dock, wharf, shipyard, claytronics, hull parts, silicon, ore, miner, trader, "
    "Antigravity, Legion, Triton, Bella, daemon, restart, volume, MCP, agent bridge, session."
)

X4_HOTWORDS = (
    "X4 Foundations Argon Prime Second Contact Hatikvah Kestrel Sentinel Discoverer Vanguard "
    "Hyperion Xenon Paranid Teladi Split Boron Terran autopilot quest objective jump gate "
    "wharf shipyard claytronics hull parts Antigravity Legion Triton Bella daemon restart "
    "volume MCP agent bridge session"
)

# Common Whisper hallucinations on near-empty clips
HALLUCINATION_PHRASES = {
    "thank you",
    "thank you.",
    "thanks for watching",
    "thanks for watching.",
    "you",
    "you.",
    "bye",
    "bye.",
    "...",
}


def clean_for_speech(text: str, max_chars: int = 900) -> str:
    text = re.sub(r"```.*?```", " code omitted. ", text, flags=re.S)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"[*_#>|]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_chars]


class LocalSTT:
    """In-process faster-whisper transcriber (CUDA GPU accelerated with CPU fallback)."""

    def __init__(
        self,
        model_name: str = WHISPER_MODEL_NAME,
        device: str = WHISPER_DEVICE,
        compute_type: str = WHISPER_COMPUTE_TYPE,
        beam_size: int = WHISPER_BEAM_SIZE,
        use_vad: bool = WHISPER_USE_VAD,
    ):
        self.model_name = model_name
        self.device = device
        self.compute_type = compute_type
        self.beam_size = beam_size
        self.use_vad = use_vad
        self.active_device = "uninitialized"
        self.active_compute = "uninitialized"
        self._model = None
        self._lock = threading.Lock()

    def warmup(self) -> None:
        with self._lock:
            if self._model is not None:
                return
            import ctranslate2
            from faster_whisper import WhisperModel

            want_cuda = self.device == "cuda" or (
                self.device == "auto" and ctranslate2.get_cuda_device_count() > 0
            )
            if want_cuda:
                ctype = "int8_float16" if self.compute_type == "auto" else self.compute_type
                try:
                    self._model = WhisperModel(self.model_name, device="cuda", compute_type=ctype)
                    self.active_device = "cuda"
                    self.active_compute = ctype
                    print(
                        f"[stt] loaded {self.model_name} on CUDA ({ctype}, beam={self.beam_size})",
                        flush=True,
                    )
                    return
                except Exception as exc:
                    print(f"[stt] CUDA init failed ({exc}); falling back to CPU int8", flush=True)

            ctype = "int8" if self.compute_type == "auto" else self.compute_type
            self._model = WhisperModel(self.model_name, device="cpu", compute_type=ctype)
            self.active_device = "cpu"
            self.active_compute = ctype
            print(
                f"[stt] loaded {self.model_name} on CPU ({ctype}, beam={self.beam_size})",
                flush=True,
            )

    def transcribe(self, audio: np.ndarray, sample_rate: int = 16000) -> str:
        self.warmup()
        assert self._model is not None
        mono = audio.reshape(-1).astype(np.float32)
        if mono.size == 0:
            return ""

        peak = float(np.max(np.abs(mono)))
        if peak < 0.004:
            return ""
        # Gently normalize quiet mic captures so Whisper hears soft speech clearly
        if peak < 0.45:
            gain = min(0.65 / peak, 12.0)
            mono = np.clip(mono * gain, -1.0, 1.0)

        kwargs = {
            "language": "en",
            "beam_size": self.beam_size,
            "best_of": self.beam_size,
            "temperature": 0.0,
            "condition_on_previous_text": False,
            "vad_filter": self.use_vad,
            "initial_prompt": X4_INITIAL_PROMPT,
            "hotwords": X4_HOTWORDS,
        }
        if self.use_vad:
            kwargs["vad_parameters"] = {
                "threshold": 0.35,
                "min_silence_duration_ms": 700,
                "speech_pad_ms": 350,
            }

        segments, _info = self._model.transcribe(mono, **kwargs)
        text = " ".join(seg.text.strip() for seg in segments).strip()
        if text.lower() in HALLUCINATION_PHRASES and peak < 0.03:
            return ""
        return text


class LocalTTS:
    """In-process Kokoro ONNX TTS with optional HTTP proxy and espeak-ng fallback."""

    def __init__(
        self,
        models_dir: Path = DEFAULT_MODELS_DIR,
        voice: str = KOKORO_VOICE,
        speed: float = KOKORO_SPEED,
        volume: float = TTS_VOLUME,
        proxy_url: str = TTS_PROXY_URL,
    ):
        self.models_dir = models_dir
        self.voice = voice
        self.speed = speed
        self.volume = max(0.0, min(2.0, volume))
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
            if self.volume != 1.0:
                samples = np.clip(samples * self.volume, -1.0, 1.0)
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
