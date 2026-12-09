# X4 Executive Assistant — Viability Review, Architecture & Phased Plan

**Revision:** 2.0 (December 2026 — Post-Audit & Design Alignment)  
**Primary Gaming Host:** Gaming PC (`triton` — i9-13900KF, RTX 4090 24 GB, Bazzite 44 Wayland, X4 v9.00 Native Linux)  
**Headless AI Server:** DGX Spark (`legion` — NVIDIA GB10 128 GB, Podman Quadlets, HTTPS reverse proxy)

---

## 1. Viability Audit of Original June 2026 Plans & Code

An end-to-end audit of the original design (`docs/archive/`), existing Python/JS code, Triton's live X4 v9.00 install, Legion's Quadlet stack, and upstream `bekopharm/x4-projects` + `odysseus` identified six critical gaps that this plan resolves:

| Area | Original June 2026 Assumption | Verified December 2026 Reality | Resolution in Plan v2.0 |
| :--- | :--- | :--- | :--- |
| **In-Game Extension** | Described at a high level; no files written | `agent_bridge` mod does not exist on disk yet | Scaffold and deploy complete LuaJIT FFI + MD extension in Phase 1 |
| **Linux Socket Transport** | Assumed `bekopharm/x4-projects` (`linux-compat`) opens TCP `127.0.0.1:9000` | `bekopharm`'s `linpipe.lua` opens `AF_UNIX` sockets inside `save/*.xml` (via `C.DeleteSavegame`), requires Lua 5.1 `.so` sideloading, and conflicts with Steam Workshop `sn_mod_support_apis`. Meanwhile, X4 v9.00 sandboxes `ffi.C`/`ffi.load` even with `uisafemode=false`, but permits `package.loadlib(...)`. | Self-contained 17 KB zero-header Lua 5.1 C socket module (`c_fallback/libab_sock.so`, compiled cleanly with `gcc -O2 -shared -fPIC`) loaded via `package.loadlib` for non-blocking `127.0.0.1:9000` TCP (`MSG_NOSIGNAL`, `O_NONBLOCK`, `SO_REUSEADDR`), with LuaJIT FFI fallback for standalone tests. Zero mod conflicts. |
| **MCP Server Bugs & Guardrails** | `PipeClient` truncated extra bytes after `\n`, double-wrapped connection errors inside `_ok(...)`, had `read_mod_file`/`backed_up` bugs, and relied on prompt-only guardrails | Prompt-only safety fails under STT noise or LLM tool-call errors; XML well-formedness alone does not catch invalid X4 MD/AI schemas | Fixed persistent line-buffered TCP framing, clean error propagation, server-side `confirm_token` challenge/approval for high-risk actions, `agent_bridge`-only default write lock, XSD schema validation hook, and `read_debug_log` tool. |
| **Odysseus Voice Stack** | Custom `routes_voice.py` (Piper) + DOM-scraping `voice_panel.js` + `/api/chat/message` | Odysseus already ships native `/api/stt/transcribe` (local `faster-whisper`) and `/api/tts/synthesize` (local Kokoro CPU / API proxy), and uses `/api/chat` + `/api/chat_stream` | Retire `routes_voice.py` and DOM-scraping `voice_panel.js`; use Odysseus native STT/TTS/MCP routes plus a dedicated thin `x4_voice_daemon.py` for global `evdev` PTT and proactive X4 alert callouts. |
| **Legion LLM Serving** | Imperative `deploy_vllm.sh` (`podman run`), `Qwen3.5-122B-A10B-NVFP4` (32K ctx) | Legion uses rootless Podman Quadlets (`vllm.service`), Let's Encrypt TLS, and actively serves `nvidia/Llama-3.3-70B-Instruct-NVFP4` (65K ctx) | Keep Legion's Quadlet stack intact; start testing immediately against running `Llama-3.3-70B-Instruct-NVFP4`, and stage `quadlets/legion/vllm-qwen35-122b.container` (65K+ ctx) as an optional standby profile. |
| **Fine-Tuning** | `X4_MODDING_TRAINING_GUIDE.md` proposed QLoRA on DeepSeek-R1-70B | Premature before live telemetry/transcript data exists | Explicitly deferred until real flight transcripts and mod-edit failure logs are collected. |

---

## 2. Target System Architecture

```mermaid
graph TD
    subgraph Triton["Triton Gaming Host (Bazzite 44, RTX 4090, X4 v9.00 Native Linux)"]
        X4["X4: Foundations v9.00<br/>extensions/agent_bridge (LuaJIT FFI + MD)"]
        X4 <-->|"TCP 127.0.0.1:9000<br/>JSON-lines (RPC + Push Events)"| MCP["x4_mcp_server.py<br/>FastMCP :8765 (confirm_token + XSD + debuglog)"]
        X4 -.->|"Push Alerts (port 9000 / MCP poll)"| Daemon["x4_voice_daemon.py<br/>evdev Global PTT + Proactive Alert Speaker"]
        Ody["Odysseus (:7000)<br/>Web/PWA UI + MCP Agent + Native STT/Kokoro TTS"] <-->|"Localhost Streamable HTTP MCP"| MCP
        Daemon -->|"/api/stt/transcribe & /api/chat_stream"| Ody
        Daemon -->|"/api/tts/synthesize (Kokoro CPU)"| Ody
        Input["Keyboard / HOTAS (/dev/input evdev)"] --> Daemon
        Daemon -->|"PipeWire Audio"| Speakers["Headset / Speakers"]
    end

    subgraph Legion["Legion AI Server (DGX Spark GB10, Podman Quadlets)"]
        HAProxy["HAProxy TLS<br/>vllm.local"] --> vLLM["vllm.service (:8000)<br/>Llama-3.3-70B-Instruct-NVFP4 (65K ctx)<br/>Standby: Qwen3.5-122B-A10B-NVFP4"]
        VoiceEng["Voice Engine (:8002, Optional)<br/>Custom Cloned Ship Computer Voices"]
    end

    Ody <-->|"LAN HTTPS /v1"| HAProxy
    Ody -.->|"Optional TTS Proxy"| VoiceEng
```

---

## 3. In-Game Extension Design (`extensions/agent_bridge/`)

### 3.1 Split of Responsibilities (Lua-First + Thin MD Bridge)
1. **UI Lua Layer (`ui.xml` → `ui/*.lua`) — Hot-reloadable via `reloadui`**:
   - **`agent_bridge_json.lua`**: Self-contained pure-Lua JSON encoder/decoder (handles arrays, objects, escapes, UTF-8, finite number guards — no `NaN`/`inf` crashes).
   - **`agent_bridge_socket.lua`**: Non-blocking POSIX TCP server on `127.0.0.1:9000` via LuaJIT `ffi.C`:
     - Uses `SO_REUSEADDR` (+ `SO_REUSEPORT` where supported) and `O_NONBLOCK`.
     - Uses `MSG_NOSIGNAL` on every `send()` so client disconnects never raise `SIGPIPE`.
     - Supports multiple concurrent local clients (e.g., `x4_mcp_server.py` for RPC + `x4_voice_daemon.py` for proactive event push).
     - Drives polling via `SetScript("onUpdate", tick)` with a strict per-frame work budget (processes at most 8 inbound requests per frame so gameplay FPS never stutters).
     - Cleanly closes server + client FDs prior to executing `ReloadUI()` so port `9000` never leaks on live UI reload.
     - Automatically falls back to `extensions/agent_bridge/c_fallback/libab_sock.so` if `ffi.C.socket` is ever unavailable.
   - **`agent_bridge_core.lua`**:
     - Handles all **read ops** directly in Lua using `GetComponentData`, `C.GetPlayerOccupiedShipID`, `C.GetPlayerObjectID`, `C.GetPlayerAccountID`, `GetTradeOffers`, `GetLogbook`, `GetMissions`, etc., with `pcall` guards around every X4 API call so version 9.00 API shifts degrade gracefully with structured errors instead of crashing the UI.
     - Handles standard **ship orders & autopilot** directly via `C.*` FFI where available, or bridges to MD via `AddUITriggeredEvent("AgentBridge", action, payload)`.
     - Receives MD responses & async alerts via `RegisterEvent("AgentBridge.Response", ...)` and `RegisterEvent("AgentBridge.Alert", ...)`, forwarding alerts immediately to subscribed TCP clients as `{"event": "alert", ...}` JSON lines.
2. **Mission Director Layer (`md/agent_bridge.xml`) — Save/Reload**:
   - **Cue Registry (`AgentBridge_CueDispatcher`)**: Maps named cues (`__list__`, `notify`, `alert_test`, `fleet_recall`, etc.) from `event_ui_triggered` into safe MD actions.
   - **Proactive Alert Watchers**: Lightweight MD cues listening to `<event_object_attacked>`, `<event_object_destroyed>`, and hostile capital-ship detection in player-owned sectors, raising `AgentBridge.Alert` to Lua (throttled/deduplicated so combat doesn't spam TTS).

### 3.2 Wire Protocol (JSON-Lines over TCP `127.0.0.1:9000`)
- **RPC Request (Client → X4)**:
  ```json
  {"id": 42, "op": "snapshot", "params": {"detail": "standard"}}
  ```
- **RPC Response (X4 → Client)**:
  ```json
  {"id": 42, "ok": true, "data": {"credits": 1250000, "sector": "Argon Prime", ...}}
  ```
- **Async Event Push (X4 → Subscribed Clients)**:
  ```json
  {"event": "alert", "severity": "warning", "code": "ship_attacked", "message": "Miner Alpha is under attack in Second Contact", "game_time": 18422.5}
  ```
- Clients opt into event push via `{"id": 1, "op": "subscribe_events", "params": {"enabled": true}}` so pure RPC clients (`x4_mcp_server.py`) never see unsolicited frames mixed into request/response streams unless desired.

---

## 4. MCP Server Design (`mcp_server/x4_mcp_server.py`)

### 4.1 Critical Fixes Applied in Phase 1
- **Persistent read buffer** in `PipeClient` (`self._rx_buf: bytearray`) — preserves partial frames and back-to-back JSON lines across `recv()` calls; cleanly skips unsolicited `event` frames if any arrive.
- **No double-wrapped errors** — helper `_call_game(op, params)` returns `{"ok": false, "error": ...}` directly when the socket or in-game handler fails.
- **File safety fixes** — `read_mod_file` checks existence & UTF-8 cleanly; `write_mod_file` computes `existed = p.exists()` *before* writing and stores timestamped backups with extension + relative path encoded.

### 4.2 Server-Side Safety Guardrails (`confirm_token`)
Instead of relying solely on system prompt instructions:
1. **Extension Write Lock**: `write_mod_file` refuses writes outside `agent_bridge` unless `allow_external=True` **and** a valid `confirm_token` is provided.
2. **Confirmation Token Challenge**: High-risk actions return:
   ```json
   {
     "ok": false,
     "requires_confirmation": true,
     "confirm_token": "ab7f3c",
     "expires_in_sec": 60,
     "reason": "Attacking non-hostile target or batch order touching >5 ships",
     "summary": "Order 8 ships to attack ARG Wharf"
   }
   ```
   The agent summarizes the action in one spoken sentence to the player; once the player confirms, the agent re-invokes the tool with `confirm_token="ab7f3c"`. Tokens are single-use, bound to the exact `(tool, canonical_params)` hash, and expire in 60 seconds.
3. **Protected Triggers**:
   - Batch orders touching `>5` ships (`issue_fleet_order` / repeated `issue_ship_order` within 15s window exceeding 5 distinct ships).
   - Destructive orders (`scrap`, `sell`, `abandon`), attacking non-hostile targets (when relation check indicates neutral/friendly), or trades exceeding `1,000,000` credits.
   - `set_player_autopilot` when live snapshot reports `player_in_combat == true` (unless `confirm_token` passed after explicit flee confirmation).
4. **XML/XSD Schema Validation & Live Log Feedback**:
   - `write_mod_file` validates XML well-formedness *and*, when unpacked X4 `.xsd` files exist under `~/.local/share/x4-schemas/` (extracted via `X4CatalogTool`) and `lxml` is installed, validates `md/*.xml` against `md.xsd` and `aiscripts/*.xml` against `aiscripts.xsd`.
   - New read tool **`read_debug_log(last_n=60, filter_text=None)`** tails `~/.config/EgoSoft/X4/<steam_id>/debuglog.txt` (requires Steam launch option `-logfile debuglog.txt`) so the agent can directly verify Lua/MD loads and diagnose errors after reloads.

---

## 5. Phased Implementation Plan

### Phase 1 — Foundation, Bridge Scaffold & Verified MCP Server *(Executing Now)*
- [x] Clone & structure `NomadicBits/x4-executive-assistant` cleanly.
- [x] Fix `x4_mcp_server.py` transport framing, error handling, `confirm_token` guardrails, XSD validation hook, and `read_debug_log`.
- [x] Scaffold `extensions/agent_bridge/` (LuaJIT FFI TCP server, JSON lib, Lua read/order dispatcher, thin MD cue registry & alert hooks, Distrobox C fallback recipe).
- [x] Deploy `extensions/agent_bridge/` to `triton` X4 `extensions/`.
- [x] Write and run automated unit & mock-socket integration tests (`tests/test_mcp_server.py`).
- [x] Stage `quadlets/legion/vllm-qwen35-122b.container` (clean Quadlet replacement for `deploy_vllm.sh`).
- [x] Update `.agents/md/x4_assistant.md` and create `.agents/skills/x4-ops/SKILL.md`.

### Phase 2 — Live X4 v9.00 Socket & API Calibration *(Requires Launching X4 on Triton)*
- [ ] Add `-logfile debuglog.txt` to X4 Steam Launch Options on `triton`; verify **Protected UI Mode = OFF** in Settings → Extensions and restart X4.
- [ ] Run `scripts/test_bridge_socket.py` on `triton` to verify `ping`, `snapshot`, `fleet`, `sector_info`, `logbook`, `missions`, and `run_cue("__list__")` against live X4 v9.00 APIs.
- [ ] Calibrate any X4 v9.00 `C.*` FFI struct signatures (e.g., `GetTradeOffers`, `CreateOrder` params) directly against `debuglog.txt` output using `reloadui` for sub-second iteration.
- [ ] Unpack X4 `md.xsd` / `aiscripts.xsd` / `common.xsd` into `~/.local/share/x4-schemas/` on `triton` to activate full XSD validation in `write_mod_file`.

### Phase 3 — Odysseus Integration & Text-Driven Co-Pilot on Triton
- [ ] Pull latest `odysseus` on `triton:~/workspace/odysseus` and deploy as a rootless Podman Quadlet (`odysseus.container`) or managed systemd user service (`odysseus.service`) bound to `127.0.0.1:7000` (with Tailscale access for phone PWA).
- [ ] Configure Odysseus LLM backend → `https://<llm-host>/v1` (`nvidia/Llama-3.3-70B-Instruct-NVFP4` initially; benchmark latency & tool-calling accuracy).
- [ ] Register `http://127.0.0.1:8765/mcp` (`x4-foundations`) in Odysseus MCP settings and load `docs/agent.md` as the X4 Co-Pilot persona/prompt.
- [ ] Verify end-to-end text-driven gameplay loop: state queries, ship orders, `confirm_token` approval flow, and `reloadui`.

### Phase 4 — Hybrid Voice Layer & Proactive Alert Callouts on Triton
- [ ] Enable Odysseus's native STT (`faster-whisper` local CPU) at `/api/stt/transcribe` and native TTS (local Kokoro CPU) at `/api/tts/synthesize` (plus optional env toggle for Legion Voice Engine `:8002` custom cloned voice).
- [ ] Configure `voice_daemon/x4_voice_daemon.py` as a `systemd --user` service on `triton`:
  - User added to `input` group; bind chosen keyboard or HOTAS `evdev` keycode (discovered via `python -m evdev.evtest`).
  - PTT captures 16 kHz audio via PipeWire/PortAudio → POST `/api/stt/transcribe` → stream `/api/chat_stream` → synthesize `/api/tts/synthesize` → play through PipeWire (with playback mutex + barge-in interrupt if PTT pressed again).
  - Concurrent asyncio task subscribes to `127.0.0.1:9000` (`subscribe_events`) and speaks debounced proactive alerts (`ship_attacked`, `capital_hostile`, `ship_destroyed`) via `/api/tts/synthesize`.
- [ ] Test fullscreen X4 gameplay with HOTAS/keyboard PTT and verify zero FPS impact.

### Phase 5 — Optional Upgrades (Post-Flight-Hours)
- [ ] **Model Benchmark**: If `Llama-3.3-70B` struggles with multi-step X4 tool schemas or latency, activate `quadlets/legion/vllm-qwen35-122b.container` (or fast MoE `Nemotron-3-Nano-30B-A3B`) on `legion` and compare end-to-end voice turn latency.
- [ ] **Expanded MD Cue Library**: Add high-value parameterized cues (`wing_recall`, `deploy_satellites_grid`, `emergency_flee_all_traders`, `sector_blacklist_toggle`).
- [ ] **Custom Voice / Fine-Tuning**: Optional custom X4 ship-computer voice via Legion Voice Engine (`:8002`), and optional QLoRA fine-tuning once real gameplay transcripts accumulate.
