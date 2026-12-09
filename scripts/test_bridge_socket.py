#!/usr/bin/env python3
"""
Smoke test for the live in-game X4 agent_bridge TCP server (127.0.0.1:9000).
Run on Triton while X4: Foundations is loaded into a save (with Protected UI Mode OFF).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "mcp_server"))
from x4_mcp_server import BridgeClient  # noqa: E402


def main() -> int:
    client = BridgeClient()
    ops = [
        ("ping", {}),
        ("snapshot", {"detail": "standard"}),
        ("fleet", {}),
        ("run_cue", {"cue": "__list__", "params": {}}),
    ]
    failed = 0
    for op, params in ops:
        resp = client.request(op, params, timeout=4.0)
        ok = resp.get("ok", False)
        status = "PASS" if ok else "FAIL"
        print(f"[{status}] {op}: {json.dumps(resp, ensure_ascii=False)[:300]}")
        if not ok:
            failed += 1
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
