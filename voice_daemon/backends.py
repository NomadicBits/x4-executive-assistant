"""Unified agent backends (Legion vLLM, Antigravity agy, and Hybrid Router)."""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Optional

try:
    import httpx  # type: ignore[import-untyped]
except ImportError:
    httpx = None

try:
    from openai import BadRequestError, OpenAI  # type: ignore[import-untyped]
except ImportError:
    BadRequestError = Exception  # type: ignore[misc,assignment]
    OpenAI = None  # type: ignore[misc,assignment]

try:
    from mcp_client import StreamableMCPClient
except ImportError:
    StreamableMCPClient = None  # type: ignore[misc,assignment]

BackendMode = Literal["hybrid", "legion", "agy"]

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_AGENT_MD = REPO_ROOT / "docs" / "agent.md"

# Keywords that indicate coding, modding, or fleet/system ops best suited for `agy`
AGY_ROUTING_PATTERNS = re.compile(
    r"\b("
    r"mod|lua|xml|script|code|coding|patch|debug|debuglog|refactor|commit|push|git|github|"
    r"deploy|systemd|quadlet|container|podman|docker|ssh|legion|waggon|triton|khonsu|"
    r"server|install|upgrade|update|fix the|write a|edit the|create a file|run tests"
    r")\b",
    re.IGNORECASE,
)

PREFIX_AGY_RE = re.compile(r"^(?:hey\s+)?(?:antigravity|anti[- ]gravity|agy|aggie)\b[,:\s-]*", re.IGNORECASE)
PREFIX_LEGION_RE = re.compile(r"^(?:hey\s+)?(?:legion|wingman|copilot|co-pilot)\b[,:\s-]*", re.IGNORECASE)

VOICE_STYLE_HINT = (
    "Respond in 1 to 2 concise spoken sentences suitable for text-to-speech while the "
    "player is flying in X4: Foundations. No markdown, no bullet lists, no code blocks."
)


@dataclass
class TurnResult:
    backend: str
    reply: str
    tool_calls: list[str]


def _load_system_prompt() -> str:
    if DEFAULT_AGENT_MD.is_file():
        return DEFAULT_AGENT_MD.read_text(encoding="utf-8")
    return (
        "You are a concise voice-driven X4: Foundations tactical co-pilot. "
        "Query live game state via tools before answering. " + VOICE_STYLE_HINT
    )


def _strip_code_fences(text: str) -> str:
    s = text.strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    return s.strip()


def _extract_json_tool_call(text: str) -> Optional[dict[str, Any]]:
    """Parse a JSON tool-call object (`{\"tool\": ..., \"arguments\": ...}`) if emitted."""
    cleaned = _strip_code_fences(text)
    if not cleaned:
        return None
    # Direct JSON object
    candidates = [cleaned]
    # Also scan for an embedded JSON block containing `"tool"`
    match = re.search(r"\{[\s\S]*\"tool\"\s*:\s*\"[^\"]+\"[\s\S]*\}", cleaned)
    if match and match.group(0) != cleaned:
        candidates.append(match.group(0))
    for cand in candidates:
        try:
            obj = json.loads(cand)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("tool"), str):
            args = obj.get("arguments", obj.get("params", {}))
            if isinstance(args, dict):
                return {"tool": obj["tool"], "arguments": args}
    return None


class LegionBackend:
    """Direct vLLM OpenAI-compatible tool-calling agent connected to x4_mcp_server."""

    def __init__(
        self,
        base_url: str,
        mcp_url: str,
        model: Optional[str] = None,
        api_key: str = "not-needed",
        max_tool_steps: int = 6,
    ):
        if OpenAI is None or StreamableMCPClient is None:
            raise RuntimeError("Install voice_daemon/requirements.txt (openai, httpx) to use LegionBackend")
        self.base_url = base_url.rstrip("/")
        self.mcp = StreamableMCPClient(mcp_url)
        self.client = OpenAI(base_url=self.base_url, api_key=api_key, timeout=90.0)
        self._explicit_model = model
        self._discovered_model: Optional[str] = None
        self.max_tool_steps = max_tool_steps
        self.native_tools_supported: Optional[bool] = None
        self.enable_thinking = os.environ.get("X4_LLM_THINKING", "false").lower() in ("1", "true", "yes")
        self.history: list[dict[str, Any]] = []
        self.system_prompt = _load_system_prompt()

    def _extra_body(self, model: str) -> Optional[dict[str, Any]]:
        if "qwen3" in model.lower() and not self.enable_thinking:
            return {"chat_template_kwargs": {"enable_thinking": False}}
        return None

    def reset(self) -> None:
        self.history.clear()

    def active_model(self) -> str:
        if self._explicit_model:
            return self._explicit_model
        if self._discovered_model:
            return self._discovered_model
        try:
            r = httpx.get(f"{self.base_url}/models", timeout=5.0)
            r.raise_for_status()
            data = r.json().get("data", [])
            if data and isinstance(data[0], dict) and data[0].get("id"):
                self._discovered_model = str(data[0]["id"])
                return self._discovered_model
        except Exception:
            pass
        return "nvidia/Llama-3.3-70B-Instruct-NVFP4"

    def _openai_tools(self) -> list[dict[str, Any]]:
        out = []
        for t in self.mcp.list_tools():
            out.append(
                {
                    "type": "function",
                    "function": {
                        "name": t["name"],
                        "description": (t.get("description") or "")[:400],
                        "parameters": t.get("inputSchema") or {"type": "object", "properties": {}},
                    },
                }
            )
        return out

    def _compact_tool_guide(self) -> str:
        lines = [
            "\n## Tool Calling Protocol",
            "When you need live X4 game data or must execute an in-game action, respond ONLY with a single JSON object (no prose around it):",
            '{"tool": "<tool_name>", "arguments": {<args>}}',
            "After receiving the TOOL_RESULT, either emit another tool JSON object or give your final concise spoken answer (plain text, 1-2 short sentences, no JSON).",
            "\nAvailable MCP tools:",
        ]
        for t in self.mcp.list_tools():
            props = t.get("inputSchema", {}).get("properties", {})
            arg_names = ", ".join(props.keys())
            desc = " ".join((t.get("description") or "").split())[:140]
            lines.append(f"- {t['name']}({arg_names}): {desc}")
        return "\n".join(lines)

    def _run_native_tools(self, model: str, user_text: str) -> TurnResult:
        tools = self._openai_tools()
        messages: list[dict[str, Any]] = [{"role": "system", "content": self.system_prompt}]
        messages.extend(self.history[-16:])
        messages.append({"role": "user", "content": user_text})

        extra = self._extra_body(model)
        called: list[str] = []
        reply = ""
        for _ in range(self.max_tool_steps):
            kwargs: dict[str, Any] = {
                "model": model,
                "messages": messages,
                "tools": tools,
                "tool_choice": "auto",
                "temperature": 0.2,
                "max_tokens": 320,
            }
            if extra:
                kwargs["extra_body"] = extra
            resp = self.client.chat.completions.create(**kwargs)
            msg = resp.choices[0].message
            if msg.tool_calls:
                messages.append(msg.model_dump(exclude_none=True))
                for tc in msg.tool_calls:
                    fn_name = tc.function.name
                    try:
                        fn_args = json.loads(tc.function.arguments or "{}")
                    except json.JSONDecodeError:
                        fn_args = {}
                    called.append(fn_name)
                    result_text = self.mcp.call_tool(fn_name, fn_args)
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": result_text[:6000],
                        }
                    )
                continue
            reply = (msg.content or "").strip()
            break

        self.history.append({"role": "user", "content": user_text})
        self.history.append({"role": "assistant", "content": reply})
        return TurnResult(backend=f"legion:{model.split('/')[-1]}", reply=reply, tool_calls=called)

    def _run_json_tool_loop(self, model: str, user_text: str) -> TurnResult:
        sys_prompt = self.system_prompt + "\n" + self._compact_tool_guide()
        messages: list[dict[str, Any]] = [{"role": "system", "content": sys_prompt}]
        messages.extend(self.history[-16:])
        messages.append({"role": "user", "content": user_text})

        extra = self._extra_body(model)
        called: list[str] = []
        reply = ""
        for _ in range(self.max_tool_steps):
            kwargs: dict[str, Any] = {
                "model": model,
                "messages": messages,
                "temperature": 0.15,
                "max_tokens": 320,
            }
            if extra:
                kwargs["extra_body"] = extra
            resp = self.client.chat.completions.create(**kwargs)
            content = (resp.choices[0].message.content or "").strip()
            tc = _extract_json_tool_call(content)
            if tc is not None:
                fn_name = tc["tool"]
                fn_args = tc["arguments"]
                called.append(fn_name)
                result_text = self.mcp.call_tool(fn_name, fn_args)
                messages.append({"role": "assistant", "content": content})
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"TOOL_RESULT ({fn_name}): {result_text[:6000]}\n"
                            "If you have enough info, answer the player concisely in 1-2 plain spoken sentences."
                        ),
                    }
                )
                continue
            reply = content
            break

        self.history.append({"role": "user", "content": user_text})
        self.history.append({"role": "assistant", "content": reply})
        return TurnResult(backend=f"legion:{model.split('/')[-1]}", reply=reply, tool_calls=called)

    def ask(self, user_text: str) -> TurnResult:
        model = self.active_model()
        if self.native_tools_supported is not False:
            try:
                res = self._run_native_tools(model, user_text)
                self.native_tools_supported = True
                return res
            except BadRequestError as exc:
                if "tool" in str(exc).lower():
                    self.native_tools_supported = False
                else:
                    raise
        return self._run_json_tool_loop(model, user_text)


class AgyBackend:
    """Antigravity CLI (`agy`) persistent conversation backend with native MCP access."""

    def __init__(
        self,
        agy_bin: Optional[str] = None,
        workdir: Optional[Path] = None,
        model: Optional[str] = None,
        effort: str = "low",
        timeout: float = 180.0,
    ):
        self.agy_bin = agy_bin or os.environ.get(
            "X4_AGY_BIN", str(Path.home() / ".local/bin/agy")
        )
        self.workdir = workdir or REPO_ROOT
        self.model = model or os.environ.get("X4_AGY_MODEL", "")
        self.effort = effort or os.environ.get("X4_AGY_EFFORT", "low")
        self.timeout = timeout
        self.conversation_id: Optional[str] = None

    def reset(self) -> None:
        self.conversation_id = None

    def ask(self, user_text: str, voice_concise: bool = True) -> TurnResult:
        prompt = user_text
        if voice_concise:
            prompt = f"[Voice turn — {VOICE_STYLE_HINT}]\n\n{user_text}"

        cmd = [
            self.agy_bin,
            "-p",
            prompt,
            "--output-format",
            "json",
            "--effort",
            self.effort,
        ]
        if self.model:
            cmd.extend(["--model", self.model])
        if self.conversation_id:
            cmd.extend(["--conversation", self.conversation_id])

        proc = subprocess.run(
            cmd,
            cwd=str(self.workdir),
            capture_output=True,
            text=True,
            timeout=self.timeout,
        )
        raw_out = (proc.stdout or "").strip()
        if proc.returncode != 0 and not raw_out:
            err = (proc.stderr or "agy exited with non-zero status").strip()[:300]
            return TurnResult(backend="agy", reply=f"Antigravity error: {err}", tool_calls=[])

        reply = raw_out
        # Parse agy --output-format json output (single JSON object or NDJSON lines)
        for candidate in reversed([ln.strip() for ln in raw_out.splitlines() if ln.strip()]):
            try:
                obj = json.loads(candidate)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                cid = obj.get("conversation_id") or obj.get("conversationId") or obj.get("session_id")
                if isinstance(cid, str) and cid:
                    self.conversation_id = cid
                if obj.get("status") == "ERROR" or obj.get("error"):
                    err_msg = str(obj.get("error") or "unknown error").strip()
                    reply = f"Antigravity error: {err_msg}."
                    break
                for key in ("result", "response", "text", "content", "message"):
                    val = obj.get(key)
                    if isinstance(val, str) and val.strip():
                        reply = val.strip()
                        break
                break

        return TurnResult(backend="agy", reply=reply, tool_calls=[])


class HybridRouter:
    """Routes voice/text turns across Legion vLLM, Antigravity (agy), or both."""

    def __init__(
        self,
        legion: LegionBackend,
        agy: AgyBackend,
        mode: BackendMode = "hybrid",
    ):
        self.legion = legion
        self.agy = agy
        self.mode: BackendMode = mode

    def _check_control_command(self, text: str) -> Optional[TurnResult]:
        norm = re.sub(r"[.!?,]+$", "", text.strip().lower())
        if norm in ("switch to legion", "use legion", "backend legion", "mode legion"):
            self.mode = "legion"
            return TurnResult("router", "Switched to Legion local co-pilot mode.", [])
        if norm in (
            "switch to antigravity",
            "switch to agy",
            "use antigravity",
            "use agy",
            "backend agy",
            "mode agy",
        ):
            self.mode = "agy"
            return TurnResult("router", "Switched to Antigravity agent mode.", [])
        if norm in ("switch to hybrid", "use hybrid", "use both", "backend hybrid", "mode hybrid"):
            self.mode = "hybrid"
            return TurnResult("router", "Switched to hybrid mode using both Legion and Antigravity.", [])
        if norm in ("reset chat", "reset session", "new session", "clear history"):
            self.legion.reset()
            self.agy.reset()
            return TurnResult("router", "Cleared both Legion and Antigravity conversation sessions.", [])
        if norm in ("which backend", "backend status", "voice status"):
            return TurnResult(
                "router",
                f"Active mode is {self.mode}. Legion model is {self.legion.active_model().split('/')[-1]}.",
                [],
            )
        return None

    def choose_backend(
        self,
        text: str,
        forced_backend: Optional[Literal["legion", "agy"]] = None,
    ) -> tuple[Literal["legion", "agy"], str]:
        if forced_backend in ("legion", "agy"):
            return forced_backend, text.strip()

        m_agy = PREFIX_AGY_RE.match(text)
        if m_agy:
            stripped = text[m_agy.end() :].strip()
            return "agy", stripped or text.strip()

        m_leg = PREFIX_LEGION_RE.match(text)
        if m_leg:
            stripped = text[m_leg.end() :].strip()
            return "legion", stripped or text.strip()

        if self.mode == "legion":
            return "legion", text.strip()
        if self.mode == "agy":
            return "agy", text.strip()

        # Hybrid auto-routing: send coding/modding/infra to agy, live tactical play to legion
        if AGY_ROUTING_PATTERNS.search(text):
            return "agy", text.strip()
        return "legion", text.strip()

    def ask(
        self,
        text: str,
        forced_backend: Optional[Literal["legion", "agy"]] = None,
        voice_concise: bool = True,
    ) -> TurnResult:
        ctrl = self._check_control_command(text)
        if ctrl is not None:
            return ctrl

        target, clean_prompt = self.choose_backend(text, forced_backend=forced_backend)
        if target == "agy":
            return self.agy.ask(clean_prompt, voice_concise=voice_concise)

        try:
            return self.legion.ask(clean_prompt)
        except Exception as exc:
            return TurnResult(
                backend="legion:error",
                reply=f"Legion backend unavailable: {exc}. Say 'Antigravity' to route through agy instead.",
                tool_calls=[],
            )
