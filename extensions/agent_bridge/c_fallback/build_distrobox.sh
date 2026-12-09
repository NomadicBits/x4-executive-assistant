#!/usr/bin/env bash
# Optional fallback builder (immutable Bazzite safe -- runs gcc inside Distrobox).
# Only needed if X4's LuaJIT ffi.C ever restricts direct libc socket calls.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BOX_NAME="${DISTROBOX_NAME:-fedora}"

echo "[+] Compiling libab_sock.so inside Distrobox (${BOX_NAME})..."
distrobox enter "${BOX_NAME}" -- gcc -O2 -shared -fPIC \
  -o "${SCRIPT_DIR}/libab_sock.so" \
  "${SCRIPT_DIR}/ab_sock.c"
echo "[+] Built ${SCRIPT_DIR}/libab_sock.so"
