import json
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "nyx"))
import api_brain
import brains


class ContextCompactionTests(unittest.TestCase):
    def test_keeps_recent_tool_results_verbatim(self):
        messages = [{"role": "tool", "content": "x" * 2500} for _ in range(9)]
        api_brain.compact_context(messages)
        self.assertEqual(len(messages[-1]["content"]), 2500)
        self.assertIn("compacted", messages[0]["content"])
        self.assertLess(len(messages[0]["content"]), 1400)

    def test_keeps_assistant_tool_calls_structure(self):
        calls = [{"id": "call_1", "type": "function"}]
        messages = [{"role": "assistant", "content": "n" * 1000, "tool_calls": calls}] + [
            {"role": "tool", "content": "ok"} for _ in range(12)
        ]
        api_brain.compact_context(messages)
        self.assertEqual(messages[0]["tool_calls"], calls)
        self.assertLess(len(messages[0]["content"]), 750)


    def test_api_brains_remain_selectable_without_keys(self):
        names = brains.options()
        for name in ("Gemini API", "Grok API", "DeepSeek", "OpenAI", "OpenRouter"):
            self.assertIn(name, names)

    def test_standard_api_brains_use_saved_provider_keys_and_vision_models(self):
        config = json.loads((pathlib.Path(__file__).resolve().parents[1] / "nyx" / "brains.json").read_text(encoding="utf-8"))
        for name in ("Gemini API", "Grok API", "DeepSeek", "OpenAI", "OpenRouter"):
            cmd = config["drivers"][name]["cmd"]
            self.assertIn("--max-turns", cmd)
            self.assertEqual(cmd[cmd.index("--max-turns") + 1], "200")
        self.assertIn("GEMINI_API_KEY", " ".join(config["drivers"]["Gemini API"]["cmd"]))
        self.assertIn("gemini-2.5-flash", config["drivers"]["Gemini API"]["cmd"])
        self.assertIn("XAI_API_KEY", " ".join(config["drivers"]["Grok API"]["cmd"]))
        self.assertIn("grok-4-1-fast-reasoning", config["drivers"]["Grok API"]["cmd"])
        self.assertEqual(api_brain._CRED_MAP["XAI_API_KEY"], "Nyx/xAI")

    def test_frame_pruning_keeps_latest_frame_for_two_windows(self):
        messages = [
            api_brain.frame_msg("A1", "data:image/jpeg;base64,AAAA", "A"),
            api_brain.frame_msg("B1", "data:image/jpeg;base64,BBBB", "B"),
        ]
        api_brain.drop_old_frames(messages, "A")
        messages.append(api_brain.frame_msg("A2", "data:image/jpeg;base64,CCCC", "A"))
        self.assertEqual(messages[0]["content"], "(older frame removed)")
        self.assertIn("BBBB", messages[1]["content"][1]["image_url"]["url"])
        self.assertIn("CCCC", messages[2]["content"][1]["image_url"]["url"])


if __name__ == "__main__":
    unittest.main()
