"""Regression tests for community-inspired choice, reconnect and project-memory logic."""
from __future__ import annotations

import asyncio
from pathlib import Path
import queue
import tempfile
import unittest

import sys as _sys
import pathlib as _pl
_sys.path.insert(0, str(_pl.Path(__file__).resolve().parents[1] / "nyx"))

import context_memory
import live_preferences
import v2_stream


class UserChoiceTests(unittest.TestCase):
    def test_question_is_bounded_and_choices_are_unique(self):
        question, choices = v2_stream.normalize_user_question({
            "question": " Which app should I use? ",
            "choices": ["Browser", "Browser", "Desktop app", "Other", "Ignored"],
        })
        self.assertEqual(question, "Which app should I use?")
        self.assertEqual(choices, ["Browser", "Desktop app", "Other", "Ignored"])

    def test_invalid_or_ambiguous_choice_list_is_refused(self):
        for args in (
            {"question": "Pick", "choices": ["Only one"]},
            {"question": "", "choices": ["A", "B"]},
            {"question": "Pick", "choices": ["A", "a"]},
        ):
            with self.subTest(args=args), self.assertRaises(ValueError):
                v2_stream.normalize_user_question(args)

    def test_live_config_registers_question_tool(self):
        names = [item["name"] for item in v2_stream.stream_live_config("test")[
            "tools"][0]["function_declarations"]]
        self.assertIn("ask_user", names)
        self.assertIn("project_memory", names)

    def test_choice_wait_returns_only_a_listed_answer(self):
        answers: queue.Queue[str] = queue.Queue()
        answers.put("not in the list")
        answers.put("Browser")
        got = asyncio.run(v2_stream.wait_for_user_choice(
            ["Browser", "Desktop app"], timeout_s=1, answers=answers))
        self.assertEqual(got, "Browser")

    def test_choice_wait_can_be_cancelled(self):
        answers: queue.Queue[str] = queue.Queue()
        got = asyncio.run(v2_stream.wait_for_user_choice(
            ["Yes", "No"], timeout_s=1, cancelled=lambda: True, answers=answers))
        self.assertIsNone(got)

    def test_choice_wait_times_out_without_inventing_an_answer(self):
        answers: queue.Queue[str] = queue.Queue()
        got = asyncio.run(v2_stream.wait_for_user_choice(
            ["Yes", "No"], timeout_s=0, answers=answers))
        self.assertIsNone(got)


class ReconnectTests(unittest.TestCase):
    def test_reconnect_note_restates_original_goal_and_progress(self):
        note = v2_stream.reconnect_note({
            "goal": "Finish the spreadsheet and save it",
            "steps": ["opened Excel", "filled totals"],
            "checklist": [
                {"part": "fill totals", "state": "done"},
                {"part": "save the workbook", "state": "todo"},
            ],
        })
        self.assertIn("Finish the spreadsheet and save it", note)
        self.assertIn("opened Excel; filled totals", note)
        self.assertIn("save the workbook", note)
        self.assertIn("do not repeat completed actions", note)

    def test_reconnect_uses_fallback_when_snapshot_has_no_goal(self):
        note = v2_stream.reconnect_note({"steps": []}, "Original task")
        self.assertIn("Original task", note)


class ProjectMemoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "context.sqlite3"

    def test_project_facts_are_isolated_and_updated(self):
        context_memory.run("remember", "PEEPCASE", "api route", "The backend uses /api/v2.", self.db)
        context_memory.run("remember", "VYNAR", "api route", "The game server uses SpacetimeDB.", self.db)
        context_memory.run("remember", "PEEPCASE", "api route", "The public API starts at /api.", self.db)
        notes = context_memory.run("recall", "PEEPCASE", db_path=self.db)
        self.assertEqual(notes["items"], [{"key": "api route", "text": "The public API starts at /api."}])
        other = context_memory.run("recall", "VYNAR", db_path=self.db)
        self.assertEqual(other["items"][0]["text"], "The game server uses SpacetimeDB.")

    def test_forget_removes_only_the_named_fact(self):
        context_memory.run("remember", "Nyx", "voice", "Gemini Live is the voice path.", self.db)
        result = context_memory.run("forget", "Nyx", "voice", db_path=self.db)
        self.assertEqual(result["removed"], 1)
        self.assertEqual(context_memory.run("recall", "Nyx", db_path=self.db)["items"], [])

    def test_clear_removes_only_the_selected_project(self):
        context_memory.run("remember", "PEEPCASE", "route", "Use /api.", self.db)
        context_memory.run("remember", "VYNAR", "server", "Use SpacetimeDB.", self.db)
        cleared = context_memory.run("clear", "PEEPCASE", db_path=self.db)
        self.assertEqual(cleared["removed"], 1)
        self.assertEqual(context_memory.run("recall", "PEEPCASE", db_path=self.db)["items"], [])
        self.assertEqual(len(context_memory.run("recall", "VYNAR", db_path=self.db)["items"]), 1)

    def test_secret_like_values_are_rejected(self):
        with self.assertRaises(ValueError):
            context_memory.run("remember", "Nyx", "key", "GEMINI_API_KEY=very-secret-value", self.db)

    def test_project_names_cannot_escape_storage_scope(self):
        with self.assertRaises(ValueError):
            context_memory.run("remember", "../outside", "fact", "safe note", self.db)


class SteeringQueueTests(unittest.TestCase):
    def make_agent(self, maxsize: int = 2):
        agent = object.__new__(v2_stream.StreamAgent)
        agent._steer_queue = asyncio.Queue(maxsize=maxsize)
        return agent

    def test_queue_normalizes_whitespace_and_bounds_message(self):
        agent = self.make_agent()
        self.assertTrue(agent.queue_steer("  change\\n  the   chosen file  "))
        self.assertEqual(agent._steer_queue.get_nowait(), "change the chosen file")
        self.assertTrue(agent.queue_steer("x" * 2000))
        self.assertEqual(len(agent._steer_queue.get_nowait()), 1600)

    def test_queue_drops_empty_messages(self):
        agent = self.make_agent()
        self.assertFalse(agent.queue_steer("  \\n  "))
        self.assertTrue(agent._steer_queue.empty())

    def test_newest_updates_replace_oldest_when_queue_is_full(self):
        agent = self.make_agent(maxsize=2)
        self.assertTrue(agent.queue_steer("first"))
        self.assertTrue(agent.queue_steer("second"))
        self.assertTrue(agent.queue_steer("third"))
        self.assertEqual(agent._steer_queue.get_nowait(), "second")
        self.assertEqual(agent._steer_queue.get_nowait(), "third")


class LivePreferencesTests(unittest.TestCase):
    def test_mouse_speed_presets_and_numeric_limits(self):
        self.assertEqual(live_preferences.mouse_speed_factor("Slow"), 2.0)
        self.assertEqual(live_preferences.mouse_speed_factor("Normal"), 1.0)
        self.assertEqual(live_preferences.mouse_speed_factor("Fast"), 0.65)
        self.assertEqual(live_preferences.mouse_speed_factor("0.1"), 0.45)
        self.assertEqual(live_preferences.mouse_speed_factor("9"), 3.0)
        self.assertEqual(live_preferences.mouse_speed_factor("unexpected"), 1.0)

    def test_custom_instructions_are_bounded_and_read_from_explicit_path(self):
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / "custom_instructions.md"
            file.write_text("Prefer concise answers. Keep the desktop theme dark.", encoding="utf-8")
            self.assertEqual(
                live_preferences.load_custom_instructions(file),
                "Prefer concise answers. Keep the desktop theme dark.",
            )
            self.assertLessEqual(len(live_preferences.load_custom_instructions(file, limit=12)), 12)

    def test_custom_instructions_ignore_missing_and_oversized_files(self):
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / "missing.md"
            self.assertEqual(live_preferences.load_custom_instructions(file), "")
            file.write_text("x" * 17000, encoding="utf-8")
            self.assertEqual(live_preferences.load_custom_instructions(file), "")


if __name__ == "__main__":
    unittest.main()
