# X4 Executive Assistant

A voice-driven, MCP-powered AI co-pilot for Egosoft's *X4: Foundations* (v9.00, native Linux on Bazzite), connecting a self-contained LuaJIT FFI in-game bridge extension on **`triton`** to a headless vLLM inference server on **`legion`** (NVIDIA DGX Spark / Blackwell GB10).

## Architecture Overview

- **In-Game Extension (`extensions/agent_bridge/`)**: Native Linux X4 v9.00 extension using LuaJIT `ffi.C` non-blocking POSIX TCP (`127.0.0.1:9000`) for zero-dependency state queries, direct `C.*` FFI ship orders, and a thin Mission Director (`md/agent_bridge.xml`) cue registry + async event alert bridge.
- **MCP Server (`mcp_server/x4_mcp_server.py`)**: FastMCP server (`http://127.0.0.1:8765/mcp`) exposing read, action, and gated mod-adaptation tools with server-side `confirm_token` guardrails, XSD schema validation, and live `debuglog.txt` inspection.
- **Hybrid Orchestration on `triton`**:
  - **Odysseus** (`http://127.0.0.1:7000`): Web/mobile PWA interface, session memory, MCP agent loop, built-in `/api/stt/transcribe` (local `faster-whisper`) and `/api/tts/synthesize` (local Kokoro CPU, with optional proxy to Legion's Voice Engine `:8002`).
  - **Thin Voice & Alert Daemon (`voice_daemon/x4_voice_daemon.py`)**: Global Wayland `evdev` push-to-talk (keyboard/HOTAS) while X4 is fullscreen, plus proactive in-game alert callouts pushed from `agent_bridge`.
- **LLM Backend on `legion`**: Podman Quadlet `vllm.service` serving `nvidia/Llama-3.3-70B-Instruct-NVFP4` (65K context), with a standby Quadlet profile for `nvidia/Qwen3.5-122B-A10B-NVFP4` in `quadlets/legion/`.

## Documentation

- [Architecture Review & Phased Implementation Plan](docs/ARCHITECTURE_AND_PLAN.md)
- [Co-Pilot Agent System Prompt](docs/agent.md)

## Quick Start (Phase 1 — Bridge + MCP Verification)

```bash
# 1. Deploy agent_bridge extension to Triton
./scripts/deploy_mod_to_triton.sh

# 2. Launch X4 on Triton with debug logging enabled (Steam Launch Options):
#    -logfile debuglog.txt
#    Ensure "Protected UI Mode" is OFF in Settings -> Extensions, then restart X4.

# 3. Smoke-test the live in-game socket on Triton
python3 scripts/test_bridge_socket.py

# 4. Run the MCP server on Triton
python3 -m venv ~/.local/share/x4-agent-venv
~/.local/share/x4-agent-venv/bin/pip install -r mcp_server/requirements.txt
~/.local/share/x4-agent-venv/bin/python mcp_server/x4_mcp_server.py
```

## Running Automated Tests

```bash
python3 -m unittest discover -s tests -v
```
