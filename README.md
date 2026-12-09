# X4 Executive Assistant

A voice-driven, MCP-powered AI co-pilot for Egosoft's *X4: Foundations* (v9.00, native Linux on Bazzite), connecting a self-contained native C/Lua in-game bridge extension on **`triton`** to **Legion** (headless vLLM on NVIDIA DGX Spark GB10), **Antigravity (`agy`)**, or a **hybrid mixture of both**.

## Architecture Overview

- **In-Game Extension (`extensions/agent_bridge/`)**: Native Linux X4 v9.00 extension backed by a 17 KB zero-header Lua 5.1 C socket module (`c_fallback/libab_sock.so`, `GLIBC_2.2.5`-only) loaded via X4's `package.loadlib` for non-blocking TCP (`127.0.0.1:9000`), live `ExecuteDebugCommand("reloadui", "")` hot-reloading, and a thin Mission Director (`md/agent_bridge.xml`) cue registry + throttled alert hooks (`ship_attacked`, `ship_destroyed`).
- **MCP Server (`mcp_server/x4_mcp_server.py`)**: FastMCP Streamable HTTP server (`:8765/mcp`) exposing read, action, and gated mod-adaptation tools with server-side `confirm_token` guardrails, XSD schema validation, and live `debuglog.txt` inspection.
- **Unified Direct Voice Router (`voice_daemon/x4_voice_daemon.py`)**: Runs natively on the gaming PC (no browser or container middleman) with:
  - In-process **`faster-whisper`** CPU STT and **`kokoro-onnx`** CPU TTS (PipeWire playback + instant PTT barge-in; optional proxy to remote Voice Engine `:8002`).
  - Global Wayland **`evdev`** push-to-talk (primary hotkey `KEY_F13` + optional secondary `KEY_F14` forcing `agy`) and proactive X4 alert callouts subscribed directly to `127.0.0.1:9000`.
  - **Three selectable agent backends** (switchable via env/flag or live by voice — *"switch to legion"*, *"switch to antigravity"*, *"switch to hybrid"*):
    - **`legion`**: Direct tool-calling loop against Legion vLLM (`Llama-3.3-70B-Instruct-NVFP4` / `Qwen3.5-122B-A10B-NVFP4`) + `x4-mcp.service`.
    - **`agy`**: Persistent local Antigravity CLI (`agy`) session with `x4-foundations` MCP registered via `agy mcp add`.
    - **`hybrid`** *(default)*: Auto-routes fast in-flight tactical queries to **Legion** and modding/coding/infra requests (or `"Antigravity, ..."` prefix / `KEY_F14`) to **`agy`**.

## Documentation

- [Architecture Review & Phased Implementation Plan](docs/ARCHITECTURE_AND_PLAN.md)
- [Co-Pilot Agent System Prompt](docs/agent.md)

## Quick Start

```bash
# 1. Deploy agent_bridge extension and compile libab_sock.so on your gaming PC
./scripts/deploy_mod_to_triton.sh

# 2. Launch X4 with Steam Launch Option `-logfile debuglog.txt`
#    Ensure "Protected UI Mode" is OFF in Settings -> Extensions, then restart X4.

# 3. Smoke-test the live in-game socket
python3 scripts/test_bridge_socket.py

# 4. Run the FastMCP server
python3 -m venv ~/.local/share/x4-agent-venv
~/.local/share/x4-agent-venv/bin/pip install -r mcp_server/requirements.txt
~/.local/share/x4-agent-venv/bin/python mcp_server/x4_mcp_server.py

# 5. Run the Unified Voice Router (or test via --text / --once)
uv venv --python 3.12 ~/.local/share/x4-voice-venv
uv pip install --python ~/.local/share/x4-voice-venv/bin/python -r voice_daemon/requirements.txt
~/.local/share/x4-voice-venv/bin/python voice_daemon/x4_voice_daemon.py --backend hybrid
```

## Running Automated Tests

```bash
python3 -m unittest discover -s tests -v
```
