#!/usr/bin/env python3
"""
x4_game_watcher.py -- Lightweight systemd lifecycle watcher for X4: Foundations.

Polls /proc for the native Linux X4: Foundations process (Steam AppId 392160)
and automatically starts/stops the user companion services (`x4-mcp.service` and
`x4-voice.service`) when the game launches and exits.

Why a host-side watcher instead of a Steam launch wrapper:
  - Works reliably across SteamLinuxRuntime_sniper (pressure-vessel) sandboxing
  - Survives game crashes / SIGKILL cleanly
  - Keeps RTX 4090 VRAM (faster-whisper) and evdev hotkey listeners completely
    idle whenever X4 is not running.

Environment variables:
  X4_WATCH_SERVICES        Space-separated systemd --user units to manage
                           (default: "x4-mcp.service x4-voice.service")
  X4_WATCH_POLL_SEC        Poll interval in seconds (default: 3.0)
  X4_WATCH_STOP_GRACE_SEC  Seconds X4 must stay absent before stopping services
                           (default: 8.0)
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Iterable, Sequence

DEFAULT_SERVICES = ("x4-mcp.service", "x4-voice.service")
POLL_SEC = float(os.environ.get("X4_WATCH_POLL_SEC", "3.0"))
STOP_GRACE_SEC = float(os.environ.get("X4_WATCH_STOP_GRACE_SEC", "8.0"))

_stopping = False


def _handle_sig(_signum: int, _frame) -> None:
    global _stopping
    _stopping = True


def is_x4_cmdline(argv: Sequence[str]) -> bool:
    """Return True if a /proc/<pid>/cmdline argument vector belongs to X4: Foundations."""
    if not argv:
        return False
    joined = " ".join(argv)
    # Match Steam reaper launcher for X4 (AppId 392160)
    if "AppId=392160" in joined and "reaper" in joined:
        return True
    # Match X4 native launcher / binary inside the Steam game directory
    for arg in argv:
        if arg.endswith("/X4 Foundations/X4") or arg.endswith("/X4 Foundations/testandlaunch"):
            return True
    # Match direct `./X4` binary spawned by `testandlaunch` inside SteamLinuxRuntime
    first = argv[0]
    if first in ("./X4", "X4") and any(a in ("-logfile", "-skipintro", "-nosound") for a in argv[1:]):
        return True
    if first == "./X4":
        return True
    return False


def is_x4_running(proc_root: Path = Path("/proc")) -> bool:
    """Scan /proc/<pid>/cmdline to check whether X4: Foundations is currently running."""
    my_pid = str(os.getpid())
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return False

    for name in entries:
        if not name.isdigit() or name == my_pid:
            continue
        try:
            raw = (proc_root / name / "cmdline").read_bytes()
        except OSError:
            continue
        if not raw:
            continue
        argv = [part.decode("utf-8", errors="ignore") for part in raw.split(b"\x00") if part]
        if is_x4_cmdline(argv):
            return True
    return False


def _unit_is_active(unit: str) -> bool:
    res = subprocess.run(
        ["systemctl", "--user", "is-active", "--quiet", unit],
        check=False,
    )
    return res.returncode == 0


def _start_services(units: Iterable[str]) -> None:
    to_start = [u for u in units if not _unit_is_active(u)]
    if not to_start:
        return
    print(f"[x4-watch] X4 detected -> starting {' '.join(to_start)}", flush=True)
    subprocess.run(["systemctl", "--user", "start", *to_start], check=False)


def _stop_services(units: Iterable[str]) -> None:
    # Stop voice daemon first, then MCP server
    ordered = list(reversed(list(units)))
    to_stop = [u for u in ordered if _unit_is_active(u)]
    if not to_stop:
        return
    print(f"[x4-watch] X4 exited -> stopping {' '.join(to_stop)}", flush=True)
    subprocess.run(["systemctl", "--user", "stop", *to_stop], check=False)


def main() -> int:
    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    env_units = os.environ.get("X4_WATCH_SERVICES", "").split()
    units = tuple(env_units) if env_units else DEFAULT_SERVICES

    print(
        f"[x4-watch] watching for X4: Foundations (AppId=392160) -> "
        f"managing {', '.join(units)} (poll={POLL_SEC:.1f}s, grace={STOP_GRACE_SEC:.1f}s)",
        flush=True,
    )

    absent_since: float | None = None
    last_running: bool | None = None

    while not _stopping:
        running = is_x4_running()
        now = time.monotonic()

        if running:
            absent_since = None
            if last_running is not True:
                _start_services(units)
            else:
                # Re-ensure services are up if X4 is still running and one stopped manually
                pass
            last_running = True
        else:
            if last_running is True:
                if absent_since is None:
                    absent_since = now
                elif (now - absent_since) >= STOP_GRACE_SEC:
                    _stop_services(units)
                    last_running = False
                    absent_since = None
            elif last_running is None:
                # Initial boot while X4 is not running: make sure companion units stay stopped
                _stop_services(units)
                last_running = False

        # Sleep in short slices so SIGTERM exits promptly
        deadline = time.monotonic() + POLL_SEC
        while not _stopping and time.monotonic() < deadline:
            time.sleep(min(0.5, max(0.05, deadline - time.monotonic())))

    print("[x4-watch] watcher exiting.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
