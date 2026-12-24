"""Offline tests for the streaming driver: no desktop input, no API calls."""
from __future__ import annotations
import sys as _sys, pathlib as _pl  # code lives in nyx/, benchmarks in bench/, tests in tests/
_sys.path[:0] = [str(_pl.Path(__file__).resolve().parents[1] / _d) for _d in ("nyx", "bench", "tests") if str(_pl.Path(__file__).resolve().parents[1] / _d) not in _sys.path]

import asyncio
import io
import types
import unittest
from unittest.mock import patch

from PIL import Image

import v2_stream
from os_events import SceneBus


def _jpeg() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (100, 100), (30, 30, 30)).save(buf, format="JPEG")
    return buf.getvalue()


def _call(cid, name, args):
    return types.SimpleNamespace(id=cid, name=name, args=args)


def _msg(*calls):
    return types.SimpleNamespace(tool_call=types.SimpleNamespace(function_calls=list(calls)),
                                 server_content=None, usage_metadata=None)


class FakeSession:
    def __init__(self, turns):
        self.turns = list(turns)
        self.events: list[tuple] = []

    async def send_realtime_input(self, **kw):
        self.events.append(("video",) if "video" in kw else ("text", kw["text"]))

    async def send_client_content(self, *, turns=None, turn_complete=False):
        parts = (turns or {}).get("parts", []) if isinstance(turns, dict) else []
        if any("inline_data" in p for p in parts):
            self.events.append(("video",))          # a frame sent in conversation order
        else:
            self.events.append(("text", " ".join(p.get("text", "") for p in parts)))

    async def send_tool_response(self, *, function_responses):
        self.events.append(("response", function_responses[0]["id"], function_responses[0]["response"]))

    async def receive(self):
        if self.turns:
            for msg in self.turns.pop(0):
                yield msg
        else:
            await asyncio.sleep(3600)


class FakeDesk:
    execute = True
    monitor = {"left": 0, "top": 0, "width": 100, "height": 100}

    def frame(self):
        return _jpeg()


class StubAgent:
    """Stands in for ClosedLoopAgent: records executed batches, every step advances."""

    def __init__(self):
        self.executed: list[int] = []
        self.uia_candidates_provider = None
        outer = self

        class Exec:
            async def arun_queue(self, steps):
                outer.executed.append(len(steps))
                return [types.SimpleNamespace(status="advanced", reason="ok") for _ in steps]
        self.executor = Exec()

    def _build_step(self, spec, stamp, obs, cands, idx):
        return object(), None

    @staticmethod
    def _short_action(a):
        return f"{a.op}[{a.target_label}]"


def _agent(session):
    agent = v2_stream.StreamAgent.__new__(v2_stream.StreamAgent)
    agent.session, agent.desk, agent.bus, agent.root = session, FakeDesk(), SceneBus(), 0
    agent.log = lambda s: None
    agent.agent = StubAgent()
    agent.payload, agent.frames_sent, agent.tokens = None, 0, 0
    agent._frame_lock = asyncio.Lock()
    agent._last_sig, agent._refused_repeat = None, False
    agent._last_changed, agent._repeats = False, 0
    agent.goal, agent.done_steps, agent._done_checked = "", [], False
    agent._screen_text = lambda: ["Display is 8"]
    agent._pending_edit = lambda: None
    agent._settle = lambda **_kw: asyncio.sleep(0)
    return agent


EIGHT = {"op": "click", "target_label": "Eight", "x": 500, "y": 500}


class StreamTests(unittest.TestCase):
    def test_override_cancels_idle_model_wait(self):
        async def scenario():
            agent = _agent(FakeSession([]))
            asyncio.get_running_loop().call_later(.05, agent.bus.halt)
            return await asyncio.wait_for(agent.run("test"), timeout=1)
        self.assertEqual(asyncio.run(scenario())["status"], "halted")

    def run_agent(self, turns):
        session = FakeSession(turns)
        agent = _agent(session)
        out = asyncio.run(agent.run("type 8", max_calls=6, timeout_s=5))
        return agent, session, out

    def test_result_is_sent_only_after_a_fresh_frame(self):
        agent, session, out = self.run_agent([[_msg(_call("a1", "act", EIGHT))],
                                              [_msg(_call("d1", "done", {"summary": "ok"}))],
                                              [_msg(_call("d2", "done", {"summary": "ok"}))]])
        self.assertEqual(out["status"], "unverified")
        kinds = [e[0] for e in session.events]
        i = kinds.index("response")
        self.assertEqual(kinds[i - 1], "video")             # frame pushed right before the result
        self.assertEqual(agent.agent.executed, [1])

    def test_identical_repeat_does_not_become_permission(self):
        agent, session, out = self.run_agent([[_msg(_call("a1", "act", EIGHT))],
                                              [_msg(_call("a2", "act", EIGHT))],
                                              [_msg(_call("a3", "act", EIGHT))],
                                              [_msg(_call("d1", "done", {}))],
                                              [_msg(_call("d2", "done", {}))]])
        statuses = [e[2].get("status") for e in session.events if e[0] == "response"]
        self.assertEqual(statuses[1], "repeat_refused")
        self.assertEqual(agent.agent.executed, [1])

    def test_oversized_batch_runs_first_eight_and_says_so(self):
        # Live (Excalidraw flowchart): a 9+ step act was dropped whole as no_action.
        agent, session, _ = self.run_agent([[_msg(_call("a", "act", {"steps": [EIGHT]*9}))],
                                            [_msg(_call("d", "done", {}))]])
        self.assertEqual(agent.agent.executed, [8])
        self.assertIn("steps_not_run", str(session.events))

    def test_repeated_failure_stops_without_more_model_turns(self):
        agent, _, out = self.run_agent([[_msg(_call(str(i), "act", {"abstain": True}))] for i in range(6)])
        self.assertEqual((out["status"], out["calls"]), ("stalled", 4))
        self.assertEqual(agent.agent.executed, [])

    def test_commit_barrier_stops_without_input(self):
        agent, session, out = self.run_agent([[_msg(_call("a1", "act", dict(EIGHT, commit_barrier=True)))]])
        self.assertEqual(out["status"], "commit_barrier")
        self.assertEqual(agent.agent.executed, [])

    def test_max_calls_bounds_a_looping_model(self):
        turns = [[_msg(_call(f"a{i}", "act", {"op": "click", "target_label": f"B{i}", "x": 500, "y": 500}))]
                 for i in range(20)]
        session = FakeSession(turns)
        agent = _agent(session)
        out = asyncio.run(agent.run("x", max_calls=3, timeout_s=5))
        self.assertEqual((out["status"], out["calls"]), ("max_calls", 3))


if __name__ == "__main__":
    unittest.main()


class TypedPickTests(unittest.TestCase):
    """12-23 web-form: the choice typed into a dropdown left it empty."""
    def picked(self, steps, open_cmb=None):
        import pick
        from unittest import mock
        chosen = []
        agent = _agent(FakeSession([]))
        agent.root, agent._open_cmb = 1, open_cmb
        agent.payload = mock.MagicMock(arm="", tile_map=None, scene_id=1, intent_id=1, candidates=())
        agent._skip_filled = lambda acts: (acts, [])
        agent._viewport_text = lambda: ""
        with mock.patch.object(pick, "close_open", lambda root: ["Country"]), \
                mock.patch.object(pick, "combo_with_option", lambda root, said: "Country" if said == "United Kingdom" else None), \
                mock.patch.object(pick, "select_option", lambda root, combo, option: (chosen.append((combo, option)) or True, option)):
            out = asyncio.run(asyncio.wait_for(agent.handle_act(_call("a", "act", {"steps": steps})), 10))
        return chosen, out[0].get("status"), agent.agent.executed

    def test_select_all_between_click_and_text(self):
        got = self.picked([{"op": "click", "target_label": "Cmb:Country"}, {"op": "key", "keys": "ctrl+a"},
                           {"op": "type", "text": "United Kingdom"}, {"op": "key", "keys": "enter"}])
        self.assertEqual(got, ([("Country", "United Kingdom")], "advanced", []))

    def test_typed_one_act_after_the_list_was_opened(self):
        for first in ([], [{"op": "key", "keys": "ctrl+a"}]):
            got = self.picked(first + [{"op": "type", "text": "United Kingdom"}, {"op": "key", "keys": "enter"}], "Country")
            self.assertEqual(got, ([("Country", "United Kingdom")], "advanced", []))

    def test_click_then_text_still_picks(self):
        got = self.picked([{"op": "click", "target_label": "Cmb:Country"}, {"op": "type", "text": "United Kingdom"}])
        self.assertEqual(got, ([("Country", "United Kingdom")], "advanced", []))


class FrameStampTests(unittest.TestCase):
    def test_step_stamp_is_anchored_to_the_frame_not_the_bus(self):
        # review #375: the model acts on a frame up to 1 s old. The step must
        # carry that frame's generations, so a change after the frame refuses
        # instead of being hidden by a fresh stamp.
        agent = _agent(FakeSession([]))
        agent.payload = types.SimpleNamespace(scene_id=3, intent_id=2,
                                              bounds=(0, 0, 100, 100), images=(_jpeg(),))
        agent.bus.feed_dirty([(0, 0, 10, 10)])   # the screen moved on after the frame
        agent.bus.feed_override("mouse")        # and the user took over
        obs, stamp = agent._observation()
        self.assertEqual((stamp.scene_id, stamp.intent_id), (3, 2))
        self.assertEqual((obs.scene_id, obs.intent_id), (3, 2))


class RefusingExec:
    async def arun_queue(self, steps):
        return [types.SimpleNamespace(status="refused", reason="scene") for _ in steps]


class RepeatSignatureTests(unittest.TestCase):
    def test_successful_click_batch_is_never_blindly_replayed(self):
        actions = [types.SimpleNamespace(op="click"), types.SimpleNamespace(op="double")]
        self.assertTrue(v2_stream._is_replayed_click_batch(actions, ("click",), ("click",), True))
        self.assertFalse(v2_stream._is_replayed_click_batch(actions, ("click",), ("click",), False))
        self.assertFalse(v2_stream._is_replayed_click_batch(
            [types.SimpleNamespace(op="key")], ("key",), ("key",), True))

    def test_repeat_child_argv_removes_parent_repeat_flags_and_goal(self):
        argv = ["--execute", "--status-stdout", "--repeat", "--timeout", "240", "open Calculator"]
        self.assertEqual(v2_stream._repeat_child_argv(argv, "open Calculator"),
                         ["--execute", "--status-stdout", "--timeout", "240",
                          "--repeat-child", "open Calculator"])

    def test_repeat_child_argv_keeps_values_equal_to_the_goal(self):
        argv = ["--window", "open Calculator", "--repeat", "open Calculator"]
        self.assertEqual(v2_stream._repeat_child_argv(argv, "open Calculator"),
                         ["--window", "open Calculator", "--repeat-child", "open Calculator"])

    def test_wake_name_match_accepts_supported_aliases(self):
        for phrase in ("Nyx, open Calculator", "Кортана! открой браузер", "Alice start music"):
            self.assertTrue(v2_stream._strip_wake_name(phrase)[0], phrase)
        self.assertFalse(v2_stream._strip_wake_name("open Calculator")[0])

    def test_a_refused_act_is_not_remembered_as_the_last_action(self):
        session = FakeSession([[_msg(_call("a1", "act", EIGHT))],
                               [_msg(_call("a2", "act", EIGHT))],
                               [_msg(_call("d1", "done", {}))]])
        agent = _agent(session)
        agent.agent.executor = RefusingExec()
        asyncio.run(agent.run("x", max_calls=3, timeout_s=5))
        statuses = [e[2].get("status") for e in session.events if e[0] == "response"]
        self.assertNotIn("repeat_refused", statuses)


class AnchorTests(unittest.TestCase):
    def test_every_result_restates_goal_and_progress(self):
        session = FakeSession([[_msg(_call("a1", "act", EIGHT))], [_msg(_call("d1", "done", {}))],
                               [_msg(_call("d2", "done", {}))]])
        agent = _agent(session)
        asyncio.run(agent.run("compute 12 + 30", max_calls=4, timeout_s=5))
        result = next(e[2] for e in session.events if e[0] == "response")
        self.assertEqual(result["goal"], "compute 12 + 30")
        self.assertEqual(result["done_so_far"], ["click[Eight]"])


class DoneCheckTests(unittest.TestCase):
    def test_model_claim_cannot_override_wrong_display(self):
        # A model that keeps claiming done still cannot override the screen (Devin's rule),
        # but it is first told what the screen really shows and may keep acting.
        for value, pending, status in [("30", None, "unverified"), ("42", "draft", "unverified"),
                                       ("42", None, "done")]:
            session = FakeSession([[_msg(_call(f"d{i}", "done", {"summary": "42"}))] for i in range(5)])
            agent = _agent(session)
            agent._pending_edit = lambda: pending
            with patch("v2_stream.visible_text", return_value=["Display is "+value]):
                out = asyncio.run(agent.run("compute 12 + 30", expect_text="Display is 42", timeout_s=5))
            self.assertEqual(out["status"], status)
            first = next(e[2] for e in session.events if e[0] == "response")
            if status == "unverified":
                self.assertEqual(first["status"], "not_verified_yet")
                self.assertEqual(first["screen_text_now"], ["Display is " + value])
                if pending:
                    self.assertIn("NOT saved", first["warning"])

    def test_stream_config_is_blocking_and_holds_the_goal(self):
        cfg = v2_stream.stream_live_config("compute 12 + 30")
        self.assertTrue(all("behavior" not in d for d in cfg["tools"][0]["function_declarations"]))
        self.assertIn("compute 12 + 30", cfg["system_instruction"])
        # Every blocking call is billed for the whole window (live: 24k gave 135k tokens in
        # 17 s), and the goal lives in the system instruction, so the window stays small.
        self.assertLessEqual(cfg["context_window_compression"]["trigger_tokens"], 32000)   # 32k/16k, user-approved 2026-12-18 (was 16k/8k 12-16)


class DedupeTests(unittest.TestCase):
    def test_label_inside_a_same_named_item_is_dropped_neighbours_stay(self):
        from live_perception import ControlCandidate
        item = ControlCandidate(label="Folder", bounds=(10, 10, 200, 40), control_type="MenuItem")
        text = ControlCandidate(label="Folder", bounds=(40, 15, 90, 35), control_type="Text")
        other = ControlCandidate(label="Folder", bounds=(10, 300, 200, 330), control_type="TreeItem")
        self.assertEqual(v2_stream.dedupe_nested((item, text)), (item,))
        self.assertEqual(v2_stream.dedupe_nested((item, other)), (item, other))


class StepsSchemaTests(unittest.TestCase):
    def test_video_act_requires_a_steps_list(self):
        cfg = v2_stream.stream_live_config("compute 12 + 30")
        act = next(d for d in cfg["tools"][0]["function_declarations"] if d["name"] == "act")
        self.assertEqual(act["parameters"]["required"], ["steps"])
        self.assertNotIn("behavior", act)


class ChangesViewTests(unittest.TestCase):
    def test_navigation_steps_split_a_batch(self):
        from v2_live_adapter import ActionSpec
        self.assertTrue(v2_stream.changes_view(ActionSpec(op="double", target_label="Item:Archive")))
        self.assertTrue(v2_stream.changes_view(ActionSpec(op="key", keys="enter")))
        self.assertTrue(v2_stream.changes_view(ActionSpec(op="click", target_label="Tree:Documents")))
        self.assertFalse(v2_stream.changes_view(ActionSpec(op="click", target_label="Btn:Plus")))
        self.assertFalse(v2_stream.changes_view(ActionSpec(op="key", keys="ctrl+x")))


class RepeatWithEffectTests(unittest.TestCase):
    def test_repeat_is_allowed_when_the_last_one_changed_the_screen(self):
        import itertools
        shades = itertools.cycle(range(10, 250, 10))      # endless: act frames grab until stable

        class ChangingDesk(FakeDesk):
            def frame(self):
                buf = io.BytesIO()
                Image.new("RGB", (100, 100), (next(shades), 30, 30)).save(buf, format="JPEG")
                return buf.getvalue()

        keys = {"steps": [{"op": "key", "keys": "left"}, {"op": "key", "keys": "down"}]}
        session = FakeSession([[_msg(_call(f"k{i}", "act", keys))] for i in range(3)]
                              + [[_msg(_call("d", "done", {}))]])
        agent = _agent(session)
        agent.desk = ChangingDesk()
        asyncio.run(agent.run("play", max_calls=6, timeout_s=5))
        statuses = [e[2].get("status") for e in session.events if e[0] == "response"]
        self.assertNotIn("repeat_refused", statuses)


class EditOpeningStepsTests(unittest.TestCase):
    def test_f2_menu_and_right_click_end_a_segment(self):
        from v2_live_adapter import ActionSpec
        self.assertTrue(v2_stream.changes_view(ActionSpec(op="key", keys="F2")))
        self.assertTrue(v2_stream.changes_view(ActionSpec(op="click", target_label="Menu:Rename")))
        self.assertTrue(v2_stream.changes_view(ActionSpec(op="right", target_label="Item:notes")))
        self.assertFalse(v2_stream.changes_view(ActionSpec(op="type", text="report")))


class RecoverableErrorTests(unittest.TestCase):
    def test_only_errors_before_input_are_recoverable(self):
        r = v2_stream.recoverable
        self.assertTrue(r({"status": "error", "reason": "unsupported or rejected key 'folder'"}))
        self.assertTrue(r({"status": "error", "reason": "error: unsupported or rejected key 'folder'"}))
        self.assertFalse(r({"status": "error", "reason": "error: sandbox guard: Explorer left the sandbox"}))
        self.assertTrue(r({"status": "error", "reason": "refusing input on another window (X 'y')"}))
        self.assertFalse(r({"status": "error", "reason": "sandbox guard: Explorer left the sandbox (C:\\\\)"}))
        self.assertTrue(r({"status": "error", "reason": "error: sandbox guard: bounced back. The window had gone to C:\\x"}))
        self.assertFalse(r({"status": "halted"}))


class TextFocusTests(unittest.TestCase):
    def test_typing_into_a_list_runs_and_delete_needs_approval(self):
        # Typing in a list is type-to-select; it must not be blocked.
        typing = {"steps": [{"op": "type", "text": "beach"}]}
        session = FakeSession([[_msg(_call("t1", "act", typing))], [_msg(_call("d", "done", {}))]])
        agent = _agent(session)
        agent._focus_kind = lambda: 50008
        asyncio.run(agent.run("x", max_calls=3, timeout_s=5))
        self.assertTrue(agent.agent.executed)

        session = FakeSession([[_msg(_call("k1", "act", {"steps": [{"op": "key", "keys": "delete"}]}))]])
        agent = _agent(session)
        agent._focus_kind = lambda: 50007
        out = asyncio.run(agent.run("x", max_calls=3, timeout_s=5))
        self.assertEqual(out["status"], "commit_barrier")
        self.assertEqual(agent.agent.executed, [])

    def test_typing_into_an_edit_box_runs(self):
        typing = {"steps": [{"op": "type", "text": "Videos"}, {"op": "key", "keys": "enter"}]}
        session = FakeSession([[_msg(_call("t1", "act", typing))], [_msg(_call("d", "done", {}))]])
        agent = _agent(session)
        agent._focus_kind = lambda: 50004
        asyncio.run(agent.run("x", max_calls=3, timeout_s=5))
        self.assertTrue(agent.agent.executed)

    def test_delete_labels_are_consequential(self):
        from v2_live_adapter import ActionSpec
        self.assertTrue(v2_stream.destructive_click(ActionSpec(op="click", target_label="Btn:Delete")))
        self.assertTrue(v2_stream.destructive_click(ActionSpec(op="click", target_label="Menu:Permanently delete")))
        self.assertFalse(v2_stream.destructive_click(ActionSpec(op="click", target_label="Btn:Rename")))


class MenuConfirmTests(unittest.TestCase):
    def test_enter_on_a_destructive_menu_item_needs_approval(self):
        blind = {"steps": [{"op": "key", "keys": "down"}, {"op": "key", "keys": "enter"}]}
        session = FakeSession([[_msg(_call("m1", "act", blind))]])
        agent = _agent(session)
        agent._focus_kind = lambda: 50011
        agent._focus_name = lambda: "Delete"
        out = asyncio.run(agent.run("x", max_calls=3, timeout_s=5))
        self.assertEqual(out["status"], "commit_barrier")

    def test_enter_on_a_harmless_menu_item_runs(self):
        blind = {"steps": [{"op": "key", "keys": "down"}, {"op": "key", "keys": "enter"}]}
        session = FakeSession([[_msg(_call("m1", "act", blind))], [_msg(_call("d", "done", {}))]])
        agent = _agent(session)
        agent._focus_kind = lambda: 50011
        agent._focus_name = lambda: "Folder"
        asyncio.run(agent.run("x", max_calls=3, timeout_s=5))
        self.assertEqual(len(agent.agent.executed), 2)

    def test_enter_in_a_list_still_opens(self):
        session = FakeSession([[_msg(_call("e1", "act", {"steps": [{"op": "key", "keys": "enter"}]}))],
                               [_msg(_call("d", "done", {}))]])
        agent = _agent(session)
        agent._focus_kind = lambda: 50007
        asyncio.run(agent.run("x", max_calls=3, timeout_s=5))
        self.assertTrue(agent.agent.executed)



class AppOnlyFrameTests(unittest.TestCase):
    def test_frame_crop_sends_only_the_app_area(self):
        import numpy as np
        from v2_runtime import DisplayDesk
        desk = DisplayDesk((100, 50, 500, 350), grab=lambda m: np.zeros((m["height"], m["width"], 4), np.uint8))
        desk.frame_crop = (150, 100, 350, 300)
        img = Image.open(io.BytesIO(desk.frame()))
        self.assertEqual(img.size, (200, 200))


class ReplaceFieldTextTests(unittest.TestCase):
    def test_typing_into_a_clicked_field_selects_its_text_first(self):
        from v2_live_adapter import ActionSpec as A
        out = v2_stream.replace_field_text([A(op="click", target_label="Edit:Address and search bar"),
                                            A(op="type", text="en.wikipedia.org"), A(op="key", keys="enter")])
        self.assertEqual([(a.op, a.keys or a.text) for a in out],
                         [("click", ""), ("key", "ctrl+a"), ("type", "en.wikipedia.org"), ("key", "enter")])
        named = v2_stream.replace_field_text([A(op="type", text="x", target_label="Edit:Search")])
        self.assertEqual([a.op for a in named], ["click", "key", "type"])
        plain = v2_stream.replace_field_text([A(op="type", text="report")])
        self.assertEqual([a.op for a in plain], ["type"])


class CaptionTests(unittest.TestCase):
    def test_caption_reads_as_plain_words(self):
        from v2_live_adapter import ActionSpec as A
        acts = v2_stream.replace_field_text([A(op="click", target_label="Edit:Address and search bar"),
                                             A(op="type", text="en.wikipedia.org"), A(op="key", keys="enter")])
        self.assertEqual(v2_stream.caption_for(acts),
                         "Clicking Address and search bar · Typing en.wikipedia.org · Pressing enter")


class OpenAppTests(unittest.TestCase):
    APPS = [("Calculator", "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App"),
            ("Spotify", "SpotifyAB.SpotifyMusic_zpdnekdrzrea0!Spotify"),
            ("Spotify Uninstall", "x"), ("File Explorer", "Microsoft.Windows.Explorer"),
            ("Microsoft Edge", "MSEdge")]

    def test_exact_then_prefix_then_contains(self):
        from v2_stream import find_app
        self.assertEqual(find_app("spotify", self.APPS)[0], "Spotify")
        self.assertEqual(find_app("calc", self.APPS)[0], "Calculator")
        self.assertEqual(find_app("explorer", self.APPS)[0], "File Explorer")
        self.assertEqual(find_app("edge", self.APPS)[0], "Microsoft Edge")
        self.assertIsNone(find_app("blender", self.APPS))
        self.assertIsNone(find_app("  ", self.APPS))

    def test_config_declares_open_app(self):
        from v2_stream import stream_live_config
        names = [d.get("name") for d in stream_live_config("x")["tools"][0]["function_declarations"]]
        self.assertIn("open_app", names)

    def test_refused_when_launching_is_off(self):
        import asyncio
        from v2_stream import StreamAgent
        agent = StreamAgent.__new__(StreamAgent)
        agent.allow_launch = False
        out = asyncio.run(agent.open_app("Calculator"))
        self.assertEqual(out["status"], "refused")


import time  # noqa: E402


class WaitToolTests(unittest.TestCase):
    def _agent(self, intent_changes_after=None):
        import asyncio
        from v2_stream import StreamAgent

        class Bus:
            n = 0

            def stamp(self_inner):
                self_inner.n += 1
                changed = intent_changes_after is not None and self_inner.n > intent_changes_after
                return type("S", (), {"intent_id": 2 if changed else 1})()
        a = StreamAgent.__new__(StreamAgent)
        a.bus, a._intent = Bus(), 1
        a.overlay = None
        shown = []
        a.send_frame = lambda **kw: asyncio.sleep(0)
        a._viewport_text = lambda: ["Downloaded"]
        a._focus_name = lambda: "x"
        return a, shown

    def test_waits_and_looks_again(self):
        import asyncio
        a, _ = self._agent()
        t0 = time.perf_counter()
        out = asyncio.run(a.wait(0.6, "download"))
        self.assertGreaterEqual(time.perf_counter() - t0, 0.55)
        self.assertEqual(out["status"], "waited")
        self.assertEqual(out["screen_text_now"], ["Downloaded"])

    def test_user_interrupt_ends_the_wait(self):
        import asyncio
        a, _ = self._agent(intent_changes_after=2)
        t0 = time.perf_counter()
        out = asyncio.run(a.wait(30))
        self.assertEqual(out["status"], "halted")
        self.assertLess(time.perf_counter() - t0, 2.0)

    def test_bad_and_capped_values(self):
        import asyncio
        from v2_stream import MAX_WAIT_S, stream_live_config
        a, _ = self._agent()
        self.assertEqual(asyncio.run(a.wait("soon"))["status"], "bad_seconds")
        self.assertEqual(MAX_WAIT_S, 600.0)
        names = [d.get("name") for d in stream_live_config("x")["tools"][0]["function_declarations"]]
        self.assertIn("wait", names)


class ConfirmPolicyTests(WaitToolTests):
    def test_block_never_proceeds(self):
        import asyncio
        a, _ = self._agent()
        a.confirm = "block"
        self.assertFalse(asyncio.run(a._confirm("Send")))
        self.assertEqual(a._barrier("Send")["status"], "commit_barrier")

    def test_countdown_goes_ahead_when_left_alone(self):
        import asyncio
        a, _ = self._agent()
        a.confirm, a.confirm_s = "countdown", 0.4
        t0 = time.perf_counter()
        self.assertTrue(asyncio.run(a._confirm("Send")))
        self.assertGreaterEqual(time.perf_counter() - t0, 0.35)

    def test_countdown_cancelled_by_the_user_halts(self):
        import asyncio
        a, _ = self._agent(intent_changes_after=2)
        a.confirm, a.confirm_s = "countdown", 5.0
        t0 = time.perf_counter()
        self.assertFalse(asyncio.run(a._confirm("Send")))
        self.assertLess(time.perf_counter() - t0, 1.5)
        self.assertEqual(a._barrier("Send")["status"], "halted")

    def test_auto_is_immediate(self):
        import asyncio
        a, _ = self._agent()
        a.confirm = "auto"
        self.assertTrue(asyncio.run(a._confirm("Send")))


class OpenWindowReuseTests(unittest.TestCase):
    def test_prefers_an_open_window_on_this_display(self):
        from unittest import mock
        from v2_stream import StreamAgent
        a = StreamAgent.__new__(StreamAgent)
        a.root = 1
        a.desk = type("D", (), {"rect": (0, 0, 1000, 1000)})()
        titles = {1: "Calculator", 2: "Calculator", 3: "Calculator", 4: "Inbox - Mail"}
        rects = {1: (0, 0, 10, 10), 2: (2000, 0, 2400, 600), 3: (100, 100, 500, 700), 4: (0, 0, 900, 900)}
        with mock.patch("win32gui.GetWindowText", side_effect=titles.get), \
                mock.patch("win32gui.GetWindowRect", side_effect=rects.get):
            self.assertEqual(a._open_window_for("calc", "Calculator", [1, 2, 3, 4]), 3)
            self.assertIsNone(a._open_window_for("Spotify", "Spotify", [1, 2, 3, 4]))


class FieldReadingTests(unittest.TestCase):
    class El:
        def __init__(self, props):
            self.props = props

        def GetCurrentPropertyValue(self, pid):
            return self.props.get(pid, object())          # unsupported -> sentinel object

    def test_edit_value_checkbox_and_password(self):
        from v2_stream import _field_reading
        El = self.El
        self.assertEqual(_field_reading(El({30019: False, 30045: "Ada"}), 50004, "First name"), 'First name = "Ada"')
        self.assertEqual(_field_reading(El({30019: False, 30045: ""}), 50004, "Email"), 'Email = ""')
        self.assertEqual(_field_reading(El({30019: True, 30045: "hunter2"}), 50004, "Password"), "Password = (password)")
        self.assertEqual(_field_reading(El({30086: 1}), 50002, "Subscribe"), "Subscribe [x]")
        self.assertEqual(_field_reading(El({30086: 0}), 50002, "Subscribe"), "Subscribe [ ]")
        self.assertEqual(_field_reading(El({30019: False}), 50003, "Country"), 'Country = ""')   # unsupported value
        self.assertEqual(_field_reading(El({30019: False, 30045: "report.slipdata.slipdata"}), 50004, ""),
                         'field = "report.slipdata.slipdata"')
        self.assertTrue(_field_reading(El({30019: False, 30045: "x" * 500}), 50004, "Doc").endswith('..."'))


class ToolStateReadingTests(unittest.TestCase):
    def test_selected_radio_and_pressed_toggle_only(self):
        from v2_stream import _field_reading
        El = FieldReadingTests.El
        self.assertEqual(_field_reading(El({30079: True}), 50013, "Eraser"), "Eraser (selected)")
        self.assertEqual(_field_reading(El({30079: False}), 50013, "Ellipse"), "")
        self.assertEqual(_field_reading(El({30086: 1}), 50000, "Bold"), "Bold (on)")
        self.assertEqual(_field_reading(El({30086: 0}), 50000, "Bold"), "")


class FrameSpaceReportTests(unittest.TestCase):
    def test_points_are_reported_in_model_space(self):
        from v2_live_adapter import ActionSpec
        from v2_stream import short_action_norm, to_frame_point
        bounds = (80, 120, 1580, 1270)
        self.assertEqual(to_frame_point((530, 465), bounds), (300, 300))
        self.assertEqual(short_action_norm(ActionSpec(op="drag", point=(530, 465), end_point=(830, 580)), bounds),
                         "drag((300, 300)->(500, 400))")
        self.assertEqual(short_action_norm(ActionSpec(op="click", target_label="Btn:Ellipse"), bounds),
                         "click[Btn:Ellipse]")


class RetypeDedupeTests(unittest.TestCase):
    def test_same_anchor_and_text_is_skipped_once(self):
        from types import SimpleNamespace as NS
        from v2_live_adapter import ActionSpec
        from v2_stream import drop_repeated_typing, typed_pairs
        dbl = ActionSpec(op="double", point=(492, 522))
        typ = ActionSpec(op="type", text="Start")
        esc = ActionSpec(op="key", keys="escape")
        ell = ActionSpec(op="click", target_label="Btn:Ellipse")
        done = typed_pairs([dbl, typ, esc], [NS(status="advanced")] * 3, None)
        kept, skipped = drop_repeated_typing([ActionSpec(op="double", point=(495, 520)), typ, esc, ell], done)
        self.assertEqual([a.op for a in kept], ["key", "click"])
        self.assertEqual(skipped, ["type 'Start'"])

    def test_different_field_or_text_is_kept(self):
        from types import SimpleNamespace as NS
        from v2_live_adapter import ActionSpec
        from v2_stream import drop_repeated_typing, typed_pairs
        first = ActionSpec(op="click", target_label="Edit:First name")
        last = ActionSpec(op="click", target_label="Edit:Last name")
        done = typed_pairs([first, ActionSpec(op="type", text="Ada")], [NS(status="advanced")] * 2, None)
        kept, skipped = drop_repeated_typing([last, ActionSpec(op="type", text="Ada")], done)
        self.assertEqual((len(kept), skipped), (2, []))
        kept, skipped = drop_repeated_typing([first, ActionSpec(op="type", text="Lovelace")], done)
        self.assertEqual((len(kept), skipped), (2, []))


class CanvasLedgerTests(unittest.TestCase):
    B = (0, 0, 1000, 1000)                                  # screen == frame space here

    def _ok(self, n):
        from types import SimpleNamespace as NS
        return [NS(status="advanced")] * n

    def test_records_shapes_labels_and_arrows(self):
        from v2_live_adapter import ActionSpec as A
        from v2_stream import CanvasLedger
        led = CanvasLedger()
        acts = [A(op="click", target_label="Btn:Rectangle"), A(op="drag", point=(180, 390), end_point=(360, 450)),
                A(op="double", point=(270, 420)), A(op="type", text="Input Tokens"), A(op="key", keys="escape"),
                A(op="key", keys="a"), A(op="drag", point=(360, 420), end_point=(420, 420))]
        led.record(acts, self._ok(len(acts)), self.B)
        self.assertEqual(led.summary(), ["rect (180,390)-(360,450) 'Input Tokens'", "arrow (360, 420)->(420, 420)"])

    def test_shape_over_existing_shape_is_refused(self):
        from v2_live_adapter import ActionSpec as A
        from v2_stream import CanvasLedger
        led = CanvasLedger()
        first = [A(op="key", keys="r"), A(op="drag", point=(679, 390), end_point=(829, 450)),
                 A(op="key", keys="enter"), A(op="type", text="Encoder Block")]
        led.record(first, self._ok(4), self.B)
        again = [A(op="click", target_label="Rectangle"), A(op="drag", point=(679, 390), end_point=(829, 450))]
        self.assertIn("Encoder Block", led.clash(again, self.B))
        beside = [A(op="click", target_label="Rectangle"), A(op="drag", point=(845, 390), end_point=(975, 450))]
        self.assertIsNone(led.clash(beside, self.B))
        arrow = [A(op="key", keys="a"), A(op="drag", point=(700, 400), end_point=(800, 420))]
        self.assertIsNone(led.clash(arrow, self.B))          # arrows connect shapes


class WindowMemoryTests(unittest.TestCase):
    def test_save_load_and_line(self):
        import tempfile, pathlib
        import v2_stream
        old = v2_stream.WINDOW_MEMORY
        with tempfile.TemporaryDirectory() as d:
            v2_stream.WINDOW_MEMORY = pathlib.Path(d) / "m.json"
            try:
                v2_stream.save_window_memory(42, {"goal": "click compose", "status": "done",
                                                  "answer": "compose is open", "steps": ["click[Btn:Compose]"]})
                item = v2_stream.load_window_memory(42)
                self.assertEqual(item["goal"], "click compose")
                other = v2_stream.load_window_memory(43)      # a recent task from another window
                self.assertTrue(other and other.get("other_window"))
                self.assertIn("do not redo it", v2_stream.memory_line(item))
            finally:
                v2_stream.WINDOW_MEMORY = old


class OffscreenButtonRecoverableTests(unittest.TestCase):
    def test_unavailable_button_is_recoverable(self):
        from v2_stream import recoverable
        self.assertTrue(recoverable({"status": "error", "reason": "error: Button is unavailable or belongs to another process"}))


class EmptyBoxControlTests(unittest.TestCase):
    def test_controls_without_area_are_not_targets(self):
        from types import SimpleNamespace as NS
        from v2_stream import has_area
        self.assertFalse(has_area(NS(bounds=(20, 120, 20, 120))))
        self.assertTrue(has_area(NS(bounds=(408, 227, 444, 263))))


class StableFrameTests(unittest.TestCase):
    def test_waits_for_paint_to_finish(self):
        import asyncio
        from types import SimpleNamespace as NS
        from v2_stream import StreamAgent
        # The app has not started painting yet (two "old" grabs), then paints in two steps.
        frames = iter([b"old", b"old", b"half", b"done", b"done"])
        fake = NS(desk=NS(frame=lambda: next(frames)))
        out = asyncio.run(StreamAgent._stable_frame(fake, b"old", before=b"old", step_s=0.001,
                                                    ceiling_s=1.0, change_wait_s=0.5))
        self.assertEqual(out, b"done")

    def test_an_act_that_changes_nothing_returns_after_the_change_wait(self):
        import asyncio, time
        from types import SimpleNamespace as NS
        from v2_stream import StreamAgent
        fake = NS(desk=NS(frame=lambda: b"same"))
        t0 = time.perf_counter()
        out = asyncio.run(StreamAgent._stable_frame(fake, b"same", before=b"same", step_s=0.01,
                                                    ceiling_s=2.0, change_wait_s=0.1))
        self.assertEqual(out, b"same")
        self.assertLess(time.perf_counter() - t0, 0.5)


class CanvasEdgeTests(unittest.TestCase):
    def test_shape_off_the_edge_is_refused_with_free_space(self):
        from types import SimpleNamespace as NS
        from v2_live_adapter import ActionSpec as A
        from v2_stream import CanvasLedger
        B = (0, 0, 1000, 1000)
        led = CanvasLedger()
        row = [A(op="key", keys="r"), A(op="drag", point=(300, 300), end_point=(450, 380))]
        led.record(row, [NS(status="advanced")] * 2, B)
        off = [A(op="key", keys="r"), A(op="drag", point=(900, 300), end_point=(1060, 380))]
        msg = led.clash(off, B)
        self.assertIn("off the visible window", msg)
        self.assertIn("new row below", msg)
        inside = [A(op="key", keys="r"), A(op="drag", point=(300, 450), end_point=(450, 530))]
        self.assertIsNone(led.clash(inside, B))


class DesignReviewTests(unittest.TestCase):
    def test_review_names_fixes_and_lists_drawing(self):
        from types import SimpleNamespace as NS
        from v2_live_adapter import ActionSpec as A
        from v2_stream import CanvasLedger, design_review
        led = CanvasLedger()
        led.record([A(op="key", keys="r"), A(op="drag", point=(300, 300), end_point=(450, 380))],
                   [NS(status="advanced")] * 2, (0, 0, 1000, 1000))
        r = design_review("flow chart", led)
        self.assertEqual(r["status"], "design_review")
        self.assertIn("ctrl+z", r["message"])
        self.assertIn("double-click inside the shape", r["message"])
        self.assertEqual(r["drawn_so_far"], ["rect (300,300)-(450,380)"])


class CanvasMoveTests(unittest.TestCase):
    def test_selection_drag_moves_the_shape_in_the_ledger(self):
        from types import SimpleNamespace as NS
        from v2_live_adapter import ActionSpec as A
        from v2_stream import CanvasLedger
        B = (0, 0, 1000, 1000)
        led = CanvasLedger()
        led.record([A(op="key", keys="r"), A(op="drag", point=(300, 300), end_point=(450, 380)),
                    A(op="double", point=(375, 340)), A(op="type", text="Input")], [NS(status="advanced")] * 4, B)
        led.record([A(op="key", keys="v"), A(op="drag", point=(375, 340), end_point=(375, 540))],
                   [NS(status="advanced")] * 2, B)
        self.assertEqual(led.summary(), ["rect (300,500)-(450,580) 'Input'"])
        # the old spot is free again
        self.assertIsNone(led.clash([A(op="key", keys="r"), A(op="drag", point=(300, 300), end_point=(450, 380))], B))


class WipeGuardTests(unittest.TestCase):
    def test_select_all_delete_is_a_wipe(self):
        from v2_live_adapter import ActionSpec as A
        from v2_stream import wipes_everything
        self.assertTrue(wipes_everything([A(op="key", keys="ctrl+a"), A(op="key", keys="Delete")]))
        self.assertFalse(wipes_everything([A(op="click", point=(1, 1)), A(op="key", keys="Delete")]))


class ChangedButtonRecoverableTests(unittest.TestCase):
    def test_changed_button_is_recoverable(self):
        from v2_stream import recoverable
        self.assertTrue(recoverable({"status": "error", "reason": "error: Button changed before activation"}))


class SoleTextFieldTests(unittest.TestCase):
    def test_one_field_is_found_two_are_not(self):
        from types import SimpleNamespace as NS
        from v2_stream import sole_text_field
        self.assertEqual(sole_text_field([NS(label="Btn:Go"), NS(label="Edit:Your answer")]), "Edit:Your answer")
        self.assertIsNone(sole_text_field([NS(label="Edit:A"), NS(label="Edit:B")]))
        self.assertIsNone(sole_text_field([NS(label="Btn:Go")]))


class SoleTextFieldTests(unittest.TestCase):
    def test_one_field_is_found_two_are_not(self):
        from types import SimpleNamespace as NS
        from v2_stream import sole_text_field
        self.assertEqual(sole_text_field([NS(label="Btn:Go"), NS(label="Edit:Your answer")]), "Edit:Your answer")
        self.assertIsNone(sole_text_field([NS(label="Edit:A"), NS(label="Edit:B")]))
        self.assertIsNone(sole_text_field([NS(label="Btn:Go")]))


class ThinkingConfigTests(unittest.TestCase):
    def test_env_sets_level(self):
        import os
        from v2_stream import stream_live_config
        os.environ["SLIP_THINKING"] = "minimal"
        try:
            self.assertEqual(stream_live_config("x")["thinking_config"], {"thinking_level": "minimal"})
        finally:
            del os.environ["SLIP_THINKING"]
        self.assertNotIn("thinking_config", stream_live_config("x"))



class ActShapeTests(unittest.TestCase):
    def test_text_ignored_points_rounded_keys_only_exempt(self):
        from v2_live_adapter import ActionSpec
        from v2_stream import act_shape
        a = (ActionSpec(op="click", point=(830, 637)), ActionSpec(op="type", text="Attention"))
        b = (ActionSpec(op="click", point=(835, 640)), ActionSpec(op="type", text="Attention: context"))
        self.assertEqual(act_shape(a), act_shape(b))
        self.assertIsNone(act_shape((ActionSpec(op="key", keys="up"), ActionSpec(op="key", keys="left"))))
        self.assertNotEqual(act_shape(a), act_shape((ActionSpec(op="click", point=(200, 637)),)))


class ClickTextTests(unittest.TestCase):
    def test_click_with_text_becomes_click_then_type(self):
        from v2_live_adapter import ActionSpec
        from v2_stream import expand_click_text
        out = expand_click_text((ActionSpec(op="click", target_label="Cmb:Search", text="Optimum"),))
        self.assertEqual([a.op for a in out], ["click", "type"])
        self.assertEqual(out[1].text, "Optimum")
        self.assertEqual(out[0].text, "")


class PendingTypingTests(unittest.TestCase):
    def test_filler_dropped_and_unsubmitted_typing_reported(self):
        from types import SimpleNamespace as N
        from v2_live_adapter import ActionSpec
        from v2_stream import expand_click_text, pending_typing
        out = expand_click_text((ActionSpec(op="click", target_label="Link:Video", text="none"),))
        self.assertEqual([(a.op, a.text) for a in out], [("click", "")])
        acts = (ActionSpec(op="click", target_label="Edit:Address"), ActionSpec(op="type", text="youtube.com"))
        ok = [N(status="advanced"), N(status="advanced")]
        self.assertIn("youtube.com", pending_typing(acts, ok))
        acts2 = acts + (ActionSpec(op="key", keys="enter"),)
        self.assertEqual(pending_typing(acts2, ok + [N(status="advanced")]), "")


class LenientStepTests(unittest.TestCase):
    def test_step_shapes_the_model_sends(self):
        from v2_live_adapter import normalize_step
        self.assertEqual(normalize_step("click:242,375"), {"op": "click", "x": 242.0, "y": 375.0})
        self.assertEqual(normalize_step("scroll_up:10")["scroll_delta"], 10)
        self.assertEqual(normalize_step({"op": "scroll_down", "scroll_delta": 5})["scroll_delta"], -5)
        self.assertEqual(normalize_step({"op": "scroll_delta", "scroll_delta": -10}),
                         {"op": "scroll", "scroll_delta": -10})

    def test_key_with_text_types_then_presses(self):
        from v2_live_adapter import ActionSpec
        from v2_stream import expand_click_text
        out = expand_click_text((ActionSpec(op="key", keys="enter", text="asus_rtx_5070ti"),))
        self.assertEqual([(a.op, a.text, a.keys) for a in out], [("type", "asus_rtx_5070ti", ""), ("key", "", "enter")])

    def test_snap_to_small_control_only_when_near(self):
        from types import SimpleNamespace as N
        from v2_agent import snap_to_control
        box = N(control_type="50002", enabled=True, label="NVIDIA", bounds=(100, 100, 116, 116), center=(108, 108))
        self.assertEqual(snap_to_control((108, 90), [box]), (108, 108))        # 10 px above: snapped
        self.assertEqual(snap_to_control((108, 300), [box]), (108, 300))      # far away: unchanged
        canvas = N(control_type="50033", enabled=True, label="Drawing canvas", bounds=(0, 0, 999, 999), center=(500, 500))
        self.assertEqual(snap_to_control((108, 90), [canvas, box]), (108, 90))  # drawing: never snapped


class HoldLookTests(unittest.TestCase):
    def test_runtime_hold_and_look_in_preview(self):
        import v2_runtime
        self.assertEqual(v2_runtime._combo_vks("w+space"), [0x57, 0x20])
        self.assertEqual(v2_runtime._combo_vks("ctrl+notakey"), [])


class HumanCheckAndChecklistTests(unittest.TestCase):
    def test_human_checks_are_detected_but_ordinary_pages_are_not(self):
        from v2_stream import human_check_text
        for t in ("I am human", "I'm not a robot", "Click the button below to continue shopping",
                  "Press & Hold to confirm you are a human (and not a bot)", "Verify you are human"):
            self.assertIsNotNone(human_check_text([t]), t)
        for t in ("This site is protected by reCAPTCHA", "Human resources", "Add to cart", "Security settings"):
            self.assertIsNone(human_check_text([t]), t)

    def test_checklist_needs_on_screen_evidence(self):
        import v2_stream
        a = v2_stream.StreamAgent.__new__(v2_stream.StreamAgent)
        a.checklist, a.root, a.goal, a.done_steps = [], 1, "g", []
        orig = v2_stream.visible_text
        v2_stream.visible_text = lambda root: ["Added to cart", "Cart 1"]
        try:
            r = a.progress({"parts": ["keyboard", "water bottle", "mouse"]})
            self.assertEqual(r["status"], "recorded")
            self.assertEqual(a.progress({"finished": "keyboard", "evidence": "Added to cart"})["status"], "recorded")
            self.assertEqual(a.progress({"finished": "mouse", "evidence": "Added 2 items"})["status"],
                             "evidence_not_on_screen")
            self.assertEqual([c["state"] for c in a.checklist], ["done", "todo", "claimed"])
            self.assertIn("water bottle", a._anchor()["next"])
        finally:
            v2_stream.visible_text = orig


class LeaveGuardTest(unittest.TestCase):
    def test_leave_keys(self):
        from types import SimpleNamespace as N
        from v2_stream import leaves_the_window
        k = lambda s: [N(op="key", keys=s)]  # noqa: E731
        self.assertEqual(leaves_the_window(k("ctrl+w"), "sort the files into folders", "CabinetWClass"), "ctrl+w")
        self.assertIsNone(leaves_the_window(k("ctrl+shift+n"), "make a folder Trip", "CabinetWClass"))
        self.assertIsNone(leaves_the_window(k("ctrl+t"), "play it in google", "Chrome_WidgetWin_1"))
        self.assertEqual(leaves_the_window(k("ctrl+w"), "find the cheapest cable", "Chrome_WidgetWin_1"), "ctrl+w")
        self.assertIsNone(leaves_the_window(k("ctrl+w"), "Close the Paris tab", "Chrome_WidgetWin_1"))
        self.assertEqual(leaves_the_window(k("alt+f4"), "Close the Paris tab", "Chrome_WidgetWin_1",
                                           "Paris - Wikipedia - Google Chrome"), "alt+f4")
        self.assertIsNone(leaves_the_window(k("alt+f4"), "close darude sandstorm in edge", "Chrome_WidgetWin_1",
                                            "Darude - Sandstorm - YouTube - Personal - Microsoft\u200b Edge"))
        self.assertEqual(leaves_the_window(k("ctrl+w"), "close the dialog then rename it", "CabinetWClass",
                                           "sandbox - File Explorer"), "ctrl+w")
        self.assertIsNone(leaves_the_window(k("ctrl+l"), "go to bbc.co.uk", "Chrome_WidgetWin_1"))


class SpawnedWindowSafetyTests(unittest.TestCase):
    """12-18: the user's terminal was called 'a window your action opened' and closed."""

    def test_preexisting_window_is_never_spawned(self):
        from v2_stream import spawned_candidate
        self.assertFalse(spawned_candidate(111, 222, {111, 222}))
        self.assertFalse(spawned_candidate(111, 222, None))          # no snapshot: never claim

    def test_new_window_of_another_app_is_not_spawned(self):
        from unittest import mock
        from v2_stream import spawned_candidate
        pids = {111: 5, 222: 9}
        with mock.patch("win32process.GetWindowThreadProcessId", lambda h: (1, pids[h])), \
                mock.patch("win32gui.GetClassName", lambda h: "CASCADIA_HOSTING_WINDOW_CLASS"):
            self.assertFalse(spawned_candidate(111, 222, {222}))
        with mock.patch("win32process.GetWindowThreadProcessId", lambda h: (1, pids[h])), \
                mock.patch("win32gui.GetClassName", lambda h: "#32770"):
            self.assertTrue(spawned_candidate(111, 222, {222}))      # a system dialog
        with mock.patch("win32process.GetWindowThreadProcessId", lambda h: (1, 9)):
            self.assertTrue(spawned_candidate(111, 222, {222}))      # the target app's own window


class TitleMismatchTests(unittest.TestCase):
    def _agent(self, goal, start):
        import v2_stream as V
        a = V.StreamAgent.__new__(V.StreamAgent)
        a.root = 1
        a.__dict__["_goal"] = goal
        a._start_title = start
        return a

    def _check(self, goal, start, title, claim):
        from unittest import mock
        with mock.patch("bg_input.is_chromium", return_value=True), \
                mock.patch("win32gui.GetWindowText", return_value=title):
            return self._agent(goal, start)._title_mismatch(claim)

    def test_claim_not_in_title_bounces(self):
        self.assertTrue(self._check("go to youtube and play sawadika by lisa", "about:blank - Google Chrome",
                                    "Laissez Faire In Paradise - YouTube - Google Chrome",
                                    "Started playing SaWaDiKa by Lisa."))

    def test_matching_title_passes(self):
        self.assertIsNone(self._check("go to youtube and play sawadika by lisa", "about:blank - Google Chrome",
                                      "LISA - SaWaDiKa (Official Music Video) - YouTube - Google Chrome",
                                      "Started playing SaWaDiKa by Lisa."))

    def test_same_thing_when_different_asked_bounces(self):
        self.assertTrue(self._check("play a song by a different artist", "Darude - Sandstorm - YouTube - Google Chrome",
                                    "Darude - Sandstorm (Official Video) - YouTube - Google Chrome", "Playing Darude"))

    def test_different_thing_passes(self):
        self.assertIsNone(self._check("play a song by a different artist", "Darude - Sandstorm - YouTube - Google Chrome",
                                      "Zombie Nation - Kernkraft 400 - YouTube - Google Chrome",
                                      "Playing Zombie Nation, similar to Sandstorm"))


class FirstStepsAndGuardsTests(unittest.TestCase):
    def test_first_step_done(self):
        import v2_stream as V
        goal = "open 2048, and get to a score of 128, remember to start a new game first"
        self.assertEqual(V.first_steps_done(goal, ["click[Btn:Start New Game]"]), ["start a new game"])
        self.assertEqual(V.first_steps_done(goal, ["type('play2048.co')"]), [])

    def test_progress_lost_text(self):
        import v2_stream as V
        self.assertTrue(V._PROGRESS_LOST.search("Are you sure? All\xa0progress will be lost."))
        self.assertFalse(V._PROGRESS_LOST.search("Score 128 Best 808"))
        self.assertTrue(V._KEEP_LABEL.search("Btn:Cancel"))
        self.assertFalse(V._KEEP_LABEL.search("Btn:Start New Game"))

    def test_failed_request_not_carried(self):
        import time
        import v2_stream as V
        item = {"goal": "b", "status": "max_calls", "at": time.time(), "steps": [],
                "thread": [{"goal": "a", "status": "error", "answer": "could not run"}]}
        self.assertEqual(V.memory_line(item), "")
        item["thread"].append({"goal": "b", "status": "unverified"})
        self.assertNotIn("could not run", V.memory_line(item))


class TitleMismatchNumbersTests(TitleMismatchTests):
    def test_score_claim_not_bounced(self):
        self.assertIsNone(self._check("open 2048, and get to a score of 128", "about:blank - Google Chrome",
                                      "2048 - Play the Free Online Game - Google Chrome",
                                      "Reached a score of 136 in 2048, surpassing the target of 128."))


class TitleMismatchNamesTests(TitleMismatchTests):
    def test_generic_goal_words_not_bounced(self):
        self.assertIsNone(self._check("open wordle and solve today's puzzle", "about:blank - Google Chrome",
                                      "Wordle - The New York Times - Google Chrome",
                                      "Today's Wordle puzzle has been successfully solved with the word TREAD."))


class CheckboxChangesTests(unittest.TestCase):
    def test_flip_reported(self):
        import v2_stream as V
        out = V.checkbox_changes(["SONIC [ ]", "AUDIO [x]"], ["SONIC [x]", "AUDIO [ ]"])
        self.assertEqual(out["now_checked"], ["SONIC"])
        self.assertEqual(out["now_UNchecked"], ["AUDIO"])
        self.assertIsNone(V.checkbox_changes(["SONIC [ ]"], ["SONIC [ ]"]))


class PlaybackCheckTests(unittest.TestCase):
    def test_cover_version_is_flagged_when_artist_was_asked(self):
        import v2_stream as V
        txt = ["Now playing: Thunderstruck by 2CELLOS", "Search results"]
        msg = V.playback_mismatch("Fischer Thunderstruck by AC/DC", txt)
        self.assertIsNotNone(msg)
        self.assertIn("2CELLOS", msg)
        self.assertIn("AC/DC", msg)
        self.assertEqual(V.now_playing(txt), "Thunderstruck by 2CELLOS")

    def test_matching_artist_is_not_flagged(self):
        import v2_stream as V
        txt = ["Now playing: Thunderstruck by AC/DC"]
        self.assertIsNone(V.playback_mismatch("Play Thunderstruck by AC/DC", txt))
        self.assertIsNone(V.playback_mismatch("play Thunderstruck", ["Now playing: Thunderstruck by 2CELLOS"]))

    def test_no_now_playing_or_not_a_play_request(self):
        import v2_stream as V
        self.assertIsNone(V.playback_mismatch("play Thunderstruck by AC/DC", ["Search results"]))
        self.assertIsNone(V.playback_mismatch("open GitHub", ["Now playing: Thunderstruck by 2CELLOS"]))


class PlayTargetTests(unittest.TestCase):
    def test_generic_play_button_is_aimed_at_the_artist_row(self):
        from types import SimpleNamespace as NS
        import v2_stream as V
        cands = [NS(label="Btn:Play Thunderstruck", enabled=True),
                 NS(label="Link:2CELLOS", enabled=True),
                 NS(label="Btn:Thunderstruck AC/DC", enabled=True),
                 NS(label="Btn:Play Thunderstruck…s Beethoven)", enabled=True)]
        self.assertEqual(
            V.prefer_artist_play_target("Play Thunderstruck", cands,
                                        "Play music to Thunderstruck by AC/DC."),
            "Btn:Thunderstruck AC/DC")
        self.assertIsNone(V.prefer_artist_play_target("Play Thunderstruck", cands, "play Thunderstruck"))
        self.assertIsNone(V.prefer_artist_play_target("Btn:Thunderstruck AC/DC", cands,
                                                      "play Thunderstruck by AC/DC"))
        self.assertIsNone(V.prefer_artist_play_target("Play Back in Black", cands,
                                                      "play Thunderstruck by AC/DC"))

    def test_row_context_labels_disambiguate_play_buttons(self):
        from live_perception import ControlCandidate
        import v2_stream as V

        def C(label, bounds, ct="50000"):
            return ControlCandidate(label=label, bounds=bounds, control_type=ct, enabled=True)

        cands = [
            # top result card: Play has no title/artist in its own name
            C("Thunderstruck", (1191, 432, 1993, 536), "50029"),
            C("Thunderstruck", (1303, 458, 1462, 488), "50029"),
            C("Song • AC/DC", (1303, 489, 1411, 510), "50029"),
            C("AC/DC", (1367, 489, 1411, 510), "50005"),
            C("Play", (1928, 460, 1977, 508)),
            # 2CELLOS row (playing)
            C("Thunderstruck", (1191, 552, 1993, 616), "50029"),
            C("Thunderstruck", (1263, 563, 1370, 585), "50029"),
            C("2CELLOS", (1263, 587, 1323, 607), "50005"),
            C("Pause Thunderstruck", (1203, 560, 1252, 608)),
            # official AC/DC row
            C("Thunderstruck", (1191, 680, 1993, 744), "50029"),
            C("Thunderstruck", (1263, 691, 1370, 713), "50029"),
            C("AC/DC", (1263, 715, 1327, 735), "50005"),
            C("Song More options for Thunderstruck Add to Liked Songs", (1730, 696, 1981, 728), "50029"),
            C("Play Thunderstruck", (1203, 688, 1252, 736)),
            # a cover with a different title must not match AC/DC
            C("Thunderstruck (AC/DC Meets Beethoven)", (1191, 744, 1993, 808), "50029"),
            C("Play Thunderstruck (AC/DC Meets Beethoven)", (1203, 752, 1252, 800)),
        ]
        ann = V.annotate_row_context(cands)
        labels = [c.label for c in ann]
        self.assertIn("Play — Thunderstruck / AC/DC", labels)
        self.assertIn("Pause Thunderstruck — 2CELLOS", labels)
        self.assertIn("Play Thunderstruck — AC/DC", labels)
        self.assertTrue(all("More options" not in x for x in labels if x.startswith(("Play", "Pause"))))
        self.assertEqual(
            V.prefer_artist_play_target("Play Thunderstruck", ann, "Thunderstruck by AC/DC"),
            "Play — Thunderstruck / AC/DC")


class CanvasDetectionTests(unittest.TestCase):
    def test_excalidraw_is_a_canvas_but_spotify_and_docs_are_not(self):
        import v2_stream as V
        self.assertTrue(V.looks_like_canvas("Excalidraw Whiteboard - Google Chrome",
                                            "Visible controls: Doc:Excalidraw Whiteboard, Btn:Rectangle"))
        self.assertFalse(V.looks_like_canvas("Search for Thunderstruck AC/DC | Spotify - Google Chrome",
                                             "Visible controls: Btn:Play Thunderstruck, Cmb:What do you want to play?"))
        self.assertFalse(V.looks_like_canvas("Ethan Dsouza - Google Docs", "Visible controls: Edit:Rename"))


class ToggleFilterTests(unittest.TestCase):
    def test_toggle_only_attributed_to_the_clicked_control(self):
        from types import SimpleNamespace as NS
        import v2_stream as V
        click_thunder = [NS(op="click", target_label="Btn:Play Thunderstruck")]
        flip = "'Pause KryHits' now reads 'Play KryHits'"
        self.assertFalse(V.toggle_matches_actions(flip, click_thunder))
        click_kry = [NS(op="click", target_label="Btn:Play KryHits")]
        self.assertTrue(V.toggle_matches_actions(flip, click_kry))
        generic = [NS(op="click", target_label="Btn:Pause")]
        self.assertTrue(V.toggle_matches_actions("'Pause Back In Black' now reads 'Play Back In Black'", generic))
        self.assertFalse(V.toggle_matches_actions(flip, [NS(op="key", keys="ctrl+l")]))


class ArrivalNoteTests(unittest.TestCase):
    def test_link_note_does_not_forbid_switching_tabs(self):
        import v2_stream as V
        acts = [type("A", (), {"op": "click", "target_label": "Link:Story"})()]
        note = V.arrival_note(acts, ["Address and search bar = \"news.ycombinator.com\""],
                              ["Address and search bar = \"example.com/story\""],
                              "Story - example.com", {})
        self.assertIn("SUCCESS: the link worked", note)
        self.assertNotIn("switch tabs", note)


class VoiceSessionTimeoutTests(unittest.TestCase):
    def test_voice_uses_long_session_timeout(self):
        args = types.SimpleNamespace(timeout=60, voice_timeout=24 * 60 * 60)
        self.assertEqual(v2_stream._effective_session_timeout(args, True), 24 * 60 * 60)

    def test_typed_requests_keep_the_regular_timeout(self):
        args = types.SimpleNamespace(timeout=60, voice_timeout=24 * 60 * 60)
        self.assertEqual(v2_stream._effective_session_timeout(args, False), 60)


class TargetedArtAndContextTests(unittest.TestCase):
    def test_upstream_repeat_ceiling_is_restored(self):
        self.assertEqual(v2_stream.MAX_REPEATS, 6)

    def test_canvas_legacy_batches_stop_after_one_stroke(self):
        from v2_live_adapter import ActionSpec as A
        actions = [
            A(op="key", keys="p"),
            A(op="drag", point=(100, 100), end_point=(220, 180)),
            A(op="drag", point=(240, 100), end_point=(360, 180)),
            A(op="type", text="label"),
        ]
        kept, deferred = v2_stream.limit_canvas_batch(actions, None)
        self.assertEqual(kept, tuple(actions[:2]))
        self.assertEqual(deferred, 2)

    def test_non_canvas_actions_keep_the_existing_batch(self):
        from v2_live_adapter import ActionSpec as A
        actions = [A(op="click", target_label="Btn:Open"),
                   A(op="drag", point=(100, 100), end_point=(200, 200))]
        kept, deferred = v2_stream.limit_canvas_batch(actions, None)
        self.assertEqual(kept, tuple(actions))
        self.assertEqual(deferred, 0)

    def test_canvas_detector_recognizes_native_paint_apps(self):
        self.assertTrue(v2_stream.looks_like_canvas("Untitled - Microsoft Paint"))
        self.assertTrue(v2_stream.looks_like_canvas("drawing.paint.net - Chrome"))
        self.assertFalse(v2_stream.looks_like_canvas("Spotify - Google Chrome"))

    def test_canvas_ledger_keeps_freehand_tool_selected(self):
        from types import SimpleNamespace as NS
        from v2_live_adapter import ActionSpec as A
        ledger = v2_stream.CanvasLedger()
        ledger.record([A(op="key", keys="p"),
                       A(op="drag", point=(100, 100), end_point=(180, 160))],
                      [NS(status="advanced"), NS(status="advanced")], (0, 0, 1000, 1000))
        self.assertEqual(ledger.tool, "draw")

    def test_task_memory_repeats_goal_progress_and_canvas(self):
        memory = v2_stream.task_memory_snapshot(
            "Draw a face and write abakan neamogus",
            ["draw_path: face outline"],
            [{"part": "write the text", "state": "todo", "evidence": ""}],
            ["draw (100,100)-(300,400)"],
            "keep the face",
        )
        self.assertIn("Current user request: Draw a face", memory)
        self.assertIn("draw_path: face outline", memory)
        self.assertIn("write the text [todo]", memory)
        self.assertIn("Verified canvas contents", memory)
        self.assertIn("keep the face", memory)
        self.assertGreaterEqual(memory.count("\n"), 3)

    def test_live_config_registers_optional_drawing_tools(self):
        names = [item["name"] for item in v2_stream.stream_live_config("draw a sketch")[
            "tools"][0]["function_declarations"]]
        self.assertIn("draw_path", names)
        self.assertIn("draw_text", names)

    def test_stroke_font_writes_text_left_to_right(self):
        from stroke_font import layout_text
        strokes = layout_text("abakan neamogus", 120, 400, 36)
        points = [point for stroke in strokes for point in stroke]
        self.assertGreaterEqual(len(strokes), 10)
        self.assertTrue(all(120 <= x <= 1000 and 400 <= y <= 1000 for x, y in points))
        self.assertLess(min(x for x, _ in points), max(x for x, _ in points))
        self.assertLess(max(y for _, y in points) - min(y for _, y in points), 80)

    def test_stroke_font_refuses_unsupported_cyrillic(self):
        from stroke_font import layout_text
        with self.assertRaises(ValueError):
            layout_text("привет", 100, 100, 36)
