#!/usr/bin/env python3
"""
inspect_x4_v9_api.py -- Sub-second .cat-indexed inspector for X4: Foundations v9.00 Lua & MD APIs.

Reads X4's tiny text .cat catalog indexes (01.cat..09.cat) and seeks directly to
the exact byte ranges of UI .lua files and common.xsd/md.xsd inside .dat archives.
Runs in <0.5s instead of scanning multi-GB audio/model archives.

Usage on Triton:
  python3 ~/src/x4-executive-assistant/scripts/inspect_x4_v9_api.py
"""

from __future__ import annotations

import glob
import os
import re
import sys
from pathlib import Path

X4_DIR = Path(
    os.environ.get(
        "X4_GAME_DIR",
        str(Path.home() / ".local/share/Steam/steamapps/common/X4 Foundations"),
    )
)

DEFAULT_PATTERNS = [
    "CreateOrder",
    "SetOrderParam",
    "EnableOrder",
    "SetDefaultOrder",
    "GetDefaultOrder",
    "GetOrders",
    "GetSubordinates",
    "GetCommander",
    "SetObjectCommander",
    "GetStorageData",
    "GetProductionModuleData",
    "GetTradeList",
    "GetContainerBuyLimit",
    "SetContainerBuyLimit",
    "SetContainerWarePrice",
    "SetContainerTradeRule",
    "TransferPlayerMoneyTo",
    "GetWorkForceInfo",
]


def iter_catalog_entries(x4_dir: Path, suffix_filter: tuple[str, ...]):
    for cat_str in sorted(glob.glob(str(x4_dir / "0*.cat"))):
        cat_path = Path(cat_str)
        dat_path = cat_path.with_suffix(".dat")
        if not dat_path.exists():
            continue
        offset = 0
        hits: list[tuple[str, int, int]] = []
        with cat_path.open("r", encoding="utf-8", errors="ignore") as cf:
            for line in cf:
                parts = line.rstrip("\r\n").rsplit(" ", 3)
                if len(parts) != 4:
                    continue
                rel, size = parts[0], int(parts[1])
                if rel.endswith(suffix_filter):
                    hits.append((rel, offset, size))
                offset += size
        if not hits:
            continue
        with dat_path.open("rb") as df:
            for rel, off, sz in hits:
                df.seek(off)
                yield cat_path.name, rel, df.read(sz).decode("utf-8", errors="ignore")


def main() -> int:
    patterns = sys.argv[1:] or DEFAULT_PATTERNS
    rx = re.compile("|".join(re.escape(p) for p in patterns))

    if not X4_DIR.exists():
        print(f"X4 game directory not found: {X4_DIR}", file=sys.stderr)
        return 1

    cdefs: set[str] = set()
    calls: dict[str, list[str]] = {}
    for _cat, rel, text in iter_catalog_entries(X4_DIR, (".lua",)):
        if "ego_detailmonitor" not in rel and "ego_mainmenu" not in rel:
            continue
        for line in text.splitlines():
            s = line.strip()
            if not rx.search(s) or s.startswith("--"):
                continue
            if s.endswith(";") and "(" in s:
                cdefs.add(s)
            else:
                for p in patterns:
                    if p in s:
                        bucket = calls.setdefault(p, [])
                        if len(bucket) < 3:
                            bucket.append(f"{Path(rel).name}: {s[:160]}")

    print(f"=== FFI CDEFS ({len(cdefs)}) ===")
    for c in sorted(cdefs):
        print(c)

    print("\n=== LUA USAGE SAMPLES ===")
    for p in sorted(calls):
        for sample in calls[p]:
            print(f"[{p}] {sample}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
