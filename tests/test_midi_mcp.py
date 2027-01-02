"""Bundled Nyx MIDI Lab server: SMF write/read roundtrip, generation, MCP protocol."""
from __future__ import annotations

import json
import pathlib as _pl
import sys as _sys
import tempfile
import unittest
from pathlib import Path

_sys.path.insert(0, str(_pl.Path(__file__).resolve().parents[1] / "nyx"))

import midi_mcp


class VlqTests(unittest.TestCase):
    def test_vlq_roundtrip(self):
        for value in (0, 1, 127, 128, 480, 8192, 0x0FFFFFFF):
            encoded = midi_mcp._vlq(value)
            decoded, pos = midi_mcp._read_vlq(encoded, 0)
            self.assertEqual(decoded, value)
            self.assertEqual(pos, len(encoded))


class GenerateTests(unittest.TestCase):
    def test_generate_writes_parseable_multitrack_midi(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = midi_mcp.generate(
                {"prompt": "sad lofi beat", "style": "lofi", "key": "A",
                 "mode": "minor", "bars": 4, "output_name": "sad-lofi"},
                music_dir=Path(tmp))
            self.assertTrue(out["ok"], out)
            path = Path(tmp) / "sad-lofi.mid"
            self.assertTrue(path.exists())
            info = midi_mcp.inspect_midi(path)
            self.assertEqual(info["format"], 1)
            self.assertGreaterEqual(info["total_notes"], 40)
            self.assertGreaterEqual(len(info["tracks"]), 4)  # conductor + parts
            self.assertTrue(any(t["channels"] == [9] for t in info["tracks"]))  # drums

    def test_explicit_progression_is_used(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = midi_mcp.generate(
                {"progression": "Am F C G", "key": "A", "bars": 4, "parts": "chords"},
                music_dir=Path(tmp))
            self.assertTrue(out["ok"], out)
            self.assertEqual(out["chords"], ["Am", "F", "C", "G"])

    def test_generation_is_deterministic_for_same_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = midi_mcp.generate({"prompt": "epic boss fight", "style": "rock",
                                   "bars": 2, "output_name": "a"}, music_dir=Path(tmp))
            b = midi_mcp.generate({"prompt": "epic boss fight", "style": "rock",
                                   "bars": 2, "output_name": "b"}, music_dir=Path(tmp))
            self.assertEqual(a["seed"], b["seed"])
            self.assertEqual((Path(tmp) / "a.mid").read_bytes(),
                             (Path(tmp) / "b.mid").read_bytes())

    def test_output_name_is_clamped_into_music_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = midi_mcp.generate({"prompt": "x", "bars": 1,
                                     "output_name": "../../evil"}, music_dir=Path(tmp))
            self.assertTrue(out["ok"], out)
            self.assertEqual(Path(out["path"]).parent, Path(tmp))
            self.assertTrue(Path(out["path"]).name.startswith("evil"))


class AudioToMidiTests(unittest.TestCase):
    def test_missing_basic_pitch_is_an_actionable_error(self):
        import midi_mcp as m
        orig_which, orig_spec = m.shutil.which, m.importlib.util.find_spec
        m.shutil.which = lambda _name: None
        m.importlib.util.find_spec = lambda _name: None
        try:
            with tempfile.TemporaryDirectory() as tmp:
                audio = Path(tmp) / "melody.wav"
                audio.write_bytes(b"RIFFfake")
                got = m.audio_to_midi({"audio_path": str(audio)}, music_dir=Path(tmp))
            self.assertFalse(got["ok"])
            self.assertEqual(got["status"], "basic_pitch_missing")
            self.assertIn("basic-pitch", got["message"])
        finally:
            m.shutil.which, m.importlib.util.find_spec = orig_which, orig_spec


class McpProtocolTests(unittest.TestCase):
    def test_initialize_and_tools_list(self):
        resp = midi_mcp.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                        "params": {}})
        self.assertEqual(resp["result"]["serverInfo"]["name"], "nyx-midi-lab")
        resp = midi_mcp.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = {t["name"] for t in resp["result"]["tools"]}
        self.assertEqual(names, {"midi_generate", "midi_chords", "midi_inspect", "audio_to_midi"})

    def test_tools_call_generates_and_notification_is_silent(self):
        self.assertIsNone(midi_mcp.handle_message(
            {"jsonrpc": "2.0", "method": "notifications/initialized"}))
        # Point the default output at the repo results dir is NOT used in tests:
        # call through the internal tool with a temp music dir via _call_tool patch.
        import midi_mcp as m
        orig = m.generate
        seen = {}
        m.generate = lambda params, music_dir=None: (seen.update(params), orig(
            params, music_dir=Path(tempfile.mkdtemp())))[1]
        try:
            resp = m.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                     "params": {"name": "midi_generate",
                                                "arguments": {"prompt": "dreamy", "bars": 2}}})
        finally:
            m.generate = orig
        self.assertEqual(seen.get("prompt"), "dreamy")
        payload = json.loads(resp["result"]["content"][0]["text"])
        self.assertTrue(payload["ok"], payload)
        self.assertFalse(resp["result"]["isError"])

    def test_unknown_method_is_jsonrpc_error(self):
        resp = midi_mcp.handle_message({"jsonrpc": "2.0", "id": 9, "method": "nope"})
        self.assertEqual(resp["error"]["code"], -32601)


class RegistryMusicTests(unittest.TestCase):
    def test_shipped_registry_has_fl_studio_and_bundled_midi(self):
        import mcp_lazy
        entries = {e["id"]: e for e in mcp_lazy.load_registry()}
        self.assertIn("fl-studio", entries)
        self.assertTrue(entries["fl-studio"]["dangerous"])  # writes into a live DAW project
        self.assertIn("nyx-midi", entries)
        server = entries["nyx-midi"]["command"][-1]
        self.assertTrue((_pl.Path(__file__).resolve().parents[1] / server).exists())


if __name__ == "__main__":
    unittest.main()
