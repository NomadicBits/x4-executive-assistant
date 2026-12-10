"""
x4_voice_daemon.py -- Unified Direct Voice Router for X4: Foundations on Triton.

Cuts Odysseus out of the real-time voice loop completely. Runs natively on
Triton with in-process faster-whisper STT + Kokoro ONNX TTS + PipeWire audio
and routes turns across:
  - `legion` : Direct tool-calling loop against Legion vLLM + x4-mcp.service
  - `agy`    : Local Antigravity CLI (`agy`) persistent session with x4-foundations MCP
  - `hybrid` : Mixture of both (default) — fast tactical play -> Legion,
               modding/coding/ops -> agy, plus voice prefix ("Antigravity, ..." /
               "Legion, ..."), voice mode switching, and optional dual PTT keys!

Run modes:
  python x4_voice_daemon.py                 # Global evdev PTT + proactive X4 alerts
  python x4_voice_daemon.py --text          # Interactive terminal chat (optional --speak)
  python x4_voice_daemon.py --once "status" # Single-shot test (--backend legion|agy|hybrid)

Environment variables:
  X4_BACKEND_MODE      hybrid | legion | agy (default: hybrid)
  X4_LLM_BASE_URL      OpenAI-compatible vLLM base URL (default: http://127.0.0.1:8000/v1)
  X4_LLM_MODEL         Optional explicit model ID (auto-discovered if unset)
  X4_MCP_URL           FastMCP endpoint (default: http://127.0.0.1:8765/mcp)
  X4_AGY_BIN           Path to agy binary (default: ~/.local/bin/agy)
  X4_AGY_EFFORT        low | medium | high (default: low)
  X4_PTT_HOTKEY        Primary evdev keycode (default: KEY_F13)
  X4_PTT_AGY_HOTKEY    Optional secondary evdev keycode forcing agy (e.g. KEY_F14)
  X4_SOCKET_HOST       In-game agent_bridge host (default: 127.0.0.1)
  X4_SOCKET_PORT       In-game agent_bridge port (default: 9000)
  X4_ALERT_COOLDOWN    Seconds between repeated alert codes (default: 15)
  X4_WHISPER_MODEL     faster-whisper model (default: base.en)
  X4_KOKORO_VOICE      Kokoro voice ID (default: af_heart)
  X4_TTS_PROXY_URL     Optional OpenAI-compatible TTS endpoint (e.g. Legion :8002)
"""

from __future__ import annotations

import argparse
import json
import os
import selectors
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Literal, Optional

import numpy as np

# Allow running directly as `python voice_daemon/x4_voice_daemon.py`
sys.path.insert(0, str(Path(__file__).resolve().parent))

from audio_io import LocalSTT, LocalTTS  # noqa: E402
from backends import AgyBackend, BackendMode, HybridRouter, LegionBackend  # noqa: E402

BACKEND_MODE: BackendMode = os.environ.get("X4_BACKEND_MODE", "hybrid").lower()  # type: ignore[assignment]
if BACKEND_MODE not in ("hybrid", "legion", "agy"):
    BACKEND_MODE = "hybrid"

LLM_BASE_URL = os.environ.get("X4_LLM_BASE_URL", "http://127.0.0.1:8000/v1")
LLM_MODEL = os.environ.get("X4_LLM_MODEL") or None
MCP_URL = os.environ.get("X4_MCP_URL", "http://127.0.0.1:8765/mcp")
HOTKEY_PRIMARY = os.environ.get("X4_PTT_HOTKEY", "KEY_F13")
HOTKEY_AGY = os.environ.get("X4_PTT_AGY_HOTKEY", "")
X4_SOCKET_HOST = os.environ.get("X4_SOCKET_HOST", "127.0.0.1")
X4_SOCKET_PORT = int(os.environ.get("X4_SOCKET_PORT", "9000"))
ALERT_COOLDOWN_SEC = float(os.environ.get("X4_ALERT_COOLDOWN", "15.0"))

SAMPLE_RATE = 16000
MAX_SECONDS = 30
PTT_TAIL_SEC = float(os.environ.get("X4_PTT_TAIL_SEC", "0.22"))

stop_event = threading.Event()


def build_router(mode: BackendMode = BACKEND_MODE) -> HybridRouter:
    legion = LegionBackend(base_url=LLM_BASE_URL, mcp_url=MCP_URL, model=LLM_MODEL)
    agy = AgyBackend()
    return HybridRouter(legion=legion, agy=agy, mode=mode)


def alert_listener_loop(tts: LocalTTS) -> None:
    """Subscribe to X4 agent_bridge async alerts and speak debounced wingman callouts."""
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
                        threading.Thread(target=tts.speak, args=(text,), daemon=True).start()
        except OSError:
            time.sleep(5.0)
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass


def run_voice_daemon(router: HybridRouter) -> None:
    import evdev
    import sounddevice as sd

    stt = LocalSTT()
    tts = LocalTTS()

    print("[voice] warming up local faster-whisper STT model...", flush=True)
    stt.warmup()
    print("[voice] STT ready.", flush=True)

    primary_code = evdev.ecodes.ecodes.get(HOTKEY_PRIMARY)
    if primary_code is None:
        sys.exit(f"Unknown keycode {HOTKEY_PRIMARY!r}; inspect keys with `python -m evdev.evtest`")

    agy_code = evdev.ecodes.ecodes.get(HOTKEY_AGY) if HOTKEY_AGY else None
    watched_codes = {primary_code}
    if agy_code is not None:
        watched_codes.add(agy_code)

    sel = selectors.DefaultSelector()
    devices_by_path: dict[str, evdev.InputDevice] = {}

    def attach_new_devices(announce: bool = True) -> int:
        added = 0
        for path in sorted(evdev.list_devices()):
            if path in devices_by_path:
                continue
            try:
                dev = evdev.InputDevice(path)
                caps = set(dev.capabilities().get(evdev.ecodes.EV_KEY, []))
                if caps & watched_codes:
                    sel.register(dev, selectors.EVENT_READ)
                    devices_by_path[path] = dev
                    added += 1
                    if announce:
                        print(f"[voice] attached input device: {path} ({dev.name})", flush=True)
                else:
                    dev.close()
            except (PermissionError, OSError):
                continue
        return added

    def detach_device(dev: evdev.InputDevice) -> None:
        path = getattr(dev, "path", "")
        name = getattr(dev, "name", "unknown")
        try:
            sel.unregister(dev)
        except (KeyError, ValueError):
            pass
        if path in devices_by_path:
            del devices_by_path[path]
        try:
            dev.close()
        except OSError:
            pass
        print(f"[voice] detached input device: {path} ({name})", flush=True)

    attach_new_devices(announce=True)
    if not devices_by_path:
        print(
            f"[voice] warning: no input device currently emits {HOTKEY_PRIMARY}; "
            "will keep polling for hotplugged/wireless keyboards...",
            flush=True,
        )

    recording = threading.Event()
    chunks: list[np.ndarray] = []
    stream_holder: list[Optional[sd.InputStream]] = [None]
    active_forced: list[Optional[Literal["legion", "agy"]]] = [None]
    active_dev_fd: list[Optional[int]] = [None]

    def _mic_cb(indata, frames, t, status):
        if recording.is_set():
            chunks.append(indata.copy())

    def start_rec(forced: Optional[Literal["legion", "agy"]], dev_fd: int) -> None:
        if recording.is_set():
            return
        # Barge-in: silence active TTS playback immediately
        tts.muted_event.set()
        tts.stop_playback()
        chunks.clear()
        active_forced[0] = forced
        active_dev_fd[0] = dev_fd
        recording.set()
        st = sd.InputStream(
            samplerate=SAMPLE_RATE,
            channels=1,
            dtype="float32",
            callback=_mic_cb,
        )
        st.start()
        stream_holder[0] = st
        tag = forced or router.mode
        print(f"[ptt:{tag}] listening...", flush=True)

    def stop_rec(dev_fd: int) -> tuple[Optional[np.ndarray], Optional[Literal["legion", "agy"]]]:
        if not recording.is_set():
            return None, None
        if active_dev_fd[0] is not None and dev_fd != active_dev_fd[0]:
            return None, None
        # Brief tail buffer so releasing PTT slightly early never clips the last syllable
        if PTT_TAIL_SEC > 0:
            time.sleep(PTT_TAIL_SEC)
        recording.clear()
        active_dev_fd[0] = None
        tts.muted_event.clear()
        if stream_holder[0] is not None:
            stream_holder[0].stop()
            stream_holder[0].close()
            stream_holder[0] = None
        forced = active_forced[0]
        if not chunks:
            return None, forced
        audio = np.concatenate(chunks)[: SAMPLE_RATE * MAX_SECONDS]
        if len(audio) < int(SAMPLE_RATE * 0.35):
            return None, forced
        return audio, forced

    def handle_turn(audio: np.ndarray, forced: Optional[Literal["legion", "agy"]]) -> None:
        t0 = time.monotonic()
        try:
            transcript = stt.transcribe(audio, sample_rate=SAMPLE_RATE)
        except Exception as exc:
            print(f"[stt] failed: {exc}", file=sys.stderr, flush=True)
            return
        if not transcript:
            print("[ptt] (no speech detected)", flush=True)
            return
        print(f"[you] ({time.monotonic()-t0:.2f}s) {transcript}", flush=True)
        res = router.ask(transcript, forced_backend=forced, voice_concise=True)
        tools_str = f" tools={res.tool_calls}" if res.tool_calls else ""
        print(f"[{res.backend}]{tools_str} {res.reply}", flush=True)
        tts.speak(res.reply)

    threading.Thread(target=alert_listener_loop, args=(tts,), daemon=True).start()

    extra = f" | Hold [{HOTKEY_AGY}] for Antigravity" if agy_code else ""
    print(
        f"[voice] ready (mode={router.mode}) on {len(devices_by_path)} input device(s). "
        f"Hold [{HOTKEY_PRIMARY}] to talk{extra}. Ctrl+C to quit.",
        flush=True,
    )

    last_rescan = time.monotonic()
    rescan_interval = 2.0

    try:
        while not stop_event.is_set():
            now = time.monotonic()
            if (now - last_rescan) >= rescan_interval:
                last_rescan = now
                attach_new_devices(announce=True)

            if not devices_by_path:
                time.sleep(0.5)
                continue

            for key, _ in sel.select(timeout=1.0):
                dev = key.fileobj
                dev_fd = dev.fd
                try:
                    events = list(dev.read())
                except BlockingIOError:
                    continue
                except OSError:
                    # Wireless keyboard went to sleep / disconnected (e.g. ENODEV)
                    if active_dev_fd[0] == dev_fd:
                        stop_rec(dev_fd)
                    detach_device(dev)
                    continue

                for event in events:
                    if event.type != evdev.ecodes.EV_KEY or event.code not in watched_codes:
                        continue
                    forced: Optional[Literal["legion", "agy"]] = "agy" if event.code == agy_code else None
                    if event.value == 1:
                        start_rec(forced, dev_fd)
                    elif event.value == 0:
                        audio, f_backend = stop_rec(dev_fd)
                        if audio is not None:
                            threading.Thread(
                                target=handle_turn, args=(audio, f_backend), daemon=True
                            ).start()
    except KeyboardInterrupt:
        stop_event.set()
        print("\n[voice] stopped.", flush=True)


def run_text_repl(router: HybridRouter, speak_replies: bool = False) -> None:
    tts = LocalTTS() if speak_replies else None
    print(
        f"X4 Voice Router REPL (mode={router.mode}). "
        "Prefix with 'Antigravity,' or 'Legion,' or say 'switch to legion|agy|hybrid'. Ctrl+D to quit."
    )
    while True:
        try:
            line = input(f"[{router.mode}]> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not line:
            continue
        res = router.ask(line, voice_concise=speak_replies)
        tools_str = f" tools={res.tool_calls}" if res.tool_calls else ""
        print(f"[{res.backend}]{tools_str} {res.reply}")
        if tts:
            tts.speak(res.reply)


def main() -> int:
    parser = argparse.ArgumentParser(description="X4 Unified Voice Router Daemon (Legion + Antigravity)")
    parser.add_argument("--backend", choices=["hybrid", "legion", "agy"], default=BACKEND_MODE)
    parser.add_argument("--text", action="store_true", help="Run interactive text REPL instead of evdev PTT")
    parser.add_argument("--once", type=str, default="", help="Run a single prompt and exit")
    parser.add_argument("--speak", action="store_true", help="Speak replies via local Kokoro TTS in --text/--once mode")
    args = parser.parse_args()

    router = build_router(mode=args.backend)

    if args.once:
        res = router.ask(args.once, voice_concise=True)
        tools_str = f" tools={res.tool_calls}" if res.tool_calls else ""
        print(f"[{res.backend}]{tools_str} {res.reply}")
        if args.speak:
            LocalTTS().speak(res.reply)
        return 0

    if args.text:
        run_text_repl(router, speak_replies=args.speak)
        return 0

    run_voice_daemon(router)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
