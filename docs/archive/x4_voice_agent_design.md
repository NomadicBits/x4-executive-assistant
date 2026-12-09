# X4 Voice Agent Project -- Full Design Record

A consolidated record of the design conversation for building a voice-controlled
AI assistant that plays X4: Foundations alongside the player, runs its model on
an NVIDIA DGX Spark, reads/acts on live game state through a custom mod + MCP
server, and can adapt its own mod at runtime. Compiled June 10, 2026.

---

## 1. Project goal (as stated)

- An agent model that plays X4: Foundations cooperatively as an assistant.
- Model inference on a DGX Spark (128 GB unified memory, Grace Blackwell).
- Fed live game state from a custom mod through an MCP server.
- Voice instructions in, in-game actions out.
- Flexible enough to update/adapt the mod live to meet requests.
- Front-end: a customized Odysseus (PewDiePie's self-hosted AI workspace).

## 2. Final topology (revised during the conversation)

Originally everything-AI lived on the Spark. Final decision: the Spark is a
**headless model server only**; everything else runs on the gaming PC.

```
GAMING PC (Windows)                              DGX SPARK (headless)
+--------------------------------------+          +---------------------+
| X4: Foundations + bridge mod (MD+Lua)|          |  vLLM serving       |
|        ^  named pipe                 |   LAN    |  Qwen3.5-122B-A10B  |
| X4 Python Pipe Server (Windows-native)| <-----> |  (OpenAI-compatible |
|        ^                             |  HTTP    |   endpoint)         |
| x4_mcp_server.py (FastMCP, :8765)    |          +---------------------+
|        ^  localhost MCP             |
| Odysseus (chat UI + agent + MCP client)
|   - faster-whisper STT (CPU)         |
|   - Piper TTS (CPU, routes/voice.py) |
|   - voice_panel.js (browser PTT)     |
| x4_ptt_helper.py (global PTT, native)|
| Phone PWA = wireless push-to-talk    |
+--------------------------------------+
```

Notes on the split:
- MCP connection is localhost-only (Odysseus agent -> MCP server) -- simple, safe.
- STT and TTS run on CPU on the gaming PC (faster-whisper CTranslate2 backend
  and Piper are both CPU-realtime), so X4 keeps the GPU and the Spark stays pure.
- Odysseus on native Windows is the recommended install path here (the X4 named
  pipe stack is Windows-native anyway); Docker would mean WSL2 indirection.
- Network exposure: keep Odysseus on 127.0.0.1; use Tailscale (or
  reverse proxy + mkcert HTTPS) for phone/PWA access. Keep AUTH_ENABLED=true.

## 3. X4 integration layer

X4's mods are Mission Director (MD) XML scripts plus Lua for UI. External
communication is a solved community problem:

- **SirNukes Mod Support APIs** (Steam Workshop / Nexus / github
  bvbohnen/x4-projects): Lua Loader, Named Pipes, Hotkey, Interact Menu,
  Simple Menu, Time APIs.
  - History note: during author inactivity a "Community Edition" fork appeared;
    the original author returned with an official X4 8.0-compatible release and
    the fork was put on hold. **Install only the official version** -- having
    both installed simultaneously breaks extension options.
- **X4 Python Pipe Server** (same repo releases): external Python process that
  hosts the named pipe. Windows-only (a community fork exists that converts the
  pipe to a socket service for Linux). Requires protected UI mode disabled.
- **Reference implementation**: "X4 External App" by Mycu -- existing companion
  app built on the pipe server; good model for state extraction.

The custom **bridge mod** is a generic, data-driven interpreter:
- Periodically serializes game state (player, fleet, sector, economy, logbook,
  missions) to JSON over the pipe.
- Listens for inbound commands -> translates to MD actions (orders, autopilot,
  trades, cue triggers).
- Exposes a **generic executor cue registry** so most "adapt the mod" requests
  become parameterized cue calls at runtime instead of file edits.

### Live mod adaptation -- the honest constraints
- X4 does NOT hot-reload MD/XML scripts; they apply on a save+reload cycle.
- UI Lua DOES reload live via `reloadui`.
- Therefore: two-tier adaptation. Tier 1 (instant): parameterized commands /
  executor cues through the pipe. Tier 2 (deferred): the agent writes/edits
  mod XML in the extensions folder, validates it, and asks the player to
  save+reload. The agent must never claim a Tier-2 change is already active.

## 4. MCP server (delivered: x4_mcp_server.py)

FastMCP server on the gaming PC, streamable HTTP at `http://127.0.0.1:8765/mcp`,
registered in Odysseus agent settings. Tools in three risk tiers:

**Read (call freely):**
- `get_state_snapshot(detail: minimal|standard|full)` -- combined snapshot;
  the context-budget control. Call first each conversation.
- `get_fleet(role?, sector?, name_contains?)` -- resolves stable ship_ids.
- `get_sector_info(sector?)`, `get_station_info(station_id)`
- `query_economy(ware, scope, best, max_results)`
- `read_logbook(category?, last_n)`, `get_missions()`

**Action (mutating; docstring guardrails ask for player confirmation on
mass orders / destructive moves):**
- `issue_ship_order(ship_id, order, params, queue)` with a ShipOrder enum:
  move_to, dock_at, attack, protect, mine, auto_trade, trade_run,
  collect_drops, flee_to, stop.
- `set_player_autopilot(destination)` -- never during combat unless asked.
- `notify_player(message, sound)` -- in-game toast for async alerts.
- `run_cue(cue, params)` -- the main extension point; `cue='__list__'`
  enumerates the bridge mod's registered cues + signatures.

**Mod adaptation (the slow path):**
- `list_mod_files(extension)`, `read_mod_file(extension, relpath)`
- `write_mod_file(...)` -- path-escape guard, XML well-formedness validation,
  automatic timestamped backups; changes inert until reload.
- `request_reload(kind: ui_lua | md_scripts)` -- ui_lua triggers live reload;
  md_scripts returns explicit "tell the player to save+reload" instructions.

The `PipeClient` class is a stub: wire `request()` to the x4-projects pipe
connection using a JSON-lines request/response protocol with matching ids.

## 5. Model + serving (researched June 2026)

**Pick: Qwen3.5-122B-A10B** (released Feb 2026, Apache 2.0).
- 262K context window -- double gpt-oss-120b's 131K. Matters because every
  turn carries a state snapshot + tool schemas + history + mod files.
- MoE: 122B total / ~10B active -- DGX Spark owners report ~40 tok/s,
  conversational speed for voice.
- Strong agentic/instruction-following benchmarks (IFBench 76.5), which is the
  trait that turns spoken requests into correct tool calls.
- Ready-made int4 AutoRound serving lane exists in the community
  `jdaln/dgx-spark-inference-stack` (Docker, vLLM-based, on-demand loading,
  idle shutdown, unified gateway).
- Practical memory note: int4 weights + KV cache means serving 128-192K
  context realistically, not the full 262K -- still far more than needed.

**Serving stack on the Spark:** vLLM via the community stack to start;
NVIDIA's official TensorRT-LLM playbook for the Spark if more throughput is
wanted later. DGX OS ships CUDA 13 / Docker / Ollama preinstalled for
day-one prototyping.

**Retraining: deferred deliberately.** Modern 100B-class models tool-call well
out of the box; leverage lives in tool design + system prompt. After weeks of
transcripts (especially corrections), run a LoRA fine-tune on the Spark:
LLaMA Factory (easiest), NeMo AutoModel (NVIDIA stack), or Unsloth (~2.5x
faster). Optional sidekick: Qwen3.5-35B-A3B for low-latency simple commands;
Odysseus multi-backend support makes routing trivial.

## 6. Odysseus (researched: github.com/pewdiepie-archdaemon/odysseus)

- MIT, launched May 2026; FastAPI backend + modular JS front-end; chat connects
  to vLLM/llama.cpp/Ollama/OpenRouter/OpenAI; **agent mode built on opencode
  with MCP support**; Cookbook, Deep Research, memory (ChromaDB), PWA mobile.
- Repo layout: `app.py` (FastAPI entry), `core/`, `src/` (llm_core, agent_loop,
  agent_tools, chat_processor), `routes/` (chat, session, document, memory,
  model endpoints), `services/`, `static/` (index.html + app.js + style.css +
  js/ modular front-end).
- Point chat/agent at the Spark via `LLM_HOST` (or Settings) -> vLLM endpoint.
- Register the X4 MCP server in agent settings (streamable HTTP, localhost).
- **Voice input already half-exists**: optional `faster-whisper` dependency
  enables the "local" STT provider (CPU, CTranslate2, no torch) with mic
  capture in the UI.
- Contribution style rules (worth following so the fork stays mergeable):
  reuse existing CSS variables (--red, --fg, --bg, --card, --border), reuse
  existing component classes, no Unicode emoji, verify with
  `python -m py_compile` and `node --check`, screenshot UI changes.

## 7. Voice layer (delivered files)

**routes_voice.py** (-> `routes/voice.py`): `/api/voice/tts` synthesizes via
local Piper CPU (env: ODYSSEUS_PIPER_BIN, ODYSSEUS_PIPER_VOICE) or proxies to
an OpenAI-compatible speech endpoint (env: ODYSSEUS_TTS_PROXY_URL); strips
code blocks/markdown before speaking; `/api/voice/health` for checks.
Register in app.py beside the other routers.

**voice_panel.js** (-> `static/js/voice_panel.js`, script tag in index.html):
hold-to-talk button + F9 hotkey, MediaRecorder -> STT route -> chat input ->
auto-send; MutationObserver speaks finished assistant replies via /api/voice/tts
with a settle debounce; replies on/off toggle; one VOICE_CFG block holds the
three DOM selectors + STT route that must be confirmed against the live app.

**x4_ptt_helper.py** (native, run elevated on Windows): global hotkey (default
F13) push-to-talk that works while X4 fullscreen has focus. Records mic
(sounddevice, 16 kHz), POSTs to Odysseus STT, forwards transcript to the chat/
agent endpoint with a persistent session id, speaks the reply via the TTS
route. Three confirm-once config values: STT_URL, CHAT_URL (+ payload/reply
shapes), API_TOKEN (Odysseus Settings -> API tokens; admin-gated).

**Focus caveat**: browser PTT requires browser focus; X4 fullscreen steals it.
Solutions: (a) phone PWA as wireless push-to-talk remote, (b) the native
helper above.

## 8. Build order

1. Bridge mod + pipe server reading state into Python (validate with prints).
2. Wrap in the MCP server; exercise tools from any MCP client with typed text.
3. Stand up vLLM + Qwen3.5-122B-A10B on the Spark; connect Odysseus chat.
4. Register the MCP server in Odysseus agent mode; drive the game by typing.
5. Add voice: faster-whisper provider, routes/voice.py + Piper, voice_panel.js.
6. Add the native PTT helper (or phone PWA) for in-game use.
7. Build out the executor cue registry; only then exercise write_mod_file +
   reload flows.
8. Later: LoRA fine-tune on accumulated transcripts (Unsloth/LLaMA Factory).

## 9. Delivered artifacts

| File | Destination | Purpose |
|---|---|---|
| x4_mcp_server.py | gaming PC, anywhere | FastMCP tool schema + pipe stub |
| routes_voice.py | odysseus/routes/voice.py | TTS endpoint (Piper/proxy) |
| voice_panel.js | odysseus/static/js/ | browser push-to-talk + spoken replies |
| x4_ptt_helper.py | gaming PC, anywhere | global PTT while X4 has focus |
| agent.md | agent context | sub-agent briefing document |

## 10. Bazzite host addendum (revision, June 10 2026)

The gaming host is Bazzite (Fedora Atomic, immutable, Wayland, PipeWire).
Net effect: simpler transport, better-supported Odysseus, one rewrite (PTT).

- **X4**: run the native Linux build (Egosoft ships one). Paths:
  game `~/.local/share/Steam/steamapps/common/X4 Foundations/`,
  user data `~/.config/EgoSoft/X4/`.
- **Transport**: the official named-pipe stack is Windows-only. Use the
  bekopharm `linux-compat` fork of x4-projects
  (github.com/bekopharm/x4-projects, branch linux-compat): it side-loads
  LuaSocket and runs a TCP/UDP socket server directly inside X4 -- the
  external Python pipe server is no longer needed at all. Proven by the
  author's x4-simpit telemetry project. X4 External App similarly moved to
  a luasocket/REST implementation (djfhe's HTTP client library mod is the
  other reference). The MCP server's PipeClient now targets
  127.0.0.1:9000 (configurable).
- **Odysseus**: native Linux install is the maintainers' recommended path
  (Windows is "not actively tested"). Use a venv in $HOME; `brew install
  tmux portaudio` via Bazzite's bundled Homebrew; or enable docker via
  ujust and use compose. Immutability is a non-issue -- nothing needs rpm-ostree.
- **PTT helper**: rewritten for Wayland. No global key hooks exist for
  apps, so it reads /dev/input via evdev (add user to `input` group,
  re-login). Default hotkey KEY_F13; any evdev-capable device works,
  including HOTAS buttons (discover codes with `python -m evdev.evtest`).
  Audio I/O via sounddevice over PipeWire's PortAudio.
- **Piper**: linux release tarball into ~/piper; routes/voice.py defaults
  updated to match.
- **Unchanged**: MCP tool schemas, voice_panel.js, the Spark serving stack,
  the model choice, and agent.md's behavioral rules.

## 11. Key references

- Odysseus: https://github.com/pewdiepie-archdaemon/odysseus
- SirNukes Mod Support APIs (upstream): https://github.com/bvbohnen/x4-projects
- Linux socket fork (use this on Bazzite): https://github.com/bekopharm/x4-projects/tree/linux-compat
- Reference companion apps: https://github.com/mycumycu/X4-External-App , https://github.com/bekopharm/x4-simpit
- Spark inference stack: https://github.com/jdaln/dgx-spark-inference-stack
- TensorRT-LLM on Spark: https://build.nvidia.com/spark/trt-llm
- FastMCP: https://github.com/jlowin/fastmcp
- Piper TTS: https://github.com/rhasspy/piper
