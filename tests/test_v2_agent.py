"""Offline unit tests for v2_agent.py (closed-loop self-correcting V2 agent, zero API calls)."""
from __future__ import annotations
import sys as _sys, pathlib as _pl  # code lives in nyx/, benchmarks in bench/, tests in tests/
_sys.path[:0] = [str(_pl.Path(__file__).resolve().parents[1] / _d) for _d in ("nyx", "bench", "tests") if str(_pl.Path(__file__).resolve().parents[1] / _d) not in _sys.path]
import os
import unittest.mock

import asyncio
import io
import threading
import types
import unittest

from PIL import Image

from live_perception import ControlCandidate
from os_events import SceneBus
from v2_agent import ClosedLoopAgent, agent_live_config
from v2_runtime import DisplayDesk


def _ns(**kwargs):
    return types.SimpleNamespace(**kwargs)


def _blank_jpeg(w: int = 400, h: int = 300) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (255, 255, 255)).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


class ScriptedLiveSession:
    def __init__(self, turns: list[list[object]]) -> None:
        self._turns = list(turns)
        self._idx = 0
        self.prompts: list[str] = []

    async def send_client_content(self, *, turns, turn_complete=True):
        texts = [p["text"] for p in turns.get("parts", []) if "text" in p]
        self.prompts.append(" ".join(texts))

    async def send_tool_response(self, *, function_responses):
        pass

    async def receive(self):
        if self._idx >= len(self._turns):
            return
        msgs = self._turns[self._idx]
        self._idx += 1
        for m in msgs:
            yield m


class ResolveTests(unittest.TestCase):
    def test_click_goes_beside_a_popup(self) -> None:
        from bg_input import beside_popup
        # The Reddit sign-in of 12-24, as pixels of its picture: the bubble with its shadow over the Password box.
        box, bubble, eye = (504, 469, 872, 525), (603, 430, 881, 508), (832, 484, 856, 508)
        x, y = beside_popup((688, 497), box, [bubble], [eye])
        self.assertTrue(504 < x < 872 and 469 < y < 525)
        self.assertFalse(603 <= x < 881 and 430 <= y < 508)
        self.assertEqual(beside_popup((688, 497), box, []), (688, 497))                          # nothing open
        self.assertEqual(beside_popup((740, 470), (620, 450, 864, 492), [bubble]), (740, 470))   # the bubble's own entry
        self.assertEqual(beside_popup((688, 497), box, [(0, 0, 1900, 1900)]), (688, 497))        # no free spot

    def test_keys_leave_the_users_own_cursor_alone(self) -> None:
        import v2_agent
        from unittest import mock
        for cls, moves in (("Chrome_WidgetWin_1", False), ("Notepad", False), ("GHOST_WindowClass", True)):
            with mock.patch("win32gui.GetClassName", return_value=cls):
                self.assertEqual(v2_agent._keys_follow_pointer(1), moves)

    def test_closest_label(self) -> None:
        from v2_agent import closest_label

        class C:
            def __init__(self, label):
                self.label, self.enabled = label, True
        cs = [C("LISA - SAWADIKA (Official Music Video)"), C("Search"), C("Darude - Sandstorm"), C("Sand")]
        self.assertEqual(closest_label("Lisa Sawadika official video", cs).label, cs[0].label)
        self.assertIsNone(closest_label("Play", cs))                    # no shared word
        self.assertIsNone(closest_label("pause video now please", cs))  # covers too little
        two = [C("Add to cart Aula F75 black"), C("Add to cart Aula F75 white")]
        self.assertIsNone(closest_label("Add to cart Aula F75", two))   # no clear winner


class TestClosedLoopAgent(unittest.TestCase):
    def test_agent_live_config_schema_valid(self) -> None:
        from google.genai import types as genai_types

        cfg = agent_live_config()
        decls = cfg["tools"][0]["function_declarations"]
        names = [d["name"] for d in decls]
        self.assertEqual(names, ["act", "done"])
        parsed = genai_types.LiveConnectConfig(
            **{k: v for k, v in cfg.items() if k != "http_options"}
        )
        self.assertEqual(str(parsed.media_resolution), "MediaResolution.MEDIA_RESOLUTION_MEDIUM")

    def test_closed_loop_self_corrects_paint_workflow_and_calls_done(self) -> None:
        jpeg = _blank_jpeg(400, 300)
        bus = SceneBus()
        bus.set_capturing(True)

        # Turn 1: click Pencil (no_evidence first try), Turn 2: self-correct + click Red,
        # Turn 3: drag stroke across canvas, Turn 4: done!
        session = ScriptedLiveSession([
            [
                _ns(
                    server_content=None,
                    tool_call=_ns(function_calls=[_ns(id="t1", name="act", args={"op": "click", "x": 100, "y": 100, "target_label": "Pencil"})]),
                    usage_metadata=_ns(total_token_count=300),
                ),
            ],
            [
                _ns(
                    server_content=None,
                    tool_call=_ns(function_calls=[_ns(id="t2", name="act", args={"op": "click", "x": 200, "y": 100, "target_label": "Red"})]),
                    usage_metadata=_ns(total_token_count=280),
                ),
            ],
            [
                _ns(
                    server_content=None,
                    tool_call=_ns(function_calls=[_ns(id="t3", name="act", args={"op": "drag", "x": 250, "y": 500, "x2": 750, "y2": 500, "target_label": ""})]),
                    usage_metadata=_ns(total_token_count=290),
                ),
            ],
            [
                _ns(
                    server_content=None,
                    tool_call=_ns(function_calls=[_ns(id="t4", name="done", args={"summary": "Drew a red horizontal line in Paint."})]),
                    usage_metadata=_ns(total_token_count=120),
                ),
            ],
        ])

        routed = []
        drawn = []

        class FakePointer:
            fake_child = 101

            def route(self, op, point, child, *, native=False, label=None, linger=None):
                routed.append((op, point))

        def fake_ink(path, _check, _stop):
            drawn.append(list(path))

        desk = DisplayDesk(
            (0, 0, 400, 300),
            execute=True,
            virtual_pointer=True,
            pointer=FakePointer(),
            ink_draw=fake_ink,
        )
        desk.frame = lambda: jpeg  # type: ignore[method-assign]
        desk.names_at = lambda _pt: None  # type: ignore[method-assign]
        desk.gap_at = lambda _pt: False  # type: ignore[method-assign]
        orig_run = desk.run
        call_count = 0

        def run_with_paint_behavior(actions):
            nonlocal call_count
            call_count += 1
            res = orig_run(actions)
            if call_count == 1:
                # Turn 1: Paint canvas repaints elsewhere (strict_scene=False must NOT freeze!)
                # and no evidence in clicked region -> agent self-corrects on Turn 2
                bus.feed_dirty([(300, 200, 380, 280)])
            else:
                # Turns 2 & 3: real visual evidence arrives in target region
                t = threading.Timer(0.005, lambda: bus.feed_dirty([(60, 20, 320, 200)]))
                t.daemon = True
                t.start()
            return res

        desk.run = run_with_paint_behavior  # type: ignore[method-assign]

        agent = ClosedLoopAgent(
            session,
            desk,
            bus=bus,
            evidence_timeout_ms=60.0,
        )
        outcome = asyncio.run(agent.run_task("Draw a red line in Paint", max_steps=6))
        self.assertEqual(outcome.status, "unverified")
        self.assertNotIn("red", outcome.summary.lower())
        self.assertEqual(len(outcome.turns), 4)
        self.assertEqual(len(routed), 2)
        self.assertEqual(len(drawn), 1)
        # Turn 2 prompt included feedback from Turn 1 so Gemini could self-correct
        self.assertIn("Previous turn:", session.prompts[1])
        self.assertEqual(outcome.total_tokens, 300 + 280 + 290 + 120)

    def test_commit_barrier_blocks_destructive_action(self) -> None:
        jpeg = _blank_jpeg(400, 300)
        bus = SceneBus()
        session = ScriptedLiveSession([
            [
                _ns(
                    server_content=None,
                    tool_call=_ns(function_calls=[_ns(id="d1", name="act", args={"op": "click", "x": 500, "y": 500, "target_label": "Delete", "commit_barrier": True})]),
                    usage_metadata=_ns(total_token_count=200),
                ),
            ]
        ])
        desk = DisplayDesk((0, 0, 400, 300), execute=True, send=lambda ev: len(ev))
        desk.frame = lambda: jpeg  # type: ignore[method-assign]
        desk.names_at = lambda _pt: None  # type: ignore[method-assign]
        desk.gap_at = lambda _pt: False  # type: ignore[method-assign]
        agent = ClosedLoopAgent(session, desk, bus=bus)
        outcome = asyncio.run(agent.run_task("Delete file"))
        self.assertEqual(outcome.status, "commit_barrier")
        self.assertEqual(desk.sent, [])

    def test_user_override_halts_immediately(self) -> None:
        jpeg = _blank_jpeg(400, 300)
        bus = SceneBus()

        class HaltingSession(ScriptedLiveSession):
            async def receive(self):
                bus.halt("user_override")
                async for m in super().receive():
                    yield m

        session = HaltingSession([
            [
                _ns(
                    server_content=None,
                    tool_call=_ns(function_calls=[_ns(id="h1", name="act", args={"op": "click", "x": 500, "y": 500, "target_label": "OK"})]),
                    usage_metadata=_ns(total_token_count=200),
                ),
            ]
        ])
        desk = DisplayDesk((0, 0, 400, 300), execute=True, send=lambda ev: len(ev))
        desk.frame = lambda: jpeg  # type: ignore[method-assign]
        desk.names_at = lambda _pt: None  # type: ignore[method-assign]
        desk.gap_at = lambda _pt: False  # type: ignore[method-assign]
        agent = ClosedLoopAgent(session, desk, bus=bus)
        outcome = asyncio.run(agent.run_task("Click OK", max_steps=2))
        self.assertEqual(desk.sent, [])

    def test_label_mismatch_refuses_and_reobserves_without_clicking(self) -> None:
        jpeg = _blank_jpeg(400, 300)
        bus = SceneBus()
        bus.set_capturing(True)

        # Turn 1: model aims for "Folder" at x=100 (where "Documents" actually sits) -> MUST refuse!
        # Turn 2: model self-corrects to x=300 (where "Folder" actually sits) -> clicks & succeeds!
        # Turn 3: done.
        session = ScriptedLiveSession([
            [
                _ns(
                    server_content=None,
                    tool_call=_ns(function_calls=[_ns(id="m1", name="act", args={"op": "click", "x": 100, "y": 500, "target_label": "Folder"})]),
                    usage_metadata=_ns(total_token_count=250),
                ),
            ],
            [
                _ns(
                    server_content=None,
                    tool_call=_ns(function_calls=[_ns(id="m2", name="act", args={"op": "click", "x": 750, "y": 500, "target_label": "Folder"})]),
                    usage_metadata=_ns(total_token_count=240),
                ),
            ],
            [
                _ns(
                    server_content=None,
                    tool_call=_ns(function_calls=[_ns(id="m3", name="done", args={"summary": "Clicked Folder."})]),
                    usage_metadata=_ns(total_token_count=100),
                ),
            ],
        ])

        routed = []

        class FakePointer:
            fake_child = 202

            def route(self, op, point, child, *, native=False, label=None, linger=None):
                routed.append((op, point))

        desk = DisplayDesk(
            (0, 0, 400, 300),
            execute=True,
            virtual_pointer=True,
            pointer=FakePointer(),
        )
        desk.frame = lambda: jpeg  # type: ignore[method-assign]
        desk.names_at = lambda pt: ("Documents",) if pt[0] < 200 else ("Folder",)  # type: ignore[method-assign]
        desk.gap_at = lambda _pt: False  # type: ignore[method-assign]
        orig_run = desk.run

        def run_with_evidence(actions):
            res = orig_run(actions)
            t = threading.Timer(0.005, lambda: bus.feed_dirty([(260, 120, 340, 180)]))
            t.daemon = True
            t.start()
            return res

        desk.run = run_with_evidence  # type: ignore[method-assign]
        candidates = (
            ControlCandidate(label="Documents", bounds=(10, 130, 80, 170), enabled=True),
            ControlCandidate(label="New", bounds=(10, 10, 80, 40), enabled=True),
        )
        agent = ClosedLoopAgent(
            session,
            desk,
            bus=bus,
            uia_candidates_provider=lambda _obs: candidates,
            evidence_timeout_ms=60.0,
        )
        outcome = asyncio.run(agent.run_task("Create a new folder", max_steps=5))
        self.assertEqual(outcome.status, "unverified")
        # Turn 1 MUST NOT have clicked Documents! Only Turn 2 clicked Folder.
        self.assertEqual(len(routed), 1)
        self.assertGreaterEqual(routed[0][1][0], 200)
        self.assertEqual(outcome.turns[0].status, "build_error")
        self.assertIn("Documents", outcome.turns[0].feedback)
        self.assertIn("Documents", session.prompts[1])

    def test_between_controls_gap_refuses_and_reobserves(self) -> None:
        jpeg = _blank_jpeg(400, 300)
        bus = SceneBus()
        session = ScriptedLiveSession([
            [
                _ns(
                    server_content=None,
                    tool_call=_ns(function_calls=[_ns(id="g1", name="act", args={"op": "click", "x": 500, "y": 500, "target_label": "Folder"})]),
                    usage_metadata=_ns(total_token_count=200),
                ),
            ],
        ])
        desk = DisplayDesk((0, 0, 400, 300), execute=True, send=lambda ev: len(ev))
        desk.frame = lambda: jpeg  # type: ignore[method-assign]
        desk.names_at = lambda _pt: None  # type: ignore[method-assign]
        desk.gap_at = lambda _pt: True  # type: ignore[method-assign]
        agent = ClosedLoopAgent(session, desk, bus=bus)
        outcome = asyncio.run(agent.run_task("Click Folder", max_steps=1))
        self.assertEqual(desk.sent, [])
        self.assertEqual(outcome.turns[0].status, "build_error")
        self.assertIn("between_controls", outcome.turns[0].feedback)

    @unittest.mock.patch.dict(os.environ, {"SLIP_RESOLVE": "0"})
    def test_unlabeled_click_on_named_control_refused(self) -> None:
        jpeg = _blank_jpeg(400, 300)
        bus = SceneBus()
        session = ScriptedLiveSession([
            [
                _ns(
                    server_content=None,
                    tool_call=_ns(function_calls=[_ns(id="u1", name="act", args={"op": "click", "x": 200, "y": 500, "target_label": ""})]),
                    usage_metadata=_ns(total_token_count=200),
                ),
            ],
        ])
        desk = DisplayDesk((0, 0, 400, 300), execute=True, send=lambda ev: len(ev))
        desk.frame = lambda: jpeg  # type: ignore[method-assign]
        desk.names_at = lambda _pt: ("Documents",)  # type: ignore[method-assign]
        desk.gap_at = lambda _pt: False  # type: ignore[method-assign]
        agent = ClosedLoopAgent(session, desk, bus=bus)
        outcome = asyncio.run(agent.run_task("Click something", max_steps=1))
        self.assertEqual(desk.sent, [])
        self.assertEqual(outcome.turns[0].status, "build_error")
        self.assertIn("unverified_no_label", outcome.turns[0].feedback)

    def test_completed_history_repeat_warning_and_trailing_tokens(self) -> None:
        jpeg = _blank_jpeg(400, 300)
        bus = SceneBus()
        bus.set_capturing(True)

        # Simulate Gemini Live delivering usage_metadata on the trailing turn_complete
        # drained at the start of the next turn (so tool_call message has usage_metadata=None).
        session = ScriptedLiveSession([
            [
                _ns(
                    server_content=None,
                    tool_call=_ns(function_calls=[_ns(id="r1", name="act", args={"op": "click", "x": 200, "y": 500, "target_label": "Seven"})]),
                    usage_metadata=None,
                ),
            ],
            [
                _ns(
                    server_content=_ns(turn_complete=True, interrupted=False),
                    tool_call=None,
                    usage_metadata=_ns(total_token_count=950),
                ),
            ],
            [
                _ns(
                    server_content=None,
                    tool_call=_ns(function_calls=[_ns(id="r2", name="act", args={"op": "click", "x": 200, "y": 500, "target_label": "Seven"})]),
                    usage_metadata=None,
                ),
            ],
            [
                _ns(
                    server_content=_ns(turn_complete=True, interrupted=False),
                    tool_call=None,
                    usage_metadata=_ns(total_token_count=980),
                ),
            ],
            [
                _ns(
                    server_content=None,
                    tool_call=_ns(function_calls=[_ns(id="r3", name="done", args={"summary": "Moved on."})]),
                    usage_metadata=None,
                ),
            ],
        ])

        class FakePointer:
            fake_child = 303

            def route(self, op, point, child, *, native=False, label=None, linger=None):
                pass

        desk = DisplayDesk((0, 0, 400, 300), execute=True, virtual_pointer=True, pointer=FakePointer())
        desk.frame = lambda: jpeg  # type: ignore[method-assign]
        desk.names_at = lambda _pt: ("Seven",)  # type: ignore[method-assign]
        desk.gap_at = lambda _pt: False  # type: ignore[method-assign]
        orig_run = desk.run

        def run_with_evidence(actions):
            res = orig_run(actions)
            t = threading.Timer(0.005, lambda: bus.feed_dirty([(40, 120, 120, 180)]))
            t.daemon = True
            t.start()
            return res

        desk.run = run_with_evidence  # type: ignore[method-assign]
        agent = ClosedLoopAgent(session, desk, bus=bus, evidence_timeout_ms=60.0)
        outcome = asyncio.run(agent.run_task("Press 7 + 5 =", max_steps=4))
        self.assertEqual(outcome.status, "unverified")
        self.assertEqual(outcome.turns[1].status, "repeat_refused")
        self.assertEqual(len(desk.sent), 1)
        # Turn 2 prompt carries completed history
        self.assertIn("Completed steps: T1:click[Seven]", session.prompts[1])
        # Turn 3 prompt carries repeat warning after 2 consecutive click[Seven]
        self.assertIn("WARNING: You already repeated click[Seven] 2 times", session.prompts[2])
        # Trailing tokens credited to turn records (not None)
        self.assertEqual(outcome.turns[1].tokens, 950)
        self.assertEqual(outcome.turns[2].tokens, 980)
        self.assertEqual(outcome.total_tokens, 1930)

    def test_unique_uia_candidate_resolves_wide_listitem_without_subcolumn_mismatch(self) -> None:
        jpeg = _blank_jpeg(400, 300)
        bus = SceneBus()
        bus.set_capturing(True)

        session = ScriptedLiveSession([
            [
                _ns(
                    server_content=None,
                    tool_call=_ns(function_calls=[_ns(id="u1", name="act", args={"op": "click", "x": 650, "y": 380, "target_label": "New folder"})]),
                    usage_metadata=_ns(total_token_count=260),
                ),
            ],
            [
                _ns(
                    server_content=None,
                    tool_call=_ns(function_calls=[_ns(id="u2", name="done", args={"summary": "Selected New folder."})]),
                    usage_metadata=_ns(total_token_count=100),
                ),
            ],
        ])

        routed = []

        class FakePointer:
            fake_child = 404

            def route(self, op, point, child, *, native=False, label=None, linger=None):
                routed.append((op, point))

        desk = DisplayDesk((0, 0, 400, 300), execute=True, virtual_pointer=True, pointer=FakePointer())
        desk.frame = lambda: jpeg  # type: ignore[method-assign]
        # Sub-column under geometric center reports "Date modified", NOT "New folder"
        desk.names_at = lambda _pt: ("Date modified",)  # type: ignore[method-assign]
        desk.gap_at = lambda _pt: False  # type: ignore[method-assign]
        orig_run = desk.run

        def run_with_evidence(actions):
            res = orig_run(actions)
            t = threading.Timer(0.005, lambda: bus.feed_dirty([(20, 95, 140, 140)]))
            t.daemon = True
            t.start()
            return res

        desk.run = run_with_evidence  # type: ignore[method-assign]
        candidates = (
            ControlCandidate(label="New folder", bounds=(20, 100, 380, 130), control_type="50007", enabled=True),
            ControlCandidate(label="Date modified", bounds=(220, 100, 340, 130), control_type="50020", enabled=True),
        )
        agent = ClosedLoopAgent(
            session,
            desk,
            bus=bus,
            uia_candidates_provider=lambda _obs: candidates,
            evidence_timeout_ms=60.0,
        )
        agent.focused_provider = lambda _bounds: "Focused text box: Edit('New folder') (ready for typing)."
        outcome = asyncio.run(agent.run_task("Select New folder", max_steps=4))
        self.assertEqual(outcome.status, "unverified")
        # Snapped to left-quarter of wide ListItem row (20 + 60 = 80, 115), NOT refused!
        self.assertEqual(routed, [("click", (80, 115))])
        self.assertIn("Focused text box: Edit('New folder')", session.prompts[0])
        self.assertIn("Visible controls: Item:New folder", session.prompts[0])

    def test_role_prefix_disambiguates_menu_vs_toolbar_and_repeat_build_error_warns(self) -> None:
        jpeg = _blank_jpeg(400, 300)
        bus = SceneBus()
        bus.set_capturing(True)

        # Turn 1: click[Menu:Rename]@None with BOTH toolbar Btn:Rename and popup Menu:Rename -> picks Menu:Rename!
        # Turn 2 & 3: click[Menu:Missing]@None fails twice -> Turn 4 prompt warns to use x,y or shortcut!
        session = ScriptedLiveSession([
            [
                _ns(
                    server_content=None,
                    tool_call=_ns(function_calls=[_ns(id="k1", name="act", args={"op": "click", "target_label": "Menu:Rename"})]),
                    usage_metadata=_ns(total_token_count=200),
                ),
            ],
            [
                _ns(
                    server_content=None,
                    tool_call=_ns(function_calls=[_ns(id="k2", name="act", args={"op": "click", "target_label": "Menu:Missing"})]),
                    usage_metadata=_ns(total_token_count=200),
                ),
            ],
            [
                _ns(
                    server_content=None,
                    tool_call=_ns(function_calls=[_ns(id="k3", name="act", args={"op": "click", "target_label": "Menu:Missing"})]),
                    usage_metadata=_ns(total_token_count=200),
                ),
            ],
            [
                _ns(
                    server_content=None,
                    tool_call=_ns(function_calls=[_ns(id="k4", name="done", args={"summary": "Done"})]),
                    usage_metadata=_ns(total_token_count=100),
                ),
            ],
        ])

        routed = []

        class FakePointer:
            fake_child = 505

            def route(self, op, point, child, *, native=False, label=None, linger=None):
                routed.append((op, point))

        desk = DisplayDesk((0, 0, 400, 300), execute=True, virtual_pointer=True, pointer=FakePointer())
        desk.frame = lambda: jpeg  # type: ignore[method-assign]
        desk.names_at = lambda _pt: None  # type: ignore[method-assign]
        desk.gap_at = lambda _pt: False  # type: ignore[method-assign]
        orig_run = desk.run

        def run_with_evidence(actions):
            res = orig_run(actions)
            t = threading.Timer(0.005, lambda: bus.feed_dirty([(150, 140, 260, 200)]))
            t.daemon = True
            t.start()
            return res

        desk.run = run_with_evidence  # type: ignore[method-assign]
        candidates = (
            ControlCandidate(label="Rename", bounds=(180, 160, 240, 180), control_type="50011", enabled=True),
            ControlCandidate(label="Rename", bounds=(20, 10, 80, 30), control_type="50000", enabled=True),
        )
        agent = ClosedLoopAgent(
            session,
            desk,
            bus=bus,
            uia_candidates_provider=lambda _obs: candidates,
            evidence_timeout_ms=60.0,
        )
        outcome = asyncio.run(agent.run_task("Rename file", max_steps=5))
        self.assertEqual(outcome.status, "unverified")
        # Picked Menu:Rename center (210, 170), NOT toolbar Btn:Rename (50, 20)
        self.assertEqual(routed, [("click", (210, 170))])
        # After 2 repeated build_errors, Turn 4 prompt explicitly warns
        self.assertIn("WARNING: Your action failed 2 times in a row", session.prompts[3])


if __name__ == "__main__":
    unittest.main()
