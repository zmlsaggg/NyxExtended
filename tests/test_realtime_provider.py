import sys
import pathlib
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "nyx"))

import realtime_provider as rp
import model_policy


class RealtimeProviderTests(unittest.TestCase):
    def test_openai_session_contains_tools_and_voice_config(self):
        cfg = {
            "system_instruction": "Act safely.",
            "tools": [{"function_declarations": [{
                "name": "act", "description": "Do work",
                "parameters": {"type": "object", "properties": {"actions": {"type": "array"}}},
            }]}],
            "speech_config": {"voice_config": {"prebuilt_voice_config": {"voice_name": "cedar"}}},
        }
        event = rp.build_session_update("openai", cfg)
        session = event["session"]
        self.assertEqual(session["instructions"], "Act safely.")
        self.assertEqual(session["audio"]["output"]["voice"], "cedar")
        self.assertEqual(session["tools"][0]["name"], "act")
        self.assertEqual(session["tools"][0]["type"], "function")
        self.assertEqual(session["audio"]["input"]["transcription"]["model"], "gpt-realtime-whisper")

    def test_google_schema_types_are_normalized(self):
        schema = {"type": "OBJECT", "properties": {
            "actions": {"type": "ARRAY", "items": {"type": "STRING"}},
            "enabled": {"type": "BOOLEAN"},
        }}
        normalized = rp._openai_schema(schema)
        self.assertEqual(normalized["type"], "object")
        self.assertEqual(normalized["properties"]["actions"]["items"]["type"], "string")
        self.assertEqual(normalized["properties"]["enabled"]["type"], "boolean")

    def test_xai_defaults_to_eve_and_grok_voice(self):
        event = rp.build_session_update("xai", {"system_instruction": "Hi"})
        session = event["session"]
        self.assertEqual(rp.PROVIDERS["xai"]["model"], "grok-voice-latest")
        # xAI Realtime expects the voice at session level, not under audio.output.
        self.assertEqual(session["voice"], "eve")
        self.assertEqual(session["turn_detection"]["type"], "server_vad")
        self.assertNotIn("turn_detection", session["audio"]["input"])

    def test_audio_resampling_preserves_pcm16(self):
        import numpy as np
        source = np.array([0, 1000, -1000, 0], dtype=np.int16).tobytes()
        converted = rp._pcm16_resample(source, 16000, 24000)
        self.assertEqual(len(converted), 12)
        self.assertEqual(rp._pcm16_resample(source, 24000, 24000), source)

    def test_provider_setting_aliases(self):
        with tempfile.TemporaryDirectory() as d:
            settings = pathlib.Path(d) / "settings.json"
            with patch.object(model_policy, "SETTINGS", settings):
                settings.write_text('{"voice_provider":"OpenAI Realtime"}', encoding="utf-8")
                self.assertEqual(model_policy.selected_provider(), "openai")
                settings.write_text('{"voice_provider":"Grok Voice"}', encoding="utf-8")
                self.assertEqual(model_policy.selected_provider(), "xai")
                settings.write_text('{"voice_provider":"Gemini Live"}', encoding="utf-8")
                self.assertEqual(model_policy.selected_provider(), "google")

    def test_provider_model_allowlist(self):
        model_policy.authorize("gpt-realtime-2.1", "voice")
        model_policy.authorize("grok-voice-latest", "chat")
        with self.assertRaises(PermissionError):
            model_policy.authorize("arbitrary-model", "voice")


if __name__ == "__main__":
    unittest.main()
