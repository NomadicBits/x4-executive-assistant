"""Automated unit and mock-socket integration tests for x4_mcp_server.py and agent_bridge."""

from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from xml.etree import ElementTree

import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "mcp_server"))

import x4_mcp_server as srv  # noqa: E402


class MockX4BridgeServer:
    """Lightweight mock TCP JSON-lines server simulating X4 agent_bridge."""

    def __init__(self, in_combat: bool = False, emit_event_before_reply: bool = False):
        self.in_combat = in_combat
        self.emit_event_before_reply = emit_event_before_reply
        self.received_ops: list[dict] = []
        self._stop = threading.Event()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.sock.listen(4)
        self.sock.settimeout(0.2)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_client, args=(conn,), daemon=True).start()

    def _handle_client(self, conn: socket.socket) -> None:
        conn.settimeout(0.5)
        buf = bytearray()
        try:
            while not self._stop.is_set():
                try:
                    chunk = conn.recv(4096)
                except socket.timeout:
                    continue
                if not chunk:
                    break
                buf.extend(chunk)
                while b"\n" in buf:
                    nl = buf.index(b"\n")
                    raw = bytes(buf[:nl]).decode("utf-8")
                    del buf[: nl + 1]
                    req = json.loads(raw)
                    self.received_ops.append(req)
                    out_lines = []
                    if self.emit_event_before_reply:
                        out_lines.append(
                            json.dumps(
                                {
                                    "event": "alert",
                                    "code": "ship_attacked",
                                    "message": "Miner Alpha under fire",
                                }
                            )
                        )
                    op = req["op"]
                    if op == "snapshot":
                        resp = {
                            "id": req["id"],
                            "ok": True,
                            "data": {
                                "sector": "Argon Prime",
                                "credits": 2500000,
                                "in_combat": self.in_combat,
                            },
                        }
                    elif op == "fail_op":
                        resp = {"id": req["id"], "ok": False, "error": "simulated in-game error"}
                    else:
                        resp = {
                            "id": req["id"],
                            "ok": True,
                            "data": {"echo_op": op, "params": req["params"]},
                        }
                    out_lines.append(json.dumps(resp))
                    # Send multiple lines in a single TCP segment to test persistent framing buffer
                    conn.sendall(("\n".join(out_lines) + "\n").encode("utf-8"))
        finally:
            conn.close()

    def close(self) -> None:
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass


class TestX4MCPServer(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.ext_dir = Path(self.tmpdir.name) / "extensions"
        (self.ext_dir / "agent_bridge" / "md").mkdir(parents=True)
        (self.ext_dir / "other_mod").mkdir(parents=True)
        self.backup_dir = Path(self.tmpdir.name) / "backups"
        self.log_path = Path(self.tmpdir.name) / "debuglog.txt"
        self.log_path.write_text(
            "[General] X4 started\n[AgentBridge] Listening on 127.0.0.1:9000\n[ERROR] sample err\n",
            encoding="utf-8",
        )

        self.mock = MockX4BridgeServer(in_combat=False, emit_event_before_reply=True)
        srv.bridge = srv.BridgeClient(host="127.0.0.1", port=self.mock.port)
        srv.guard = srv.ConfirmationGuard(ttl=60.0)
        srv.X4_EXTENSIONS_DIR = self.ext_dir
        srv.BACKUP_DIR = self.backup_dir
        srv.X4_DEBUG_LOG_OVERRIDE = str(self.log_path)

    def tearDown(self) -> None:
        srv.bridge._disconnect()
        self.mock.close()
        self.tmpdir.cleanup()

    def test_framing_skips_unsolicited_events_and_preserves_rpc(self) -> None:
        res1 = json.loads(srv.ping_bridge())
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["data"]["echo_op"], "ping")
        self.assertIn("rtt_ms", res1["data"])
        self.assertGreaterEqual(len(srv.bridge.recent_events), 1)
        self.assertEqual(srv.bridge.recent_events[0]["event"], "alert")

        # Second call on the same persistent connection must succeed cleanly
        res2 = json.loads(srv.get_state_snapshot("minimal"))
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["data"]["sector"], "Argon Prime")

    def test_connection_errors_are_not_double_wrapped(self) -> None:
        srv.bridge = srv.BridgeClient(host="127.0.0.1", port=1)
        res = json.loads(srv.get_state_snapshot("minimal"))
        self.assertFalse(res["ok"])
        self.assertIn("error", res)
        self.assertNotIn("data", res)

    def test_destructive_order_requires_confirm_token(self) -> None:
        first = json.loads(srv.issue_ship_order("SHP-1", srv.ShipOrder.scrap))
        self.assertFalse(first["ok"])
        self.assertTrue(first["requires_confirmation"])
        token = first["confirm_token"]

        # Wrong token rejected
        bad = json.loads(
            srv.issue_ship_order("SHP-1", srv.ShipOrder.scrap, confirm_token="deadbe")
        )
        self.assertFalse(bad["ok"])

        # Valid token succeeds
        ok = json.loads(
            srv.issue_ship_order("SHP-1", srv.ShipOrder.scrap, confirm_token=token)
        )
        self.assertTrue(ok["ok"])

        # Token cannot be reused
        reused = json.loads(
            srv.issue_ship_order("SHP-1", srv.ShipOrder.scrap, confirm_token=token)
        )
        self.assertFalse(reused["ok"])

    def test_fleet_batch_and_rolling_window_guard(self) -> None:
        # 6 ships in one batch requires confirmation
        res = json.loads(
            srv.issue_fleet_order(
                [f"S{i}" for i in range(6)],
                srv.ShipOrder.move_to,
                {"sector": "Argon Prime"},
            )
        )
        self.assertFalse(res["ok"])
        self.assertTrue(res["requires_confirmation"])

        # 5 individual ships pass, 6th triggers cumulative guard
        for i in range(5):
            r = json.loads(
                srv.issue_ship_order(
                    f"IND-{i}", srv.ShipOrder.move_to, {"sector": "Argon Prime"}
                )
            )
            self.assertTrue(r["ok"])
        sixth = json.loads(
            srv.issue_ship_order(
                "IND-5", srv.ShipOrder.move_to, {"sector": "Argon Prime"}
            )
        )
        self.assertFalse(sixth["ok"])
        self.assertTrue(sixth["requires_confirmation"])

    def test_attack_neutral_and_high_spend_guards(self) -> None:
        atk = json.loads(
            srv.issue_ship_order(
                "MIL-1",
                srv.ShipOrder.attack,
                {"target_id": "ARG-WHARF", "target_relation": "neutral"},
            )
        )
        self.assertTrue(atk["requires_confirmation"])

        trade = json.loads(
            srv.issue_ship_order(
                "TRD-1",
                srv.ShipOrder.trade_run,
                {"ware": "claytronics", "amount": 1000, "estimated_cost": 1_500_000},
            )
        )
        self.assertTrue(trade["requires_confirmation"])

    def test_autopilot_blocked_in_combat_until_confirmed(self) -> None:
        self.mock.in_combat = True
        blocked = json.loads(srv.set_player_autopilot("Argon Prime"))
        self.assertFalse(blocked["ok"])
        self.assertTrue(blocked["requires_confirmation"])

        allowed = json.loads(
            srv.set_player_autopilot("Argon Prime", confirm_token=blocked["confirm_token"])
        )
        self.assertTrue(allowed["ok"])

    def test_missions_and_mission_autopilot_forwarding(self) -> None:
        missions_res = json.loads(srv.get_missions())
        self.assertTrue(missions_res["ok"])
        self.assertEqual(missions_res["data"]["echo_op"], "missions")

        ap_res = json.loads(srv.set_player_autopilot("mission"))
        self.assertTrue(ap_res["ok"])
        self.assertEqual(ap_res["data"]["echo_op"], "autopilot")
        self.assertEqual(ap_res["data"]["params"]["destination"], "mission")

    def test_mod_file_lock_backup_and_xml_validation(self) -> None:
        # External extension blocked by default
        ext_blocked = json.loads(
            srv.write_mod_file("other_mod", "test.xml", "<root/>")
        )
        self.assertFalse(ext_blocked["ok"])

        # External extension with allow_external requires confirm_token
        ext_chal = json.loads(
            srv.write_mod_file("other_mod", "test.xml", "<root/>", allow_external=True)
        )
        self.assertTrue(ext_chal["requires_confirmation"])

        # Malformed XML rejected
        bad_xml = json.loads(
            srv.write_mod_file("agent_bridge", "md/bad.xml", "<mdscript><unclosed></mdscript>")
        )
        self.assertFalse(bad_xml["ok"])

        # First write reports backed_up=False; second write reports backed_up=True and creates backup
        w1 = json.loads(
            srv.write_mod_file("agent_bridge", "md/sample.xml", "<mdscript name='T'/>")
        )
        self.assertTrue(w1["ok"])
        self.assertFalse(w1["data"]["backed_up"])

        w2 = json.loads(
            srv.write_mod_file("agent_bridge", "md/sample.xml", "<mdscript name='T2'/>")
        )
        self.assertTrue(w2["ok"])
        self.assertTrue(w2["data"]["backed_up"])
        self.assertTrue(Path(w2["data"]["backup_path"]).is_file())

        # Missing file read returns structured error instead of raising
        missing = json.loads(srv.read_mod_file("agent_bridge", "md/does_not_exist.xml"))
        self.assertFalse(missing["ok"])

    def test_read_debug_log(self) -> None:
        res = json.loads(srv.read_debug_log(last_n=10, filter_text="AgentBridge"))
        self.assertTrue(res["ok"])
        self.assertEqual(res["data"]["total_matched"], 1)
        self.assertIn("127.0.0.1:9000", res["data"]["lines"][0])

    def test_agent_bridge_extension_xml_files_are_well_formed(self) -> None:
        ext_root = REPO_ROOT / "extensions" / "agent_bridge"
        xml_files = list(ext_root.rglob("*.xml"))
        self.assertGreaterEqual(len(xml_files), 3)
        for xf in xml_files:
            ElementTree.parse(xf)

    def test_pack1_order_normalization_and_subordinate_assignment_guards(self) -> None:
        # Order alias normalization (dock_at -> dock, target extracted from station_name)
        o_res = json.loads(
            srv.issue_ship_order("SHP-1", srv.ShipOrder.dock_at, {"station_name": "Hull Parts Alpha"})
        )
        self.assertTrue(o_res["ok"])
        self.assertEqual(o_res["data"]["params"]["order"], "dock")
        self.assertEqual(o_res["data"]["params"]["target"], "Hull Parts Alpha")

        # Single subordinate assignment executes immediately
        a1 = json.loads(
            srv.assign_subordinate("MNR-1", srv.SubordinateAssignment.mining, commander_name="Hull Parts Alpha")
        )
        self.assertTrue(a1["ok"])
        self.assertEqual(a1["data"]["echo_op"], "assign_subordinate")
        self.assertEqual(a1["data"]["params"]["assignment"], "mining")

        # Batch assignment of 6 ships requires confirm_token, then succeeds on replay
        six = [f"MNR-{i}" for i in range(10, 16)]
        chal = json.loads(
            srv.assign_fleet_subordinates(six, srv.SubordinateAssignment.mining, commander_id="99999")
        )
        self.assertFalse(chal["ok"])
        self.assertTrue(chal["requires_confirmation"])

        ok_batch = json.loads(
            srv.assign_fleet_subordinates(
                six,
                srv.SubordinateAssignment.mining,
                commander_id="99999",
                confirm_token=chal["confirm_token"],
            )
        )
        self.assertTrue(ok_batch["ok"])
        self.assertEqual(len(ok_batch["data"]["results"]), 6)

    def test_pack2_stations_audit_economy_and_budget_guard(self) -> None:
        h = json.loads(srv.get_fleet_hierarchy())
        self.assertTrue(h["ok"])
        self.assertEqual(h["data"]["echo_op"], "fleet_hierarchy")

        st_list = json.loads(srv.get_player_stations(sector="Argon Prime"))
        self.assertTrue(st_list["ok"])
        self.assertEqual(st_list["data"]["echo_op"], "stations")

        st_one = json.loads(srv.get_station_info(station_name="Hull Parts"))
        self.assertTrue(st_one["ok"])
        self.assertEqual(st_one["data"]["params"]["station_name"], "Hull Parts")

        audit = json.loads(srv.audit_empire_logistics())
        self.assertTrue(audit["ok"])
        self.assertEqual(audit["data"]["echo_op"], "logistics_audit")

        econ = json.loads(srv.query_economy("hullparts", scope="known_space"))
        self.assertTrue(econ["ok"])
        self.assertEqual(econ["data"]["params"]["scope"], "galaxy")

        # Budget transfer <= 1M Cr executes immediately
        b_small = json.loads(srv.transfer_station_budget(500_000, station_name="Hull Parts"))
        self.assertTrue(b_small["ok"])
        self.assertEqual(b_small["data"]["echo_op"], "station_budget")

        # Budget transfer > 1M Cr requires confirm_token
        b_big = json.loads(srv.transfer_station_budget(2_500_000, station_name="Hull Parts"))
        self.assertFalse(b_big["ok"])
        self.assertTrue(b_big["requires_confirmation"])

        b_big_ok = json.loads(
            srv.transfer_station_budget(
                2_500_000,
                station_name="Hull Parts",
                confirm_token=b_big["confirm_token"],
            )
        )
        self.assertTrue(b_big_ok["ok"])


if __name__ == "__main__":
    unittest.main()
