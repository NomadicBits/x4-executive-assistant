"""
X4 Foundations MCP Server (v2.0)
================================
Bridges an MCP-capable agent (Odysseus / CLI) on Triton to a running native
Linux X4: Foundations (v9.00) instance via the `agent_bridge` LuaJIT FFI TCP
server on 127.0.0.1:9000.

Key v2.0 upgrades:
  - Persistent line-buffered TCP framing (no lost trailing bytes; skips async
    push event frames cleanly during RPC waits).
  - No double-wrapping of bridge errors inside {"ok": true, ...}.
  - No automatic retry on mutating operations after send (prevents duplicate
    ship orders on timeout).
  - Server-side ConfirmationGuard (`confirm_token`) for high-risk actions:
      * Batch or rolling orders touching >5 ships
      * Destructive actions (scrap / sell / abandon)
      * Attacking neutral/friendly targets
      * Spending >1,000,000 credits
      * Engaging autopilot while player is in combat
      * Writing outside the `agent_bridge` extension
  - Optional X4 XSD schema validation (md.xsd / aiscripts.xsd) via lxml when
    unpacked schemas are present in X4_SCHEMAS_DIR.
  - `read_debug_log` tool for closed-loop verification of Lua/MD reloads.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import socket
import threading
import time
from collections import deque
from enum import Enum
from pathlib import Path
from typing import Any, Literal, Optional
from xml.etree import ElementTree

try:
    from fastmcp import FastMCP
except ImportError:  # Allows unit-testing core functions without fastmcp installed
    class FastMCP:  # type: ignore[no-redef]
        def __init__(self, name: str):
            self.name = name

        def tool(self):
            def _decorator(fn):
                return fn
            return _decorator

        def run(self, **kwargs):
            raise RuntimeError("fastmcp is not installed. Run: pip install -r mcp_server/requirements.txt")

try:
    from lxml import etree as lxml_etree  # type: ignore[import-untyped]
except ImportError:
    lxml_etree = None


mcp = FastMCP("x4-foundations")

# ---------------------------------------------------------------------------
# Configuration (env-overridable for testing and multi-host portability)
# ---------------------------------------------------------------------------
X4_EXTENSIONS_DIR = Path(
    os.environ.get(
        "X4_EXTENSIONS_DIR",
        str(Path.home() / ".local/share/Steam/steamapps/common/X4 Foundations/extensions"),
    )
)
X4_CONFIG_BASE_DIR = Path(
    os.environ.get("X4_CONFIG_DIR", str(Path.home() / ".config/EgoSoft/X4"))
)
X4_DEBUG_LOG_OVERRIDE = os.environ.get("X4_DEBUG_LOG", "")
X4_SCHEMAS_DIR = Path(
    os.environ.get("X4_SCHEMAS_DIR", str(Path.home() / ".local/share/x4-schemas"))
)
BACKUP_DIR = Path(
    os.environ.get(
        "X4_BACKUP_DIR",
        str(Path.home() / ".local/state/x4-executive-assistant/mod_backups"),
    )
)
AGENT_MOD_ID = os.environ.get("X4_AGENT_MOD_ID", "agent_bridge")
X4_SOCKET_HOST = os.environ.get("X4_SOCKET_HOST", "127.0.0.1")
X4_SOCKET_PORT = int(os.environ.get("X4_SOCKET_PORT", "9000"))
X4_MCP_HOST = os.environ.get("X4_MCP_HOST", "127.0.0.1")
X4_MCP_PORT = int(os.environ.get("X4_MCP_PORT", "8765"))

MAX_UNCONFIRMED_SHIPS = 5
MAX_UNCONFIRMED_CREDITS = 1_000_000
SHIP_WINDOW_SECONDS = 15.0
CONFIRM_TTL_SECONDS = 60.0


# ---------------------------------------------------------------------------
# Transport: persistent line-buffered JSON-lines TCP client
# ---------------------------------------------------------------------------
class BridgeClient:
    """Thread-safe persistent JSON-lines TCP client for X4's agent_bridge."""

    def __init__(self, host: str = X4_SOCKET_HOST, port: int = X4_SOCKET_PORT):
        self.host = host
        self.port = port
        self.sock: Optional[socket.socket] = None
        self._rx_buf = bytearray()
        self.lock = threading.Lock()
        self.next_id = 1
        self.recent_events: deque[dict[str, Any]] = deque(maxlen=50)

    def _connect(self, timeout: float) -> None:
        if self.sock is not None:
            return
        try:
            sock = socket.create_connection((self.host, self.port), timeout=timeout)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.sock = sock
            self._rx_buf.clear()
        except OSError as exc:
            raise ConnectionError(
                f"Could not connect to X4 agent_bridge at {self.host}:{self.port}: {exc}"
            ) from exc

    def _disconnect(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None
        self._rx_buf.clear()

    def _read_line(self, deadline: float) -> str:
        """Read one newline-delimited UTF-8 frame while preserving leftover bytes."""
        assert self.sock is not None
        while True:
            nl_idx = self._rx_buf.find(b"\n")
            if nl_idx != -1:
                raw = bytes(self._rx_buf[:nl_idx])
                del self._rx_buf[: nl_idx + 1]
                return raw.decode("utf-8", errors="replace").strip()

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Timed out waiting for response from X4 agent_bridge.")
            self.sock.settimeout(remaining)
            chunk = self.sock.recv(8192)
            if not chunk:
                raise ConnectionResetError("X4 agent_bridge closed the socket connection.")
            self._rx_buf.extend(chunk)

    def request(
        self,
        op: str,
        params: Optional[dict[str, Any]] = None,
        timeout: float = 5.0,
        retry_on_error: bool = True,
    ) -> dict[str, Any]:
        """Send an RPC request and return the normalized response envelope."""
        with self.lock:
            req_id = self.next_id
            self.next_id += 1
            payload = (
                json.dumps(
                    {"id": req_id, "op": op, "params": params or {}},
                    ensure_ascii=False,
                )
                + "\n"
            ).encode("utf-8")

            attempts = 2 if retry_on_error else 1
            for attempt in range(attempts):
                sent = False
                try:
                    self._connect(timeout=min(timeout, 5.0))
                    assert self.sock is not None
                    self.sock.settimeout(timeout)
                    self.sock.sendall(payload)
                    sent = True

                    deadline = time.monotonic() + timeout
                    while True:
                        line = self._read_line(deadline)
                        if not line:
                            continue
                        msg = json.loads(line)
                        # Store unsolicited async push events without breaking RPC pairing
                        if "event" in msg and "id" not in msg:
                            self.recent_events.append(msg)
                            continue
                        if msg.get("id") != req_id:
                            raise ValueError(
                                f"Response ID mismatch: expected {req_id}, got {msg.get('id')}"
                            )
                        if "ok" in msg:
                            return msg
                        return {"ok": True, "data": msg}
                except (OSError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
                    self._disconnect()
                    # Never resend a mutating op after bytes were already written to the socket
                    if attempt == attempts - 1 or (sent and not retry_on_error):
                        return {"ok": False, "error": f"X4 Bridge Error ({op}): {exc}"}

            return {"ok": False, "error": f"X4 Bridge Error ({op}): connection failed."}


# ---------------------------------------------------------------------------
# Server-side ConfirmationGuard (enforces destructive/mass-order safety)
# ---------------------------------------------------------------------------
class ConfirmationGuard:
    """Issues and validates single-use, parameter-bound confirmation tokens."""

    def __init__(self, ttl: float = CONFIRM_TTL_SECONDS):
        self.ttl = ttl
        self._lock = threading.Lock()
        # token -> (action_digest, expires_at)
        self._tokens: dict[str, tuple[str, float]] = {}
        # rolling window of (timestamp, ship_id)
        self._recent_ships: deque[tuple[float, str]] = deque()

    @staticmethod
    def _digest(action: str, fingerprint: dict[str, Any]) -> str:
        canonical = json.dumps(
            {"action": action, "params": fingerprint},
            sort_keys=True,
            ensure_ascii=False,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _prune(self, now: float) -> None:
        expired = [tok for tok, (_, exp) in self._tokens.items() if exp <= now]
        for tok in expired:
            del self._tokens[tok]
        cutoff = now - SHIP_WINDOW_SECONDS
        while self._recent_ships and self._recent_ships[0][0] < cutoff:
            self._recent_ships.popleft()

    def record_ship_order(self, ship_id: str) -> None:
        with self._lock:
            now = time.monotonic()
            self._prune(now)
            self._recent_ships.append((now, ship_id))

    def recent_distinct_ships(self, candidate_ship_ids: list[str]) -> int:
        with self._lock:
            now = time.monotonic()
            self._prune(now)
            distinct = {sid for _, sid in self._recent_ships}
            distinct.update(candidate_ship_ids)
            return len(distinct)

    def check_or_issue(
        self,
        action: str,
        fingerprint: dict[str, Any],
        reason: str,
        summary: str,
        confirm_token: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Return None if confirmed, else return a requires_confirmation dict."""
        digest = self._digest(action, fingerprint)
        now = time.monotonic()
        with self._lock:
            self._prune(now)
            if confirm_token:
                entry = self._tokens.get(confirm_token)
                if entry is not None and entry[0] == digest and entry[1] > now:
                    del self._tokens[confirm_token]
                    return None
                return {
                    "ok": False,
                    "error": (
                        "Invalid, mismatched, or expired confirm_token. "
                        "Ask the player to confirm again using a fresh challenge."
                    ),
                }

            token = secrets.token_hex(3)
            self._tokens[token] = (digest, now + self.ttl)
            return {
                "ok": False,
                "requires_confirmation": True,
                "confirm_token": token,
                "expires_in_sec": int(self.ttl),
                "reason": reason,
                "summary": summary,
                "instruction": (
                    "State the summary to the player in one short sentence and wait "
                    "for confirmation before re-calling with this confirm_token."
                ),
            }


bridge = BridgeClient()
guard = ConfirmationGuard()


def _json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _ok(data: Any) -> str:
    return _json({"ok": True, "data": data})


def _err(msg: str) -> str:
    return _json({"ok": False, "error": msg})


def _forward(resp: dict[str, Any]) -> str:
    """Serialize a bridge response without double-wrapping ok/error envelopes."""
    return _json(resp)


def _resolve_debug_log_path() -> Optional[Path]:
    if X4_DEBUG_LOG_OVERRIDE:
        return Path(X4_DEBUG_LOG_OVERRIDE).expanduser()
    direct = X4_CONFIG_BASE_DIR / "debuglog.txt"
    if direct.is_file():
        return direct
    if X4_CONFIG_BASE_DIR.is_dir():
        candidates = sorted(
            X4_CONFIG_BASE_DIR.glob("*/debuglog.txt"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if candidates:
            return candidates[0]
        # Fallback to first numeric profile directory even if file not yet created
        profiles = sorted(
            p for p in X4_CONFIG_BASE_DIR.iterdir() if p.is_dir() and p.name.isdigit()
        )
        if profiles:
            return profiles[0] / "debuglog.txt"
    return direct


def _validate_xml_content(relpath: str, content: str) -> tuple[bool, Optional[str], str]:
    """Validate XML well-formedness and optional X4 XSD schema compliance."""
    try:
        ElementTree.fromstring(content)
    except ElementTree.ParseError as exc:
        return False, f"XML well-formedness error: {exc}", "failed"

    if lxml_etree is None or not X4_SCHEMAS_DIR.is_dir():
        return True, None, "well_formed_only"

    norm = relpath.replace("\\", "/").lower()
    schema_name: Optional[str] = None
    if norm.startswith("md/"):
        schema_name = "md.xsd"
    elif norm.startswith("aiscripts/"):
        schema_name = "aiscripts.xsd"

    if not schema_name:
        return True, None, "well_formed_only"

    schema_path = X4_SCHEMAS_DIR / schema_name
    if not schema_path.is_file():
        return True, None, "well_formed_only"

    try:
        schema_doc = lxml_etree.parse(str(schema_path))
        schema = lxml_etree.XMLSchema(schema_doc)
        doc = lxml_etree.fromstring(content.encode("utf-8"))
        if not schema.validate(doc):
            errors = "; ".join(str(e) for e in list(schema.error_log)[:5])
            return False, f"X4 XSD validation failed ({schema_name}): {errors}", "xsd_failed"
        return True, None, f"xsd_valid:{schema_name}"
    except Exception as exc:
        return True, None, f"well_formed_only (xsd skipped: {exc})"


# ===========================================================================
# 1. STATE / READ TOOLS (safe, read-only, automatic reconnect)
# ===========================================================================


@mcp.tool()
def ping_bridge() -> str:
    """Check live connectivity, protocol version, and latency to X4's
    in-game agent_bridge LuaJIT FFI socket."""
    t0 = time.monotonic()
    resp = bridge.request("ping", {}, timeout=3.0, retry_on_error=True)
    if resp.get("ok"):
        resp.setdefault("data", {})
        if isinstance(resp["data"], dict):
            resp["data"]["rtt_ms"] = round((time.monotonic() - t0) * 1000.0, 2)
    return _forward(resp)


@mcp.tool()
def get_state_snapshot(
    detail: Literal["minimal", "standard", "full"] = "standard",
) -> str:
    """Get a single combined snapshot of current game state. Call FIRST in
    any new conversation or after time has passed.

    minimal  -> player ship, sector, credits, in_combat, alert flags (~0.3 KB)
    standard -> + target, hull/shields, fleet summary counts, active missions,
                last 5 logbook entries (~2 KB)
    full     -> + per-ship fleet rows, sector contact list (~10-30 KB)
    """
    return _forward(bridge.request("snapshot", {"detail": detail}))


@mcp.tool()
def get_fleet(
    role: Optional[str] = None,
    sector: Optional[str] = None,
    name_contains: Optional[str] = None,
    idle_only: bool = False,
    unassigned_only: bool = False,
    commander_id: Optional[str] = None,
    assignment: Optional[str] = None,
    class_filter: Optional[str] = None,
    limit: int = 100,
) -> str:
    """List player-owned ships with stable ship_ids, class, role_hint,
    commander/assignment, current/default order, idle flag, location, hull %,
    and cargo capacity. Always resolve ship_id here before calling
    issue_ship_order, issue_fleet_order, or assign_subordinate."""
    return _forward(
        bridge.request(
            "fleet",
            {
                "role": role,
                "sector": sector,
                "name_contains": name_contains,
                "idle_only": idle_only,
                "unassigned_only": unassigned_only,
                "commander_id": commander_id,
                "assignment": assignment or role,
                "class_filter": class_filter,
                "limit": limit,
            },
        )
    )


@mcp.tool()
def get_fleet_hierarchy(limit: int = 40) -> str:
    """Get structured empire fleet hierarchy: all ship commanders and player
    stations with subordinate counts by role (trade, mining, defence, attack,
    intercept, bombard, supply), plus a list of unassigned idle ships."""
    return _forward(bridge.request("fleet_hierarchy", {"limit": limit}))


@mcp.tool()
def get_player_stations(
    sector: Optional[str] = None,
    name_contains: Optional[str] = None,
    limit: int = 50,
) -> str:
    """List all player-owned stations with station_id, sector, operating
    credits, manager, workforce, assigned trader/miner/defender counts, and
    detected logistics bottlenecks (starved inputs, full outputs, missing
    miners/traders, low budget)."""
    return _forward(
        bridge.request(
            "stations",
            {"sector": sector, "name_contains": name_contains, "limit": limit},
        )
    )


@mcp.tool()
def get_sector_info(sector: Optional[str] = None) -> str:
    """Contacts in a sector (default: player's current sector): stations,
    ships by faction, known hostiles, gates, and ownership."""
    return _forward(bridge.request("sector_info", {"sector": sector}))


@mcp.tool()
def get_station_info(
    station_id: Optional[str] = None,
    station_name: Optional[str] = None,
) -> str:
    """Full logical overview for one station (lookup by station_id or fuzzy
    station_name): wares & storage fill %, starved resources, full outputs,
    workforce, manager, operating budget, assigned subordinates by role,
    and actionable bottlenecks."""
    if not station_id and not station_name:
        return _err("Provide either station_id or station_name.")
    return _forward(
        bridge.request(
            "station_info",
            {"station_id": station_id, "station_name": station_name},
        )
    )


@mcp.tool()
def audit_empire_logistics(max_stations: int = 25) -> str:
    """Executive one-call logistics audit across ALL player stations and ships:
    identifies every bottlenecked station (starved inputs <15%, full outputs
    >=90%, missing miners/traders, low budget) alongside available idle miners
    and traders ready to be reassigned."""
    return _forward(
        bridge.request("logistics_audit", {"max_stations": max_stations}, timeout=10.0)
    )


@mcp.tool()
def query_economy(
    ware: str,
    scope: str = "current_sector",
    best: Literal["buy", "sell", "both"] = "both",
    max_results: int = 12,
) -> str:
    """Find live buy/sell trade offers for a ware (e.g. 'energycells',
    'hullparts', 'claytronics'). scope may be 'current_sector', 'galaxy',
    or a specific sector name."""
    norm_scope = "galaxy" if scope == "known_space" else scope
    return _forward(
        bridge.request(
            "economy",
            {"ware": ware, "scope": norm_scope, "best": best, "limit": max_results},
            timeout=10.0,
        )
    )


@mcp.tool()
def read_logbook(
    category: Optional[Literal["general", "missions", "news", "alerts", "upkeep"]] = None,
    last_n: int = 20,
) -> str:
    """Recent in-game logbook entries, newest first, with game timestamps."""
    return _forward(
        bridge.request("logbook", {"category": category, "last_n": last_n})
    )


@mcp.tool()
def get_missions() -> str:
    """Active and accepted missions with ids, briefs, active flag, objective
    details/targets (when available), rewards, and timers. To fly directly to
    the active mission objective, call set_player_autopilot(destination='mission')."""
    return _forward(bridge.request("missions", {}))


@mcp.tool()
def read_debug_log(
    last_n: int = 60,
    filter_text: Optional[str] = None,
) -> str:
    """Tail X4's debuglog.txt to verify agent_bridge load status, Lua errors,
    or MD XML load errors after reloadui / save+reload. Requires Steam launch
    option: -logfile debuglog.txt."""
    log_path = _resolve_debug_log_path()
    if log_path is None or not log_path.is_file():
        return _err(
            f"Debug log not found at {log_path}. Ensure X4 is launched with "
            "Steam Launch Option: -logfile debuglog.txt"
        )
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        return _err(f"Could not read debug log {log_path}: {exc}")

    if filter_text:
        needle = filter_text.lower()
        lines = [ln for ln in lines if needle in ln.lower()]

    bounded = max(1, min(last_n, 500))
    return _ok(
        {
            "path": str(log_path),
            "total_matched": len(lines),
            "lines": lines[-bounded:],
        }
    )


# ===========================================================================
# 2. ACTION TOOLS (mutating — enforced server-side confirmation guardrails)
# ===========================================================================


class ShipOrder(str, Enum):
    move_to = "move_to"            # params: target | sector | object_id
    dock_at = "dock_at"            # params: target | station_id | station_name
    attack = "attack"              # params: target_id, target_relation?
    protect = "protect"            # params: target | sector, set_default?
    patrol = "patrol"              # params: target | sector, set_default?
    mine = "mine"                  # params: ware?, sector?
    auto_trade = "auto_trade"      # params: ware?, sector?
    trade_run = "trade_run"        # params: ware, amount, buy_station_id, sell_station_id, estimated_cost?
    collect_drops = "collect_drops"
    flee_to = "flee_to"            # params: sector | station_id
    repair = "repair"              # params: target | station_id
    resupply = "resupply"          # params: target | station_id
    stop = "stop"                  # clear all orders
    scrap = "scrap"                # destructive — always requires confirm_token
    sell = "sell"                  # destructive — always requires confirm_token
    abandon = "abandon"            # destructive — always requires confirm_token


class SubordinateAssignment(str, Enum):
    trade = "trade"
    mining = "mining"
    defence = "defence"
    attack = "attack"
    intercept = "intercept"
    bombard = "bombard"
    assist = "assist"
    supply = "supply"
    follow = "follow"
    unassign = "unassign"


_BRIDGE_ORDER_ALIAS = {
    "move_to": "fly_to",
    "dock_at": "dock",
    "protect": "protect_position",
    "mine": "automine",
    "auto_trade": "autotrade",
    "flee_to": "flee",
}


def _build_bridge_order_payload(
    ship_id: str,
    order: ShipOrder,
    clean_params: dict[str, Any],
    queue: bool,
) -> dict[str, Any]:
    target = (
        clean_params.get("target")
        or clean_params.get("station_id")
        or clean_params.get("station_name")
        or clean_params.get("target_id")
        or clean_params.get("object_id")
        or clean_params.get("sector")
        or ""
    )
    return {
        "ship_id": ship_id,
        "order": _BRIDGE_ORDER_ALIAS.get(order.value, order.value),
        "target": str(target) if target else "",
        "ware": str(clean_params.get("ware", "") or ""),
        "set_default": bool(clean_params.get("set_default", False)),
        "params": clean_params,
        "queue": queue,
    }


DESTRUCTIVE_ORDERS = {ShipOrder.scrap, ShipOrder.sell, ShipOrder.abandon}


def _evaluate_order_risk(
    ship_ids: list[str],
    order: ShipOrder,
    params: dict[str, Any],
) -> Optional[tuple[str, str]]:
    """Return (reason, summary) if order requires explicit player confirmation."""
    if order in DESTRUCTIVE_ORDERS:
        return (
            f"Destructive order '{order.value}' cannot execute without confirmation.",
            f"{order.value.capitalize()} {len(ship_ids)} ship(s): {', '.join(ship_ids[:5])}",
        )

    if len(ship_ids) > MAX_UNCONFIRMED_SHIPS:
        return (
            f"Batch order affects {len(ship_ids)} ships (limit without confirmation: {MAX_UNCONFIRMED_SHIPS}).",
            f"Issue '{order.value}' to {len(ship_ids)} ships.",
        )

    if guard.recent_distinct_ships(ship_ids) > MAX_UNCONFIRMED_SHIPS:
        return (
            f"More than {MAX_UNCONFIRMED_SHIPS} distinct ships ordered within {int(SHIP_WINDOW_SECONDS)}s.",
            f"Issue '{order.value}' to {ship_ids[0]} (cumulative fleet batch > {MAX_UNCONFIRMED_SHIPS} ships).",
        )

    if order == ShipOrder.attack:
        rel = str(params.get("target_relation", "unknown")).lower()
        if rel in ("neutral", "friendly", "ally", "player"):
            return (
                f"Target faction relation is '{rel}'.",
                f"Attack {rel} target {params.get('target_id', 'unknown')} with {len(ship_ids)} ship(s).",
            )

    est_cost = params.get("estimated_cost", params.get("total_credits", 0))
    try:
        cost_val = float(est_cost or 0)
    except (TypeError, ValueError):
        cost_val = 0.0
    if cost_val > MAX_UNCONFIRMED_CREDITS:
        return (
            f"Estimated credit spend ({cost_val:,.0f} Cr) exceeds {MAX_UNCONFIRMED_CREDITS:,} Cr threshold.",
            f"Execute '{order.value}' spending ~{cost_val:,.0f} credits.",
        )

    return None


@mcp.tool()
def issue_ship_order(
    ship_id: str,
    order: ShipOrder,
    params: Optional[dict[str, Any]] = None,
    queue: bool = False,
    confirm_token: Optional[str] = None,
) -> str:
    """Issue one order to one ship (or fleet leader). queue=False replaces
    current orders; queue=True appends. High-risk orders return a
    requires_confirmation challenge with a short-lived confirm_token."""
    clean_params = params or {}
    risk = _evaluate_order_risk([ship_id], order, clean_params)
    if risk is not None:
        reason, summary = risk
        challenge = guard.check_or_issue(
            action="issue_ship_order",
            fingerprint={
                "ship_id": ship_id,
                "order": order.value,
                "params": clean_params,
                "queue": queue,
            },
            reason=reason,
            summary=summary,
            confirm_token=confirm_token,
        )
        if challenge is not None:
            return _json(challenge)

    resp = bridge.request(
        "order",
        _build_bridge_order_payload(ship_id, order, clean_params, queue),
        retry_on_error=False,
    )
    if resp.get("ok"):
        guard.record_ship_order(ship_id)
    return _forward(resp)


@mcp.tool()
def issue_fleet_order(
    ship_ids: list[str],
    order: ShipOrder,
    params: Optional[dict[str, Any]] = None,
    queue: bool = False,
    confirm_token: Optional[str] = None,
) -> str:
    """Issue the same order to multiple ships at once. Enforces confirm_token
    whenever >5 ships are targeted or any destructive/high-spend trigger fires."""
    if not ship_ids:
        return _err("ship_ids must not be empty")
    clean_params = params or {}
    risk = _evaluate_order_risk(ship_ids, order, clean_params)
    if risk is not None:
        reason, summary = risk
        challenge = guard.check_or_issue(
            action="issue_fleet_order",
            fingerprint={
                "ship_ids": ship_ids,
                "order": order.value,
                "params": clean_params,
                "queue": queue,
            },
            reason=reason,
            summary=summary,
            confirm_token=confirm_token,
        )
        if challenge is not None:
            return _json(challenge)

    results = []
    for sid in ship_ids:
        r = bridge.request(
            "order",
            _build_bridge_order_payload(sid, order, clean_params, queue),
            retry_on_error=False,
        )
        if r.get("ok"):
            guard.record_ship_order(sid)
        results.append({"ship_id": sid, **r})
    all_ok = all(item.get("ok") for item in results)
    return _json({"ok": all_ok, "data": {"results": results}})


@mcp.tool()
def assign_subordinate(
    ship_id: str,
    assignment: SubordinateAssignment,
    commander_id: Optional[str] = None,
    commander_name: Optional[str] = None,
    confirm_token: Optional[str] = None,
) -> str:
    """Assign or reassign a player ship to a station or fleet commander with
    a role (trade, mining, defence, attack, intercept, bombard, assist, supply,
    follow), or pass assignment='unassign' to remove its current commander."""
    if assignment != SubordinateAssignment.unassign and not commander_id and not commander_name:
        return _err("Provide commander_id or commander_name unless assignment='unassign'.")

    if guard.recent_distinct_ships([ship_id]) > MAX_UNCONFIRMED_SHIPS:
        challenge = guard.check_or_issue(
            action="assign_subordinate",
            fingerprint={
                "ship_id": ship_id,
                "assignment": assignment.value,
                "commander_id": commander_id,
                "commander_name": commander_name,
            },
            reason=f"More than {MAX_UNCONFIRMED_SHIPS} distinct ships reassigned within {int(SHIP_WINDOW_SECONDS)}s.",
            summary=f"Assign ship {ship_id} as '{assignment.value}' under {commander_name or commander_id or 'none'}.",
            confirm_token=confirm_token,
        )
        if challenge is not None:
            return _json(challenge)

    resp = bridge.request(
        "assign_subordinate",
        {
            "ship_id": ship_id,
            "commander_id": commander_id or "",
            "commander_name": commander_name or "",
            "assignment": assignment.value,
        },
        retry_on_error=False,
    )
    if resp.get("ok"):
        guard.record_ship_order(ship_id)
    return _forward(resp)


@mcp.tool()
def assign_fleet_subordinates(
    ship_ids: list[str],
    assignment: SubordinateAssignment,
    commander_id: Optional[str] = None,
    commander_name: Optional[str] = None,
    confirm_token: Optional[str] = None,
) -> str:
    """Batch-assign multiple ships to a station or fleet commander (e.g., move
    3 idle miners to a Hull Parts complex). Requires confirm_token if >5 ships
    are affected."""
    if not ship_ids:
        return _err("ship_ids must not be empty.")
    if assignment != SubordinateAssignment.unassign and not commander_id and not commander_name:
        return _err("Provide commander_id or commander_name unless assignment='unassign'.")

    if len(ship_ids) > MAX_UNCONFIRMED_SHIPS or guard.recent_distinct_ships(ship_ids) > MAX_UNCONFIRMED_SHIPS:
        challenge = guard.check_or_issue(
            action="assign_fleet_subordinates",
            fingerprint={
                "ship_ids": ship_ids,
                "assignment": assignment.value,
                "commander_id": commander_id,
                "commander_name": commander_name,
            },
            reason=f"Batch reassignment affects {len(ship_ids)} ships (limit without confirmation: {MAX_UNCONFIRMED_SHIPS}).",
            summary=f"Assign {len(ship_ids)} ships as '{assignment.value}' under {commander_name or commander_id or 'none'}.",
            confirm_token=confirm_token,
        )
        if challenge is not None:
            return _json(challenge)

    results = []
    for sid in ship_ids:
        r = bridge.request(
            "assign_subordinate",
            {
                "ship_id": sid,
                "commander_id": commander_id or "",
                "commander_name": commander_name or "",
                "assignment": assignment.value,
            },
            retry_on_error=False,
        )
        if r.get("ok"):
            guard.record_ship_order(sid)
        results.append({"ship_id": sid, **r})
    all_ok = all(item.get("ok") for item in results)
    return _json({"ok": all_ok, "data": {"results": results}})


@mcp.tool()
def transfer_station_budget(
    amount: int,
    station_id: Optional[str] = None,
    station_name: Optional[str] = None,
    confirm_token: Optional[str] = None,
) -> str:
    """Transfer credits between the player account and a player station's
    operating account. Positive amount deposits into the station; negative
    amount withdraws back to the player. Transfers exceeding 1,000,000 Cr
    require confirm_token."""
    if not station_id and not station_name:
        return _err("Provide either station_id or station_name.")
    if amount == 0:
        return _err("amount must be a non-zero integer.")

    if abs(amount) > MAX_UNCONFIRMED_CREDITS:
        direction = "deposit into" if amount > 0 else "withdraw from"
        challenge = guard.check_or_issue(
            action="transfer_station_budget",
            fingerprint={
                "amount": amount,
                "station_id": station_id,
                "station_name": station_name,
            },
            reason=f"Credit transfer ({abs(amount):,} Cr) exceeds {MAX_UNCONFIRMED_CREDITS:,} Cr threshold.",
            summary=f"{direction.capitalize()} {station_name or station_id}: {abs(amount):,} credits.",
            confirm_token=confirm_token,
        )
        if challenge is not None:
            return _json(challenge)

    return _forward(
        bridge.request(
            "station_budget",
            {
                "station_id": station_id or "",
                "station_name": station_name or "",
                "amount": int(amount),
            },
            retry_on_error=False,
        )
    )


@mcp.tool()
def set_player_autopilot(
    destination: str,
    confirm_token: Optional[str] = None,
) -> str:
    """Engage the player ship's autopilot toward a sector, station_id, gate,
    or the active mission objective. Pass 'mission', 'objective', 'quest', or
    'guidance' to engage autopilot directly on the active mission's guidance
    without overwriting it. Pass 'stop' or 'off' to disengage. Automatically
    checks live combat state and requires confirm_token if the player is
    currently in combat."""
    snap = bridge.request("snapshot", {"detail": "minimal"}, timeout=3.0)
    in_combat = False
    if snap.get("ok") and isinstance(snap.get("data"), dict):
        in_combat = bool(snap["data"].get("in_combat", False))

    if in_combat:
        challenge = guard.check_or_issue(
            action="set_player_autopilot",
            fingerprint={"destination": destination},
            reason="Player ship is currently in combat.",
            summary=f"Engage autopilot to {destination} while in combat.",
            confirm_token=confirm_token,
        )
        if challenge is not None:
            return _json(challenge)

    return _forward(
        bridge.request(
            "autopilot",
            {"destination": destination},
            retry_on_error=False,
        )
    )


@mcp.tool()
def notify_player(message: str, sound: bool = True) -> str:
    """Show a short in-game HUD notification (<=200 chars). Use for async
    alerts only; normal replies stay in voice/chat."""
    return _forward(
        bridge.request(
            "notify",
            {"text": message[:200], "sound": sound},
            retry_on_error=False,
        )
    )


@mcp.tool()
def run_cue(
    cue: str,
    params: Optional[dict[str, Any]] = None,
    confirm_token: Optional[str] = None,
) -> str:
    """Fire a registered Mission Director cue exposed by agent_bridge. Call
    with cue='__list__' to enumerate available cues and parameter signatures.
    Destructive/high-impact cues may require confirm_token."""
    clean_params = params or {}
    if cue == "__list__":
        return _forward(bridge.request("run_cue", {"cue": "__list__", "params": {}}))

    if clean_params.get("requires_confirmation"):
        challenge = guard.check_or_issue(
            action="run_cue",
            fingerprint={"cue": cue, "params": clean_params},
            reason=f"Cue '{cue}' flagged as high-impact.",
            summary=f"Run Mission Director cue '{cue}'.",
            confirm_token=confirm_token,
        )
        if challenge is not None:
            return _json(challenge)

    return _forward(
        bridge.request(
            "run_cue",
            {"cue": cue, "params": clean_params},
            retry_on_error=False,
        )
    )


# ===========================================================================
# 3. MOD ADAPTATION TOOLS (locked to agent_bridge by default + XSD validated)
# ===========================================================================


@mcp.tool()
def list_mod_files(extension: str = AGENT_MOD_ID) -> str:
    """List files (relative paths and byte sizes) inside one extension folder."""
    base = X4_EXTENSIONS_DIR.resolve()
    root = (base / extension).resolve()
    if not root.is_relative_to(base):
        return _err("extension path escapes extensions directory")
    if not root.is_dir():
        return _err(f"extension not found: {extension}")
    files = sorted(
        (
            {"path": str(p.relative_to(root)), "bytes": p.stat().st_size}
            for p in root.rglob("*")
            if p.is_file()
        ),
        key=lambda item: item["path"],
    )
    return _ok(files)


@mcp.tool()
def read_mod_file(extension: str, relpath: str) -> str:
    """Read one UTF-8 file from an extension folder. Always read a file
    before overwriting it."""
    base = X4_EXTENSIONS_DIR.resolve()
    p = (base / extension / relpath).resolve()
    if not p.is_relative_to(base):
        return _err("path escapes extensions dir")
    if not p.is_file():
        return _err(f"file not found: {extension}/{relpath}")
    try:
        text = p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return _err(f"could not read {extension}/{relpath}: {exc}")
    return _ok({"extension": extension, "path": relpath, "content": text})


@mcp.tool()
def write_mod_file(
    extension: str,
    relpath: str,
    content: str,
    allow_external: bool = False,
    confirm_token: Optional[str] = None,
) -> str:
    """Write or overwrite a file in an extension folder.
    - Locked to `agent_bridge` by default; writing to any other extension
      requires allow_external=True AND a valid confirm_token.
    - XML files are validated for well-formedness and (when unpacked schemas
      exist in X4_SCHEMAS_DIR with lxml installed) X4 XSD compliance.
    - Previous versions are backed up automatically under BACKUP_DIR.
    - Call request_reload afterward (ui_lua is live; md_scripts need save+reload).
    """
    base = X4_EXTENSIONS_DIR.resolve()
    p = (base / extension / relpath).resolve()
    if not p.is_relative_to(base):
        return _err("path escapes extensions dir")

    if extension != AGENT_MOD_ID:
        if not allow_external:
            return _err(
                f"Writes are restricted to '{AGENT_MOD_ID}' by default. "
                "Set allow_external=True and obtain player confirmation to edit another extension."
            )
        challenge = guard.check_or_issue(
            action="write_mod_file",
            fingerprint={
                "extension": extension,
                "relpath": relpath,
                "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
            },
            reason=f"Writing outside '{AGENT_MOD_ID}' into external extension '{extension}'.",
            summary=f"Modify file {extension}/{relpath}.",
            confirm_token=confirm_token,
        )
        if challenge is not None:
            return _json(challenge)

    validation_mode = "not_xml"
    if p.suffix.lower() == ".xml":
        valid, err_msg, validation_mode = _validate_xml_content(relpath, content)
        if not valid:
            return _err(err_msg or "XML validation failed")

    existed = p.exists()
    backup_path: Optional[Path] = None
    if existed:
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        safe_rel = relpath.replace("/", "__").replace("\\", "__")
        backup_path = BACKUP_DIR / f"{int(time.time())}_{extension}__{safe_rel}"
        backup_path.write_text(p.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")

    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return _ok(
        {
            "extension": extension,
            "written": relpath,
            "backed_up": existed,
            "backup_path": str(backup_path) if backup_path else None,
            "validation": validation_mode,
        }
    )


@mcp.tool()
def request_reload(kind: Literal["ui_lua", "md_scripts"]) -> str:
    """Apply written mod changes.
    ui_lua     -> live: closes bridge cleanly and triggers X4 ReloadUI().
    md_scripts -> NOT live: returns explicit instructions to ask the player to
                  save and reload, then verify via read_debug_log / run_cue.
    """
    if kind == "ui_lua":
        return _forward(bridge.request("reload_ui", {}, timeout=5.0, retry_on_error=False))
    return _ok(
        {
            "live": False,
            "action_required": (
                "MD/XML scripts only apply on save+reload. Ask the player to save "
                "and reload when convenient, then verify with read_debug_log and run_cue."
            ),
        }
    )


if __name__ == "__main__":
    mcp.run(transport="http", host=X4_MCP_HOST, port=X4_MCP_PORT)
