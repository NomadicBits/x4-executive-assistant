#!/usr/bin/env bash
# Deploy extensions/agent_bridge to Triton's native Linux X4 Foundations extensions directory
# and compile the zero-header Lua 5.1 C socket module (libab_sock.so) on Triton.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
SRC_DIR="${REPO_ROOT}/extensions/agent_bridge/"

TRITON_HOST="${TRITON_HOST:-triton}"
TRITON_USER="${TRITON_USER:-$USER}"
SSH_KEY="${SSH_KEY:-$HOME/.ssh/id_ed25519}"
SSH_OPTS=(-i "${SSH_KEY}" -o ConnectTimeout=5)
if [ -n "${SSH_HOST_KEY_ALIAS:-}" ]; then
  SSH_OPTS+=(-o "HostKeyAlias=${SSH_HOST_KEY_ALIAS}")
fi

echo "[+] Deploying agent_bridge -> ${TRITON_USER}@${TRITON_HOST}"
ssh "${SSH_OPTS[@]}" "${TRITON_USER}@${TRITON_HOST}" \
  "mkdir -p ~/.local/share/Steam/steamapps/common/'X4 Foundations'/extensions/agent_bridge"

rsync -av -s --delete \
  --exclude='c_fallback/*.o' \
  --exclude='c_fallback/libab_sock.so' \
  -e "ssh ${SSH_OPTS[*]}" \
  "${SRC_DIR}" \
  "${TRITON_USER}@${TRITON_HOST}:.local/share/Steam/steamapps/common/X4 Foundations/extensions/agent_bridge/"

echo "[+] Compiling libab_sock.so natively on Triton..."
ssh "${SSH_OPTS[@]}" "${TRITON_USER}@${TRITON_HOST}" '
  CFB="$HOME/.local/share/Steam/steamapps/common/X4 Foundations/extensions/agent_bridge/c_fallback"
  gcc -O2 -Wall -Wextra -shared -fPIC -o "$CFB/libab_sock.so" "$CFB/ab_sock.c"
  ls -la "$CFB/libab_sock.so"
'

echo "[+] Deployment & build complete."
echo "    In X4 (live UI): open chat/console and run /reloadui (or reload your save for MD XML changes)."
