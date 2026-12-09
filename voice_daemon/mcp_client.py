"""Lightweight Streamable HTTP MCP client for x4_mcp_server.py."""

from __future__ import annotations

import json
import threading
from typing import Any, Optional

import httpx


class StreamableMCPClient:
    """Thread-safe JSON-RPC 2.0 Streamable HTTP client for FastMCP."""

    def __init__(self, url: str, timeout: float = 15.0):
        self.url = url
        self.timeout = timeout
        self._lock = threading.Lock()
        self._session_id: Optional[str] = None
        self._req_id = 1
        self._client = httpx.Client(timeout=timeout)
        self._tools_cache: Optional[list[dict[str, Any]]] = None

    def _next_id(self) -> int:
        rid = self._req_id
        self._req_id += 1
        return rid

    @staticmethod
    def _parse_body(text: str) -> dict[str, Any]:
        stripped = text.strip()
        if not stripped:
            return {}
        if stripped.startswith("{"):
            return json.loads(stripped)
        # Parse Server-Sent Events (`event: message\ndata: {...}`)
        last_data = None
        for line in stripped.splitlines():
            if line.startswith("data:"):
                payload = line[5:].strip()
                if payload:
                    last_data = payload
        if last_data:
            return json.loads(last_data)
        raise ValueError(f"Unparseable MCP response: {stripped[:200]}")

    def _post(self, payload: dict[str, Any], require_session: bool = True) -> dict[str, Any]:
        if require_session and not self._session_id:
            self._initialize()
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._session_id:
            headers["mcp-session-id"] = self._session_id

        resp = self._client.post(self.url, json=payload, headers=headers)
        if resp.status_code in (400, 404) and require_session:
            # Session expired (e.g. MCP server restarted) -> re-initialize once
            self._session_id = None
            self._initialize()
            if self._session_id:
                headers["mcp-session-id"] = self._session_id
            resp = self._client.post(self.url, json=payload, headers=headers)
        resp.raise_for_status()
        if "mcp-session-id" in resp.headers:
            self._session_id = resp.headers["mcp-session-id"]
        return self._parse_body(resp.text)

    def _initialize(self) -> None:
        self._post(
            {
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "x4-voice-daemon", "version": "2.0"},
                },
            },
            require_session=False,
        )
        # Send initialized notification
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._session_id:
            headers["mcp-session-id"] = self._session_id
        self._client.post(
            self.url,
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers=headers,
        )

    def list_tools(self, refresh: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            if self._tools_cache is not None and not refresh:
                return self._tools_cache
            msg = self._post(
                {"jsonrpc": "2.0", "id": self._next_id(), "method": "tools/list", "params": {}}
            )
            tools = msg.get("result", {}).get("tools", [])
            self._tools_cache = tools
            return tools

    def call_tool(self, name: str, arguments: Optional[dict[str, Any]] = None) -> str:
        with self._lock:
            try:
                msg = self._post(
                    {
                        "jsonrpc": "2.0",
                        "id": self._next_id(),
                        "method": "tools/call",
                        "params": {"name": name, "arguments": arguments or {}},
                    }
                )
            except Exception as exc:
                return json.dumps({"ok": False, "error": f"MCP call failed ({name}): {exc}"})

            if "error" in msg:
                return json.dumps({"ok": False, "error": msg["error"]})
            result = msg.get("result", {})
            content = result.get("content", [])
            if content and isinstance(content, list) and isinstance(content[0], dict):
                return str(content[0].get("text", json.dumps(result)))
            return json.dumps(result)
