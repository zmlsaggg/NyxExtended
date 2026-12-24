import sys as _sys, pathlib as _pl  # code lives in nyx/, benchmarks in bench/, tests in tests/
_sys.path[:0] = [str(_pl.Path(__file__).resolve().parents[1] / _d) for _d in ("nyx", "bench", "tests") if str(_pl.Path(__file__).resolve().parents[1] / _d) not in _sys.path]
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import model_policy as policy
import slip


class PolicyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "audit.jsonl"
        self.enterContext(patch.object(policy, "AUDIT", self.path))
        self.enterContext(patch.dict(os.environ, NYX_ALLOW_HYDROGEN="0"))

    def rows(self):
        return [json.loads(line) for line in self.path.read_text().splitlines()]


    def test_voice_provider_does_not_change_typed_task_provider(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = Path(directory) / "settings.json"
            settings.write_text(json.dumps({"voice_provider": "OpenAI Realtime"}), encoding="utf-8")
            with patch.object(policy, "SETTINGS", settings):
                self.assertEqual(policy.selected_provider("chat"), "google")
                self.assertEqual(policy.selected_provider("voice"), "openai")

    def test_gemini_key_uses_nyx_shared_credential_resolver(self):
        with patch.dict(os.environ, {}, clear=True):
            with patch("api_brain.find_api_key", side_effect=lambda name: {
                "GEMINI_API_KEY": "saved-gemini-key"
            }.get(name, "")) as resolver:
                self.assertEqual(policy.api_key("google"), "saved-gemini-key")
                resolver.assert_called_once_with("GEMINI_API_KEY")

    async def test_live_override_blocked_before_key_lookup(self):
        with patch("slip.gemini_key") as key, self.assertRaises(SystemExit):
            await slip.live(Mock(), SimpleNamespace(chat=True, model="gemini-3.6-flash"))
        key.assert_not_called()
        self.assertEqual(self.rows()[0]["event"], "blocked")

    async def test_hydrogen_opt_in_does_not_unlock_live(self):
        client = Mock()
        generate = client.models.generate_content = AsyncMock()
        with self.assertRaises(PermissionError):
            await policy.generate_hydrogen(client, contents="private", config={})
        generate.assert_not_awaited()
        with patch.dict(os.environ, NYX_ALLOW_HYDROGEN="1"):
            await policy.generate_hydrogen(client, contents="private", config={})
            with self.assertRaises(PermissionError):
                async with policy.connect(client, "chat", {}, model=policy.HYDROGEN):
                    self.fail("not allowed")
        client.live.connect.assert_not_called()
        generate.assert_awaited_once()
        self.assertNotIn("private", self.path.read_text())

    async def test_metadata_only_per_send(self):
        client = Mock()
        connection = client.live.connect.return_value = AsyncMock()
        raw = connection.__aenter__.return_value
        async with policy.connect(client, "voice", {"system_instruction": "private"}) as session:
            await session.send_realtime_input(audio={"data": b"private"})
            await session.send_realtime_input(video={"data": b"private"})
            await session.send_realtime_input(text="private")
            await session.send_client_content(turns="private")
            await session.send_tool_response(function_responses=["private"])
        raw.send_client_content.assert_awaited_once_with(turns="private")
        rows = self.rows()
        self.assertEqual([row["event"] for row in rows], [
            "connect", "connected", "send.audio", "send.video", "send.text",
            "send.turn", "send.tool_response", "ended"])
        self.assertEqual(len({row["session"] for row in rows}), 1)
        self.assertNotIn("private", self.path.read_text())
        self.assertTrue(all(row["model"] == policy.LIVE and row["purpose"] == "voice" for row in rows))

    async def test_no_unlogged_connection(self):
        client = Mock()
        with patch.object(policy, "AUDIT", self.path.parent), self.assertRaises(OSError):
            async with policy.connect(client, "arena", {}):
                self.fail("audit unavailable")
        client.live.connect.assert_not_called()
