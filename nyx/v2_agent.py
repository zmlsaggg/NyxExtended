"""Closed-loop, self-correcting Nyx V2 agent for real Windows workflows.

Runs directly on any app open on the target display (Paint, Blender, Discord,
Settings, Browser) without opening or closing the user's windows:
  observe -> Gemini 4 Live (1-4 actions or done) -> execute (virtual black
  cursor + synthetic pen, strict_scene=False for safe steps) -> fresh frame
  feedback -> self-correct until done or user halts.

Hard safety brakes remain active:
- `commit_barrier=True` (send/delete/buy/submit) refuses without authorization.
- User physical override on the agent display, F12, or VAD speech halts immediately.
- All mouse/drag/keyboard inputs stay fenced to the target display.
"""
from __future__ import annotations

import dataclasses

import os
import re
import argparse
import asyncio
import json
import sys
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Sequence

from live_perception import ControlCandidate, LivePerceptionPipeline
import nyx1_eye
from os_events import OsEvents, SceneBus, Stamp, list_monitors
from v2_contract import Decision, Observation, Point, Rect
from v2_executor import Executor, Step, StepResult
from v2_result import verdict, visible_text
from v2_live_adapter import (
    ActionSpec,
    GeminiLiveTransport,
    V2_ACT_TOOL,
    build_uia_candidate_provider,
    format_uia_control_list,
    v2_live_config,
)
from v2_runtime import (
    DeskLike,
    DisplayDesk,
    SceneFeed,
    evidence_region,
    label_matches,
    primary_bounds,
    snap_uia_candidate,
)


V2_DONE_TOOL: dict[str, Any] = {
    "name": "done",
    "behavior": "NON_BLOCKING",
    "description": "Call when the user's goal is visibly complete on screen, or explain why it cannot be completed.",
    "parameters": {
        "type": "OBJECT",
        "required": ["summary"],
        "properties": {
            "summary": {"type": "STRING", "description": "One-sentence summary of what is now on screen."},
        },
    },
}


def agent_live_config(
    *,
    media_resolution: str = "MEDIA_RESOLUTION_MEDIUM",
    low_resolution: bool = False,
    compress_trigger_tokens: int = 2500,
    compress_target_tokens: int = 1000,
) -> dict[str, Any]:
    """Compact Gemini 4 Live config with both `act` (1-4 steps) and `done` tools."""
    cfg = v2_live_config(
        system_instruction=(
            "You are in a live self-correcting loop. After each action you receive a fresh "
            "screenshot, Visible controls list, and short status. When Visible controls are listed, "
            "set target_label to the exact visible control name so the runtime clicks the exact control. "
            "Put deliberate repetitions in one batch; never replay the last batch. "
            "Batch 2-4 obvious sequential steps in steps[] when all targets are already on screen "
            "(e.g. click buttons in sequence, or type + Enter). Only set commit_barrier=true for "
            "irreversible external actions (send message, delete, pay, submit form) — NOT for typing "
            "a search query or naming a new folder. Call `done` as soon as the goal is visibly achieved."
        ),
        low_resolution=low_resolution,
        media_resolution=media_resolution,
        compress_trigger_tokens=compress_trigger_tokens,
        compress_target_tokens=compress_target_tokens,
    )
    decls = list(cfg["tools"][0]["function_declarations"])
    decls.append(V2_DONE_TOOL)
    cfg["tools"] = [{"function_declarations": decls}]
    return cfg


_KEY_ALIASES = {"esc": "escape", "return": "enter", "del": "delete", "ins": "insert", "control": "ctrl",
                "pgup": "pageup", "pgdn": "pagedown", "windows": "win", "cmd": "win", "option": "alt"}


def normalize_keys(keys: str) -> str:
    """'Alt+Up Arrow' -> 'alt+up', 'Page Down' -> 'pagedown' (live: a spaced key name was a
    malformed action and ended the run)."""
    parts = []
    for k in keys.split("+"):
        k = re.sub(r"\s*arrow\s*", " ", k.strip().casefold()).strip()
        k = re.sub(r"\bkey\b", "", k).replace(" ", "")
        # 'numpad_1', 'num 1', 'kp1', 'keypad1' -> 'numpad1'
        k = re.sub(r"^(?:numpad|num|kp|keypad)_?(\d|plus|minus|multiply|divide|decimal)$", r"numpad\1", k)
        parts.append(_KEY_ALIASES.get(k, k))
    return "+".join(p for p in parts if p) or keys


def focused_text_contains(text: str) -> bool:
    """True when the focused UI element's value or name contains `text` (case-insensitive)."""
    try:
        import comtypes.client
        lib = comtypes.client.GetModule("UIAutomationCore.dll")
        auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
        el = auto.GetFocusedElement()
        got = el.CurrentName or ""
        try:
            pat = el.GetCurrentPattern(10002)                     # ValuePattern
            if pat:
                got += " " + (pat.QueryInterface(lib.IUIAutomationValuePattern).CurrentValue or "")
        except Exception:
            pass
        return text.strip().casefold() in got.casefold()
    except Exception:
        return False


def _is_window_itself(pt, names) -> bool:
    """The point hits only the top-level window or its page (named like the window title):
    no control is there, so it is a canvas (live: Excalidraw read as its Chrome window)."""
    try:
        import win32gui
        roots = [win32gui.GetAncestor(win32gui.WindowFromPoint((int(pt[0]), int(pt[1]))), 2),
                 # Our launcher bar can sit over the spot (live: YouTube under its caption
                 # panel), so also compare with the window the user is working in.
                 win32gui.GetAncestor(win32gui.GetForegroundWindow(), 2)]
        titles = [(win32gui.GetWindowText(r) or "").strip() for r in roots if r]
    except Exception:
        return False
    for title in titles:
        if not title:
            continue
        # "Page - Google Chrome" or, with a profile, "Page - Google Chrome - Ethan D"
        if any(n.strip() and (n.strip() == title or title.startswith(n.strip() + " - ")) for n in names):
            return True
    return False



_CLICKABLE = {"50000", "50002", "50003", "50004", "50005", "50007", "50011", "50013", "50019", "50024", "50031"}
_SURFACE_NAMES = ("drawing canvas", "canvas", "drawing area")


def snap_to_control(pt, candidates, radius: int = 30):
    """Move a click that landed just outside a small control onto its centre. Leaves the
    point alone when it is already on a control, on a drawing surface, or nothing is near."""
    x, y = pt
    for c in candidates:
        l, t, r, b = c.bounds
        if l <= x < r and t <= y < b and (str(c.control_type) in _CLICKABLE
                                          or c.label.strip().casefold() in _SURFACE_NAMES):
            return pt
    if _hits_interactive(pt):
        # The point is on a real control that just isn't in the listed candidates (live:
        # Amazon's search box missing from Visible controls; snapping moved four clicks off it).
        return pt
    best, best_d = None, radius + 1
    for c in candidates:
        if str(c.control_type) not in _CLICKABLE or not c.enabled:
            continue
        l, t, r, b = c.bounds
        if (r - l) > 400 or (b - t) > 120:                # only small targets need help aiming
            continue
        dx = max(l - x, 0, x - (r - 1))
        dy = max(t - y, 0, y - (b - 1))
        d = (dx * dx + dy * dy) ** 0.5
        if d < best_d:
            best, best_d = c, d
    return best.center if best is not None else pt


def _hits_interactive(pt) -> bool:
    """What is actually under the point (live UIA hit test): an interactive control or text field?"""
    try:
        import ctypes
        import comtypes.client
        lib = comtypes.client.GetModule("UIAutomationCore.dll")
        auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)

        import win32gui
        top = win32gui.GetAncestor(win32gui.WindowFromPoint((int(pt[0]), int(pt[1]))), 2)
        if win32gui.GetClassName(top) == "NyxRustHud":
            return True                                    # our bar is over it: can't tell, don't move
        el = auto.ElementFromPoint(lib.tagPOINT(int(pt[0]), int(pt[1])))
        walker = auto.ControlViewWalker
        for _ in range(3):
            if not el:
                return False
            ct = str(el.CurrentControlType)
            if ct in _CLICKABLE:
                return True
            if ct in ("50030", "50033", "50032"):          # reached the page, a pane or the window
                return False
            el = walker.GetParentElement(el)
    except Exception:
        return True                                        # unsure: don't move the click
    return False



def ocr_point(root: int, label: str) -> tuple[int, int] | None:
    """Screen point of `label` read with Windows OCR inside the window, or None when it is
    missing or not unique. Runs in its own thread (the OCR helper starts its own loop)."""
    label = re.sub(r"\s+", " ", (label or "").strip())
    if not label or len(label) > 60:
        return None
    try:
        import concurrent.futures
        import mss
        import numpy as np
        import win32gui
        import targeting
        l, t, r, b = win32gui.GetWindowRect(root)
        if r - l < 20 or b - t < 20:
            return None
        with mss.mss() as sct:
            img = np.asarray(sct.grab({"left": l, "top": t, "width": r - l, "height": b - t}))
        def find():
            try:
                return targeting.label_center(img, label)
            except ValueError:
                # Labels often carry the role or punctuation the screen doesn't show.
                bare = re.sub(r"[^\w\s.]", " ", label).strip()
                if bare and bare != label:
                    try:
                        return targeting.label_center(img, bare)
                    except ValueError:
                        return None
                return None
        with concurrent.futures.ThreadPoolExecutor(1) as ex:
            got = ex.submit(find).result(timeout=3.0)
        return (l + int(got[0]), t + int(got[1])) if got else None
    except Exception:
        return None

def drop_outside_file_list(pt) -> str | None:
    """Sandbox mode: a drag may only drop inside Explorer's file list. Night 12-16: drags onto
    the navigation pane's pinned 'Pictures'/'Documents'/'Music' moved sandbox files into the
    user's real folders (the window never left the sandbox, so the window guard saw nothing).
    Fails closed: if the drop point can't be read, the drag is refused."""
    try:
        import comtypes.client
        lib = comtypes.client.GetModule("UIAutomationCore.dll")
        auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
        el = auto.ElementFromPoint(lib.tagPOINT(int(pt[0]), int(pt[1])))
        walker = auto.ControlViewWalker
        for _ in range(8):
            if not el:
                break
            ct = str(el.CurrentControlType)
            if ct in ("50023", "50024"):             # Tree / TreeItem: the navigation pane
                break
            if ct in ("50008", "50007", "50029"):   # the file list, a file, a details row
                return None
            if ct in ("50032", "50033"):             # reached the window or a top pane
                break
            el = walker.GetParentElement(el)
    except Exception:
        pass
    return ("drop refused: in this task, drag files only onto folders in the file list (the "
            "middle of the window). The side pane and address bar lead to folders outside the "
            "task folder. Nothing was moved.")


def describe_point(pt) -> str:
    """What a click at this screen point lands on, for the model to read back: the nearest
    named control under it, or 'empty area'. Live: nine round-number clicks on YouTube results,
    each reported only as 'advanced', so it never learned it was hitting nothing."""
    names = {"50000": "Btn", "50005": "Link", "50004": "Edit", "50002": "Chk", "50003": "Cmb",
             "50007": "Item", "50024": "Item", "50013": "Rad", "50019": "Tab", "50020": "Text", "50006": "Img"}
    try:
        import comtypes.client
        lib = comtypes.client.GetModule("UIAutomationCore.dll")
        auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
        el = auto.ElementFromPoint(lib.tagPOINT(int(pt[0]), int(pt[1])))
        walker = auto.ControlViewWalker
        text = ""
        for _ in range(4):
            if not el:
                break
            ct = str(el.CurrentControlType)
            nm = (el.CurrentName or "").strip()
            if ct in _CLICKABLE or ct in ("50004", "50003"):
                return f"{names.get(ct, 'Ctl')}:{nm[:70]}" if nm else f"an unnamed {names.get(ct, 'control')}"
            if ct in ("50030", "50033", "50032"):
                break
            if nm and not text:
                text = nm[:60]
            el = walker.GetParentElement(el)
        return f"text '{text}' (not a button or link)" if text else "empty area (no button, link or text)"
    except Exception:
        return "unknown"


def scroll_into_view_point(root, label: str):
    """Find a control by name anywhere in the window (also off screen), scroll it into view
    and return its centre, or None."""
    if not root or not label:
        return None
    try:
        import time as _t
        import comtypes.client
        lib = comtypes.client.GetModule("UIAutomationCore.dll")
        auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
        top = auto.ElementFromHandle(root)
        want = label.strip().rstrip("\u2026.").strip().casefold()
        if len(want) < 3:
            return None
        el = top.FindFirst(4, auto.CreatePropertyCondition(30005, label.strip()))   # exact name
        if not el:
            types = [auto.CreatePropertyCondition(30003, t) for t in (50000, 50002, 50005, 50007, 50011, 50013, 50019, 50024)]
            cond = types[0]
            for c in types[1:]:
                cond = auto.CreateOrCondition(cond, c)
            found = top.FindAll(4, cond)
            names = []
            for i in range(min(found.Length, 4000)):
                e = found.GetElement(i)
                nm = (e.CurrentName or "").strip().casefold()
                if nm.startswith(want):
                    el = e
                    break
                names.append((e, nm))
            if not el:
                # The model reads titles off the video, which rarely match the control's full
                # name (live: YouTube titles "not in Visible controls"). Take the control whose
                # name holds most of the words asked for (at least 70% of them).
                import re as _re
                words = {w for w in _re.findall(r"[\w']+", want) if len(w) >= 3}
                best, best_k = None, 0.0
                for e, nm in names:
                    if not nm:
                        continue
                    have = set(_re.findall(r"[\w']+", nm))
                    k = len(words & have) / len(words) if words else 0.0
                    if k > best_k or (k == best_k and best is not None and len(nm) < len(best[1])):
                        best, best_k = (e, nm), k
                if best and best_k >= 0.7 and len(words) >= 2:
                    el = best[0]
        if not el:
            return None
        try:
            sip = el.GetCurrentPattern(10017).QueryInterface(lib.IUIAutomationScrollItemPattern)
            sip.ScrollIntoView()
            _t.sleep(0.35)
        except Exception:
            # No scroll pattern (Chrome's tabs): fine if it is already on screen (12-16: the model
            # asked for 'W - Paris - Wikipedia', the tab is 'Paris - Wikipedia'; it guessed a
            # point instead, closed the wrong tab).
            pass
        r = el.CurrentBoundingRectangle
        if el.CurrentIsOffscreen or r.right <= r.left or r.bottom <= r.top:
            return None
        return ((r.left + r.right) // 2, (r.top + r.bottom) // 2)
    except Exception:
        return None


def _resolve_on() -> bool:
    return os.environ.get("SLIP_RESOLVE", "1") != "0"


def _label_words(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", text.casefold()) if len(w) > 1 or w.isdigit()]


def value_point(root: int, label: str) -> tuple[int, int] | None:
    """Centre of the one on-screen box whose shown value is the label's text."""
    m = re.search(r'=\s*"([^"]+)"', label or "")
    want = (m.group(1) if m else re.sub(r"^\w{2,6}:", "", label or "")).strip().casefold()
    want = re.sub(r"\s*\(.*$", "", want) if not m else want
    if not want or len(want) > 80:
        return None
    try:
        import comtypes.client
        import win32gui
        lib = comtypes.client.GetModule("UIAutomationCore.dll")
        auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
        wl, wt, wr, wb = win32gui.GetWindowRect(root)
        cond = auto.CreateOrCondition(auto.CreatePropertyCondition(30003, 50004),
                                      auto.CreateOrCondition(auto.CreatePropertyCondition(30003, 50003),
                                                             auto.CreatePropertyCondition(30003, 50000)))
        found = auto.ElementFromHandle(root).FindAll(4, cond)
        hits = []
        for i in range(min(found.Length, 300)):
            el = found.GetElement(i)
            try:
                v = el.GetCurrentPropertyValue(30045)
                if not isinstance(v, str) or v.strip().casefold() != want or el.CurrentIsOffscreen:
                    continue
                rc = el.CurrentBoundingRectangle
                cx, cy = (rc.left + rc.right) // 2, (rc.top + rc.bottom) // 2
                if wl <= cx < wr and wt <= cy < wb and rc.right - rc.left > 8:
                    hits.append((cx, cy))
            except Exception:
                continue
        return hits[0] if len(hits) == 1 else None
    except Exception:
        return None


def _button_sized(bounds: Rect) -> bool:
    """A named box this small is a tool, not a page (12-23 Method Draw, miniPaint: every tool is a plain
    <div>, and naming one was refused as "the whole page"). SLIP_SMALL_SURFACE=0 refuses it as before."""
    w, h = bounds[2] - bounds[0], bounds[3] - bounds[1]
    return os.environ.get("SLIP_SMALL_SURFACE", "1") != "0" and 0 < w <= 220 and 0 < h <= 120


def closest_label(label: str, candidates):
    """The enabled control whose name shares the most words with `label`, if it clearly
    beats the runner-up and covers most of the label (never a one-word coincidence)."""
    for dots in ("…", "..."):
        if dots in label:
            # The listing elides long names ("Real McCoy - Anothe…, 59 seconds") and the model
            # echoes that form, often without its Link: prefix (12-18 similar-song refusal).
            pre, _, post = label.partition(dots)
            pre, post = pre.strip().casefold(), post.strip().casefold()
            if len(pre) >= 4:
                hits = [c for c in candidates if getattr(c, "enabled", True) and c.label
                        and c.label.strip().casefold().startswith(pre)
                        and c.label.strip().casefold().endswith(post)]
                if hits and len({" ".join(c.label.split()) for c in hits}) == 1:
                    return hits[0]
            break
    want = set(_label_words(label))
    if not want:
        return None
    scored = []
    for c in candidates:
        if not getattr(c, "enabled", True) or not c.label:
            continue
        have = set(_label_words(c.label))
        if not have:
            continue
        common = len(want & have)
        if not common:
            continue
        cover = common / len(want)
        jacc = common / len(want | have)
        scored.append((cover + jacc, cover, c))
    if not scored:
        return None
    scored.sort(key=lambda s: -s[0])
    best = scored[0]
    if len(want) == 1:
        # One word: only when exactly one control has it (no coincidences).
        names = {" ".join(s[2].label.split()) for s in scored}
        return best[2] if len(names) == 1 else None
    if best[1] < 0.6:
        return None
    if len(scored) > 1 and scored[1][0] >= best[0] - 0.15 and scored[1][2].label != best[2].label:
        return None
    return best[2]


# Apps that send a key to the panel under the REAL mouse. Everywhere else the key goes to the focused window, and moving
# the user's own cursor at every key press only grabbed it from their hand (12-24: every Enter in Chrome).
_POINTER_KEY_CLASSES = ("GHOST_WindowClass", "UnrealWindow", "UnityContainerWndClass")


def _keys_follow_pointer(root: int) -> bool:
    mode = os.environ.get("SLIP_KEY_POINTER", "1")
    if mode in ("0", "all"):
        return mode == "all"
    try:
        import win32gui
        return win32gui.GetClassName(root) in _POINTER_KEY_CLASSES
    except Exception:
        return False


@dataclass(frozen=True, slots=True)
class TurnRecord:
    turn: int
    status: str
    feedback: str
    actions: tuple[ActionSpec, ...] = ()
    step_results: tuple[StepResult, ...] = ()
    tokens: int | None = None
    elapsed_ms: float = 0.0


@dataclass(frozen=True, slots=True)
class TaskOutcome:
    status: str  # done requires caller-specified evidence; model claims alone are unverified
    summary: str
    turns: tuple[TurnRecord, ...] = ()
    total_tokens: int = 0
    total_ms: float = 0.0


class _DoneAwareTransport(GeminiLiveTransport):
    """GeminiLiveTransport subclass that also recognizes the `done` tool call."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.done_summary: str | None = None

    async def infer(self, payload):
        self.done_summary = None
        self.last_actions = ()
        self.last_payload = payload
        sent_ns = await self._send_payload(payload)
        chosen_call, first_output_ns, tool_ns, tokens_total, interrupted = await self._receive_turn()

        if interrupted or chosen_call is None:
            from live_perception import ModelIntent
            return ModelIntent(
                scene_id=payload.scene_id,
                intent_id=payload.intent_id,
                sent_ns=sent_ns,
                first_output_ns=first_output_ns,
                tool_ns=tool_ns,
                tokens=tokens_total,
            )

        name = getattr(chosen_call, "name", None) or (
            chosen_call.get("name") if isinstance(chosen_call, dict) else ""
        )
        args = getattr(chosen_call, "args", None) or (
            chosen_call.get("args") if isinstance(chosen_call, dict) else {}
        ) or {}
        if name == "done":
            from live_perception import ModelIntent
            self.done_summary = str(args.get("summary") or "Completed")
            return ModelIntent(
                scene_id=payload.scene_id,
                intent_id=payload.intent_id,
                sent_ns=sent_ns,
                first_output_ns=first_output_ns,
                tool_ns=tool_ns or self._clock_ns(),
                tokens=tokens_total,
            )

        from v2_live_adapter import parse_tool_call_to_intent
        actions = self._parse_all_calls(self._last_turn_calls or (chosen_call,), payload)
        self.last_actions = actions
        return parse_tool_call_to_intent(
            chosen_call,
            payload,
            sent_ns=sent_ns,
            first_output_ns=first_output_ns,
            tool_ns=tool_ns or self._clock_ns(),
            tokens=tokens_total,
        )


def _clamp(rect: Rect, bounds: Rect) -> Rect | None:
    l, t = max(rect[0], bounds[0]), max(rect[1], bounds[1])
    r, b = min(rect[2], bounds[2]), min(rect[3], bounds[3])
    return (l, t, r, b) if r > l and b > t else None


async def wait_for_model(awaitable, bus, intent):
    """Cancel stalled cloud I/O on local override, never cancel mid-dispatch."""
    task = asyncio.ensure_future(awaitable)
    try:
        while not task.done():
            if bus.ids[1] != intent:
                return None
            await asyncio.wait((task,), timeout=.025)
        return task.result()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def action_signature(actions):
    return tuple((a.op, (a.target_label or "").strip().casefold(),
                  a.point, a.end_point, getattr(a, "end_label", None),
                  a.scroll_delta, a.text, a.keys) for a in actions)


class ClosedLoopAgent:
    """Autonomous self-correcting observe -> act(1-4) -> feedback loop over V2 modules."""

    def __init__(
        self,
        session: Any,
        desk: DeskLike,
        *,
        arm: str = "ordered_jpeg",
        bus: SceneBus | None = None,
        root_provider: Callable[[], int | None] | None = None,
        uia_candidates_provider: Callable[[Observation], Sequence[ControlCandidate]] | None = None,
        pad_px: int = 64,
        evidence_timeout_ms: float = 450.0,
        approach_settle_ms: float = 40.0,
        approach_ceiling_ms: float = 120.0,
    ) -> None:
        self.desk = desk
        self.bus = bus or SceneBus()
        self.transport = _DoneAwareTransport(session, ack_tool_calls=True)
        self.pipeline = LivePerceptionPipeline(
            transport=self.transport,
            arm=arm,  # type: ignore[arg-type]
        )
        self.transport.on_trailing_tokens = self.pipeline.meter.record
        self.feed = SceneFeed(self.pipeline)
        self.bus.subscribe(self.feed)
        self.executor = Executor(self.bus)
        self.root_provider = root_provider
        self.uia_candidates_provider = uia_candidates_provider or (
            build_uia_candidate_provider(root_provider) if root_provider is not None else None
        )
        self.pad_px = int(pad_px)
        self.evidence_timeout_ms = float(evidence_timeout_ms)
        self.approach_settle_ms = float(approach_settle_ms)
        self.approach_ceiling_ms = float(approach_ceiling_ms)
        self.focused_provider: Callable[[Rect], str] | None = None

    async def _observe(self, instruction: str) -> tuple[Observation, Stamp]:
        self.feed.sync()
        stamp = self.bus.stamp()
        bounds = primary_bounds(self.desk)
        jpeg = await asyncio.to_thread(self.desk.frame)
        return (
            Observation(
                timestamp_ns=self.bus.clock(),
                scene_id=stamp.scene_id,
                intent_id=stamp.intent_id,
                bounds=bounds,
                jpeg=jpeg,
                instruction=instruction,
            ),
            stamp,
        )

    def _checked_click(self, cmd: str, local, screen_pt, root) -> dict[str, Any]:
        """Click on a surface with no control list: move, short pause (games ignore a click
        that lands in the same instant as the move), click, then look whether anything
        changed around the point. A click that changed nothing is reported as a miss."""
        import time as _t
        import visual_snap
        before = visual_snap.grab(screen_pt[0], screen_pt[1], 90)
        res = self._run_desk([f"movepx {local[0]} {local[1]}", "pausems 40",
                              f"{cmd} {local[0]} {local[1]}"], root)
        _t.sleep(0.18)
        after = visual_snap.grab(screen_pt[0], screen_pt[1], 90)
        changed = visual_snap.patch_changed(before[0] if before else None, after[0] if after else None)
        if changed is False:
            self.click_checks.append(screen_pt)
        return res

    click_checks: list = []

    def _run_desk(self, commands: Sequence[str], root: int | None = None) -> dict[str, Any]:
        if not self.desk.execute:
            raise RuntimeError("preview only")
        prev_root = getattr(self.desk, "target_root", None)
        has_root = hasattr(self.desk, "target_root")
        if has_root and root is not None:
            self.desk.target_root = root
        try:
            res = self.desk.run(list(commands))
        finally:
            if has_root:
                self.desk.target_root = prev_root
        if res.get("error"):
            raise RuntimeError(str(res["error"]))
        return res

    def _nearby_labels(self, pt: Point, candidates: Sequence[ControlCandidate], radius_px: int = 200) -> str:
        if not candidates:
            return ""
        r2 = radius_px * radius_px
        scored: list[tuple[int, str]] = []
        for c in candidates:
            if not c.enabled or not c.label:
                continue
            cx, cy = c.center
            d2 = (cx - pt[0]) ** 2 + (cy - pt[1]) ** 2
            if d2 <= r2:
                scored.append((d2, c.label))
        scored.sort(key=lambda item: item[0])
        seen: list[str] = []
        for _, lbl in scored:
            if lbl not in seen:
                seen.append(lbl)
            if len(seen) >= 6:
                break
        return f" (nearby: {', '.join(seen)})" if seen else ""

    def _verify_click_point(
        self,
        pt: Point,
        target_label: str | None,
        candidates: Sequence[ControlCandidate],
    ) -> str | None:
        """Refuse clicks that land on a different named UIA control or an inter-control gap.

        Unlabeled regions (e.g. Paint canvas, Blender viewport) return None and pass through.
        """
        names: tuple[str, ...] | None = None
        names_fn = getattr(self.desk, "names_at", None)
        if callable(names_fn):
            names = names_fn(pt)
        if not names and candidates:
            enclosing = [
                c for c in candidates
                if c.label and c.bounds[0] <= pt[0] < c.bounds[2] and c.bounds[1] <= pt[1] < c.bounds[3]
            ]
            if enclosing:
                smallest = min(
                    enclosing,
                    key=lambda c: max(1, (c.bounds[2] - c.bounds[0]) * (c.bounds[3] - c.bounds[1])),
                )
                names = (smallest.label,)

        if names:
            if not target_label and names[0].strip().casefold() in ("drawing canvas", "canvas", "drawing area"):
                return None
            if not target_label and (any(len(n) > 80 for n in names) or _is_window_itself(pt, names)):
                # A canvas reads as its container, named with all the page's text (live:
                # Excalidraw's drawing area refused every coordinate click and draw).
                return None
            if not target_label:
                if getattr(self, "allow_unlabeled", False) or _resolve_on():
                    # Resolve, don't refuse (12-18 real set: 42 "point needs a label" refusals):
                    # the model pointed at it, so click it; the result names what it hit.
                    return None
                # Say what is there: the model meant empty space (live flowchart: label clicks
                # kept landing on Excalidraw's style panel and "provide target_label" sent it
                # round in circles until the run stalled).
                return (f"unverified_no_label: that x,y is on the control {names[0]!r}, not empty "
                        "space; if you meant open space, pick a point clear of it (look at the frame), "
                        "or name the control in target_label if you meant it")
            if not label_matches(target_label, names):
                nearby = self._nearby_labels(pt, candidates)
                return f"label_mismatch: wanted {target_label!r} but point hit {names[0]!r}{nearby}"
            return None

        gap_fn = getattr(self.desk, "gap_at", None)
        if callable(gap_fn) and gap_fn(pt) is True:
            nearby = self._nearby_labels(pt, candidates)
            return f"between_controls: point hit gap between controls{nearby}"
        return None

    _ROLE_PREFIX_TO_TYPE: dict[str, str] = {
        "btn": "50000", "button": "50000",
        "chk": "50002", "checkbox": "50002",
        "cmb": "50003", "combobox": "50003",
        "edit": "50004",
        "link": "50005", "hyperlink": "50005",
        "item": "50007", "listitem": "50007",
        "menu": "50011", "menuitem": "50011",
        "rad": "50013", "radio": "50013",
        "tab": "50019", "tabitem": "50019",
        "tree": "50024", "treeitem": "50024",
        "doc": "50030", "document": "50030",
        "split": "50031", "splitbutton": "50031",
    }

    @classmethod
    def _split_role_label(cls, target_label: str) -> tuple[str | None, str]:
        raw = target_label.strip()
        if ":" in raw:
            prefix, rest = raw.split(":", 1)
            role = cls._ROLE_PREFIX_TO_TYPE.get(prefix.strip().casefold())
            if role is not None and rest.strip():
                return role, rest.strip()
        return None, raw

    @classmethod
    def _resolve_unique_candidate(
        cls,
        target_label: str,
        candidates: Sequence[ControlCandidate],
        hint_pt: Point | None = None,
    ) -> tuple[ControlCandidate | None, str | None]:
        """Resolve `target_label` against enabled UIA candidates (stripping role prefixes like Menu:/Btn:)."""
        wanted_role, clean_label = cls._split_role_label(target_label)
        # Models often add the keyboard shortcut from the frame ("Btn:Skip (k)") while the
        # accessibility control is named just "Skip" (live 12-19: skip-ad click refused).
        clean_label = re.sub(r"\s*\([a-z0-9]\)\s*$", "", clean_label, flags=re.I).strip() or clean_label
        wanted = clean_label.casefold()
        if not wanted:
            return None, None
        exact = [c for c in candidates if c.enabled and c.label.strip().casefold() == wanted]
        matches = exact if exact else [
            c for c in candidates if c.enabled and label_matches(clean_label, (c.label,))
        ]
        mid = re.split(r"\u2026|\ufffd|\.\.\.", clean_label, maxsplit=1)
        if not exact and not matches and len(mid) == 2 and mid[0].strip() and mid[1].strip():
            # Middle-elided name from the control list: 'head…tail'.
            head, tail = mid[0].strip().casefold(), mid[1].strip().casefold()
            matches = [c for c in candidates if c.enabled
                       and " ".join(c.label.split()).casefold().startswith(head)
                       and " ".join(c.label.split()).casefold().endswith(tail)]
        stem = re.sub(r"(\u2026|\.\.\.|\ufffd)+$", "", clean_label).rstrip().casefold()
        if not exact and stem != wanted and len(stem) >= 6:
            # The control list shortens long names with an ellipsis and the model copies the
            # short form (live: 'Add USB-C cable, braided 1 m to…' matched nothing).
            pre = [c for c in candidates if c.enabled and c.label.strip().casefold().startswith(stem)]
            names = sorted({" ".join(c.label.split()) for c in pre})
            if len(names) > 1 and not matches and os.environ.get("SLIP_MID_ELIDE", "1") != "0" and _resolve_on():
                # Resolve, don't refuse: the one nearest the model's point, else the first in
                # reading order (a results list: the model copies the first one it reads).
                shown = [c for c in pre if c.enabled] or list(pre)
                if hint_pt is not None:
                    return min(shown, key=lambda c: (c.center[0] - hint_pt[0]) ** 2 + (c.center[1] - hint_pt[1]) ** 2), None
                return min(shown, key=lambda c: (c.bounds[1] // 20, c.bounds[0])), None
            if len(names) > 1 and not matches and os.environ.get("SLIP_MID_ELIDE", "1") != "0":
                # Several DIFFERENT controls share that short form: never guess.
                return None, ("ambiguous_label: " + repr(clean_label) + " matches " + str(len(names))
                              + " different controls: " + "; ".join(n[:70] for n in names[:8])
                              + ". Use the full name of the one you mean.")
            if len(pre) == 1 or (pre and not matches):
                matches = pre
        if wanted_role and not exact:
            matches = [c for c in matches if str(c.control_type) == wanted_role]
        if len(matches) > 1 and os.environ.get("SLIP_INNER_CONTROL", "1") != "0":
            # 12-23 cart table: Chrome names a cell after the button in it, and the middle of the wide
            # cell is not on the button. Of a box and a control inside it with one name, take the control.
            def _holds(outer, inner):
                o, i = outer.bounds, inner.bounds
                return (outer is not inner and str(inner.control_type) in _CLICKABLE and str(outer.control_type) not in _CLICKABLE
                        and outer.label.strip().casefold() == inner.label.strip().casefold()
                        and o[0] - 2 <= i[0] and o[1] - 2 <= i[1] and i[2] <= o[2] + 2 and i[3] <= o[3] + 2)
            matches = [c for c in matches if not any(_holds(c, o) for o in matches)] or matches
        if len(matches) == 1:
            return matches[0], None
        if len(matches) > 1:
            if wanted_role is not None:
                role_hits = [c for c in matches if str(c.control_type) == wanted_role]
                if len(role_hits) == 1:
                    return role_hits[0], None
                if role_hits:
                    matches = role_hits
            if hint_pt is not None:
                nearest = min(
                    matches,
                    key=lambda c: (c.center[0] - hint_pt[0]) ** 2 + (c.center[1] - hint_pt[1]) ** 2,
                )
                d2 = (nearest.center[0] - hint_pt[0]) ** 2 + (nearest.center[1] - hint_pt[1]) ** 2
                if d2 <= 200 * 200:
                    return nearest, None
            # The same name twice is usually one thing shown twice (D: in Explorer's sidebar and
            # its main list; a video's thumbnail and its title). Refusing stopped every such
            # click live; take the biggest visible one, which is the main content.
            shown = [c for c in matches if c.enabled] or matches
            return max(shown, key=lambda c: (c.bounds[2] - c.bounds[0]) * (c.bounds[3] - c.bounds[1])), None
        return None, None

    @staticmethod
    def _candidate_click_point(c: ControlCandidate) -> Point:
        """Click point for a resolved UIA candidate (left-quarter for wide ListItem/TreeItem rows)."""
        l, t, r, b = c.bounds
        w = r - l
        cy = (t + b) // 2
        if w > 240 and str(c.control_type) in ("50007", "50024"):
            return (l + min(60, w // 4), cy)
        return c.center

    def _build_step(
        self,
        spec: ActionSpec,
        stamp: Stamp,
        obs: Observation,
        candidates: Sequence[ControlCandidate],
        index: int,
    ) -> tuple[Step | None, str | None]:
        bounds = obs.bounds
        m = self.desk.monitor
        ml, mt = int(m["left"]), int(m["top"])
        root = self.root_provider() if self.root_provider is not None else None
        strict = bool(spec.commit_barrier)

        if spec.op in ("click", "double", "right"):
            pt = spec.point
            resolved_uniquely = False
            described = False           # the label describes something nameless; nyx-1 was not sure where it is
            resolve_err: str | None = None
            # Resolve unique UIA label first (stripping role prefixes like Menu:/Btn:); otherwise snap + verify.
            if spec.target_label and candidates:
                unique, resolve_err = self._resolve_unique_candidate(spec.target_label, candidates, pt)
                if unique is not None:
                    # A surface name identifies a coordinate system, not a button.
                    if (str(unique.control_type) in ("50025", "50026", "50030", "50033") and not _button_sized(unique.bounds)) or \
                            unique.label.strip().casefold() in ("drawing canvas", "canvas", "drawing area"):
                        l, t, r, b = unique.bounds
                        if not pt or not (l <= pt[0] < r and t <= pt[1] < b):
                            return None, (f"surface_requires_point: {unique.label!r} is the whole page/player "
                                          "area (it is already open), not a link or button; to act inside it "
                                          "give x,y inside it")
                        nested = [c for c in candidates if c is not unique and c.enabled and c.label
                                  and c.bounds[0] <= pt[0] < c.bounds[2] and c.bounds[1] <= pt[1] < c.bounds[3]
                                  and str(c.control_type) in self._ROLE_PREFIX_TO_TYPE.values()
                                  and str(c.control_type) != "50030"]
                        if nested:
                            return None, f"surface point hits {nested[0].label!r}; target it explicitly"
                    else:
                        pt = self._candidate_click_point(unique)
                    resolved_uniquely = True
                elif pt is not None:
                    _, clean_label = self._split_role_label(spec.target_label)
                    if nyx1_eye.on() and root and not resolve_err:
                        # It described something with no name and gave its own point: nyx-1 looks for the exact one.
                        seen = nyx1_eye.point(root, clean_label, pt)
                        if seen is not None:
                            pt, resolved_uniquely = seen, True
                        described = seen is None and not strict
                    if not described and not resolved_uniquely:
                        pt = snap_uia_candidate(pt, clean_label, candidates)
            if pt is None and not spec.target_label and root:
                # Game view: a click with no point means "at the crosshair" (window centre).
                try:
                    import win32gui
                    import visual_snap
                    l, t, r, b = win32gui.GetWindowRect(root)
                    centre = ((l + r) // 2, (t + b) // 2)
                    if visual_snap.opaque_surface(centre):
                        pt, resolved_uniquely = centre, True
                except Exception:
                    pass
            if (pt is None and spec.target_label and not resolve_err and _resolve_on()
                    and ("…" in spec.target_label or "..." in spec.target_label)):
                # An elided name was copied from the listing: it names something on screen.
                _, clean_label = self._split_role_label(spec.target_label)
                near = closest_label(clean_label, candidates)
                if near is not None:
                    pt, resolved_uniquely = self._candidate_click_point(near), True
            if pt is None and spec.target_label and not resolve_err:
                # Named but off screen (live: Amazon filters it had scrolled past): let the
                # app scroll it into view, then click where it landed.
                _, clean_label = self._split_role_label(spec.target_label)
                pt = scroll_into_view_point(root, clean_label)
                resolved_uniquely = pt is not None
            if pt is None and spec.target_label and not resolve_err and root \
                    and os.environ.get("SLIP_SELECT_OPTIONS", "1") != "0":
                # A box with no name, known only by what it shows (12-18 outlet-pc: the sort
                # menu read 'field = "Relevância"'; clicks on that or 'Cmb:Relevância' found nothing).
                pt = value_point(root, spec.target_label)
                resolved_uniquely = pt is not None
            if pt is None and spec.target_label and not resolve_err and root \
                    and os.environ.get("SLIP_OCR_POINT", "1") != "0":
                # No accessibility name (games, Qt/Java launchers, canvas UIs; live 12-16:
                # Minecraft "Multiplayer", Prism): find the words on screen and click them.
                _, clean_label = self._split_role_label(spec.target_label)
                pt = ocr_point(root, clean_label)
                resolved_uniquely = pt is not None
            if pt is None and spec.target_label and not resolve_err and root and nyx1_eye.on():
                # No name and no readable words: let nyx-1 look for it.
                _, clean_label = self._split_role_label(spec.target_label)
                pt = nyx1_eye.point(root, clean_label)
                resolved_uniquely = pt is not None
            if pt is None and spec.target_label and not resolve_err and _resolve_on():
                # Resolve, don't refuse (12-18 real set: 36 "label not found"): the closest
                # name on screen by words, if one clearly wins.
                _, clean_label = self._split_role_label(spec.target_label)
                near = closest_label(clean_label, candidates)
                if near is not None:
                    pt, resolved_uniquely = self._candidate_click_point(near), True
            if pt is None:
                if resolve_err:
                    return None, resolve_err
                return None, f"no_target_point: {spec.target_label!r} not in Visible controls; include x,y coordinates or use a keyboard shortcut"
            if not resolved_uniquely and not spec.target_label and getattr(self, "allow_unlabeled", False):
                # Aim help: a coordinate click just off a small control lands on it (live:
                # Amazon filter checkboxes missed by a few pixels, "you clicked slightly above").
                pt = snap_to_control(pt, candidates)
            if not resolved_uniquely:
                # A description is not a name to compare: keep the model's own point, as for a click with no label.
                mismatch = self._verify_click_point(pt, None if described else spec.target_label, candidates)
                if mismatch is not None:
                    return None, mismatch
            region = evidence_region(pt, bounds, spec.expected_change_rect, pad_px=self.pad_px)
            if region is None:
                return None, "point_outside_bounds"
            opaque = False
            if not resolved_uniquely and not spec.target_label:
                import visual_snap
                if visual_snap.opaque_surface(pt):
                    # A game / GL window: no control list, so aim on the real pixels.
                    opaque = True
                    pt = visual_snap.snap_on_screen(pt)
            local = (int(pt[0] - ml), int(pt[1] - mt))
            cmd = {"click": "clickpx", "double": "doublepx", "right": "rightpx"}[spec.op]
            if spec.op == "click" and getattr(spec, "hold_ms", 0):
                cmd = f"clickhold {spec.hold_ms}"
            if opaque:
                return Step(
                    name=f"agent_{spec.op}_{obs.scene_id}_{index}",
                    action=lambda c=cmd, p=local, s=pt: self._checked_click(c, p, s, root),
                    stamp=stamp, expected_region=region, root=root, strict_scene=strict,
                    commit_barrier=spec.commit_barrier, require_capture=False,
                    evidence_timeout_ms=self.evidence_timeout_ms,
                ), None
            mod = (spec.keys or "").strip().lower() if spec.op == "click" else ""
            if mod in ("ctrl", "control", "shift"):
                # Click with the modifier held (add to / extend a selection).
                cmd = f"modclickpx {'shift' if mod == 'shift' else 'ctrl'}"
            # Which text field this click means to put the cursor in (checked before typing).
            lab = spec.target_label or ""
            field = lab.split(":", 1)[1].strip() if lab.lower().startswith(("edit:", "cmb:")) else None

            around = sorted((tuple(int(v) for v in k.bounds) for k in candidates or []
                             if k.bounds and k.bounds[0] <= pt[0] < k.bounds[2] and k.bounds[1] <= pt[1] < k.bounds[3]),
                            key=lambda q: (q[2] - q[0]) * (q[3] - q[1]))
            box = around[0] if around and resolved_uniquely and root else None
            inner = [q for q in (tuple(int(v) for v in k.bounds) for k in candidates or [] if k.bounds)
                     if box and q != box and box[0] <= q[0] and box[1] <= q[1] and q[2] <= box[2] and q[3] <= box[3]]

            def _aim(p):
                if not box or os.environ.get("SLIP_BESIDE_POPUP", "1") == "0":
                    return p
                # Looked at now, not when the steps were planned: typing the user name is what opens the bubble.
                try:
                    import bg_input
                    to = bg_input.beside_popup((p[0] + ml, p[1] + mt), box, bg_input.popup_rects(root), inner)
                    return (to[0] - ml, to[1] - mt)
                except Exception:
                    return p

            def _click(c=cmd, p=local, f=field):
                self.desk.expect_field = f
                at = _aim(p)
                try:
                    return self._run_desk([f"{c} {at[0]} {at[1]}"], root)
                except RuntimeError as exc:
                    # A popup opened under the click; nothing was pressed yet. Once more, beside it.
                    if "Button changed before activation" not in str(exc):
                        raise
                    time.sleep(0.15)
                    at = _aim(p)
                    return self._run_desk([f"{c} {at[0]} {at[1]}"], root)
            return Step(
                name=f"agent_{spec.op}_{obs.scene_id}_{index}",
                action=_click,
                stamp=stamp,
                expected_region=region,
                root=root,
                strict_scene=strict,
                commit_barrier=spec.commit_barrier,
                require_capture=False,
                evidence_timeout_ms=self.evidence_timeout_ms,
            ), None

        if spec.op == "drag":
            named_drop = False
            # Ends given by name (drag a file onto a folder): resolve them like click targets.
            if spec.point is None and spec.target_label and candidates:
                unique, err = self._resolve_unique_candidate(spec.target_label, candidates, None)
                if unique is None:
                    return None, f"drag source {spec.target_label!r}: {err or 'not in Visible controls (may already be moved)'}"
                spec = dataclasses.replace(spec, point=self._candidate_click_point(unique))
            if spec.end_point is None and getattr(spec, "end_label", None) and candidates:
                drop_pool = candidates
                if getattr(self, "sandbox_root", None):
                    # A folder the model just made ('Music') shares its name with the side
                    # pane's real one: drop targets come from the file list only (night 12-16).
                    drop_pool = [c for c in candidates if str(c.control_type) not in ("50023", "50024")]
                unique, err = self._resolve_unique_candidate(spec.end_label, drop_pool, None)
                if unique is None:
                    return None, f"drag end {spec.end_label!r}: {err or 'not in Visible controls'}"
                spec = dataclasses.replace(spec, end_point=self._candidate_click_point(unique))
                named_drop = str(unique.control_type) in ("50007", "50029")   # a file-list item
            if spec.point is None or spec.end_point is None:
                return None, "drag_missing_endpoints"
            if getattr(self, "sandbox_root", None) and not named_drop:
                # Raw pixel drops are hit-tested; a named file-list target is already known to
                # be inside the folder view (our own working overlay can sit over it and fool
                # the hit test: messy, 12-16).
                drop_err = drop_outside_file_list(spec.end_point)
                if drop_err:
                    return None, drop_err
            if spec.point == spec.end_point:
                return None, "drag endpoints coincide; give distinct start and end points"
            if any(not (bounds[0] <= x < bounds[2] and bounds[1] <= y < bounds[3])
                   for x, y in (spec.point, spec.end_point)):
                return None, "drag_outside_bounds"
            l1 = (int(spec.point[0] - ml), int(spec.point[1] - mt))
            l2 = (int(spec.end_point[0] - ml), int(spec.end_point[1] - mt))
            drag_box = (
                min(spec.point[0], spec.end_point[0]),
                min(spec.point[1], spec.end_point[1]),
                max(spec.point[0], spec.end_point[0]) + 1,
                max(spec.point[1], spec.end_point[1]) + 1,
            )
            region = evidence_region(spec.end_point, bounds, spec.expected_change_rect or drag_box, pad_px=self.pad_px)
            return Step(
                name=f"agent_drag_{obs.scene_id}_{index}",
                action=lambda: self._run_desk([f"dragpx {l1[0]} {l1[1]} {l2[0]} {l2[1]}"], root),
                stamp=stamp,
                expected_region=region,
                root=root,
                strict_scene=strict,
                commit_barrier=spec.commit_barrier,
                require_capture=False,
                evidence_timeout_ms=self.evidence_timeout_ms,
            ), None

        if spec.op == "type" and spec.text:
            region = _clamp(spec.expected_change_rect, bounds) if spec.expected_change_rect else bounds
            return Step(
                name=f"agent_type_{obs.scene_id}_{index}",
                action=lambda t=spec.text: self._run_desk([f"type {t}"], root),
                stamp=stamp,
                expected_region=region,
                # Second proof besides paint: the focused field now holds the text (live: names
                # typed into Explorer's in-place rename box read as no_evidence, the model
                # typed them again and the folder was named twice).
                confirm=(lambda t=spec.text: focused_text_contains(t)) if getattr(self.desk, "execute", False) else None,
                root=root,
                strict_scene=strict,
                commit_barrier=spec.commit_barrier,
                require_capture=False,
                evidence_timeout_ms=self.evidence_timeout_ms,
            ), None

        if spec.op == "look" and (spec.dx or spec.dy or spec.point is not None):
            cmd_look = (f"lookat {int(spec.point[0])} {int(spec.point[1])}" if spec.point is not None
                        else f"look {spec.dx} {spec.dy}")
            return Step(
                name=f"agent_look_{obs.scene_id}_{index}",
                action=lambda c=cmd_look: self._run_desk([c], root),
                stamp=stamp, expected_region=bounds, root=root, strict_scene=False,
                commit_barrier=False, require_capture=False, evidence_timeout_ms=self.evidence_timeout_ms,
            ), None

        if spec.op == "key" and spec.keys:
            region = _clamp(spec.expected_change_rect, bounds) if spec.expected_change_rect else bounds
            held = getattr(spec, "hold_ms", 0)
            def action(k=normalize_keys(spec.keys), h=held, ml=ml, mt=mt):
                cmds = [f"keyhold {h} {k}" if h else f"key {k}"]
                if (root and _keys_follow_pointer(root)
                        and not getattr(self.desk, "background", False)):
                    # Apps like Blender send a shortcut to the panel under the mouse, not to
                    # the focused window: with the pointer outside, Shift+A did nothing (12-19).
                    try:
                        import win32api
                        import win32gui
                        cx, cy = win32api.GetCursorPos()
                        l, t, r, b = win32gui.GetWindowRect(root)
                        _vp = getattr(getattr(self.desk, "_pointer", None), "position", None)
                        _vp_in = bool(_vp and l <= _vp[0] < r and t <= _vp[1] < b)
                        if (r - l > 40 and b - t > 40
                                and (not (l <= cx < r and t <= cy < b)
                                     or (_vp_in and abs(cx - _vp[0]) + abs(cy - _vp[1]) > 4))):
                            # The REAL cursor: the virtual pointer only posts messages, and
                            # Blender reads the key's panel from GetCursorPos. Put it where the
                            # agent last pointed in this window, else the window's middle.
                            # Injected input, so the takeover detector ignores it.
                            from v2_runtime import _mouse_events, _send_input
                            ptr = getattr(self.desk, "_pointer", None)
                            pos = getattr(ptr, "position", None)
                            if pos and l <= pos[0] < r and t <= pos[1] < b:
                                tx, ty = int(pos[0]), int(pos[1])
                            else:
                                tx, ty = (l + r) // 2, (t + b) // 2
                            _send_input(_mouse_events("movepx", tx, ty))
                            import time as _t
                            _t.sleep(0.03)
                    except Exception:
                        pass
                return self._run_desk(cmds, root)
            confirm, timeout_ms = None, self.evidence_timeout_ms
            if (spec.keys.strip().lower() in ("up", "down", "left", "right", "arrowup", "arrowdown",
                                               "arrowleft", "arrowright") and not held
                    and os.environ.get("SLIP_KEY_FAST", "1") != "0"):
                # A game's arrow tap shows within a frame or two, or not at all (that direction
                # cannot move): 12-19 bar, each no-op tap waited out 2-3.5 s.
                # The next tap of a run needs no more than that frame (12-23: 92 ms a key); the run as a whole is checked.
                timeout_ms = min(timeout_ms or 250, int(os.environ.get("SLIP_KEY_FAST_MS", "40")))
            if spec.keys.lower().replace(" ", "") in ("ctrl+c", "ctrl+x", "ctrl+insert", "control+c", "control+x"):
                # Copy changes nothing on screen: held-out explorer-copy (night 12-16) stopped at
                # Ctrl+C as no_evidence and Ctrl+V never ran. The clipboard changing is the proof
                # (Explorer can take a moment the first time, so allow up to 2 s; it returns as
                # soon as the clipboard changes).
                import ctypes
                seq = ctypes.windll.user32.GetClipboardSequenceNumber
                box: dict[str, int] = {}
                plain = action

                def action(plain=plain, box=box):
                    box["before"] = seq()
                    return plain()

                def confirm(box=box):
                    return seq() != box.get("before", seq())
                timeout_ms = max(timeout_ms or 0, 2000)
            return Step(
                name=f"agent_key_{obs.scene_id}_{index}:{(spec.keys or '').strip().lower()}",
                action=action,
                stamp=stamp,
                expected_region=region,
                root=root,
                strict_scene=strict,
                commit_barrier=spec.commit_barrier,
                require_capture=False,
                evidence_timeout_ms=timeout_ms,
                confirm=confirm,
            ), None

        if spec.op == "scroll" and spec.scroll_delta:
            cmds: list[str] = []
            if spec.point is not None:
                cmds.append(f"movepx {int(spec.point[0] - ml)} {int(spec.point[1] - mt)}")
            cmds.append(f"scroll {spec.scroll_delta}")
            region = _clamp(spec.expected_change_rect, bounds) if spec.expected_change_rect else bounds
            return Step(
                name=f"agent_scroll_{obs.scene_id}_{index}",
                action=lambda c=cmds: self._run_desk(c, root),
                stamp=stamp,
                expected_region=region,
                root=root,
                strict_scene=strict,
                commit_barrier=spec.commit_barrier,
                require_capture=False,
                evidence_timeout_ms=self.evidence_timeout_ms,
            ), None

        return None, "unsupported_action"

    def _window_title(self) -> str:
        if self.root_provider is None:
            return ""
        root = self.root_provider()
        if not root:
            return ""
        try:
            import win32gui
            return str(win32gui.GetWindowText(root) or "").strip()
        except Exception:
            return ""

    @staticmethod
    def _short_action(spec: ActionSpec) -> str:
        if spec.op in ("click", "double", "right"):
            return f"{spec.op}[{spec.target_label}]" if spec.target_label else f"{spec.op}@{spec.point}"
        if spec.op == "type":
            return f"type({spec.text!r})"
        if spec.op == "key":
            return f"key({spec.keys}{', ' + str(spec.hold_ms) + 'ms' if getattr(spec, 'hold_ms', 0) else ''})"
        if spec.op == "look":
            return f"look({spec.dx},{spec.dy})"
        if spec.op == "drag":
            return f"drag({spec.point}->{spec.end_point})"
        if spec.op == "scroll":
            return f"scroll({spec.scroll_delta})"
        return spec.op

    def _focused_edit_hint(self, bounds: Rect) -> str:
        """If focus is inside an Edit/Document control on the target display, report it so the model types."""
        if self.focused_provider is not None:
            try:
                return str(self.focused_provider(bounds) or "").strip()
            except Exception:
                return ""
        if self.root_provider is None:
            return ""
        try:
            import comtypes.client
            lib = comtypes.client.GetModule("UIAutomationCore.dll")
            auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
            el = auto.GetFocusedElement()
            if not el or el.CurrentControlType not in (50004, 50030):  # Edit, Document
                return ""
            r = el.CurrentBoundingRectangle
            cx, cy = (int(r.left) + int(r.right)) // 2, (int(r.top) + int(r.bottom)) // 2
            if not (bounds[0] <= cx < bounds[2] and bounds[1] <= cy < bounds[3]):
                return ""
            name = (el.CurrentName or "").strip()
            label = f"Edit({name!r})" if name else "Edit"
            return f"Focused text box: {label} (ready for typing)."
        except Exception:
            return ""

    async def run_task(
        self,
        goal: str,
        *,
        max_steps: int = 12,
        expect_text: str | None = None,
        on_turn: Callable[[TurnRecord], None] | None = None,
    ) -> TaskOutcome:
        """Run a closed-loop self-correcting task until `done`, user halt, or `max_steps`."""
        started_ns = self.bus.clock()
        original_intent = self.bus.stamp().intent_id
        if isinstance(self.desk, DisplayDesk):
            self.desk.interrupted = lambda: self.bus.ids[1] != original_intent
        turns: list[TurnRecord] = []
        history: list[str] = []
        last_feedback = ""
        last_ok_sig = None
        last_ok_desc = ""
        repeat_count = 0
        build_err_repeat = 0
        last_build_err = ""

        for turn_num in range(1, max_steps + 1):
            if self.bus.stamp().intent_id != original_intent:
                return TaskOutcome("halted", "User override", tuple(turns),
                                   self.pipeline.meter.total_tokens, (self.bus.clock()-started_ns)/1e6)
            if build_err_repeat >= 3 or repeat_count >= 3:
                return TaskOutcome("stalled", last_feedback, tuple(turns),
                                   self.pipeline.meter.total_tokens, (self.bus.clock()-started_ns)/1e6)
            t0 = self.bus.clock()
            prev_tokens = self.pipeline.meter.total_tokens
            obs, stamp = await self._observe("")
            candidates = (
                self.uia_candidates_provider(obs) if self.uia_candidates_provider is not None else ()
            )
            title = self._window_title()
            focus_hint = self._focused_edit_hint(obs.bounds)
            controls_line = format_uia_control_list(candidates, max_items=60)
            win_prefix = f"Window: {title!r}. " if title else ""
            focus_prefix = f"{focus_hint} " if focus_hint else ""
            controls_suffix = f" {controls_line}." if controls_line else ""
            if turn_num == 1:
                prompt = f"{win_prefix}{focus_prefix}{goal}{controls_suffix}".strip()
            else:
                parts = [f"{win_prefix}{focus_prefix}Goal: {goal}."]
                if history:
                    parts.append(f"Completed steps: {'; '.join(history[-8:])}.")
                parts.append(f"Previous turn: {last_feedback}.")
                if controls_line:
                    parts.append(f"{controls_line}.")
                if build_err_repeat >= 2:
                    parts.append(
                        f"WARNING: Your action failed {build_err_repeat} times in a row ({last_build_err}). "
                        f"Do NOT repeat it — include explicit x,y coordinates from the screenshot, pick a different control, or use a keyboard shortcut (e.g. F2, Ctrl+C, Ctrl+V, Enter)."
                    )
                elif repeat_count >= 2:
                    parts.append(
                        f"WARNING: You already repeated {last_ok_desc} {repeat_count} times in a row "
                        f"and it succeeded. Do NOT repeat it again — advance to the NEXT step of the goal or call done."
                    )
                else:
                    parts.append(
                        "Inspect the new screenshot, advance to the NEXT uncompleted step "
                        "(do not repeat completed steps), self-correct if needed, or call done."
                    )
                prompt = " ".join(parts)

            obs = replace(obs, instruction=prompt)
            decision = await wait_for_model(self.pipeline.decide(obs), self.bus, original_intent)
            if decision is None or self.bus.stamp().intent_id != original_intent:
                return TaskOutcome("halted", "User override", tuple(turns),
                                   self.pipeline.meter.total_tokens, (self.bus.clock()-started_ns)/1e6)
            delta_tokens = self.pipeline.meter.total_tokens - prev_tokens
            turn_tokens = decision.tokens if decision.tokens is not None else (delta_tokens if delta_tokens > 0 else None)

            # Check if Gemini declared the goal done
            if self.transport.done_summary is not None:
                root = self.root_provider() if self.root_provider else None
                labels = visible_text(root) if root and expect_text else []
                status, feedback = verdict(expect_text, labels)
                if not self.desk.execute:
                    status, feedback = "preview", "Preview only"
                rec = TurnRecord(
                    turn=turn_num,
                    status=status,
                    feedback=feedback,
                    tokens=turn_tokens,
                    elapsed_ms=(self.bus.clock() - t0) / 1e6,
                )
                turns.append(rec)
                if on_turn:
                    on_turn(rec)
                return TaskOutcome(
                    status=status,
                    summary=feedback,
                    turns=tuple(turns),
                    total_tokens=self.pipeline.meter.total_tokens,
                    total_ms=(self.bus.clock() - started_ns) / 1e6,
                )

            actions = self.transport.last_actions
            if not actions and decision.point is not None and not self.transport._last_turn_calls:
                intent = self.pipeline.last_intent
                actions = (
                    ActionSpec(
                        op="click",
                        point=decision.point,
                        target_label=getattr(intent, "target_label", None),
                        expected_change_rect=getattr(intent, "expected_change_rect", None),
                        commit_barrier=bool(getattr(intent, "commit_barrier", False)),
                    ),
                )

            if not actions:
                reason = self.pipeline.last_reason or "abstain"
                if reason == "commit_barrier_unauthorized":
                    rec = TurnRecord(
                        turn=turn_num,
                        status="commit_barrier",
                        feedback="Blocked consequential action (commit_barrier=true); awaiting user authorization.",
                        tokens=turn_tokens,
                        elapsed_ms=(self.bus.clock() - t0) / 1e6,
                    )
                    turns.append(rec)
                    if on_turn:
                        on_turn(rec)
                    return TaskOutcome(
                        status="commit_barrier",
                        summary=rec.feedback,
                        turns=tuple(turns),
                        total_tokens=self.pipeline.meter.total_tokens,
                        total_ms=(self.bus.clock() - started_ns) / 1e6,
                    )
                last_feedback = f"no action taken ({reason})"
                rec = TurnRecord(
                    turn=turn_num,
                    status=reason,
                    feedback=last_feedback,
                    tokens=turn_tokens,
                    elapsed_ms=(self.bus.clock() - t0) / 1e6,
                )
                turns.append(rec)
                if on_turn:
                    on_turn(rec)
                continue

            # Hard brake on any commit_barrier inside a batch
            if any(a.commit_barrier for a in actions):
                rec = TurnRecord(
                    turn=turn_num,
                    status="commit_barrier",
                    feedback="Blocked consequential action (commit_barrier=true); awaiting user authorization.",
                    actions=actions,
                    tokens=turn_tokens,
                    elapsed_ms=(self.bus.clock() - t0) / 1e6,
                )
                turns.append(rec)
                if on_turn:
                    on_turn(rec)
                return TaskOutcome(
                    status="commit_barrier",
                    summary=rec.feedback,
                    turns=tuple(turns),
                    total_tokens=self.pipeline.meter.total_tokens,
                    total_ms=(self.bus.clock() - started_ns) / 1e6,
                )

            steps: list[Step] = []
            build_err: str | None = None
            if action_signature(actions) == last_ok_sig:
                repeat_count += 1
                last_feedback = "Duplicate batch refused. Inspect the last result instead of replaying."
                rec = TurnRecord(turn_num, "repeat_refused", last_feedback, actions,
                                 tokens=turn_tokens, elapsed_ms=(self.bus.clock()-t0)/1e6)
                turns.append(rec)
                if on_turn:
                    on_turn(rec)
                continue
            for idx, spec in enumerate(actions):
                step, err = self._build_step(spec, stamp, obs, candidates, idx)
                if err or step is None:
                    build_err = err or "step_build_failed"
                    break
                steps.append(step)

            if build_err:
                build_err_repeat += 1
                last_build_err = build_err
                last_feedback = f"refused before clicking ({build_err}); adjust coordinates or label"
                rec = TurnRecord(
                    turn=turn_num,
                    status="build_error",
                    feedback=last_feedback,
                    actions=actions,
                    tokens=turn_tokens,
                    elapsed_ms=(self.bus.clock() - t0) / 1e6,
                )
                turns.append(rec)
                if on_turn:
                    on_turn(rec)
                continue
            build_err_repeat = 0
            last_build_err = ""

            if not self.desk.execute:
                rec = TurnRecord(
                    turn=turn_num,
                    status="preview",
                    feedback=f"preview only: planned {[self._short_action(a) for a in actions]}",
                    actions=actions,
                    tokens=turn_tokens,
                    elapsed_ms=(self.bus.clock() - t0) / 1e6,
                )
                turns.append(rec)
                if on_turn:
                    on_turn(rec)
                return TaskOutcome(
                    status="preview",
                    summary=rec.feedback,
                    turns=tuple(turns),
                    total_tokens=self.pipeline.meter.total_tokens,
                    total_ms=(self.bus.clock() - started_ns) / 1e6,
                )

            results = await self.executor.arun_queue(steps)
            # Stop immediately on user halt / physical override
            if any(r.reason == "intent" for r in results):
                rec = TurnRecord(
                    turn=turn_num,
                    status="halted",
                    feedback="Stopped by user override/halt.",
                    actions=actions,
                    step_results=tuple(results),
                    tokens=turn_tokens,
                    elapsed_ms=(self.bus.clock() - t0) / 1e6,
                )
                turns.append(rec)
                if on_turn:
                    on_turn(rec)
                return TaskOutcome(
                    status="halted",
                    summary=rec.feedback,
                    turns=tuple(turns),
                    total_tokens=self.pipeline.meter.total_tokens,
                    total_ms=(self.bus.clock() - started_ns) / 1e6,
                )

            summary_parts = [
                f"{self._short_action(a)}:{r.status}({r.reason})"
                for a, r in zip(actions, results)
            ]
            last_feedback = "; ".join(summary_parts)
            ok_parts = [self._short_action(a) for a, r in zip(actions, results) if r.status == "advanced"]
            if ok_parts:
                history.append(f"T{turn_num}:{'+'.join(ok_parts)}")
                last_ok_sig = action_signature(actions)
                last_ok_desc = "+".join(ok_parts)
                repeat_count = 1

            rec = TurnRecord(
                turn=turn_num,
                status=results[-1].status if results else "empty",
                feedback=last_feedback,
                actions=actions,
                step_results=tuple(results),
                tokens=turn_tokens,
                elapsed_ms=(self.bus.clock() - t0) / 1e6,
            )
            turns.append(rec)
            if on_turn:
                on_turn(rec)

        return TaskOutcome(
            status="max_steps",
            summary=f"Reached {max_steps} turns. Last: {last_feedback}",
            turns=tuple(turns),
            total_tokens=self.pipeline.meter.total_tokens,
            total_ms=(self.bus.clock() - started_ns) / 1e6,
        )


def _parse_rect(raw: str) -> Rect:
    vals = [int(v.strip()) for v in raw.split(",")]
    if len(vals) != 4 or vals[2] <= vals[0] or vals[3] <= vals[1]:
        raise ValueError(f"Expected L,T,R,B with R>L and B>T, got {raw!r}")
    return (vals[0], vals[1], vals[2], vals[3])


SKIP_CLASSES = {"Shell_SecondaryTrayWnd", "Shell_TrayWnd", "EdgeUiInputTopWndClass", "Progman", "WorkerW"}


def display_root(rect: tuple[int, int, int, int], title: str | None = None) -> int | None:
    """Topmost real app window on the display (or the one whose title contains `title`).

    EnumWindows walks the z-order top to bottom; skip hidden, cloaked (suspended UWP
    frames), untitled and shell windows. Popups/menus are found by UIA from their owner.
    """
    import win32gui
    from ctypes import byref, c_int, sizeof, windll
    found: list[int] = []

    def visit(h: int, _: Any) -> bool:
        if (not win32gui.IsWindowVisible(h) or win32gui.GetClassName(h) in SKIP_CLASSES
                or win32gui.GetWindow(h, 4)):          # GW_OWNER: menus, popups, dialogs
            return True
        text = win32gui.GetWindowText(h)
        if not text or (title and title.casefold() not in text.casefold()):
            return True
        if not title and text.strip().casefold() in ("restore pages?", "restore pages"):
            return True
        cloaked = c_int(0)
        windll.dwmapi.DwmGetWindowAttribute(h, 14, byref(cloaked), sizeof(cloaked))
        if cloaked.value:
            return True
        l, t, r, b = win32gui.GetWindowRect(h)
        cx, cy = (l + r) // 2, (t + b) // 2
        if rect[0] <= cx < rect[2] and rect[1] <= cy < rect[3]:
            found.append(h)
            return False
        return True
    try:
        win32gui.EnumWindows(visit, None)
    except Exception:
        pass                    # EnumWindows raises when the callback stops it early
    return found[0] if found else None


def explorer_paths(hwnd: int) -> list[str] | None:
    """Folder path of every tab in the Explorer window hwnd (None if it is not Explorer)."""
    import pythoncom
    import win32com.client
    pythoncom.CoInitialize()
    paths = []
    for w in win32com.client.Dispatch("Shell.Application").Windows():
        try:
            if int(w.HWND) == int(hwnd):
                paths.append(str(w.Document.Folder.Self.Path))
        except Exception:
            paths.append("")                      # unreadable tab: treated as outside
    return paths or None


def sandbox_guard(hwnd: int, sandbox: str) -> Callable[[], str | None]:
    """A check that fails once the Explorer window shows anything outside `sandbox`."""
    import os
    root = os.path.normcase(os.path.abspath(sandbox))

    def check() -> str | None:
        paths = explorer_paths(hwnd)
        if not paths:
            return "sandbox guard: target window is not a readable Explorer window"
        for path in paths:
            full = os.path.normcase(os.path.abspath(path)) if path else ""
            if not full or not (full == root or full.startswith(root + os.sep)):
                # The check runs before any input, so nothing was done out there yet: take
                # the window back inside and let the model carry on (night suite: one stray
                # double-click on "Videos" in the sidebar ended a run that was going well).
                if path and _bounce_back(hwnd, sandbox):
                    return (f"sandbox guard: bounced back. The window had gone to {path}, outside "
                            f"the allowed folder; it is back in {sandbox}. Nothing was done there.")
                return f"sandbox guard: Explorer left the sandbox ({path or 'unknown location'})"
        return None
    return check


def _bounce_back(hwnd: int, folder: str) -> bool:
    """Navigate the Explorer window hwnd back to folder; True once it is there."""
    import os
    import time
    import pythoncom
    import win32com.client
    pythoncom.CoInitialize()
    try:
        for w in win32com.client.Dispatch("Shell.Application").Windows():
            if int(w.HWND) == int(hwnd):
                w.Navigate(folder)
        for _ in range(20):
            time.sleep(0.1)
            paths = explorer_paths(hwnd) or []
            if paths and all(os.path.normcase(p) == os.path.normcase(folder) for p in paths):
                return True
    except Exception:
        pass
    return False


def _describe(spec: Any) -> str:
    label = getattr(spec, "target_label", None)
    point = getattr(spec, "point", None)
    extra = getattr(spec, "text", None) or getattr(spec, "keys", None) or ""
    return f"{spec.op}[{label or '-'}]@{point}{(' ' + repr(extra)) if extra else ''}"


async def _run_cli(args: argparse.Namespace) -> int:
    from google import genai
    import model_policy
    from slip import gemini_key

    mons = list_monitors()
    if args.display:
        rect = _parse_rect(args.display)
    else:
        # Default to secondary monitor if attached, else primary
        m = next((m for m in mons if not m["primary"]), mons[0])
        rect = tuple(m["rect"])

    selected = None
    if args.interactive:
        import win32gui
        print("V2 ordered frames | Gemini 4 Live receives the full selected display. Mic OFF.")
        for index, monitor in enumerate(mons, 1):
            print(f"{index}: {monitor['rect']}", "primary" if monitor["primary"] else "")
        choice = input("Display number: ").strip()
        if choice not in {str(i+1) for i in range(len(mons))}:
            return 2
        rect = tuple(mons[int(choice)-1]["rect"])
        args.window = input("Target window title (or unique part): ").strip()
        selected = display_root(rect, args.window) if args.window else None
        if not selected:
            print("No matching window on this display.")
            return 2
        print("Target:", win32gui.GetWindowText(selected))
        args.goal = input("Task: ").strip()
        if not args.goal:
            return 2
        args.expect_text = input("Exact expected output label (blank = unverified): ").strip() or None
        mode = input("P preview / E execute / Q cancel: ").strip().upper()
        if mode not in ("P", "E"):
            return 0
        args.execute = mode == "E"
        print("Press F12 to halt. Avoid input on the target display.")

    cx, cy = (rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2
    desk = DisplayDesk(
        rect,
        execute=args.execute,
        virtual_pointer=not args.send_input,
    )
    model = args.model or model_policy.LIVE
    model_policy.authorize(model, "chat")
    key = gemini_key()
    cfg = agent_live_config(
        media_resolution="MEDIA_RESOLUTION_HIGH" if args.high_res else "MEDIA_RESOLUTION_MEDIUM",
    )

    with OsEvents(monitor=(cx, cy), scope_overrides=True) as ev:
        async with genai.Client(api_key=key.strip()).aio as client:
            async with model_policy.connect(client, "chat", cfg, model=model) as session:
                root = display_root(rect, args.window)
                if selected and root != selected:
                    print("Selected window changed. No input sent.")
                    return 2
                if root is None:
                    print("no app window on the target display", flush=True)
                    return 2
                import win32gui
                print(f"target window: {win32gui.GetWindowText(root)!r} ({root})", flush=True)
                desk.fence_root = root          # pointer input never leaves this window/app
                guard = sandbox_guard(root, args.sandbox) if args.sandbox else None
                if guard is not None:
                    problem = guard()
                    if problem:
                        print(problem, flush=True)
                        return 3
                    send = desk.run

                    def guarded_run(actions: Sequence[str]) -> dict[str, Any]:
                        problem = guard()                     # before EVERY input, not per turn
                        if problem:
                            print(problem, flush=True)
                            return {"error": problem}
                        return send(actions)
                    desk.run = guarded_run  # type: ignore[method-assign]
                agent = ClosedLoopAgent(session, desk, bus=ev.bus, root_provider=lambda: root, arm=args.arm)
                print(f"delivery arm: {args.arm}", flush=True)

                def _log_turn(rec: TurnRecord) -> None:
                    if guard is not None and guard():
                        print(f"[turn {rec.turn}] {rec.status} | {'; '.join(_describe(a) for a in rec.actions)}", flush=True)
                        raise SystemExit(f"STOPPED: {guard()}")
                    print(
                        f"[turn {rec.turn}] {rec.status} | {rec.elapsed_ms:.0f}ms | "
                        f"tok={rec.tokens} | {'; '.join(_describe(a) for a in rec.actions)} | {rec.feedback}",
                        flush=True,
                    )

                outcome = await agent.run_task(args.goal, max_steps=args.max_steps, on_turn=_log_turn,
                                               expect_text=args.expect_text)
                print(
                    json.dumps(
                        {
                            "status": outcome.status,
                            "summary": outcome.summary,
                            "turns": len(outcome.turns),
                            "total_tokens": outcome.total_tokens,
                            "total_ms": round(outcome.total_ms, 1),
                        }
                    ),
                    flush=True,
                )
    return 0


def main() -> int:
    # Before any capture or UIA call: a DPI-unaware process gets scaled coordinates on
    # scaled monitors (live: a click exactly on Explorer's New button read back as a
    # sidebar item ~230 px lower, so the label check refused the right click).
    import ctypes
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        pass
    parser = argparse.ArgumentParser(description="Nyx V2 closed-loop self-correcting agent")
    parser.add_argument("goal", nargs="?", help="Natural-language goal for the target app")
    parser.add_argument("--interactive", action="store_true", help="Choose display, window, goal and mode")
    parser.add_argument("--display", help="Target display rect L,T,R,B (defaults to Monitor 2 if attached)")
    parser.add_argument("--execute", action="store_true", help="Actually execute actions (default: preview)")
    parser.add_argument("--send-input", action="store_true", help="Use SendInput instead of virtual black cursor")
    parser.add_argument("--high-res", action="store_true", help="Use MEDIA_RESOLUTION_HIGH instead of MEDIUM")
    parser.add_argument("--max-steps", type=int, default=12)
    parser.add_argument("--arm", default="ordered_jpeg",
                        choices=["ordered_jpeg", "persistent_video", "change_crop_overview"],
                        help="How frames reach Gemini Live: one JPEG per turn, or Live video (send_realtime_input)")
    parser.add_argument("--sandbox", help="Explorer only: refuse every input and stop once the window shows a folder outside this path")
    parser.add_argument("--window", help="Act in the window on the display whose title contains this (default: topmost)")
    parser.add_argument("--expect-text", help="Exact visible output label required for verified completion")
    parser.add_argument("--model", default=None)
    args = parser.parse_args()
    if not args.interactive and not args.goal:
        parser.error("Supply a goal or use --interactive")
    return asyncio.run(_run_cli(args))


if __name__ == "__main__":
    raise SystemExit(main())
