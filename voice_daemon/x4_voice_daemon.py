"""
x4_voice_daemon.py -- Hybrid global PTT + proactive X4 alert speaker (Triton / Bazzite).

Works alongside Odysseus on Triton:
  1. Global Wayland push-to-talk via Linux /dev/input (evdev) while X4 is fullscreen.
     - Records 16 kHz mono mic audio via PipeWire/PortAudio (sounddevice)
     - POSTs WAV to Odysseus native /api/stt/transcribe (faster-whisper CPU)
     - Sends transcript to Odysseus /api/chat (with persistent X4 session)
     - Synthesizes reply via Odysseus native /api/tts/synthesize (Kokoro CPU or Legion proxy)
     - Plays back via PipeWire with mutex + barge-in support
  2. Proactive X4 alert subscriber:
     - Connects to agent_bridge on 127.0.0.1:9000 and subscribes to push events
     - Debounces and speaks high-priority alerts (ship attacked, hostile capital, ship destroyed)

Environment variables (load via systemd EnvironmentFile with chmod 600):
  ODYSSEUS_URL        (default: http://127.0.0.1:7000)
  ODYSSEUS_API_TOKEN  (required if Odysseus AUTH_ENABLED=true)
  X4_SESSION_ID       (default: x4-voice)
  X4_PTT_HOTKEY       (default: KEY_F13; discover with `python -m evdev.evtest`)
  X4_SOCKET_HOST      (default: 127.0.0.1)
  X4_SOCKET_PORT      (default: 9000)
  X4_ALERT_COOLDOWN   (default: 15 seconds per alert code)
"""

from __future__ import annotations

import io
import json
import os
import selectors
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Optional

import evdev
import numpy as np
import requests
import sounddevice as sd
import soundfile as sf

# ----------------------------- configuration -------------------------------
ODYSSEUS_URL = os.environ.get("ODYSSEUS_URL", "http://127.0.0.1:7000").rstrip("/")
STT_URL = f"{ODYSSEUS_URL}/api/stt/transcribe"
CHAT_URL = f"{ODYSSEUS_URL}/api/chat"
TTS_URL = f"{ODYSSEUS_URL}/api/tts/synthesize"
API_TOKEN = os.environ.get("ODYSSEUS_API_TOKEN", "")
SESSION_ID = os.environ.get("X4_SESSION_ID", "x4-voice")
HOTKEY = os.environ.get("X4_PTT_HOTKEY", "KEY_F13")
X4_SOCKET_HOST = os.environ.get("X4_SOCKET_HOST", "127.0.0.1")
X4_SOCKET_PORT = int(os.environ.get("X4_SOCKET_PORT", "9000"))
ALERT_COOLDOWN_SEC = float(os.environ.get("X4_ALERT_COOLDOWN", "15.0"))

SAMPLE_RATE = 16000
MAX_SECONDS = 30
HEADERS = {"Authorization": f"Bearer {API_TOKEN}"} if API_TOKEN else {}

# ----------------------------- shared state --------------------------------
recording = threading.Event()
chunks: list[np.ndarray] = []
stream: Optional[sd.InputStream] = None
playback_lock = threading.Lock()
stop_event = threading.Event()


def build_chat_payload(text: str) -> dict:
    return {
        "session_id": SESSION_ID,
        "message": text,
        "mode": "agent",
    }


def extract_reply(resp_json: dict) -> str:
    for key in ("response", "reply", "message", "content", "text"):
        val = resp_json.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return str(resp_json)[:400]


# ----------------------------- audio I/O -----------------------------------
def _mic_callback(indata, frames, t, status):
    if recording.is_set():
        chunks.append(indata.copy())


def start_recording() -> None:
    global stream
    if recording.is_set():
        return
    # Barge-in: stop any currently playing TTS audio when the player speaks
    sd.stop()
    chunks.clear()
    recording.set()
    stream = sd.InputStream(
        samplerate=SAMPLE_RATE,
        channels=1,
        dtype="float32",
        callback=_mic_callback,
    )
    stream.start()
    print("[ptt] listening... (release to send)", flush=True)


def stop_recording() -> Optional[np.ndarray]:
    global stream
    if not recording.is_set():
        return None
    recording.clear()
    if stream is not None:
        stream.stop()
        stream.close()
        stream = None
    if not chunks:
        return None
    audio = np.concatenate(chunks)[: SAMPLE_RATE * MAX_SECONDS]
    if len(audio) < int(SAMPLE_RATE * 0.35):
        return None
    return audio


def speak(text: str) -> None:
    clean = text.strip()
    if not clean:
        return
    try:
        r = requests.post(
            TTS_URL,
            headers=HEADERS,
            timeout=45,
            json={"text": clean, "format": "audio"},
        )
        r.raise_for_status()
    except requests.RequestException as exc:
        print(f"[tts] request failed: {exc}", file=sys.stderr, flush=True)
        return

    suffix = ".mp3" if "mpeg" in r.headers.get("Content-Type", "") else ".wav"
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        tmp.write(r.content)
        audio_path = Path(tmp.name)

    try:
        data, rate = sf.read(audio_path, dtype="float32")
        with playback_lock:
            if not recording.is_set():
                sd.play(data, rate)
                sd.wait()
    except Exception as exc:
        print(f"[tts] playback failed: {exc}", file=sys.stderr, flush=True)
    finally:
        audio_path.unlink(missing_ok=True)


# ----------------------------- voice turn ----------------------------------
def transcribe(audio: np.ndarray) -> str:
    buf = io.BytesIO()
    sf.write(buf, audio, SAMPLE_RATE, format="WAV", subtype="PCM_16")
    buf.seek(0)
    r = requests.post(
        STT_URL,
        headers=HEADERS,
        timeout=60,
        files={"file": ("speech.wav", buf, "audio/wav")},
    )
    r.raise_for_status()
    data = r.json()
    return (data.get("text") or data.get("transcript") or "").strip()


def ask_agent(text: str) -> str:
    r = requests.post(
        CHAT_URL,
        headers=HEADERS,
        timeout=180,
        json=build_chat_payload(text),
    )
    r.raise_for_status()
    return extract_reply(r.json())


def handle_turn(audio: np.ndarray) -> None:
    try:
        text = transcribe(audio)
        if not text:
            print("[ptt] (no speech detected)", flush=True)
            return
        print(f"[you] {text}", flush=True)
        reply = ask_agent(text)
        print(f"[copilot] {reply}", flush=True)
        speak(reply)
    except requests.RequestException as exc:
        print(f"[ptt] request failed: {exc}", file=sys.stderr, flush=True)


# ----------------------------- proactive X4 alerts -------------------------
def alert_listener_loop() -> None:
    """Subscribe to X4 agent_bridge async alerts and speak debounced callouts."""
    last_spoken: dict[str, float] = {}
    while not stop_event.is_set():
        sock: Optional[socket.socket] = None
        try:
            sock = socket.create_connection((X4_SOCKET_HOST, X4_SOCKET_PORT), timeout=5.0)
            sock.settimeout(5.0)
            sub_req = json.dumps(
                {"id": 1, "op": "subscribe_events", "params": {"enabled": True}}
            ) + "\n"
            sock.sendall(sub_req.encode("utf-8"))
            print(f"[alerts] subscribed to X4 bridge at {X4_SOCKET_HOST}:{X4_SOCKET_PORT}", flush=True)

            rx_buf = bytearray()
            while not stop_event.is_set():
                try:
                    chunk = sock.recv(4096)
                except socket.timeout:
                    continue
                if not chunk:
                    raise ConnectionResetError("X4 bridge closed alert stream")
                rx_buf.extend(chunk)
                while True:
                    nl = rx_buf.find(b"\n")
                    if nl == -1:
                        break
                    line = bytes(rx_buf[:nl]).decode("utf-8", errors="replace").strip()
                    del rx_buf[: nl + 1]
                    if not line:
                        continue
                    try:
                        msg = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if msg.get("event") != "alert":
                        continue
                    code = str(msg.get("code", "generic"))
                    text = str(msg.get("message", "")).strip()
                    now = time.monotonic()
                    if text and (now - last_spoken.get(code, 0.0)) >= ALERT_COOLDOWN_SEC:
                        last_spoken[code] = now
                        print(f"[alert:{code}] {text}", flush=True)
                        threading.Thread(target=speak, args=(text,), daemon=True).start()
        except OSError:
            time.sleep(5.0)
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass


# ----------------------------- evdev loop ----------------------------------
def find_key_devices(keycode: int) -> list[evdev.InputDevice]:
    devs = []
    for path in evdev.list_devices():
        try:
            dev = evdev.InputDevice(path)
            if keycode in dev.capabilities().get(evdev.ecodes.EV_KEY, []):
                devs.append(dev)
        except (PermissionError, OSError):
            continue
    return devs


def main() -> None:
    keycode = evdev.ecodes.ecodes.get(HOTKEY)
    if keycode is None:
        sys.exit(f"Unknown keycode {HOTKEY!r}; run `python -m evdev.evtest` to inspect keys.")
    devices = find_key_devices(keycode)
    if not devices:
        sys.exit(
            f"No input device emits {HOTKEY} or missing /dev/input permissions "
            "(ensure user is in the 'input' group and re-login)."
        )

    threading.Thread(target=alert_listener_loop, daemon=True).start()

    sel = selectors.DefaultSelector()
    for d in devices:
        sel.register(d, selectors.EVENT_READ)
    print(
        f"[ptt] ready on {len(devices)} device(s). Hold [{HOTKEY}] to talk. Ctrl+C to quit.",
        flush=True,
    )

    try:
        while not stop_event.is_set():
            for key, _ in sel.select(timeout=1.0):
                for event in key.fileobj.read():
                    if event.type != evdev.ecodes.EV_KEY or event.code != keycode:
                        continue
                    if event.value == 1:
                        start_recording()
                    elif event.value == 0:
                        audio = stop_recording()
                        if audio is not None:
                            threading.Thread(target=handle_turn, args=(audio,), daemon=True).start()
    except KeyboardInterrupt:
        stop_event.set()
        print("\n[ptt] stopped.", flush=True)


if __name__ == "__main__":
    main()
