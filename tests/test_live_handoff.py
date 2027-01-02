"""Gemini Live handoff helpers: resumption handle, go_away, SAFETY vs transient."""
from __future__ import annotations

import pathlib as _pl
import sys as _sys
import unittest
from types import SimpleNamespace

_sys.path.insert(0, str(_pl.Path(__file__).resolve().parents[1] / "nyx"))

import live_handoff as h


class ResumptionHandleTests(unittest.TestCase):
    def test_object_style_message(self):
        msg = SimpleNamespace(session_resumption_update=SimpleNamespace(
            resumable=True, handle="handle-1"))
        self.assertEqual(h.resumption_handle(msg), "handle-1")

    def test_dict_and_camel_case_wire_keys(self):
        msg = {"sessionResumptionUpdate": {"resumable": True, "handle": "h2"}}
        self.assertEqual(h.resumption_handle(msg), "h2")

    def test_non_resumable_or_missing_handle_is_none(self):
        msg = {"session_resumption_update": {"resumable": False, "handle": "x"}}
        self.assertIsNone(h.resumption_handle(msg))
        self.assertIsNone(h.resumption_handle(SimpleNamespace(server_content=None)))
        self.assertIsNone(h.resumption_handle(None))


class GoAwayTests(unittest.TestCase):
    def test_go_away_detected_on_message_and_server_content(self):
        self.assertEqual(h.go_away({"go_away": {"time_left": "45s"}}), "45s")
        msg = SimpleNamespace(server_content=SimpleNamespace(
            go_away=SimpleNamespace(time_left="1m")))
        self.assertEqual(h.go_away(msg), "1m")

    def test_reconnect_only_between_steps(self):
        self.assertTrue(h.should_reconnect_after_go_away(busy=False, open_call=False))
        self.assertFalse(h.should_reconnect_after_go_away(busy=True, open_call=False))
        self.assertFalse(h.should_reconnect_after_go_away(busy=False, open_call=True))


class FinishReasonTests(unittest.TestCase):
    def test_safety_finish_is_a_refusal_not_a_disconnect(self):
        msg = SimpleNamespace(server_content=SimpleNamespace(finish_reason="SAFETY"))
        self.assertTrue(h.is_safety_refusal(msg))
        self.assertEqual(h.finish_reason(msg), "SAFETY")
        self.assertFalse(h.is_transient_disconnect(ConnectionError("SAFETY")))

    def test_transient_disconnects_reconnect(self):
        for text in ("1011 high demand", "websocket connection closed 1006",
                     "go_away: server ending session", "503 UNAVAILABLE"):
            self.assertTrue(h.is_transient_disconnect(text), text)
        self.assertFalse(h.is_transient_disconnect("invalid api key"))


class ReconnectNoteTests(unittest.TestCase):
    def test_interrupted_step_is_redone_not_the_task(self):
        note = h.reconnect_step_note("act click 500 300", done_steps=["opened the app"])
        self.assertIn("act click 500 300", note)
        self.assertIn("redo only that step", note)
        self.assertIn("opened the app", note)
        self.assertIn("do not repeat completed actions", note)

    def test_no_interrupted_step_means_plain_continue(self):
        self.assertEqual(h.reconnect_step_note(""), "")


if __name__ == "__main__":
    unittest.main()
