import unittest
from unittest.mock import patch

from nyx import no_api_browser


class NoApiBrowserModeTests(unittest.TestCase):
    def test_auto_uses_browser_only_without_any_api_key(self):
        with patch.object(no_api_browser, "any_api_key_configured", return_value=False):
            self.assertTrue(no_api_browser.no_api_enabled({"no_api_mode": "auto"}))
        with patch.object(no_api_browser, "any_api_key_configured", return_value=True):
            self.assertFalse(no_api_browser.no_api_enabled({"no_api_mode": "auto"}))

    def test_manual_modes_override_api_key_presence(self):
        with patch.object(no_api_browser, "any_api_key_configured", return_value=True):
            self.assertTrue(no_api_browser.no_api_enabled({"no_api_mode": "on"}))
            self.assertFalse(no_api_browser.no_api_enabled({"no_api_mode": "off"}))

    def test_unknown_mode_falls_back_to_auto(self):
        with patch.object(no_api_browser, "any_api_key_configured", return_value=False):
            self.assertTrue(no_api_browser.no_api_enabled({"no_api_mode": "unknown"}))

    def test_playground_selection_has_safe_default(self):
        self.assertEqual(no_api_browser.selected_site({"no_api_site": "Qwen"}), "Qwen")
        self.assertEqual(no_api_browser.selected_site({"no_api_site": "not-a-site"}), "DeepSeek")

    def test_sensitive_screen_fields_are_removed_or_redacted(self):
        value = no_api_browser._sanitize_screen(
            "button: Continue\nEdit: password = hunter2\nEdit: user@example.com\nCard: 4111 1111 1111 1111"
        )
        self.assertNotIn("hunter2", value)
        self.assertNotIn("user@example.com", value)
        self.assertNotIn("4111 1111 1111 1111", value)
        self.assertIn("Continue", value)

    def test_observation_parser_keeps_outer_screen_json(self):
        import json
        payload = {
            "visible_controls": "Edit: Search",
            "screen_text_now": 'Example output: {"reply":"not an observation","done":false}',
        }
        parsed = no_api_browser._observation(json.dumps(payload))
        self.assertEqual(parsed["visible_controls"], "Edit: Search")
        self.assertIn("not an observation", parsed["screen_text_now"])

    def test_response_parser_ignores_json_schema_example(self):
        schema = '{"reply":"short Russian status or final answer","actions":[{"op":"click","target_label":"exact visible control"}],"done":false}'
        self.assertIsNone(no_api_browser._decode_json_object(schema, require_done=True))

    def test_response_parser_accepts_new_done_object(self):
        output = '{"reply":"Готово","actions":[],"done":true}'
        parsed = no_api_browser._decode_json_object(output, require_done=True)
        self.assertEqual(parsed["reply"], "Готово")


if __name__ == "__main__":
    unittest.main()
