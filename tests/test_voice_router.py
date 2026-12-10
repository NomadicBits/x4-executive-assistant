"""Unit tests for the Unified Voice Router (Legion + Antigravity + Hybrid)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "voice_daemon"))

import backends  # noqa: E402
import x4_game_watcher  # noqa: E402


class TestHybridRouter(unittest.TestCase):
    def setUp(self) -> None:
        self.legion = MagicMock()
        self.legion.active_model.return_value = "nvidia/Llama-3.3-70B-Instruct-NVFP4"
        self.legion.ask.return_value = backends.TurnResult("legion:Llama-3.3", "You are in Argon Prime.", ["get_state_snapshot"])

        self.agy = MagicMock()
        self.agy.ask.return_value = backends.TurnResult("agy", "Checked debuglog, zero errors.", [])

        self.router = backends.HybridRouter(self.legion, self.agy, mode="hybrid")

    def test_hybrid_routes_tactical_to_legion_and_modding_to_agy(self) -> None:
        b1, p1 = self.router.choose_backend("What sector am I in and how many credits do I have?")
        self.assertEqual(b1, "legion")
        self.assertIn("sector", p1)

        b2, p2 = self.router.choose_backend("Check the debuglog and fix the lua mod script")
        self.assertEqual(b2, "agy")
        self.assertIn("debuglog", p2)

    def test_explicit_voice_prefixes_override_mode(self) -> None:
        self.router.mode = "legion"
        b, clean = self.router.choose_backend("Antigravity, summarize my current ship status")
        self.assertEqual(b, "agy")
        self.assertEqual(clean, "summarize my current ship status")

        self.router.mode = "agy"
        b2, clean2 = self.router.choose_backend("Hey Legion, dock my scout at the wharf")
        self.assertEqual(b2, "legion")
        self.assertEqual(clean2, "dock my scout at the wharf")

    def test_voice_mode_switch_commands(self) -> None:
        r1 = self.router.ask("Switch to Antigravity.")
        self.assertEqual(r1.backend, "router")
        self.assertEqual(self.router.mode, "agy")

        r2 = self.router.ask("switch to legion")
        self.assertEqual(self.router.mode, "legion")

        r3 = self.router.ask("use both")
        self.assertEqual(self.router.mode, "hybrid")

        r4 = self.router.ask("reset chat")
        self.assertEqual(r4.backend, "router")
        self.legion.reset.assert_called_once()
        self.agy.reset.assert_called_once()

    def test_extract_json_tool_call(self) -> None:
        tc = backends._extract_json_tool_call('```json\n{"tool": "get_state_snapshot", "arguments": {"detail": "minimal"}}\n```')
        self.assertIsNotNone(tc)
        assert tc is not None
        self.assertEqual(tc["tool"], "get_state_snapshot")
        self.assertEqual(tc["arguments"], {"detail": "minimal"})
        self.assertIsNone(backends._extract_json_tool_call("You are in Argon Prime with ten thousand credits."))

    def test_x4_game_watcher_cmdline_matching(self) -> None:
        self.assertTrue(
            x4_game_watcher.is_x4_cmdline(
                ["/path/to/reaper", "SteamLaunch", "AppId=392160", "--", "/path/to/X4 Foundations/testandlaunch"]
            )
        )
        self.assertTrue(x4_game_watcher.is_x4_cmdline(["./X4", "-logfile", "debuglog.txt"]))
        self.assertTrue(
            x4_game_watcher.is_x4_cmdline(["/home/user/.local/share/Steam/steamapps/common/X4 Foundations/X4"])
        )
        self.assertFalse(x4_game_watcher.is_x4_cmdline(["/usr/bin/python3", "/home/user/voice_daemon/x4_voice_daemon.py"]))
        self.assertFalse(x4_game_watcher.is_x4_cmdline(["/usr/bin/python3", "/home/user/mcp_server/x4_mcp_server.py"]))
        self.assertFalse(x4_game_watcher.is_x4_cmdline([]))


if __name__ == "__main__":
    unittest.main()
