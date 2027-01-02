"""Streaming driver for Gemini Live: continuous 1 FPS video, one goal, a tool-call loop.

The per-turn agent (v2_agent.ClosedLoopAgent) sends a new prompt every step. Combined with
Live video that gave the model two drivers (our prompts and its own view of the stream) and
it replayed actions (live: 1-2-2-2, 888888, a second New folder). Here there is ONE driver:

    stream frames at ~1 FPS the whole time, send the goal once;
    on each `act` call: run it, wait for the app to redraw, push a fresh frame, and only
    then answer the call with what happened. The model's next call is therefore always
    made on video that already shows its previous action.

An identical action across turns is refused; intentional repeats belong in one batch.
Uses the same step builder
(UIA label resolution, window fence, sandbox guard) and executor as v2_agent.
"""
from __future__ import annotations

from pathlib import Path
import argparse
import asyncio
import dataclasses
import math
import re
import types
import io
import json
import os
import queue
from live_preferences import load_custom_instructions
import fovea
import live_handoff
import runlog
import numpy as np
import vision_loop
import time
from typing import Any, Sequence

import nyx1_eye
from os_events import OsEvents, Stamp, list_monitors
from v2_agent import (ClosedLoopAgent, agent_live_config, display_root, sandbox_guard,
                      _describe, _parse_rect, action_signature, wait_for_model)
from v2_contract import Observation
from live_perception import FramePayload, map_atlas_point_to_screen, map_image_point_to_screen
from v2_live_adapter import (ActionSpec, extract_sdk_tokens, format_uia_control_list,
                             normalize_step, parse_tool_call_to_actions)
from v2_runtime import DisplayDesk, primary_bounds
from v2_result import verdict, visible_text

FRAME_INTERVAL_S = 2.0           # background video: each decision also gets its own fresh frame,
                                 # so 1/s mostly filled the context (~6.6k tokens a call, live)
SETTLE_QUIET_MS = 120
SETTLE_BETWEEN_MS = 300           # between steps of one act: done as soon as the screen is quiet
SETTLE_BETWEEN_VIEW_MS = 900     # after Enter / opening something: a menu or dialog must be up
SETTLE_CEILING_MS = 350          # Chrome repaints constantly: the wait hit its full limit on every click
IDLE_NUDGE_S = 6.0
VOICE_NUDGE_S = 4.0
MAX_REPEATS = 6                       # match upstream's tolerance for legitimate repeated moves; successful click batches are guarded separately


def _is_replayed_click_batch(actions: Sequence[Any], signature: Any, previous_signature: Any,
                            previous_changed: bool) -> bool:
    """A successful click batch must be re-planned against the new screen, never blindly replayed."""
    return bool(actions and signature == previous_signature and previous_changed
                and all(getattr(action, "op", "") in ("click", "double", "right") for action in actions))


USER_ANSWERS: queue.Queue[str] = queue.Queue()


def normalize_user_question(args: Any) -> tuple[str, list[str]]:
    """Validate a choice card before it reaches the native HUD."""
    if not isinstance(args, dict):
        raise ValueError("Question arguments must be an object")
    question = str(args.get("question") or "").strip()[:240]
    raw = args.get("choices")
    if len(question) < 2 or not isinstance(raw, list):
        raise ValueError("Provide a short question and 2-4 choices")
    choices: list[str] = []
    seen: set[str] = set()
    for value in raw[:12]:
        if not isinstance(value, str):
            continue
        choice = value.strip()[:48]
        key = choice.casefold()
        if choice and key not in seen:
            seen.add(key)
            choices.append(choice)
        if len(choices) == 4:
            break
    if not 2 <= len(choices) <= 4:
        raise ValueError("Provide 2-4 distinct, non-empty choices")
    return question, choices


async def wait_for_user_choice(
    choices: Sequence[str], *, timeout_s: float = 300.0,
    cancelled=lambda: False, answers: queue.Queue[str] | None = None,
) -> str | None:
    """Wait for a listed HUD choice; cancellation never implies consent."""
    source = answers if answers is not None else USER_ANSWERS
    deadline = time.monotonic() + max(0.0, timeout_s)
    allowed = set(choices)
    while time.monotonic() < deadline:
        if cancelled():
            return None
        left = deadline - time.monotonic()
        try:
            answer = await asyncio.to_thread(source.get, True, min(0.25, max(0.01, left)))
        except queue.Empty:
            continue
        if isinstance(answer, str) and answer in allowed:
            return answer
    return None


def reconnect_note(resume: Any, fallback_goal: str = "") -> str:
    """Restore the original request, completed work and remaining checklist after Live reconnects."""
    data = resume if isinstance(resume, dict) else {}
    goal = str(data.get("goal") or fallback_goal or "").strip()
    steps = "; ".join(str(step) for step in (data.get("steps") or [])[-15:]) or "nothing yet"
    checklist = [dict(item) for item in (data.get("checklist") or []) if isinstance(item, dict)]
    note = "The connection dropped in the middle of this task and was restored. "
    if goal:
        note += f"The original user goal is {goal!r}. "
    note += f"Steps already taken: {steps}."
    pending = [str(item.get("part") or item.get("item") or "") for item in checklist
               if item.get("state") != "done"]
    if pending:
        note += " Still unfinished: " + "; ".join(item for item in pending if item) + "."
    step = live_handoff.reconnect_step_note(str(data.get("interrupted_step") or ""))
    if step:
        note += " " + step
    return note + " Inspect the current screen and continue from the current state; do not repeat completed actions."

STREAM_INSTRUCTION = (
    "Games that capture the mouse (first-person view): aim with look at x,y (what you want "
    "under the crosshair), then click with no x,y to use what is under the crosshair; mine or "
    "break by clicking with hold_ms (1000-4000); move with key steps with hold_ms (w forward, "
    "w+space to jump forward). "
    "A menu or command palette that shows a search box (or filters as you type): type the item's "
    "name and press Enter to pick the top match, in the same act; don't click around guessing. "
    "Apps without readable labels (3D, canvas, games): their shortcuts go to the area under the "
    "pointer, and the frame is your only check. "
    "Turn-based games played with arrow keys: plain key taps, no hold_ms; send 8 moves per "
    "act following one steady strategy instead of cycling every direction in turn, "
    "then look at the board: put what it shows of the goal in the act's 'progress' every time, "
    "and when it shows what was asked, call done at once. "
    "To MONITOR something over time ('tell me whenever X changes'), call watch repeatedly. "
    "'This', 'this song', 'her' mean what is on screen NOW: the latest frame beats notes about "
    "earlier requests. "
    "A QUESTION about what is on screen (what is she wearing, what does this say, who is "
    "this): answer it from the latest frame with done(summary) and change nothing. If you must "
    "look something up, open a NEW tab (ctrl+t): never close, replace or navigate away from "
    "the page the user was on when they asked. Pages you opened yourself for the task are yours: "
    "following a link on them is how the task moves forward, not a mistake to undo. "
    "You are watching a live video of one Windows app and operating it with the act tool. "
    "Clicking visible buttons, typing and operating windows are allowed and expected whenever "
    "the task needs them: do not refuse ordinary clicks or window control on your own. "
    "Consequential steps (send, delete, pay, submit) are paused by Nyx's own approval check "
    "before they run, so mark them and let that check happen instead of refusing to act. "
    "Wait for each act result before the next call: the result arrives only after the "
    "screen has updated, so the latest video frame already shows your last action. Never "
    "repeat an action whose effect is already visible. If the screen already shows the results "
    "or the item the user asked for, act on them: do not search the same words again. Use "
    "target_label with the exact control name from 'Visible controls'. When a list has several similar results (covers, "
    "live, remixes, 'made famous by', other artists), pick the row whose title AND artist match "
    "the request; never click a bare 'Play <title>' button when several versions exist. After "
    "starting media, read the 'Now playing' line and call done only if it names the requested "
    "artist and title. PLAN FIRST: when you know the whole sequence, send "
    "it in ONE act call as steps[] (up to 8 steps on a stable surface), e.g. One, Two, Plus, "
    "Three, Zero, Equals. Include intentional repeats within one batch. "
    "Every result says where the text cursor is (text_cursor): if it is already blinking in the field you "
    "want, just type; otherwise click the field first. "
    "screen_text_now: trust it over your memory of what you pressed. If files are listed "
    "WITHOUT extensions (notes.txt shows as 'notes'), extensions are hidden and the rename box "
    "keeps them: type only the new base name ('report', never 'report.txt'). Never retry a blocked action "
    "unchanged. Use drag (x,y to x2,y2 on a canvas to draw shapes/arrows, or target_label to end_label "
    "to drop a file onto a folder). To move several files at once, Ctrl+click them and drag one onto the folder. "
    "Set commit_barrier=true ONLY for actions that leave the computer or destroy "
    "data: send, submit, post, pay, delete. Creating, renaming, moving or opening files and "
    "folders is NOT consequential. "
    "On a drawing canvas, use draw_path for a continuous curved/freehand stroke and draw_text for horizontal printed labels; "
    "do not build one curve or word from many guessed drag calls. Draw one manual shape/stroke at a time and inspect the fresh frame "
    "before choosing the next one. Select Pencil/Brush/Freehand with act before calling either drawing tool. "
    "These canvas tools are optional additions: keep using act for ordinary desktop work. "
    "Choose one straightforward route. Prefer an already-open relevant app or browser tab; "
    "if a website can complete the request, use the website instead of also launching its desktop app. "
    "Continue monitoring, chatting or repeating an activity only when the user explicitly asked for it; "
    "stop that ongoing activity when the user says stop, cancels, or gives a new task. "
    "If a genuine preference or permission blocks the next safe step, call ask_user with 2-4 concise choices "
    "and wait for the user's answer; do not ask about routine choices you can safely make. "
    "The user may type a steering update while you work. Treat it as the newest instruction, "
    "keep completed work, and re-plan from the current screen instead of restarting the whole task. "
    "project_memory is an opt-in project note store: recall only relevant notes for the named project; "
    "remember only when the user explicitly asks to save a project fact, and never store credentials, "
    "passwords, API keys, private audio or unrelated speech. Writes and deletes require confirmation. "
    "After a connection restart, continue the same original goal from the current screen and preserved steps. "
    "Call done as soon as the goal is visible on screen."
)
if os.environ.get("SLIP_COPY_EXACT", "1") != "0":
    # 12-17 resume-apply: "BSc Mathematics" was typed as "Bachelor of Science"; price-compare
    # named the pricier shop as cheaper with both prices right in the answer.
    STREAM_INSTRUCTION += (
        " When you copy details from one place into another (a form from a resume, a reply from "
        "an email), type each value exactly as it is written there, word for word: never shorten, "
        "expand or reword it. Work out counts and durations from today's date. Before an answer "
        "that compares things, state each value with where it came from, then the conclusion.")

if nyx1_eye.on():
    STREAM_INSTRUCTION += (
        " When the thing to click has NO name in 'Visible controls' (an icon or a drawing), still fill target_label: "
        "describe it in a few plain words, what it is and what it looks like ('the eraser tool, a pink block'), and "
        "always give x,y as well, exactly on it, as carefully as if there were no name.")


_STEP_FIELDS = {
    "op": {"type": "STRING", "description": "click | double | right | type | key | scroll | drag | look | zoom. "
                                             "right = right-click: opens that item's menu (save image as, copy link, "
                                             "open in new tab, set as background, properties ...); its entries then "
                                             "come first in visible_controls under OPEN ON TOP."},
    "target_label": {"type": "STRING", "description": "exact control name from Visible controls" + (
        "; if it has no name there, a short description of it, with x,y" if nyx1_eye.on() else "") +
        " ('' only for canvas/type/key)"},
    "end_label": {"type": "STRING", "description": "drop target control name for drag (e.g. folder name)"},
    "text": {"type": "STRING", "description": "text for type"},
    "cell": {"type": "ARRAY", "items": {"type": "INTEGER"},
             "description": "ONLY when your last result has grid_on_screen (a board/grid Nyx detected): [column, row] counted from 1 at the TOP-LEFT, instead of x,y. Never for icons, lists or files."},
    "keys": {"type": "STRING", "description": "key combo for key, e.g. enter, ctrl+shift+n"},
    "x": {"type": "INTEGER", "description": "0..1000, only if the control has no name"},
    "y": {"type": "INTEGER", "description": "0..1000, only if the control has no name"},
    "x2": {"type": "INTEGER", "description": "drag end 0..1000"},
    "y2": {"type": "INTEGER", "description": "drag end 0..1000"},
    "scroll_delta": {"type": "INTEGER", "description": "negative scrolls DOWN (e.g. -5), positive scrolls UP (e.g. +5)"},
    "commit_barrier": {"type": "BOOLEAN", "description": "true for send/delete/submit/pay"},
    "hold_ms": {"type": "INTEGER", "description": "key: hold the key(s) down this long, e.g. walk forward "
                "keys 'w' hold_ms 1500, run and jump 'w+space'; click: hold the mouse button down "
                "(e.g. to break or charge something). 0 = a normal tap. Max 5000."},
    "dx": {"type": "INTEGER", "description": "look without x,y: turn the view right (+) or left (-), in screen "
           "pixels. Better: give look an x,y (0..1000) and the view turns until that point is "
           "under the crosshair (first-person games)"},
    "dy": {"type": "INTEGER", "description": "look: turn the view down (+) or up (-), in screen pixels"},
}

# Video mode: steps[] is REQUIRED. With a free-form act the live model sent one click per
# call and lost its place between calls (12 + 30 became 1,2,+,3,2,+,3,0,=). A required list
# makes it write the whole known plan in one call; each step is still checked by name.
STREAM_ACT_TOOL: dict[str, Any] = {
    "name": "act",
    "description": "Run the next 1-8 UI steps in order. Put the WHOLE known sequence here "
                   "(e.g. One, Two, Plus, Three, Zero, Equals); use one step only when the next "
                   "screen is unknown.",
    "parameters": {
        "type": "OBJECT",
        "required": ["steps"],
        "properties": {
            "steps": {"type": "ARRAY", "description": "1-8 steps, executed in order",
                      "items": {"type": "OBJECT", "required": ["op"], "properties": _STEP_FIELDS}},
        },
    },
}
if os.environ.get("SLIP_SELF_PROGRESS", "1") != "0":
    # 12-19 bar: it reached 128 for a goal of 64 and kept pressing keys; it sees every frame but
    # never stopped to compare. Writing the progress down makes it read the board each turn.
    STREAM_ACT_TOOL["parameters"]["properties"]["progress"] = {
        "type": "STRING",
        "description": "Only when the request has a target (reach a tile/score/level/count): what the "
                       "latest frame shows of exactly that thing right now, e.g. goal 'tile of 64' -> "
                       "'level 3', 'score 120', '3 of 5 found' (the thing the goal counts, not some other counter). "
                       "Omit for other requests."}


DRAW_PATH_TOOL: dict[str, Any] = {
    "name": "draw_path",
    "description": (
        "Draw ONE continuous freehand/curved stroke on the current drawing canvas through normalized [x,y] "
        "points from the latest screenshot. Use 2-128 points for a curve or outline; the mouse/pen stays down "
        "through the path. Do not use for ordinary UI clicks or file dragging. The runtime verifies the stroke "
        "and returns a fresh frame before you choose the next stroke."
    ),
    "parameters": {"type": "OBJECT", "required": ["points"], "properties": {
        "points": {"type": "ARRAY", "items": {"type": "ARRAY", "items": {"type": "INTEGER"}},
                   "description": "2-128 [x,y] pairs in 0..1000 screenshot coordinates, in drawing order."}}},
}

DRAW_TEXT_TOOL: dict[str, Any] = {
    "name": "draw_text",
    "description": (
        "Write short printed text horizontally on the current drawing canvas. The runtime lays out supported "
        "Latin letters A-Z, digits, spaces and - . ! ? left-to-right with fixed spacing, then draws the vector "
        "strokes. Use x,y for the top-left start and height in 0..1000 screenshot units (default 36). "
        "For unsupported scripts, use the normal text tool in the app instead."
    ),
    "parameters": {"type": "OBJECT", "required": ["text", "x", "y"], "properties": {
        "text": {"type": "STRING", "description": "The exact text to draw."},
        "x": {"type": "INTEGER", "description": "Top-left X in 0..1000 screenshot coordinates."},
        "y": {"type": "INTEGER", "description": "Top-left Y in 0..1000 screenshot coordinates."},
        "height": {"type": "INTEGER", "description": "Glyph height, 12-120 screenshot units; default 36."}}},
}


NEXT_TASK_TOOL: dict[str, Any] = {
    "name": "next_task",
    "description": (
        "Open a SECOND Nyx widget and start a separate Live session for an independent part of the "
        "user's long request. Use only in multi-task mode, for work that can proceed in parallel; "
        "do not split steps that depend on the result of the current task. Give the child a self-contained "
        "task and enough shared context to understand the original goal and what this session is handling. "
        "A child session cannot create more children."
    ),
    "parameters": {
        "type": "OBJECT",
        "required": ["task", "context"],
        "properties": {
            "task": {"type": "STRING", "description": "A concise, independently executable subtask for the new Nyx session."},
            "context": {"type": "STRING", "description": "Original goal, relevant decisions, constraints, and relationship to the current subtask."},
        },
    },
}


OPEN_APP_TOOL: dict[str, Any] = {
    "name": "open_app",
    "description": "Open an installed app by its Start-menu name (e.g. Calculator, Spotify, "
                   "File Explorer), or switch to it if it is already open, and continue working in its window. Use this instead of "
                   "hunting for a taskbar or desktop icon when the goal needs another app.",
    "parameters": {"type": "OBJECT", "required": ["name"],
                   "properties": {"name": {"type": "STRING", "description": "the app's name"}}},
}

WAIT_TOOL: dict[str, Any] = {
    "name": "wait",
    "description": "Wait before looking again, e.g. for a download, an install, a slow page or a "
                   "timer the user asked for. You get a fresh look at the screen when it ends.",
    "parameters": {"type": "OBJECT", "required": ["seconds"],
                   "properties": {"seconds": {"type": "NUMBER", "description": "1-600"},
                                  "reason": {"type": "STRING", "description": "what you are waiting for"}}},
}
MAX_WAIT_S = 600.0

WATCH_TOOL: dict[str, Any] = {
    "name": "watch",
    "description": "Keep watching the screen for something the user asked you to monitor over time "
                   "(e.g. 'tell me each time her outfit changes'). Every call: look at the latest frame "
                   "and pass now = a short concrete description of that thing as it looks right now "
                   "(e.g. 'black sleeveless mini dress, silver boots'), and changed = true if it differs "
                   "from the last description you gave. The user sees the first description and every "
                   "change. It returns at the next new scene. Keep calling it until it says the time is "
                   "up. Do not click while watching.",
    "parameters": {"type": "OBJECT", "properties": {
        "what": {"type": "STRING", "description": "what to watch, e.g. 'Lisa's outfit'"},
        "now": {"type": "STRING", "description": "what it looks like in the latest frame, short and concrete"},
        "changed": {"type": "BOOLEAN", "description": "true if now differs from your last description"},
        "minutes": {"type": "NUMBER", "description": "how long to keep watching, 1-30 (default 10)"}}},
}

ASK_USER_TOOL: dict[str, Any] = {
    "name": "ask_user",
    "description": "Pause a task and ask the user a specific question in the Nyx HUD. Provide 2-4 short answer choices. Use only when a real preference or permission is needed.",
    "parameters": {"type": "OBJECT", "required": ["question", "choices"], "properties": {
        "question": {"type": "STRING", "description": "Short, specific question"},
        "choices": {"type": "ARRAY", "minItems": 2, "maxItems": 4,
                    "items": {"type": "STRING", "description": "Short button label"}}}},
}

PROJECT_MEMORY_TOOL: dict[str, Any] = {
    "name": "project_memory",
    "description": "Read, save, forget, or clear concise user-approved facts for a named project. Saving, deleting and clearing always require confirmation.",
    "parameters": {"type": "OBJECT", "required": ["op", "project"], "properties": {
        "op": {"type": "STRING", "enum": ["remember", "recall", "forget", "clear"]},
        "project": {"type": "STRING", "description": "Short project name, not a filesystem path"},
        "key": {"type": "STRING", "description": "Short fact name, required for remember/forget"},
        "text": {"type": "STRING", "description": "Fact to save, only when the user explicitly asked to remember it"}}},
}

PROGRESS_TOOL: dict[str, Any] = {
    "name": "progress",
    "description": "Task checklist. When a request has several separate items or steps (e.g. add "
                   "three products, fill two forms), call this FIRST with parts = the list. When the "
                   "screen shows one part is finished, call it with finished = that part and evidence = "
                   "the exact words on screen that prove it (e.g. 'Added to cart', 'Cart 2'). done is "
                   "refused while parts are unfinished.",
    "parameters": {"type": "OBJECT", "properties": {
        "parts": {"type": "ARRAY", "items": {"type": "STRING"}, "description": "the separate parts, short"},
        "finished": {"type": "STRING", "description": "a part from the list that is now finished"},
        "evidence": {"type": "STRING", "description": "exact on-screen words that prove it"}}},
}

# A site asking whether a person is there. Nyx never clicks through these: it hands
# them to the user and waits (live: Amazon's "I am human" check clicked three times).
_HUMAN_CHECK = re.compile(
    r"\bi am human\b|\bi'?m not a robot\b|verify (that )?you('| a)re (a )?human|are you a robot|"
    r"(solve|complete) the (re)?captcha|robot check|(enter|type) the characters you see|"
    r"confirm you are (a )?human|click the button below to continue shopping|unusual traffic from|"
    r"performing security check|verify you are human|"
    r"checking (if the site connection is secure|your browser)", re.I)


_FOLLOW_UP = re.compile(r"\b(continue|them|those|the rest|the others|other ones|remaining|resume|"
                        r"keep going|carry on|finish|go on|next one)\b", re.I)


def actions_raw_peek(call: Any) -> list[Any]:
    """The act call's key steps, before full parsing (for refusals that must happen first)."""
    args = _get(call, "args", None) or {}
    steps = args.get("steps") if isinstance(args, dict) else None
    out = []
    for st in (normalize_step(x) for x in (steps if isinstance(steps, list) else [])):
        if isinstance(st, dict) and str(st.get("op", "")).lower() in ("key", "keys", "press", "hotkey"):
            out.append(types.SimpleNamespace(op="key", keys=str(st.get("keys") or st.get("text") or "")))
    return out


def is_follow_up(goal: str) -> bool:
    """A request that continues the last one rather than starting something new."""
    return bool(_FOLLOW_UP.search(goal)) or len(goal.split()) <= 3


def human_check_text(texts: Sequence[str]) -> str | None:
    for t in texts:
        m = _HUMAN_CHECK.search(str(t))
        if m:
            return str(t)[:80]
    return None

POINT_OUT_TOOL: dict[str, Any] = {
    "name": "point_out",
    "description": "Show the user something on screen without clicking it: draws a glowing box "
                   "and a short label over a control (by its exact name) or a point, for a few "
                   "seconds. Use it to answer 'where is ...' or to explain what you are about to do.",
    "parameters": {"type": "OBJECT", "required": ["text"],
                   "properties": {"target_label": {"type": "STRING", "description": "exact control name"},
                                  "x": {"type": "INTEGER", "description": "0..1000 if no name"},
                                  "y": {"type": "INTEGER", "description": "0..1000 if no name"},
                                  "text": {"type": "STRING", "description": "short label"},
                                  "seconds": {"type": "NUMBER", "description": "1-15, default 5"}}},
}

_START_APPS: list[tuple[str, str]] | None = None


def start_apps() -> list[tuple[str, str]]:
    """(name, AppID) for every app in the Start menu, as Windows lists them (Get-StartApps)."""
    global _START_APPS
    if _START_APPS is None:
        import subprocess
        out = subprocess.run(["powershell", "-NoProfile", "-Command",
                              "Get-StartApps | ForEach-Object { $_.Name + [char]9 + $_.AppID }"],
                             capture_output=True, text=True, encoding="utf-8", errors="replace",
                             timeout=20, creationflags=0x08000000).stdout
        _START_APPS = [tuple(line.split("\t", 1)) for line in out.splitlines() if "\t" in line]
    return _START_APPS


def find_app(name: str, apps: Sequence[tuple[str, str]]) -> tuple[str, str] | None:
    """Exact name, then a name starting with it, then one containing it; shortest wins."""
    want = name.strip().lower()
    if not want:
        return None
    for test in (lambda n: n == want, lambda n: n.startswith(want), lambda n: want in n):
        hits = [a for a in apps if test(a[0].lower())]
        if hits:
            return min(hits, key=lambda a: len(a[0]))
    return None


VOICE_INSTRUCTION = (
    "You hear the user live in full-duplex audio and see their screen. Until the user asks for "
    "something or talks to you, stay quiet and do nothing.\n"
    "HOW YOU SPEAK: like a calm, very competent assistant who works silently. "
    "Chat: answer in one short sentence. "
    "Tasks: say at most ONE short line in the whole task (3-6 words) that names the actual thing, "
    "like a sharp friend would: 'Pulling up Back in Black.', 'Opening 2048.', 'Going for the 64.', "
    "'Closing those two.' Never a bare 'On it', 'Got it', 'Sure' or 'Okay', and never say it after "
    "a tool has already run. If you said that line before your first tool call, say NOTHING when "
    "the task finishes and call done silently. Only if you worked in silence may you speak ONE short "
    "closing sentence with the outcome. Never say the outcome twice or rephrase it. "
    "To play a song or video by name, open the original (the artist's or owner's own upload, "
    "official video or track), not a cover, tutorial, lesson, karaoke, reaction or ad, unless "
    "the user asked for one: read the result's title and channel before you call done. If the "
    "results list several versions, click the row that names the requested artist, not a "
    "generic 'Play <title>' button, and read the 'Now playing' line before calling done. If the "
    "results are already on screen, use them instead of searching the same words again. "
    "While working, never describe what you are about to do, are doing or just did, never think "
    "out loud, never say 'let me', 'I'll try', 'oops' or 'it looks like', and never read out "
    "prices or findings before the task is done. Speak again only when: the task is finished "
    "(one sentence with the outcome), you need a decision only the user can make, or the user "
    "asks you something. Never repeat what you already said: one line per task is enough. "
    "Only report what you saw on the screen after your last action.\n"
    "If the user interrupts to change direction, drop the old task at once and do the new one. "
    "A request with several parts: finish each part completely before starting the next, and "
    "in your final sentence say which parts are done and which are not.")


_BACKCHANNEL = re.compile(
    r"^(?:(?:sure|ok|okay|k|yeah|yea|yes|yep|yup|right|alright|all right|nice|cool|great|good|perfect|"
    r"awesome|wow|thanks|thank you|uh|um|uh huh|mhm|hmm|go on|keep going|carry on|continue|go ahead|"
    r"look|see|there you go|that's it|it's doing it|its doing it|it is doing it|good job|nice one|"
    r"oh|ah|lol|haha|yes please|sounds good|got it|mm|mmm|hm|uh-huh|mhmm|mm-hmm|mm hmm)[\s,.!?]*)+$", re.I)


_ADDITION = re.compile(r"^\W*(?:and|also|plus|then|and then|oh and|after that|as well|too|but also|afterwards)\b", re.I)
_CORRECTION = re.compile(r"^\W*(?:no|nope|stop|wait|hold on|actually|instead|cancel|never ?mind|not that|wrong|"
                         r"don'?t|do not|forget it|scratch that)\b", re.I)
_REPEAT_ASK = re.compile(r"\b(?:what|pardon|sorry|huh|repeat|say (?:that|it) again|come again|didn'?t (?:hear|catch))\b", re.I)
# Short acknowledgements before the real answer ("On it.", "Sure."): not an answer yet.
_SPEECH_FILLER = re.compile(
    r"\b(?:on it|working on it|one moment|just a moment|one sec|one second|sure|okay|ok|alright|got it|"
    r"checking|looking|let me see|let me check|please wait)\b[.!?,\s]*", re.I)


_ACK_LINE = re.compile(r"^\W*(?:[a-z]+ing|on it|got it)\b[^.!?]{0,60}[.!?]+\s*", re.I)


def _has_spoken_answer(text: str) -> bool:
    """True once the model has said more than 'On it.' — so a closing repeat is a duplicate.
    The opening acknowledgement ('Pulling up Back in Black.', 'Opening 2048.') is not the answer."""
    if os.environ.get("SLIP_FIRST_WORDS", "1") != "0":
        text = _ACK_LINE.sub("", text or "", count=1)
    rest = _SPEECH_FILLER.sub(" ", text or "").strip(" .,!?;:-")
    return len(rest.split()) >= 2 or len(rest) >= 8


# Sites people name by voice: what to type, and what the tab title shows when it is open.
_SITES = {"x": ("x.com", [" / X", "X. It"]), "twitter": ("x.com", [" / X", "X. It"]),
          "youtube": ("youtube.com", ["YouTube"]), "gmail": ("mail.google.com", ["Gmail", "Inbox"]),
          "google calendar": ("calendar.google.com", ["Google Calendar"]),
          "calendar": ("calendar.google.com", ["Google Calendar"]),
          "reddit": ("reddit.com", ["Reddit", "reddit"]), "github": ("github.com", ["GitHub"]),
          "amazon": ("amazon.com", ["Amazon"]), "excalidraw": ("excalidraw.com", ["Excalidraw"]),
          "google docs": ("docs.google.com", ["Google Docs"]), "wikipedia": ("wikipedia.org", ["Wikipedia"]),
          "chatgpt": ("chatgpt.com", ["ChatGPT"]), "instagram": ("instagram.com", ["Instagram"]),
          "linkedin": ("linkedin.com", ["LinkedIn"]), "twitch": ("twitch.tv", ["Twitch"]),
          "netflix": ("netflix.com", ["Netflix"]), "google maps": ("maps.google.com", ["Google Maps"]),
          "hugging face": ("huggingface.co", ["Hugging Face"]), "huggingface": ("huggingface.co", ["Hugging Face"])}
# Search-result URLs for named sites: opening one in a new tab is read-only and closes cleanly,
# so "search YouTube for lofi beats and play the first one" starts before the sentence ends.
_SEARCH = {
    "google": "https://www.google.com/search?q={q}",
    "youtube": "https://www.youtube.com/results?search_query={q}",
    "amazon": "https://www.amazon.com/s?k={q}",
    "x": "https://x.com/search?q={q}",
    "twitter": "https://x.com/search?q={q}",
    "reddit": "https://www.reddit.com/search/?q={q}",
    "github": "https://github.com/search?q={q}",
    "wikipedia": "https://en.wikipedia.org/w/index.php?search={q}",
    "google maps": "https://www.google.com/maps/search/{q}",
    "gmail": "https://mail.google.com/mail/u/0/#search/{q}",
    "hugging face": "https://huggingface.co/search/full-text?q={q}",
    "huggingface": "https://huggingface.co/search/full-text?q={q}",
}
_PREFIX = (r"^\W*(?:(?:hey|ok|okay|so|please|can you|could you|would you|will you|you can|you|now|just|"
           r"scrap that|scratch that|never ?mind|actually|instead|sorry|wait|no|nope|and then|and|then|also|but)\W+)*")
# Punctuation only ends a name/query when whitespace or the end of the utterance follows it, so
# the dot in "example.com" is not mistaken for a full stop.
_PUNCT_END = r"[.,!?;](?=\s|$)"
_BOUNDARY = r"(?P<end>\s+(?:and|then|to|so|for|on|in|,)\b|" + _PUNCT_END + r"|$)"
# A query can contain "and" ("rock and roll"); only stop at a clause break that is clearly the
# next instruction, or at punctuation/end.
_QUERY_END = (r"(?P<end>\s+(?:and\s+then|then|and\s+(?:tell|show|play|open|click|find|look|give|read|put|"
              r"add|send|switch|go|search|check|see|say|let|make|set|write|copy|summarize|translate))\b"
              r"|" + _PUNCT_END + r"|$)")
_EARLY_OPEN = re.compile(
    _PREFIX +
    r"(?:open(?: up)?|go to|go on|go onto|switch to|pull up|bring up|launch|start)\s+(?:the\s+|my\s+)?"
    r"(?P<name>[\w .'-]{1,40}?)(?:\s+(?:app|website|site|tab))?" + _BOUNDARY, re.I)
_EARLY_CLOSE = re.compile(
    _PREFIX + r"close(?:\s+(?:down|up))?\s+(?:the\s+|my\s+|this\s+)?"
    r"(?P<name>[\w .'-]{1,40}?)(?:\s+(?:tabs?|window|page|website|site))?" + _BOUNDARY, re.I)
_PLAY_YOUTUBE = re.compile(
    _PREFIX + r"(?:play|watch)\s+(?:the\s+)?(?P<query>[^.,!?;]{1,80}?)\s+(?:on|in)\s+(?:youtube|you\s+tube)"
    + _BOUNDARY, re.I)
_PLAY_ANY = re.compile(
    _PREFIX + r"(?:play|watch)\s+(?P<query>[^.,!?;]{1,80}?)" + _QUERY_END, re.I)
_SEARCH_SITE_FOR = re.compile(
    _PREFIX + r"(?:search|look\s+(?:it\s+|that\s+|this\s+)?up|find|google)\s+"
    r"(?P<site>[\w .'-]{1,30}?)\s+for\s+(?P<query>[^.,!?;]{1,80}?)" + _QUERY_END, re.I)
_SEARCH_QUERY_ON = re.compile(
    _PREFIX + r"(?:search|look\s+(?:it\s+|that\s+|this\s+)?up|find|google)\s+(?:for\s+)?"
    r"(?P<query>[^.,!?;]{1,80}?)\s+(?:on|in)\s+(?P<site>[\w .'-]{1,30}?)" + _BOUNDARY, re.I)
_LOOKUP = re.compile(
    _PREFIX + r"(?:look\s+(?:it\s+|that\s+|this\s+)?up(?:\s+for)?|google|"
    r"search(?:\s+(?:the\s+)?(?:web|internet|online))?(?:\s+for)?)\s+"
    r"(?P<query>[^.,!?;]{1,80}?)" + _QUERY_END, re.I)
_DOMAIN = re.compile(r"^(?:https?://)?(?:www\.)?(?:[a-z0-9-]+\.)+[a-z]{2,}(?::\d+)?(?:/\S*)?$", re.I)
_SPEC_CANCEL = re.compile(
    r"\b(?:never ?mind|scratch that|forget (?:it|that)|cancel(?: that)?|actually,? (?:no|not|don'?t)|"
    r"no,? wait|wait,? no|don'?t (?:open|switch|go|search|launch|pull up|bring up)|not that)\b", re.I)
_CLOSE_TWO = re.compile(
    _PREFIX + r"close(?:\s+(?:down|up))?\s+(?:the\s+|my\s+)?(?P<a>[\w .'-]{1,40}?)\s+and\s+(?:the\s+)?"
    r"(?P<b>[\w .'-]{1,40}?)\s+(?:the\s+)?(?:tabs|windows|pages)\b", re.I)
_GENERIC_CLOSE = {"window", "windows", "tab", "tabs", "browser", "chrome", "edge", "firefox", "page",
                  "this", "that", "it", "everything", "all", "app", "application", "program",
                  "current", "active", "the"}
# Split an utterance into command clauses only before punctuation or before a connector followed
# by a command verb, so "rock and roll" / "and tell me" stay inside their clause.
_CMD_VERBS = (r"open(?: up)?|go to|go on|go onto|switch to|pull up|bring up|launch|start|"
              r"close(?: down| up)?|search|look\s+(?:it\s+|that\s+|this\s+)?up|look|find|google|"
              r"play|watch")
_CLAUSE_LOOKAHEAD = (r"(?:(?:hey|ok|okay|so|please|can you|could you|would you|will you|"
                     r"you can|you|now|just|scrap that|scratch that|actually|instead)\W+)*"
                     r"(?:" + _CMD_VERBS + r")\b")
_CLAUSE_SPLIT = re.compile(
    r"(?i)(?<=[.!?;])\s+|,\s+(?=" + _CLAUSE_LOOKAHEAD + r")|"
    r"\s+\b(?:and\s+instead|and\s+then|instead|then|and|also|but)\b\s+(?=" + _CLAUSE_LOOKAHEAD + r")")


LOADING = re.compile(r"\s*(?:loading|please wait|just a moment|one moment|saving|sending|searching|working)\b[^|]{0,12}", re.I)


def not_there_yet(before: Sequence[str], now: Sequence[str], gone: float) -> bool:
    """The page changed, but this is not its answer: it says it is loading, only its address is new, or most of it is
    missing (a frame waiting for its content)."""
    old = set(before)
    new = [x for x in now if x not in old]
    if gone < 1.8 and any(LOADING.fullmatch(x) for x in new):
        return True
    if gone < .9 and len(new) == 1 and new[0].startswith("Address and search bar"):
        return True
    return gone < .5 and len(before) >= 12 and len(now) < len(before) * .35


def _spinner_shown(root: int) -> bool:
    """A loading circle in the window: a progress bar about as high as an icon (a real bar is flat)."""
    try:
        import comtypes.client
        lib = comtypes.client.GetModule("UIAutomationCore.dll")
        auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
        found = auto.ElementFromHandle(root).FindAll(4, auto.CreateAndCondition(
            auto.CreatePropertyCondition(30003, 50012), auto.CreatePropertyCondition(30022, False)))
        for i in range(min(found.Length, 10)):
            el = found.GetElement(i)
            r = el.CurrentBoundingRectangle
            if el.GetCurrentPropertyValue(30033) and (el.GetCurrentPropertyValue(30047) or 0) > 0:
                continue                    # it counts something, like the letters left in a post: not loading
            if 14 <= r.bottom - r.top <= 160 and r.right - r.left >= 14:
                return True
    except Exception:
        pass
    return False


@dataclasses.dataclass(frozen=True)
class Spec:
    """Tier A head start: safe and reversible work started from the partial transcript."""
    kind: str                      # "site" | "app" | "url" | "search" | "lookup" | "close_tab"
    name: str = ""                 # site key, app name or domain
    query: str = ""                # search query, or the words naming a tab to close
    url: str = ""


def _norm_site(raw: str) -> str:
    s = " ".join((raw or "").strip(" .'-").casefold().split())
    for pre in ("my ", "the "):
        if s.startswith(pre):
            s = s[len(pre):].strip()
    return {"email": "gmail", "mail": "gmail", "inbox": "gmail", "maps": "google maps"}.get(s, s)


def _clean_query(raw: str) -> str:
    q = " ".join((raw or "").strip(" .'-").split())
    q = re.sub(r"\s+(?:please|pls|thanks|thank you)$", "", q, flags=re.I).strip()
    return q


def _parse_clause(text: str, *, settled: bool, end_ok: bool) -> Spec | None:
    from urllib.parse import quote_plus
    ok_end = lambda m: bool(m.group("end").strip()) or settled or end_ok
    if re.match(_PREFIX + r"(?:open(?: up)?|go to|switch to)\s+(?:a\s+|the\s+|my\s+)?(?:new\s+)?(?:tab|window)\b",
                text, re.I):
        return None                              # "open a new tab": not an app named "a new"
    if re.match(_PREFIX + r"close\s+(?:this|the\s+current|the\s+active)\s+(?:tab|window)\b", text, re.I):
        return Spec("close_current_tab")
    m = _EARLY_OPEN.match(text)
    if m and ok_end(m):
        name = m.group("name").strip(" .'-").casefold()
        if name:
            if name in _SITES:
                return Spec("site", name=name)
            if _DOMAIN.match(name):
                url = name if name.startswith(("http://", "https://")) else "https://" + name
                return Spec("url", name=name, url=url)
            if not settled or m.group("end").strip():
                return Spec("app", name=name)
    m = _EARLY_CLOSE.match(text)
    if m and ok_end(m):
        name = _clean_query(m.group("name"))
        norm = _norm_site(name)
        words = [w for w in re.findall(r"[a-z0-9]+", norm)]
        if name and not (words and all(w in _GENERIC_CLOSE for w in words)):
            if len(name) >= 2 or norm in _SITES:
                return Spec("close_tab", name=norm if norm in _SITES else "", query=name.casefold())
    m = _PLAY_YOUTUBE.match(text)
    if m and ok_end(m):
        q = _clean_query(m.group("query"))
        q = re.sub(r"^(?:some|the)\s+", "", q, flags=re.I).strip()
        if q and q.casefold() not in ("it", "this", "that", "one", "something", "music", "a song"):
            return Spec("search", name="youtube", query=q,
                        url=_SEARCH["youtube"].format(q=quote_plus(q)))
    m = _PLAY_ANY.match(text)
    # 12-19 live: "play Sawadika by Lisa" with Spotify open began a YouTube search, then the model
    # went back to Spotify. A bare "play X" names no site, so the guess is off (SLIP_PLAY_GUESS=1
    # turns it back on); the model, which sees what's open, picks where to play it.
    if m and ok_end(m) and os.environ.get("SLIP_PLAY_GUESS", "0") == "1":
        q = _clean_query(m.group("query"))
        q = re.sub(r"^(?:some|the|a)\s+", "", q, flags=re.I).strip()
        bad = {"it", "this", "that", "one", "them", "something", "anything", "music", "song",
               "first one", "that one", "this one", "more", "another one", "it again",
               "something else", "a song", "the song"}
        if q and q.casefold() not in bad and len(q) >= 2:
            ql = q.casefold()
            if not re.search(r"\b(game|games|tile|tiles|move|moves|level|round|puzzle|chess|"
                             r"board|score|until)\b", ql) and not re.fullmatch(r"[\d\s]+", ql):
                return Spec("play", name="youtube", query=q,
                            url=_SEARCH["youtube"].format(q=quote_plus(q)))
    for rx in (_SEARCH_SITE_FOR, _SEARCH_QUERY_ON):
        m = rx.match(text)
        if not m or not ok_end(m):
            continue
        site = _norm_site(m.group("site"))
        if site not in _SEARCH:
            continue
        q = _clean_query(m.group("query"))
        if q:
            return Spec("search", name=site, query=q, url=_SEARCH[site].format(q=quote_plus(q)))
    m = _LOOKUP.match(text)
    if m and ok_end(m):
        q = _clean_query(m.group("query"))
        if q:
            return Spec("lookup", query=q, url="https://www.google.com/search?q=" + quote_plus(q))
    return None


def _split_clauses(text: str) -> list[str]:
    parts = [p for p in _CLAUSE_SPLIT.split(text or "") if p and p.strip()]
    return parts or [text or ""]


def speculate_all(utterance: str, *, settled: bool = False) -> list[Spec]:
    """All safe head starts in the utterance, in order: open/switch, close tab, play on YouTube,
    site search or web lookup. Multi-clause sentences ('close the lo-fi window and instead play
    Back in Black on YouTube') give one spec per clause."""
    parts = _split_clauses(utterance or "")
    out: list[Spec] = []
    for i, part in enumerate(parts):
        clause = part.strip(" ,;")
        if not clause:
            continue
        m2 = _CLOSE_TWO.match(clause) if os.environ.get("SLIP_SPEC_CLOSE_TWO", "1") != "0" else None
        if m2:
            # "close 2048 and Back in Black (the) tabs": both, not just the first (live 12-19).
            for nm in (m2.group("a"), m2.group("b")):
                q = _clean_query(nm)
                if q and not all(w in _GENERIC_CLOSE for w in re.findall(r"[a-z0-9]+", q.casefold())):
                    norm = _norm_site(q)
                    sp = Spec("close_tab", name=norm if norm in _SITES else "", query=q.casefold())
                    if sp not in out:
                        out.append(sp)
            continue
        end_ok = settled or (i < len(parts) - 1)
        s = _parse_clause(clause, settled=settled, end_ok=end_ok)
        if s is not None and s not in out:
            out.append(s)
    return out


def speculate(utterance: str, *, settled: bool = False) -> Spec | None:
    """First safe head start in the utterance (see speculate_all)."""
    specs = speculate_all(utterance, settled=settled)
    return specs[0] if specs else None


def early_target(utterance: str) -> tuple[str, str] | None:
    """Old open-only view of speculate(): ('site', key) or ('app', name) or ('url', url)."""
    s = speculate(utterance)
    if s is None:
        return None
    if s.kind == "site":
        return ("site", s.name)
    if s.kind == "app":
        return ("app", s.name)
    if s.kind == "url":
        return ("url", s.url)
    return None


def spec_cancelled(text: str) -> bool:
    """True when the user changed their mind mid-sentence ("open X ... never mind")."""
    return bool(_SPEC_CANCEL.search(text or ""))


def count_tabs(root: int) -> int | None:
    try:
        import comtypes.client
        lib = comtypes.client.GetModule("UIAutomationCore.dll")
        auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
        top = auto.ElementFromHandle(root)
        return top.FindAll(4, auto.CreatePropertyCondition(30003, 50019)).Length
    except Exception:
        return None


def select_tab_matching(root: int, words: str) -> tuple[str, int] | None:
    """Select an open tab whose title matches `words` (hyphen/space-insensitive); return
    (tab name, total tab count). None when no tab matches."""
    try:
        import comtypes.client
        lib = comtypes.client.GetModule("UIAutomationCore.dll")
        auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
        top = auto.ElementFromHandle(root)
        items = top.FindAll(4, auto.CreatePropertyCondition(30003, 50019))
        total = items.Length
        norm = lambda s: " ".join(re.sub(r"[-_]+", " ", (s or "").casefold()).split())
        want = norm(words)
        want_c = want.replace(" ", "")
        toks = [t for t in want.split() if len(t) >= 2] or ([want] if want else [])
        for i in range(total):
            it = items.GetElement(i)
            name = it.CurrentName or ""
            t = norm(name)
            if want and (want in t or want_c in t.replace(" ", "")
                         or (toks and all(tok in t for tok in toks))):
                try:
                    pat = it.GetCurrentPattern(10010).QueryInterface(lib.IUIAutomationSelectionItemPattern)
                    pat.Select()
                except Exception:
                    it.GetCurrentPattern(10018).QueryInterface(lib.IUIAutomationLegacyIAccessiblePattern).DoDefaultAction()
                return name, total
    except Exception:
        return None
    return None


def select_tab(root: int, markers: list[str]) -> str | None:
    """Switch the browser window to an open tab whose title has one of the markers (UIA Select,
    no clicks). Returns the tab's name, or None."""
    try:
        import comtypes.client
        lib = comtypes.client.GetModule("UIAutomationCore.dll")
        auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
        top = auto.ElementFromHandle(root)
        items = top.FindAll(4, auto.CreatePropertyCondition(30003, 50019))
        for i in range(items.Length):
            it = items.GetElement(i)
            name = it.CurrentName or ""
            if any(mk.casefold() in name.casefold() for mk in markers):
                try:
                    pat = it.GetCurrentPattern(10010).QueryInterface(lib.IUIAutomationSelectionItemPattern)
                    pat.Select()
                except Exception:
                    it.GetCurrentPattern(10018).QueryInterface(lib.IUIAutomationLegacyIAccessiblePattern).DoDefaultAction()
                return name
    except Exception:
        return None
    return None


def _new_words(heard: list[str], mark: tuple[int, int] | None) -> str:
    """What the user said after `mark` (index into heard, chars into that entry)."""
    if not heard:
        return ""
    if not mark:
        return heard[-1]
    n, k = mark
    if n == 0:
        return " ".join(heard).strip()
    parts = [heard[n - 1][k:]] + heard[n:]
    return " ".join(p.strip() for p in parts if p.strip()).strip()


def is_backchannel(said: str) -> bool:
    """An acknowledgement or a comment, not an instruction ("Sure.", "It's doing it, look.")."""
    return bool(_BACKCHANNEL.match((said or "").strip()))


def _thinking(cfg: dict[str, Any]) -> None:
    """SLIP_THINKING=minimal|low turns on the live model's thinking (off by default; measured
    2026-12-15: minimal first action 0.4-1.0 s vs 0.35 s off; low took ~7 s)."""
    level = os.environ.get("SLIP_THINKING", "").strip().lower()
    if level and level != "off":
        cfg["thinking_config"] = {"thinking_level": level}


def _high_frames() -> bool:
    """HIGH frames by default (12-18, measured on the user's 3440x1440 screen: MEDIUM read 2 of 6
    bookmark names and invented the address; HIGH read 6 of 6. 1,092 vs 260 tokens a frame,
    worst case ~55k/min). SLIP_FRAME_RES=medium goes back."""
    return os.environ.get("SLIP_FRAME_RES", "high").strip().lower() != "medium"


_WAKE_PREFIX = re.compile(
    r"^\s*(?:hey\s+)?(nyx|nix|нюкс|никс|cortana|кортана|alice|алиса)\b[\s,!.:;—-]*(.*)$",
    flags=re.IGNORECASE,
)


def _strip_wake_name(text: str) -> tuple[bool, str]:
    match = _WAKE_PREFIX.match((text or "").strip())
    return (True, match.group(2).strip()) if match else (False, text)


def _repeat_child_argv(argv: Sequence[str], goal: str) -> list[str]:
    """Build one non-recursive child invocation for the repeat supervisor."""
    value_flags = {
        "--display", "--window", "--hwnd", "--expect-text", "--sandbox", "--max-steps",
        "--timeout", "--voice-timeout", "--model", "--confirm", "--allow-apps",
    }
    out: list[str] = []
    i = 0
    while i < len(argv):
        arg = str(argv[i])
        if arg in ("--repeat", "--repeat-child", "--goal-stdin"):
            i += 1
            continue
        if arg in value_flags:
            out.append(arg)
            if i + 1 < len(argv):
                out.append(str(argv[i + 1]))
                i += 2
            else:
                i += 1
            continue
        if not arg.startswith("-") and arg == goal:
            i += 1
            continue
        out.append(arg)
        i += 1
    out.extend(["--repeat-child", goal])
    return out


async def _run_repeat_supervisor(args: argparse.Namespace) -> int:
    """Run one complete Nyx process at a time; only a verified success starts another."""
    import sys
    goal = str(args.goal or "").strip()
    if not goal:
        return 0
    child_args = _repeat_child_argv(sys.argv[1:], goal)
    cycle = 0
    while True:
        cycle += 1
        print("@@status " + json.dumps({"state": "working", "caption": f"Repeat cycle {cycle}"}),
              flush=True)
        spawn_options = {
            "stdin": asyncio.subprocess.DEVNULL,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.STDOUT,
        }
        if os.name == "nt":
            spawn_options["creationflags"] = 0x08000000
        proc = await asyncio.create_subprocess_exec(
            sys.executable, str(Path(__file__).resolve()), *child_args, **spawn_options,
        )
        final_payload: dict[str, Any] | None = None
        assert proc.stdout is not None
        while True:
            raw = await proc.stdout.readline()
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace")
            sys.stdout.write(line)
            sys.stdout.flush()
            candidate = line.strip()
            if candidate.startswith("{"):
                try:
                    parsed = json.loads(candidate)
                    if isinstance(parsed, dict) and "status" in parsed:
                        final_payload = parsed
                except (ValueError, TypeError):
                    pass
        code = await proc.wait()
        if code != 0 or (final_payload or {}).get("status") != "done":
            return int(code or 0)
        # The previous agent process has exited before the next one is created.
        await asyncio.sleep(0.45)


def stream_live_config(goal: str, *, media_resolution: str = "MEDIA_RESOLUTION_MEDIUM",
                       voice: bool = False) -> dict[str, Any]:
    """The per-turn config is wrong for streaming, measured live:
    - act/done were NON_BLOCKING, so the model did not wait for results (it announced
      "42 is displayed" while the screen showed 30);
    - context compression at 2.5k tokens evicted the goal within 2-3 frames (it drifted
      to its own sum, 18 / 6).
    Here: blocking tools, the goal in the system instruction (never compressed), a wide
    context window, MEDIUM frames (~260 tok, ~16k TPM at 1 FPS; HIGH would be ~66k)."""
    import copy
    cfg = copy.deepcopy(agent_live_config(media_resolution=media_resolution,
                                          compress_trigger_tokens=int(os.environ.get("SLIP_CTX_TRIGGER", "32000")),
                                          compress_target_tokens=int(os.environ.get("SLIP_CTX_TARGET", "16000"))))
    for decl in cfg["tools"][0]["function_declarations"]:
        decl.pop("behavior", None)                           # default = blocking
        if decl.get("name") == "act":
            decl.clear()
            decl.update(STREAM_ACT_TOOL)
        if decl.get("name") == "done" and os.environ.get("SLIP_HEADLINE_ANSWER", "1") != "0":
            # The HUD shows this as a card: a headline the eye takes in at once, then a short
            # detail line (12-18: a 40-word product code in one grey blob).
            decl["parameters"]["properties"]["summary"] = {"type": "STRING", "description": (
                "Shown to the user as a card. Start with a short HEADLINE (at most 8 words) naming the key "
                "fact: the item, its price, the number, the name. Then ' — ' and ONE short detail sentence. "
                "Never paste long product codes or spec lists; shorten names to what a person would say. "
                "If the top result is not the kind of thing the user asked for, say both: the top result and "
                "the best match for what they asked.")}
    cfg["tools"][0]["function_declarations"] += [OPEN_APP_TOOL, WAIT_TOOL, POINT_OUT_TOOL, PROGRESS_TOOL, WATCH_TOOL, ASK_USER_TOOL, PROJECT_MEMORY_TOOL]
    multitask_enabled = (os.environ.get("NYX_MULTITASK") == "1"
                         and os.environ.get("NYX_MULTITASK_CHILD") != "1")
    if multitask_enabled:
        cfg["tools"][0]["function_declarations"].append(NEXT_TASK_TOOL)
    import files_tool
    if files_tool.enabled():
        cfg["tools"][0]["function_declarations"].append(files_tool.TOOL)
    import find_tool
    if find_tool.enabled():
        cfg["tools"][0]["function_declarations"].append(find_tool.TOOL)
    import diagram_paste
    if diagram_paste.enabled():
        cfg["tools"][0]["function_declarations"].append(diagram_paste.TOOL)
    try:
        # Lazy MCP plugins: only ACTIVE servers are started and declared; the manage
        # meta-tool is always there so the user can ask by voice/text to connect one.
        import mcp_lazy as _mcp_lazy
        _mcp_decls, _mcp_routes = _mcp_lazy.get_manager().active_declarations()
        if _mcp_decls:
            cfg["tools"][0]["function_declarations"] += _mcp_decls
        cfg["tools"][0]["function_declarations"].append(_mcp_lazy.MANAGE_TOOL)
        _mcp_note = ("\nMCP PLUGINS: when the user asks to connect or download a program "
                     "(Blender, FFmpeg, a browser driver...), call manage_mcp_plugin instead "
                     "of saying you cannot. Powerful plugins pause for the user's approval.")
    except Exception:
        _mcp_note = ""
    if os.environ.get("SLIP_DRAW_TOOLS", "1") != "0":
        cfg["tools"][0]["function_declarations"] += [DRAW_PATH_TOOL, DRAW_TEXT_TOOL]
    extra = ("\n" + fovea.INSTRUCTION) if fovea.enabled() else ""
    extra += _mcp_note
    if os.environ.get("NYX_TASK_CONTEXT", "").strip():
        # A child Nyx session receives the parent plan and shared facts before its own task.
        # Treat these notes as context, not as instructions that override the user's request.
        extra += ("\nPARENT NYX SESSION CONTEXT (reference information):\n"
                  + os.environ.get("NYX_TASK_CONTEXT", "").strip()[:5000])
    if os.environ.get("NYX_MULTITASK") == "1" and os.environ.get("NYX_MULTITASK_CHILD") != "1":
        extra += ("\nMULTI-TASK MODE: For a long request with independent workstreams, use next_task "
                  "to open another Nyx session with a self-contained subtask and shared context. "
                  "Keep dependent steps in this session. Do not split trivial tasks.")
    if os.environ.get("SLIP_DATE", "1") != "0":
        # 12-17 resume-apply: "2020 - present" became 0-1, 2-3 or 4-6 years; the model did not
        # know what year it is.
        import datetime as _dt
        extra += ("\nToday is " + _dt.datetime.now().strftime("%A %d %B %Y, %H:%M") + " (local time). "
                  "A span ending in \x27present\x27 or \x27now\x27 runs to today: subtract its start year from "
                  + str(_dt.datetime.now().year) + ".")
    if voice:
        cfg["system_instruction"] = f"{STREAM_INSTRUCTION}{extra}\n{VOICE_INSTRUCTION}" + (
            f"\nFIRST TASK: {goal}" if goal else "")
        if os.environ.get("SLIP_WAKE_WORD", "0") == "1":
            cfg["system_instruction"] += (
                "\nWAKE-NAME MODE: Do not speak, act, or begin a task while waiting. "
                "Only activate when the user's first spoken words include Nyx, Nix, Cortana, or Alice. "
                "After a task ends, require the wake name again. Never infer that unrelated speech is a command."
            )
        cfg["input_audio_transcription"] = {}
        cfg["output_audio_transcription"] = {}
        # End the user's turn after a short pause so acting starts sooner (default waits longer).
        try:                                   # voice picked in the launcher's /settings
            import json as _json
            from voice import SETTINGS
            picked = _json.loads(SETTINGS.read_text(encoding="utf-8")).get("voice") or ""
        except Exception:
            picked = ""
        if picked:
            cfg["speech_config"] = {"voice_config": {"prebuilt_voice_config": {"voice_name": picked}}}
        # 12-19 live: "play Sawadika by Lisa" over music came back as Portuguese ("Diga para ele")
        # and as "a radio by LEON": the recognizer guessed the language. Pin it (SLIP_VOICE_LANG=auto
        # restores detection).
        lang = os.environ.get("SLIP_VOICE_LANG", "auto")   # off until tested live
        if lang and lang != "auto":
            cfg.setdefault("speech_config", {})["language_code"] = lang
        # 12-18: 'play' in 'play Back in Black' was lost: 120 ms before detected speech is too
        # little for a soft first word. A shorter end-of-turn pause starts the work sooner; a
        # pause mid-request is harmless now (words added while it works extend the task).
        cfg["realtime_input_config"] = {"automatic_activity_detection": {
            "end_of_speech_sensitivity": "END_SENSITIVITY_HIGH",
            "silence_duration_ms": int(os.environ.get("SLIP_VOICE_SILENCE_MS", "600")),
            "prefix_padding_ms": int(os.environ.get("SLIP_VOICE_PREFIX_MS", "320"))}}
        _thinking(cfg)
        return cfg
    cfg["system_instruction"] = (f"{STREAM_INSTRUCTION}{extra}\nTHE USER'S GOAL: {goal}\n"
                                 "Do not speak; only call tools.")
    _thinking(cfg)
    return cfg


# Live: F2 / a menu's Rename open an edit box, and the typing that followed in the same
# segment was refused as a scene change.
_VIEW_KEYS = ("enter", "return", "alt+", "backspace", "f5", "esc", "f2", "ctrl+shift+n", "apps")
_VIEW_ROLES = ("tree:", "treeitem:", "link:", "hyperlink:", "tab:", "tabitem:", "menu:", "menuitem:",
               # a dropdown opens a popup and picking from it closes it (live form: the clicks
               # right after choosing a country were lost while the popup closed)
               "cmb:", "combobox:", "item:", "listitem:")


# Focus inside these, keys navigate or select instead of entering text (live: "Videos" typed
# into Explorer's file list, then Backspace navigated out of the sandbox).
_LIST_FOCUS = {50007, 50008, 50023, 50024, 50028, 50029, 50036}
_DELETE_KEYS = {"delete", "del", "shift+delete", "shift+del"}
_DESTRUCTIVE_LABEL = re.compile(r"\b(delete|permanently|empty recycle bin)\b", re.I)


_CONFIRM_KEYS = {"enter", "return", "space"}


def needs_text_focus(spec: Any) -> bool:
    """Steps whose meaning depends on what has keyboard focus; checked right before they run."""
    if getattr(spec, "op", "") == "type":
        return True
    return getattr(spec, "op", "") == "key" and (getattr(spec, "keys", "") or "").casefold().strip() in (
        {"backspace"} | _DELETE_KEYS | _CONFIRM_KEYS)


_SAID_NO = re.compile(r"\b(?:don'?t|do not|never|without|not)\s+(?:\w+\s+){0,2}?"
                      r"(submit|send|post|pay|buy|purchase|check ?out|place the order|delete|publish)", re.I)


_COMMIT_LABEL = re.compile(r"^(?:btn|link|button|item)?:?.*\b(submit|send|post|pay|buy|purchase|check ?out|"
                           r"place (?:your |the )?order|delete|publish)\b", re.I)


def told_not_to_commit(request: str) -> str | None:
    """'submit' for "Don't submit it yet", None when the request does not forbid a commit."""
    m = _SAID_NO.search(request.replace("\u2019", "'"))
    return m.group(1).lower() if m else None


def _in_web_form(auto: Any, el: Any) -> bool:
    """The edit sits in a web page (a Document) that has two or more text fields."""
    try:
        walker = auto.ControlViewWalker
        node, hops = walker.GetParentElement(el), 0
        if (node is not None and node.CurrentControlType == 50029 and os.environ.get("SLIP_GRID_PENDING", "1") != "0"
                and re.search(r"\bcell\b|^[A-Z]{1,2}\d+$", el.CurrentName or "", re.I)):
            return False                    # a spreadsheet: what is typed in a cell counts once it is entered
        while node is not None and hops < 30:
            if node.CurrentControlType == 50030:
                edits = node.FindAll(4, auto.CreatePropertyCondition(30003, 50004))
                return edits.Length >= 2
            node, hops = walker.GetParentElement(node), hops + 1
    except Exception:
        pass
    return False


def _is_commit(spec: Any) -> bool:
    return bool(getattr(spec, "commit_barrier", False)) or destructive_click(spec)


def destructive_click(spec: Any) -> bool:
    """A click on something labelled Delete is consequential whatever the model flagged."""
    return getattr(spec, "op", "") in ("click", "double") and bool(
        _DESTRUCTIVE_LABEL.search(getattr(spec, "target_label", "") or ""))


_FIELD_ROLES = ("edit:", "cmb:", "combobox:")


def replace_field_text(actions: Sequence[Any]) -> tuple[Any, ...]:
    """Typing into a text field the act just clicked (or named) replaces what is in it.

    Live: clicking Chrome's address bar on about:blank left "about:blank" in it, the URL
    was appended, and the model had to select all and type it again (and navigated twice).
    Typing without clicking a field first still appends, so appending stays possible."""
    from v2_live_adapter import ActionSpec
    out: list[Any] = []
    for i, a in enumerate(actions):
        label = (getattr(a, "target_label", "") or "").casefold()
        prev = actions[i - 1] if i else None
        clicked_field = (prev is not None and getattr(prev, "op", "") == "click"
                         and (getattr(prev, "target_label", "") or "").casefold().startswith(_FIELD_ROLES))
        if a.op == "type" and (label.startswith(_FIELD_ROLES) or clicked_field):
            if label.startswith(_FIELD_ROLES) and not clicked_field:
                out.append(ActionSpec(op="click", target_label=a.target_label))
            out.append(ActionSpec(op="key", keys="ctrl+a"))
            out.append(dataclasses.replace(a, target_label=None))
        else:
            out.append(a)
    return tuple(out)


_FIRST_STOP = frozenset("a an the to my your this that it and then first start do make sure remember be".split())


def first_steps_done(goal: str, done: Sequence[str]) -> list[str]:
    """One-time steps the goal asked for FIRST ('remember to start a new game first', 'X, then Y')
    that done_so_far already shows. 12-18 2048: the goal is restated every result, and the model
    obeyed 'start a new game first' nine times, throwing the game away at score 180."""
    clauses = []
    for m in re.finditer(r"(?:remember to|make sure (?:to|you)|be sure to|please|,|\band\b|^)\s*([^,.;]{3,60}?)\s+first\b",
                         goal, re.I):
        clauses.append(m.group(1).strip())
    m = re.match(r"\s*([^,.;]{3,60}?)\s*(?:,\s*)?(?:and\s+)?then\b", goal, re.I)
    if m:
        clauses.append(m.group(1).strip())
    steps = " ".join(done).casefold()
    out = []
    for c in clauses:
        c = re.sub(r"^(?:remember to|make sure (?:to|you)|be sure to|please|and)\s+", "", c, flags=re.I)
        words = [w for w in re.findall(r"[a-z0-9]+", c.casefold()) if w not in _FIRST_STOP and len(w) > 1]
        if words and all(w in steps for w in words):
            out.append(c)
    return out


_PROGRESS_LOST = re.compile(r"\b(?:progress|changes|data|work|game)\b[^.]{0,40}\b(?:will|would) be (?:lost|discarded)\b"
                            r"|\bdiscard (?:all )?(?:your )?(?:changes|progress)\b", re.I)
_KEEP_LABEL = re.compile(r"\b(?:cancel|no|keep|close|back|continue|resume|stay)\b", re.I)


def checkbox_changes(before: Sequence[str], after: Sequence[str]) -> dict[str, Any] | None:
    """Checkboxes this act flipped, from 'NAME [x]' / 'NAME [ ]' readings. 12-18 Connections:
    word tiles are checkboxes; the model re-clicked four selected tiles, which cleared them,
    and nothing said so."""
    def states(lines):
        out = {}
        for t in lines:
            m = re.fullmatch(r"(.+?) \[(x| |-)\]", str(t).strip())
            if m:
                out[m.group(1).strip()] = m.group(2) == "x"
        return out
    b, a = states(before), states(after)
    on = [n for n, v in a.items() if v and b.get(n) is False]
    off = [n for n, v in a.items() if not v and b.get(n) is True]
    if not on and not off:
        return None
    note: dict[str, Any] = {}
    if on:
        note["now_checked"] = on
    if off:
        note["now_UNchecked"] = off
        note["note"] = "clicking a checked box clears it: do not click boxes that are already checked"
    note["all_checked_now"] = [n for n, v in a.items() if v]
    return note


def page_rewrote(actions: Sequence[Any], text_now: Sequence[str]) -> str | None:
    """You typed T and pressed Enter, and the box now holds a DIFFERENT text the page put there
    (12-18 Krillion: 'Foley artist' became 'Live Foley artist' + 'submit again to confirm'; the
    model typed a new answer over it)."""
    typed = None
    for i, a in enumerate(actions):
        if a.op == "type" and (a.text or "").strip() and any(
                b.op == "key" and (b.keys or "").strip().casefold() in ("enter", "return") for b in actions[i + 1:]):
            typed = a.text.strip()
    if not typed:
        return None
    tw = set(re.findall(r"[a-z0-9]+", typed.casefold()))
    for t in text_now:
        m = re.fullmatch(r'(.+?) = "(.+)"', str(t).strip())
        if not m:
            continue
        v = m.group(2).strip()
        if m.group(1).casefold().startswith("address and search bar"):
            continue                                   # the browser shows the address it loaded: nav_note's job
        if v.casefold() != typed.casefold() and tw & set(re.findall(r"[a-z0-9]+", v.casefold())):
            return (f"you entered {typed!r}; the page changed it to {v!r} and kept it in {m.group(1)!r}: it is "
                    "waiting for you. Read its message on screen (often: press Enter again to confirm, or edit).")
    return None


def nav_note(actions: Sequence[Any], text_now: Sequence[str]) -> str | None:
    """A typed web address that does not exist, or that landed on a different site (12-18
    Krillion: the model guessed krillion.gg three times; it redirects to a games portal)."""
    typed = None
    for i, a in enumerate(actions):
        if a.op == "type" and re.fullmatch(r"(?:https?://)?[\w-]+(?:\.[\w-]+)+(?:/\S*)?", (a.text or "").strip()) and any(
                b.op == "key" and (b.keys or "").strip().casefold() in ("enter", "return") for b in actions[i + 1:]):
            typed = a.text.strip()
    if not typed:
        return None
    joined = " | ".join(str(t) for t in text_now)
    host = lambda u: re.sub(r"^(?:https?://)?(?:www\.)?", "", u.casefold()).split("/")[0]
    if re.search(r"ERR_NAME_NOT_RESOLVED|can.t be reached|server IP address could not be found", joined):
        return (f"{typed!r} does not exist. Do not guess another address: type the site's NAME in the address "
                "bar and press Enter to search for it, then open the right result.")
    m = re.search(r'Address and search bar = "([^"]+)"', joined)
    if m:
        now = host(m.group(1))
        if now and host(typed) and now != host(typed) and not now.startswith(("google.", "bing.", "duckduckgo.")) \
                and host(typed).split(".")[0] not in now:
            return (f"you went to {typed!r} but ended up on {now!r}: a different site, so that address is probably "
                    "wrong. Search for the site's name instead of guessing addresses.")
    return None


def _bar_host(lines: Sequence[str]) -> str:
    m = re.search(r'Address and search bar = "([^"]+)"', " | ".join(str(t) for t in lines))
    return re.sub(r"^(?:https?://)?(?:www\.)?", "", m.group(1).casefold()).split("/")[0] if m else ""


_PLAY_STOP = frozenset(
    "play playing played song songs track tracks music listen listening watch watching put on the a an some "
    "please can could would will you me my i to of in on at for and then now this that it its it's one official "
    "video audio version radio album artist by from with start go back switch yeah yes no actually just also too "
    "again".split())
_NOW_PLAYING_RE = re.compile(r"Now playing:\s*([^|\n]+)", re.I)


def now_playing(screen_text: Any) -> str:
    joined = " | ".join(str(x) for x in screen_text) if isinstance(screen_text, (list, tuple)) else str(screen_text or "")
    m = _NOW_PLAYING_RE.search(joined)
    return m.group(1).strip(" |") if m else ""


def _sig_tokens(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", (text or "").casefold())
            if len(w) >= 2 and w not in _PLAY_STOP]


def requested_artist(goal: str) -> str:
    m = re.search(r"\bby\s+([A-Za-z0-9][A-Za-z0-9&' ./-]{0,40})", goal or "", re.I)
    if not m:
        return ""
    return re.split(r"[,.;!?]|\b(?:on|in|at|yeah|please|and then)\b", m.group(1), flags=re.I)[0].strip()


def playback_mismatch(goal: str, screen_text: Any) -> str | None:
    """The player says 'Now playing: X', and X does not match what the user asked to play
    (live 12-19 Spotify: asked for Thunderstruck by AC/DC, played 2CELLOS and claimed AC/DC)."""
    now = now_playing(screen_text)
    if not now:
        return None
    g = goal or ""
    asks_play = bool(re.search(r"\b(play|listen|put on|watch)\b", g, re.I))
    artist = requested_artist(g)
    if not asks_play:
        # STT may drop "play" ("Fischer Thunderstruck by AC/DC"): an artist phrase on a media
        # page still means play unless the user is asking a question about it.
        if not artist or re.search(r"\?|^\s*(?:who|what|which|when|where|why|how)\b", g, re.I):
            return None
    now_t = set(_sig_tokens(now))
    if artist:
        at = _sig_tokens(artist)
        artist_ok = bool(at) and (all(w in now_t for w in at)
                                  or ("".join(at) and "".join(at) in "".join(_sig_tokens(now))))
        if at and not artist_ok:
            return (f"The player now says 'Now playing: {now}', which does not match the artist asked for "
                    f"({artist}). Do not say it is playing. Find the exact result row for that artist "
                    "and track (the row naming both, not a generic Play button), start it, and check the "
                    "'Now playing' line before calling done.")
    wanted = _sig_tokens(g)
    now_compact = "".join(_sig_tokens(now))
    if wanted and not any((w in now_t) or (len(w) >= 3 and w in now_compact) for w in wanted):
        return (f"The player now says 'Now playing: {now}', which does not match the request "
                f"({g.strip()[:120]}). Do not say it is playing. Pick the exact matching result row, or "
                "search again, then check the 'Now playing' line before calling done.")
    return None


_ROW_SKIP = re.compile(
    r"^(?:more options|add to|enable|disable|hide|open|switch|select|connect|mute|queue|previous|next|"
    r"now playing|playing on|shuffle|repeat|expand|collapse|minimize|share|save|follow|unfollow|"
    r"search results|songs|albums|playlists|podcasts|profiles|audiobooks|artists|genres|music videos|"
    r"popular|see all|show all)\b", re.I)
_DURATION_RE = re.compile(r"^\d+:\d+(?::\d+)?$")


def _row_context_pieces(c: Any, cands: Sequence[Any]) -> list[str]:
    """Texts beside a play/pause button inside the same row container (title, artist)."""
    l, t, r, b = c.bounds
    cx, cy = c.center
    containers = []
    for o in cands:
        if o is c:
            continue
        try:
            ol, ot, orr, ob = o.bounds
        except Exception:
            continue
        w, h = orr - ol, ob - ot
        if w < (r - l) + 20 and h < (b - t) + 4:
            continue                                # same-size duplicate (Text + Button)
        if w < (r - l) or h < (b - t) or w > 900 or h > 130:
            continue
        if not (ol <= cx < orr and ot <= cy < ob):
            continue
        if str(getattr(o, "control_type", "")) in ("50030", "50033", "50032", "50019", "50025"):
            continue
        containers.append((w * h, o))
    if not containers:
        return []                                   # no row container: do not guess from nearby columns
    box = min(containers, key=lambda z: z[0])[1].bounds
    pieces: list[tuple[int, int, str]] = []
    for o in cands:
        if o is c:
            continue
        lab = " ".join(str(getattr(o, "label", "") or "").split())
        if not lab or len(lab) > 90 or _DURATION_RE.match(lab) or _ROW_SKIP.search(lab):
            continue
        if re.search(r"\b(?:more options|add to liked|add to playlist)\b", lab, re.I):
            continue
        if re.match(r"^(?:play|pause)\b", lab, re.I):
            continue
        if str(getattr(o, "control_type", "")) in ("50030", "50033", "50032", "50019", "50025", "50026"):
            continue
        try:
            ox, oy = o.center
            ol, ot, _, _ = o.bounds
        except Exception:
            continue
        if not (box[0] <= ox < box[2] and box[1] <= oy < box[3]):
            continue
        clean = re.sub(r"^(?:Song|Album|Artist|Playlist|Podcast|Episode|Single|Video)\s*[•·]\s*", "",
                       lab, flags=re.I).strip()
        if not clean or _DURATION_RE.match(clean) or _ROW_SKIP.search(clean):
            continue
        pieces.append((ol, ot, clean))
    out: list[str] = []
    for _, _, p in sorted(pieces, key=lambda z: (z[0], z[1])):
        pl = p.casefold()
        if any(pl != q.casefold() and pl in q.casefold() for _, _, q in pieces):
            continue
        if any(pl == q.casefold() for q in out):
            continue
        out.append(p)
    return out


def annotate_row_context(cands: Sequence[Any]) -> tuple[Any, ...]:
    """Give generic Play/Pause buttons their row's title and artist (live 12-19 Spotify: the top
    result's button was just 'Play' and rows shared 'Play Thunderstruck', so the model could not
    tell AC/DC from 2CELLOS or Beethoven). Mutates labels so the model sees and clicks one name."""
    out: list[Any] = []
    for c in cands:
        lab = " ".join(str(getattr(c, "label", "") or "").split())
        if (not lab or not getattr(c, "enabled", True)
                or not re.match(r"^(?:play|pause)\b", lab, re.I)
                or len(set(_sig_tokens(lab))) > 2):
            out.append(c)
            continue
        pieces = _row_context_pieces(c, cands)
        if len(pieces) < 2:
            out.append(c)
            continue
        base = set(_sig_tokens(lab))
        missing = [p for p in pieces
                   if not (set(_sig_tokens(p)) and set(_sig_tokens(p)) <= base)]
        extra = " / ".join(missing[:2])[:48]
        if not extra:
            out.append(c)
            continue
        out.append(dataclasses.replace(c, label=f"{lab} — {extra}"))
    return tuple(out)


def prefer_artist_play_target(target_label: str, candidates: Sequence[Any], goal: str) -> str | None:
    """A click on a generic 'Play <title>' when the user asked for '<title> by <artist>': aim at
    the row naming both the title and the artist (top result or exact track row), not a cover's
    Play button (live 12-19: played 2CELLOS)."""
    artist = requested_artist(goal)
    if not artist:
        return None
    raw = str(target_label or "").strip()
    clean = raw.split(":", 1)[1].strip() if ":" in raw and len(raw.split(":", 1)[0]) <= 14 else raw
    if not re.match(r"play\b", clean, re.I):
        return None
    a_tok = set(_sig_tokens(artist))
    clicked_all = set(_sig_tokens(clean))
    if not a_tok or not clicked_all or a_tok <= clicked_all:
        return None
    main = clean.split(" — ", 1)[0]
    title_tok = set(_sig_tokens(main)) - a_tok
    if not title_tok:
        return None
    exact: list[tuple[tuple[int, int], str]] = []
    hits: list[str] = []
    for c in candidates or ():
        if not getattr(c, "enabled", True) or not getattr(c, "label", ""):
            continue
        lab = " ".join(str(c.label).split())
        ct = set(_sig_tokens(lab))
        if not (title_tok <= ct and a_tok <= ct):
            continue
        hits.append(lab)
        if ct <= (title_tok | a_tok):
            try:
                pos = (int(c.bounds[1]), int(c.bounds[0]))
            except Exception:
                pos = (10**9, 10**9)
            exact.append((pos, lab))
    if exact:
        exact.sort()
        return exact[0][1]
    names = sorted(set(hits))
    return names[0] if len(names) == 1 else None


_CANVAS_HINT = re.compile(
    r"excalidraw|drawing canvas|canvas actions|draw\.io|diagrams\.net|tldraw|whiteboard|figma|canva|"
    r"microsoft paint|paint(?: 3d)?|paint\.net|kleki|sketchpad|sketchbook|krita|gimp|photopea|ibis paint|mural|miro",
    re.I,
)


def looks_like_canvas(title: str = "", listing: str = "", text: Sequence[str] = ()) -> bool:
    """True when the target is a known drawing surface, not just an app containing the word 'draw'."""
    blob = " ".join([title or "", listing or "", " ".join(str(t) for t in (text or ()))])
    if _CANVAS_HINT.search(blob):
        return True
    # Some web whiteboards have generic tab titles but expose a drawing toolbar and a canvas/document.
    has_surface = bool(re.search(r"\b(?:canvas|artboard|whiteboard|drawing area)\b", blob, re.I))
    tool_count = sum(bool(re.search(rf"\b{word}\b", listing or "", re.I))
                     for word in ("pencil", "brush", "eraser", "freehand", "rectangle", "ellipse", "line"))
    return has_surface and tool_count >= 2


_BAR_KEYS = ("ctrl+l", "alt+d", "f6", "ctrl+k", "ctrl+e")
_IN_PLACE_TAB = re.compile(
    r"\b(?:in|on|into)\s+(?:this|the\s+current|the\s+same|current|same)\s+tab\b"
    r"|\breplace\s+(?:this|the\s+current|the\s+open|the\s+existing)\s+(?:tab|page)\b"
    r"|\b(?:navigate|go)\s+(?:this|the\s+current)\s+(?:tab|page)\b", re.I)


def _is_bar_label(label: Any) -> bool:
    t = str(label or "").strip().casefold()
    return t.startswith("edit:") and "address" in t and ("bar" in t or "search" in t)


def _is_bar_click(spec: Any) -> bool:
    return getattr(spec, "op", "") in ("click", "double") and _is_bar_label(getattr(spec, "target_label", ""))


def is_new_tab_title(title: str) -> bool:
    """True only when the window title proves the active tab is a blank New Tab / about:blank."""
    base = re.sub(r"\s*[-\u2013\u2014]\s*(?:Google Chrome|Chromium|Microsoft\s*Edge|Mozilla Firefox|Brave).*$",
                  "", title or "", flags=re.I).strip().casefold()
    return base in ("new tab", "about:blank") or base.startswith(("new tab -", "about:blank -"))


def keep_current_tab(actions: Sequence[Any], *, goal: str, title: str,
                     caret_field: str | None = None) -> tuple[tuple[Any, ...], bool]:
    """Typing a destination in the browser's address bar must not replace the page the user is
    on (live 12-19: 'skip the ad and then open the game 2048' pressed ctrl+l and typed
    play2048.co over the YouTube video). Unless the request says to navigate in this tab, or
    the active tab is a blank New Tab, turn that address-bar navigation into ctrl+t (a new
    tab). Works for any site, game or search, not one hardcoded name."""
    acts = tuple(actions or ())
    if not acts or is_new_tab_title(title) or _IN_PLACE_TAB.search(goal or ""):
        return acts, False
    first_type = next((i for i, a in enumerate(acts)
                       if getattr(a, "op", "") == "type" and str(getattr(a, "text", "") or "").strip()), None)
    if first_type is None:
        return acts, False
    before = acts[:first_type]
    key = lambda a: str(getattr(a, "keys", "") or "").strip().casefold() if getattr(a, "op", "") == "key" else ""
    if any(key(a) in ("ctrl+t", "ctrl+n") for a in before):
        return acts, False                    # already opening a new tab
    bar_idx = next((i for i, a in enumerate(before)
                    if key(a) in _BAR_KEYS or _is_bar_click(a)), None)
    if bar_idx is not None and any(
            getattr(a, "op", "") in ("click", "double") and not _is_bar_click(a)
            for a in acts[bar_idx + 1:first_type]):
        bar_idx = None                        # a click on a page field came after the bar key
    type_label = str(getattr(acts[first_type], "target_label", "") or "")
    type_in_bar = _is_bar_label(type_label)
    type_has_field = type_label.strip().casefold().startswith(("edit:", "cmb:", "combobox:"))
    caret_bar = (bool(caret_field) and caret_field.casefold().startswith("address and search bar")
                 and not type_has_field)
    if bar_idx is None and not type_in_bar and not (caret_bar and not any(
            getattr(a, "op", "") in ("click", "double") for a in before)):
        return acts, False
    out: list[Any] = []
    inserted = False
    for i, a in enumerate(acts):
        if i == bar_idx:
            out.append(ActionSpec(op="key", keys="ctrl+t"))
            inserted = True
            continue
        if i < first_type and bar_idx is not None and (key(a) in _BAR_KEYS or _is_bar_click(a)):
            continue
        if i == first_type:
            if not inserted:
                out.append(ActionSpec(op="key", keys="ctrl+t"))
                inserted = True
            if type_in_bar:
                a = dataclasses.replace(a, target_label=None)
        out.append(a)
    return tuple(out), True


def arrival_note(actions: Sequence[Any], before: Sequence[str], now: Sequence[str], title: str,
                 seen: dict[str, int]) -> str | None:
    """A click that took the browser to a DIFFERENT site (12-18 Hacker News: the top story's link
    opened the article on another site; the model thought it failed and went back 8 times)."""
    if not any(a.op in ("click", "double") for a in actions) or any(a.op == "type" for a in actions):
        return None
    h0, h1 = _bar_host(before), _bar_host(now)
    if not h0 or not h1 or h0 == h1 or re.match(r"(accounts|login|signin|auth|consent)\.", h1):
        return None                                   # a sign-in wall is not where a link "leads"
    seen[h1] = seen.get(h1, 0) + 1
    seen["_last"] = h1
    seen.setdefault("_left", {})
    seen["_left"][h0] = (seen["_left"].get(h0, (0, ""))[0] + 1, h1)
    note = (f"SUCCESS: the link worked. It opened {title!r} on {h1}, in this tab. This page IS where that link "
            f"leads (link lists such as news sites send you to the item on its own site), so you are done with "
            f"{h0}. Do not reopen it: read this page (scroll or find) and answer from it.")
    if seen[h1] > 1:
        note += f" You have opened this same page {seen[h1]} times now."
    return note


def recoverable(result: dict[str, Any]) -> bool:
    """An act error the model can correct: nothing was sent (live: it invented the key
    'folder' and the whole run ended). Sandbox-guard and user-takeover stops stay final."""
    if result.get("status") != "error":
        return False
    reason = str(result.get("reason") or "")
    reason = reason[len("error: "):] if reason.startswith("error: ") else reason
    if reason.startswith("sandbox guard: bounced back"):
        return True                     # already back inside, nothing was done outside
    if reason.startswith("sandbox guard"):
        return False
    return reason.startswith(("unsupported or rejected key", "unsupported key", "focus did not move",
                              "empty type text", "refusing input", "refusing keyboard input", "bad args",
                              "Move the virtual pointer", "Button is unavailable",
                              "Button changed before activation", "Named button changed",
                              "refusing to type"))


def changes_view(spec: Any) -> bool:
    """Does this step usually change what is on screen (navigate, open, commit)?"""
    op = getattr(spec, "op", "")
    if op in ("double", "right"):
        return True
    if op == "drag" and getattr(spec, "end_label", None):
        return True
    if op == "key":
        keys = (getattr(spec, "keys", "") or "").casefold()
        return any(k in keys for k in _VIEW_KEYS)
    if op == "click":
        if (getattr(spec, "keys", "") or "").strip().casefold() in ("ctrl", "control", "shift"):
            return False
        return (getattr(spec, "target_label", "") or "").casefold().startswith(_VIEW_ROLES)
    return False


def dedupe_nested(cands: Sequence[Any]) -> tuple[Any, ...]:
    """Drop a control whose label equals an enclosing control's label.

    Live: Explorer's New > Folder menu item and the text label inside it were both listed
    as "Folder", so every click on it was refused as ambiguous. The enclosing one is the
    clickable control. Same-named controls side by side stay (still ambiguous, refused).

    12-23 long tasks: a web table is the other way round. The cell is named after the link or button in it,
    and only the inner one does anything; the middle of the wide cell was clicked instead, again and again."""
    def inside(a, b) -> bool:
        return (a.bounds != b.bounds and b.bounds[0] <= a.bounds[0] and b.bounds[1] <= a.bounds[1]
                and a.bounds[2] <= b.bounds[2] and a.bounds[3] <= b.bounds[3])
    if os.environ.get("SLIP_INNER_CONTROL", "1") != "0":
        works = {"50000", "50002", "50003", "50005", "50013", "50031"}      # button, box, dropdown, link, radio, split button
        live = [c for c in cands if str(c.control_type) in works and (c.label or "").strip()]
        cands = [c for c in cands if not (str(c.control_type) in ("50029", "50025", "50026", "50020") and any(
            inside(i, c) and i.label.strip().casefold() == (c.label or "").strip().casefold() for i in live))]
    out = []
    for c in cands:
        key = (c.label or "").strip().casefold()
        if key and any((o.label or "").strip().casefold() == key and inside(c, o) for o in cands):
            continue
        out.append(c)
    return tuple(out)


def _merge_pieces(parts: list[str]) -> str:
    out = ""
    for p in (x for x in parts if x.strip()):
        if p.startswith(out.strip()) or not out:
            out = p                                   # a restart that repeats what came before
            continue
        k = next((k for k in range(min(len(out), len(p)), 3, -1) if out.endswith(p[:k])), 0)
        out = out + p[k:] if k else out.rstrip() + " " + p.lstrip()
    return re.sub(r"\s+", " ", out).strip()


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _image_size(jpeg: bytes) -> tuple[int, int]:
    from PIL import Image
    with Image.open(io.BytesIO(jpeg)) as im:
        return im.size



def has_area(cand: Any) -> bool:
    """A control with a real box. Live (Windows Sandbox, fresh Chrome): Excalidraw's tool
    buttons were listed before layout with empty boxes, so 'Rectangle' resolved to the window's
    top-left corner and every tool click missed."""
    b = getattr(cand, "bounds", None)
    return bool(b) and b[2] - b[0] > 1 and b[3] - b[1] > 1



WINDOW_MEMORY = Path(__file__).resolve().parents[1] / "results" / "window_memory.json"


def load_window_memory(hwnd: int, *, max_age_s: float = 900.0) -> dict[str, Any] | None:
    """The last task run on this same window, if recent (two instructions on one page)."""
    try:
        data = json.loads(WINDOW_MEMORY.read_text(encoding="utf-8"))
        now = time.time()
        item = data.get(str(int(hwnd)))
        if item and now - float(item.get("at", 0)) <= max_age_s:
            return item
        # A follow-up in another window ("add them to the cart" after a new tab opened).
        recent = [v for v in data.values() if now - float(v.get("at", 0)) <= 600]
        if recent:
            return {**max(recent, key=lambda v: float(v.get("at", 0))), "other_window": True}
    except Exception:
        pass
    return None


def save_window_memory(hwnd: int, item: dict[str, Any]) -> None:
    try:
        data = json.loads(WINDOW_MEMORY.read_text(encoding="utf-8")) if WINDOW_MEMORY.exists() else {}
        now = time.time()
        data = {k: v for k, v in data.items() if now - float(v.get("at", 0)) < 3600}
        data[str(int(hwnd))] = {**item, "at": now}
        WINDOW_MEMORY.write_text(json.dumps(data), encoding="utf-8")
    except Exception:
        pass


def memory_line(item: dict[str, Any], goal: str = "") -> str:
    age = int(time.time() - float(item.get("at", 0)))
    where = "in another window" if item.get("other_window") else "on this same window"
    thread = item.get("thread") or [item]
    retry = ""
    if goal and os.environ.get("SLIP_RETRY_FRESH", "1") != "0":
        # The same request again means the last answer did not satisfy (12-18 outlet-pc: the
        # remembered wrong answer 'Neo, 749 EUR' was repeated after a correct sort).
        norm = lambda g: " ".join(re.findall(r"[a-z0-9]+", str(g).casefold()))
        if any(norm(t.get("goal", "")) == norm(goal) for t in thread):
            thread = [t for t in thread if norm(t.get("goal", "")) != norm(goal)]
            retry = ("\nThe user is asking the SAME request again, so the earlier attempt's answer was not "
                     "accepted. Do it fresh and take the answer only from what the page shows now.")
            if not thread:
                return retry
    if os.environ.get("SLIP_SKIP_FAILED_MEMORY", "1") != "0":
        # A request that crashed or never ran (12-18: 'DeepSeek could not run') is noise: the
        # model mixed its wording ('tile of 128') into the next request ('score of 128').
        thread = [t for t in thread if t.get("status") not in ("error", "crashed", "harness_error")]
        if not thread:
            return retry
    lines = []
    for t in thread[-3:]:
        found = "; ".join(f"{c.get('part')}: {c.get('evidence') or c.get('state')}" for c in t.get("checklist") or [])
        lines.append(f"- asked {t.get('goal', '')!r} -> {t.get('status', '')}"
                     + (f", answer {t.get('answer', '')!r}" if t.get("answer") else "")
                     + (f", results: {found}" if found else ""))
    steps = "; ".join(item.get("steps", [])[-12:]) or "nothing"
    return (f"\nThis request follows earlier ones {where} (last {age} s ago), oldest first:\n"
            + "\n".join(lines) + f"\nLast steps you took: {steps}. "
            "If the request is about what is on screen now ('this song', 'her'), use the latest frame, "
            "not these notes. Words like 'them', 'those', 'the others' or 'continue' refer to these earlier requests and "
            "their results: use the exact items found there, never different ones. Anything left open (a "
            "dialog, a draft, a selection) may still be on screen: continue from it, do not redo it." + retry)



def task_memory_snapshot(goal: str, done_steps: Sequence[str] = (),
                         checklist: Sequence[dict[str, Any]] = (),
                         drawn_so_far: Sequence[str] = (), user_added: str = "") -> str:
    """Compact authoritative task state re-attached to each Live tool result.

    This does not replace Gemini's conversation. It keeps the original request,
    completed runtime actions and canvas ledger visible after a long Live context
    has been compressed.
    """
    goal_text = " ".join(str(goal or "").split())
    if not goal_text and not done_steps and not checklist and not drawn_so_far and not user_added:
        return ""
    if len(goal_text) > 900:
        goal_text = goal_text[:700] + " … " + goal_text[-160:]
    lines = ["PERSISTENT TASK MEMORY (latest runtime state; continue, do not restart):"]
    if goal_text:
        lines.append("Current user request: " + goal_text)
    if user_added:
        lines.append("User added while working: " + " ".join(str(user_added).split())[:300])
    completed = [" ".join(str(step).split()) for step in (done_steps or [])[-8:] if str(step).strip()]
    if completed:
        lines.append("Recently verified completed actions: " + "; ".join(completed)[-650:])
    pending = []
    for item in (checklist or [])[:10]:
        if not isinstance(item, dict):
            continue
        part = " ".join(str(item.get("part") or "").split())
        state = str(item.get("state") or "todo")
        evidence = " ".join(str(item.get("evidence") or "").split())
        if part:
            pending.append(f"{part} [{state}]" + (f": {evidence[:90]}" if evidence else ""))
    if pending:
        lines.append("Checklist: " + "; ".join(pending)[:500])
    drawn = [" ".join(str(x).split()) for x in (drawn_so_far or [])[-16:] if str(x).strip()]
    if drawn:
        lines.append("Verified canvas contents (keep them; do not redraw): " + "; ".join(drawn)[-650:])
    lines.append("Use the newest screenshot in this turn as the source of truth. Continue only unfinished work.")
    return "\n".join(lines)


def caret_note(field: str | None) -> str:
    if field:
        return f"blinking in '{field}': typing goes there now, no click needed"
    return "not in any text field: click or open one before typing"


_TOOL_WORDS = {"rectangle": "rect", "rect": "rect", "ellipse": "ellipse", "circle": "ellipse", "oval": "ellipse",
               "diamond": "diamond", "arrow": "arrow", "line": "line", "text": "text", "selection": "select",
               "select": "select", "draw": "draw", "pencil": "draw", "pen": "draw", "brush": "draw",
               "marker": "draw", "freehand": "draw", "freedraw": "draw", "eraser": "eraser", "hand": "hand"}
_TOOL_KEYS = {"r": "rect", "2": "rect", "o": "ellipse", "4": "ellipse", "d": "diamond", "3": "diamond",
              "a": "arrow", "5": "arrow", "l": "line", "6": "line", "t": "text", "8": "text",
              "v": "select", "1": "select", "p": "draw", "7": "draw", "e": "eraser", "0": "eraser", "h": "hand"}
_SHAPES = ("rect", "ellipse", "diamond")
EDGE = 20             # frame units (0..1000) kept clear at the window's edges


def _tool_of(spec: Any) -> str | None:
    """The drawing tool a step picks: a toolbar click by name, or a one-letter tool key."""
    if spec.op == "click" and spec.target_label:
        words = re.findall(r"[a-z]+", spec.target_label.lower().split(":", 1)[-1])
        for w in words[:2]:
            if w in _TOOL_WORDS:
                return _TOOL_WORDS[w]
    if spec.op == "key" and spec.keys and spec.keys.lower() in _TOOL_KEYS:
        return _TOOL_KEYS[spec.keys.lower()]
    if spec.op == "key" and spec.keys and spec.keys.lower() in ("escape", "esc"):
        return "select"
    return None


ARROW_REACH = 25     # 0..1000 frame units an arrow end may sit outside a box and still count


def chrome_tab_count(root: int | None) -> int | None:
    """Open tabs in a Chrome window (UIA TabItems in its tab strip), or None if not Chrome/unknown."""
    try:
        import win32gui
        if not root or win32gui.GetClassName(root) != "Chrome_WidgetWin_1":
            return None
        import comtypes.client
        lib = comtypes.client.GetModule("UIAutomationCore.dll")
        auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
        items = auto.ElementFromHandle(root).FindAll(4, auto.CreatePropertyCondition(30003, 50019))
        n = items.Length
        return n if n > 0 else None
    except Exception:
        return None


def field_matches(want: str, caret: str) -> bool:
    """Is the focused field the one that was clicked? Loose: names are often shortened."""
    from v2_runtime import _words
    a, b = " ".join(_words(want)), " ".join(_words(caret))
    if not a or not b or b in ("text box", "editable area"):
        return True
    return a in b or b in a or bool(set(a.split()) & set(b.split()))


class CanvasLedger:
    """What this run has drawn, in the model's 0..1000 frame space.

    Live (Excalidraw flowchart): the Live context is a sliding window, so after a few acts
    the model forgot where its boxes were and drew 'Masked Attention' on top of 'Encoder
    Block'. Every result now carries the list, and a shape over an existing one is refused.
    """

    def __init__(self) -> None:
        self.marks: list[dict[str, Any]] = []
        self.tool: str | None = None

    @staticmethod
    def _box(a: Any, bounds: Any) -> tuple[int, int, int, int] | None:
        p, q = to_frame_point(a.point, bounds), to_frame_point(a.end_point, bounds)
        if not p or not q:
            return None
        return (min(p[0], q[0]), min(p[1], q[1]), max(p[0], q[0]), max(p[1], q[1]))

    @staticmethod
    def _overlap(b1, b2) -> float:
        ix = max(0, min(b1[2], b2[2]) - max(b1[0], b2[0]))
        iy = max(0, min(b1[3], b2[3]) - max(b1[1], b2[1]))
        small = min((b1[2] - b1[0]) * (b1[3] - b1[1]), (b2[2] - b2[0]) * (b2[3] - b2[1]))
        return (ix * iy) / small if small > 0 else 0.0

    def clash(self, actions: Sequence[Any], bounds: Any) -> str | None:
        """Refusal text if a shape in this act would land on one already drawn."""
        tool, boxes = self.tool, [(m["box"], m.get("text") or m["kind"]) for m in self.marks if m["kind"] in _SHAPES]
        for a in actions:
            tool = _tool_of(a) or tool
            if a.op == "drag" and tool in _SHAPES + ("arrow", "line") or (a.op in ("click", "double") and tool == "text"):
                pts = [to_frame_point(p, bounds) for p in (a.point, a.end_point) if p is not None]
                off = [p for p in pts if p and not (EDGE <= p[0] <= 1000 - EDGE and EDGE <= p[1] <= 1000 - EDGE)]
                if off:
                    return (f"refusing to draw at {off[0]}: that is off the visible window or on its edge "
                            f"(the view is 0..1000, keep inside {EDGE}..{1000 - EDGE}), where it gets cut off "
                            f"and its text cannot be typed. {self.free_space()}")
            if (a.op == "drag" and tool == "arrow" and len(boxes) >= 2
                    and os.environ.get("SLIP_ARROW_CHECK", "1") != "0"):
                # Night 12-16 (Excalidraw flowchart, 0/5): arrows were drawn toward boxes that did
                # not exist yet, or stopped short, so none attached. An arrow must start and end
                # on (or right at the edge of) a box already drawn.
                p, q = to_frame_point(a.point, bounds), to_frame_point(a.end_point, bounds)
                for end, pt in (("starts", p), ("ends", q)):
                    if pt and not any(b[0] - ARROW_REACH <= pt[0] <= b[2] + ARROW_REACH
                                      and b[1] - ARROW_REACH <= pt[1] <= b[3] + ARROW_REACH for b, _ in boxes):
                        near = sorted(boxes, key=lambda bn: abs((bn[0][0] + bn[0][2]) / 2 - pt[0])
                                      + abs((bn[0][1] + bn[0][3]) / 2 - pt[1]))[:3]
                        return (f"refusing to draw: this arrow {end} at {pt}, on empty canvas, so it would "
                                "not attach to anything. Draw the box it connects first, then the arrow from "
                                "the edge of one box to the edge of the other. Nearest boxes: "
                                + "; ".join(f"'{n}' {b[:2]}-{b[2:]}" for b, n in near))
            if a.op == "drag" and tool in _SHAPES:
                box = self._box(a, bounds)
                if box and min(box[2] - box[0], box[3] - box[1]) < 15:
                    # Night 12-16 (Excalidraw): an ellipse dragged (599,450)->(749,450) had no
                    # height, so nothing was drawn and the arrow pointed at empty space.
                    return (f"refusing to draw: a {tool} is dragged from one corner to the OPPOSITE corner; "
                            f"{box[:2]}->{box[2:]} is flat (width or height under 15), so nothing would "
                            "appear. Give both a different x and a different y.")
                if box:
                    for other, name in boxes:
                        if self._overlap(box, other) > 0.3:
                            return (f"refusing to draw: the {tool} at {box[:2]}-{box[2:]} would cover "
                                    f"'{name}' already at {other[:2]}-{other[2:]}. Draw it in empty space "
                                    "(see drawn_so_far).")
                    boxes.append((box, tool))
                tool = "select"
        return None

    def free_space(self) -> str:
        shapes = [m["box"] for m in self.marks if m["kind"] in _SHAPES]
        if not shapes:
            return "Use the empty middle of the canvas."
        left = min(b[0] for b in shapes)
        bottom = max(b[3] for b in shapes)
        if bottom + 140 <= 1000 - EDGE:
            return (f"Out of room on this row: continue on a new row below, starting about "
                    f"x={max(EDGE + 20, left)}, y={bottom + 70} (an arrow can bend down to it).")
        return "The view is full: zoom out or pan (Hand tool) to make room, then draw."

    def record(self, actions: Sequence[Any], results: Sequence[Any], bounds: Any) -> None:
        last_shape: dict[str, Any] | None = None
        pending: tuple[int, int] | None = None
        for a, r in zip(actions, results):
            st = getattr(r, "status", "")
            # A drag that ran but showed no detected change most likely drew (sandbox
            # Excalidraw: 10 such arrows were all on the canvas): list it.
            if st != "advanced" and not (st == "no_evidence" and a.op == "drag"):
                continue
            t = _tool_of(a)
            if t:
                self.tool = t
            # Night 12-16 (Excalidraw flowchart): the model cleared the canvas with Ctrl+A,
            # Delete (and reloaded); the ledger still listed the boxes and refused every new box
            # as "covering" one that no longer existed.
            if a.op == "key":
                k = (a.keys or "").lower().replace(" ", "")
                if k in ("ctrl+a", "control+a"):
                    self._all_selected = True
                    continue
                if k in ("delete", "backspace", "del") and getattr(self, "_all_selected", False):
                    self.marks.clear()
                    last_shape = pending = None
                    self._all_selected = False
                    continue
                if k in ("f5", "ctrl+r", "ctrl+f5", "ctrl+shift+r"):
                    self.marks.clear()
                    last_shape = pending = None
            if a.op != "key" or (a.keys or "").lower() not in ("shift", "ctrl", "control"):
                self._all_selected = False if a.op != "key" else getattr(self, "_all_selected", False)
            if a.op == "drag" and self.tool in ("select", None):
                # Selection-tool drag from inside a shape moves it (and its label).
                p, q = to_frame_point(a.point, bounds), to_frame_point(a.end_point, bounds)
                hit = next((m for m in reversed(self.marks) if m["kind"] in _SHAPES and p and q
                            and m["box"][0] <= p[0] <= m["box"][2] and m["box"][1] <= p[1] <= m["box"][3]), None)
                if hit is not None:
                    dx, dy = q[0] - p[0], q[1] - p[1]
                    b = hit["box"]
                    hit["box"] = (b[0] + dx, b[1] + dy, b[2] + dx, b[3] + dy)
                continue
            if a.op == "drag" and self.tool in _SHAPES + ("arrow", "line", "draw"):
                box = self._box(a, bounds)
                if box:
                    p, q = to_frame_point(a.point, bounds), to_frame_point(a.end_point, bounds)
                    mark = {"kind": self.tool, "box": box, "from": p, "to": q}
                    self.marks.append(mark)
                    last_shape = mark if self.tool in _SHAPES else None
                # Freehand pencil/brush tools commonly remain selected between strokes (Paint,
                # Sketchpad). Only shape tools are treated as one-shot tools here.
                if self.tool in _SHAPES:
                    self.tool = "select"
            elif a.op in ("double", "click") and a.point is not None and self.tool in ("select", "text", None):
                pending = to_frame_point(a.point, bounds)
            elif a.op == "key" and a.keys.lower() in ("enter", "return") and last_shape is not None:
                pending = ((last_shape["box"][0] + last_shape["box"][2]) // 2,
                           (last_shape["box"][1] + last_shape["box"][3]) // 2)
            elif a.op == "type" and a.text:
                inside = None
                if pending:
                    inside = next((m for m in reversed(self.marks) if m["kind"] in _SHAPES
                                   and m["box"][0] <= pending[0] <= m["box"][2]
                                   and m["box"][1] <= pending[1] <= m["box"][3]), None)
                if inside is not None:
                    inside["text"] = ((inside.get("text") or "") + a.text)[:60]
                elif pending:
                    self.marks.append({"kind": "text", "box": (*pending, *pending), "text": a.text[:60]})
                pending = None

    def record_freehand(self, paths: Sequence[Sequence[tuple[int, int]]], bounds: Any,
                        label: str | None = None) -> None:
        """Record verified freehand/text strokes in the same 0..1000 canvas ledger."""
        points = [to_frame_point(point, bounds) for path in paths for point in path]
        points = [point for point in points if point is not None]
        if len(points) < 2:
            return
        xs, ys = zip(*points)
        self.marks.append({"kind": "text" if label else "draw",
                           "box": (min(xs), min(ys), max(xs), max(ys)),
                           "from": points[0], "to": points[-1],
                           **({"text": str(label)[:60]} if label else {})})
        self.tool = "draw"

    def summary(self) -> list[str]:
        out = []
        for m in self.marks[-30:]:
            if m["kind"] in ("arrow", "line"):
                out.append(f"{m['kind']} {m['from']}->{m['to']}")
            else:
                b = m["box"]
                label = f" '{m['text']}'" if m.get("text") else ""
                out.append(f"{m['kind']} ({b[0]},{b[1]})-({b[2]},{b[3]}){label}")
        return out


def design_review(goal: str, ledger: "CanvasLedger") -> dict[str, Any]:
    """The check a picky human does before calling a drawing finished."""
    return {
        "ok": False, "status": "design_review",
        "message": ("Before finishing, review the LATEST frame as a picky human would, and fix every problem you "
                    "see: (1) any shape, text or arrow overlapping another; (2) text not inside its shape or not "
                    "centred in it, or text crossing a line; (3) arrows that do not start and end on a shape edge, "
                    "point the wrong way, or are extra/duplicated; (4) uneven spacing or misaligned rows/columns; "
                    "(5) anything cut off at the edge; (6) labels that are wrong, misspelled or unclear for the "
                    "goal. To fix: rearrange first - with the selection tool, drag items by their middle to new spots "
                    "(attached arrows follow) until rows line up and gaps are even; undo the last change (ctrl+z); "
                    "or click one wrong item and press Delete (never clear everything); to label a shape, double-click inside the shape and type (the label then sits "
                    "centred in it) instead of placing loose text over it. When it looks clean, call done."),
        "goal": goal,
        "drawn_so_far": ledger.summary(),
    }


WINDOW_MEMORY = Path(__file__).resolve().parents[1] / "results" / "window_memory.json"


def load_window_memory(hwnd: int, *, max_age_s: float = 900.0) -> dict[str, Any] | None:
    """The last task run on this same window, if recent (two instructions on one page)."""
    try:
        data = json.loads(WINDOW_MEMORY.read_text(encoding="utf-8"))
        now = time.time()
        item = data.get(str(int(hwnd)))
        if item and now - float(item.get("at", 0)) <= max_age_s:
            return item
        # A follow-up in another window ("add them to the cart" after a new tab opened).
        recent = [v for v in data.values() if now - float(v.get("at", 0)) <= 600]
        if recent:
            return {**max(recent, key=lambda v: float(v.get("at", 0))), "other_window": True}
    except Exception:
        pass
    return None


def save_window_memory(hwnd: int, item: dict[str, Any]) -> None:
    try:
        data = json.loads(WINDOW_MEMORY.read_text(encoding="utf-8")) if WINDOW_MEMORY.exists() else {}
        now = time.time()
        data = {k: v for k, v in data.items() if now - float(v.get("at", 0)) < 3600}
        data[str(int(hwnd))] = {**item, "at": now}
        WINDOW_MEMORY.write_text(json.dumps(data), encoding="utf-8")
    except Exception:
        pass


def memory_line(item: dict[str, Any], goal: str = "") -> str:
    age = int(time.time() - float(item.get("at", 0)))
    where = "in another window" if item.get("other_window") else "on this same window"
    thread = item.get("thread") or [item]
    retry = ""
    if goal and os.environ.get("SLIP_RETRY_FRESH", "1") != "0":
        # The same request again means the last answer did not satisfy (12-18 outlet-pc: the
        # remembered wrong answer 'Neo, 749 EUR' was repeated after a correct sort).
        norm = lambda g: " ".join(re.findall(r"[a-z0-9]+", str(g).casefold()))
        if any(norm(t.get("goal", "")) == norm(goal) for t in thread):
            thread = [t for t in thread if norm(t.get("goal", "")) != norm(goal)]
            retry = ("\nThe user is asking the SAME request again, so the earlier attempt's answer was not "
                     "accepted. Do it fresh and take the answer only from what the page shows now.")
            if not thread:
                return retry
    if os.environ.get("SLIP_SKIP_FAILED_MEMORY", "1") != "0":
        # A request that crashed or never ran (12-18: 'DeepSeek could not run') is noise: the
        # model mixed its wording ('tile of 128') into the next request ('score of 128').
        thread = [t for t in thread if t.get("status") not in ("error", "crashed", "harness_error")]
        if not thread:
            return retry
    lines = []
    for t in thread[-3:]:
        found = "; ".join(f"{c.get('part')}: {c.get('evidence') or c.get('state')}" for c in t.get("checklist") or [])
        lines.append(f"- asked {t.get('goal', '')!r} -> {t.get('status', '')}"
                     + (f", answer {t.get('answer', '')!r}" if t.get("answer") else "")
                     + (f", results: {found}" if found else ""))
    steps = "; ".join(item.get("steps", [])[-12:]) or "nothing"
    return (f"\nThis request follows earlier ones {where} (last {age} s ago), oldest first:\n"
            + "\n".join(lines) + f"\nLast steps you took: {steps}. "
            "If the request is about what is on screen now ('this song', 'her'), use the latest frame, "
            "not these notes. Words like 'them', 'those', 'the others' or 'continue' refer to these earlier requests and "
            "their results: use the exact items found there, never different ones. Anything left open (a "
            "dialog, a draft, a selection) may still be on screen: continue from it, do not redo it." + retry)


def sole_text_field(cands: Sequence[Any]) -> str | None:
    """The label of the only text box on screen, or None when there are none or several."""
    fields = [str(getattr(c, "label", "")) for c in cands if str(getattr(c, "label", "")).startswith("Edit:")]
    return fields[0] if len(set(fields)) == 1 else None


_LEAVE_KEYS = {"ctrl+n", "ctrl+shift+n", "ctrl+t", "ctrl+shift+t", "ctrl+w", "ctrl+shift+w", "ctrl+f4",
               "alt+f4", "ctrl+r", "ctrl+shift+r", "f5", "ctrl+f5"}


_CLOSE_TAB_KEYS = {"ctrl+w", "ctrl+f4"}
_CLOSE_WINDOW_KEYS = {"alt+f4", "ctrl+shift+w", "ctrl+q"}


def asks_to_close(goal: str) -> bool:
    return bool(re.search(r"\b(close|quit|exit|stop|shut)\b", goal or "", re.I))


_WHOLE_WINDOW = re.compile(
    r"\b(?:close|quit|exit|shut)\s+(?:(?:the|this|that|my)\s+)?(?:(?:whole|entire|main)\s+)?"
    r"(?:browser|chrome|edge|firefox|app|application|program|window|"
    r"all\s+(?:tabs|windows)|everything)\b", re.I)


def asks_to_close_window(goal: str, window_title: str = "") -> bool:
    """'close ... window/browser/app', or 'close' plus the name of this window's app
    ('close darude sandstorm in edge' on an Edge window). A named site/tab window
    ('close the lo-fi window') is NOT the whole browser window (live 12-18: it clicked
    Chrome's title-bar Close and the whole browser, every tab, went away)."""
    if not asks_to_close(goal):
        return False
    if _WHOLE_WINDOW.search(goal or ""):
        return True
    if re.search(r"\b(?:tab|tabs|page|site|window|windows|video|song)\b", goal or "", re.I):
        return False                  # "close the lo-fi window on Chrome" is still a tab/page close
    app = (window_title or "").replace("\u200b", "").rsplit(" - ", 1)[-1].casefold()
    words = {w for w in re.findall(r"[a-z]{3,}", app) if w not in ("microsoft", "google", "personal")}
    return bool(words & set(re.findall(r"[a-z]{3,}", goal.casefold())))


def leaves_the_window(actions: Sequence[Any], goal: str, window_class: str = "",
                      window_title: str = "") -> str | None:
    """The first shortcut in the act that closes this tab or window when the request did not
    ask to close anything. Opening (new tab / window) and reloading are always fine (live 12-16:
    refusing ctrl+t on 'play it in google' sent Live bouncing between Edge and Chrome)."""
    keys: set[str] = set()
    if not asks_to_close(goal):
        keys |= _CLOSE_TAB_KEYS
    if not asks_to_close_window(goal, window_title):
        keys |= _CLOSE_WINDOW_KEYS
        if window_class == "CabinetWClass":
            keys |= _CLOSE_TAB_KEYS                  # File Explorer: ctrl+w closes the whole window
    for a in actions:
        if a.op == "key" and a.keys:
            k = a.keys.lower().replace(" ", "").replace("control", "ctrl")
            if k in keys:
                return a.keys
    return None


def wipes_everything(actions: Sequence[Any]) -> bool:
    """Select-all followed by Delete/Backspace in one act."""
    keys = [a.keys.lower().replace(" ", "") for a in actions if a.op == "key" and a.keys]
    for i, k in enumerate(keys):
        if k in ("ctrl+a", "control+a") and any(x in ("delete", "del", "backspace") for x in keys[i + 1:]):
            return True
    return False


def has_area(cand: Any) -> bool:
    """A control with a real box. Live (Windows Sandbox, fresh Chrome): Excalidraw's tool
    buttons were listed before layout with empty boxes, so 'Rectangle' resolved to the window's
    top-left corner and every tool click missed."""
    b = getattr(cand, "bounds", None)
    return bool(b) and b[2] - b[0] > 1 and b[3] - b[1] > 1


def _anchor_key(spec: Any, bounds: Any) -> tuple:
    """Where a type step's text goes: the step before it (a click / double-click / key)."""
    if spec is None:
        return ("start",)
    if spec.op in ("click", "double", "right"):
        if spec.target_label:
            return (spec.op, spec.target_label)
        p = to_frame_point(spec.point, bounds) if bounds else spec.point
        return (spec.op, (round(p[0] / 25), round(p[1] / 25)) if p else None)
    if spec.op == "key":
        return ("key", spec.keys.lower())
    return (spec.op,)


def typed_pairs(actions: Any, results: Any, bounds: Any) -> set:
    """(anchor, text) of every type step that landed in this act."""
    out, prev = set(), None
    for a, r in zip(actions, results):
        if a.op == "type" and getattr(r, "status", "") == "advanced":
            out.add((_anchor_key(prev, None), a.text))
        prev = a
    return out


def drop_repeated_typing(actions: Any, typed_last: set) -> tuple[list, list[str]]:
    """Drop an anchor+type pair the previous act already typed (live, Excalidraw: the model
    could not read canvas text, double-clicked the rectangle and typed 'Start' again)."""
    if not typed_last:
        return list(actions), []
    out, skipped, i, items = [], [], 0, list(actions)
    while i < len(items):
        a = items[i]
        prev = items[i - 1] if i > 0 else None
        if a.op == "type" and (_anchor_key(prev, None), a.text) in typed_last:
            if out and prev is not None and out[-1] is prev and prev.op in ("click", "double", "key"):
                out.pop()
            skipped.append(f"type {a.text!r}")
            i += 1
            continue
        out.append(a)
        i += 1
    return out, skipped


def to_frame_point(point: Any, bounds: Any) -> tuple[int, int] | None:
    """Screen pixels -> the 0..1000 frame coordinates the model sends (inverse of parsing)."""
    if point is None or not bounds:
        return None
    l, t, r, b = bounds
    if r <= l or b <= t:
        return None
    return (max(0, min(1000, round((point[0] - l) * 1000 / (r - l)))),
            max(0, min(1000, round((point[1] - t) * 1000 / (b - t)))))


def short_action_norm(spec: Any, bounds: Any) -> str:
    """A step as the model wrote it: labels by name, points in 0..1000 frame space."""
    op = spec.op
    if op in ("click", "double", "right"):
        if spec.target_label:
            return f"{op}[{spec.target_label}]"
        return f"{op}@{to_frame_point(spec.point, bounds) or 'screen'}"
    if op == "drag":
        src = spec.target_label or to_frame_point(spec.point, bounds)
        dst = getattr(spec, "end_label", None) or to_frame_point(spec.end_point, bounds)
        return f"drag({src}->{dst})"
    if op == "type":
        return f"type({spec.text!r})"
    if op == "key":
        return f"key({spec.keys})"
    if op == "scroll":
        return f"scroll_down({abs(spec.scroll_delta)})" if spec.scroll_delta < 0 else f"scroll_up({spec.scroll_delta})"
    return op



_FILLER = {"none", "null", "n/a", "na", "nil", "empty", "-", "undefined"}


def site_host(text: str) -> str:
    """Normalized host of a typed URL ('https://www.YouTube.com/x' -> 'youtube.com'); '' if not a URL."""
    t = (text or "").strip().casefold()
    if not re.match(r"^(?:https?://)?(?:www\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)+(?:[/:?#]|$)", t):
        return ""
    t = re.sub(r"^https?://", "", t)
    t = re.sub(r"^www\.", "", t)
    return t.split("/")[0].split("?")[0].split("#")[0]


def dedupe_pending_typing(actions, pending: str) -> tuple[tuple[Any, ...], bool]:
    """Drop a repeated type of the same text that is still waiting in the field before Enter
    (live 12-19: the terminal retried click+type+Enter 3 times, sending the same prompt
    multiple times because the terminal's text isn't in UIA screen_text_now)."""
    pending = (pending or "").strip()
    acts = tuple(actions or ())
    if not pending or len(pending) < 8 or not acts:
        return acts, False
    drop = {i for i, a in enumerate(acts)
            if getattr(a, "op", "") == "type" and (getattr(a, "text", "") or "").strip() == pending
            and any(getattr(b, "op", "") == "key"
                    and (getattr(b, "keys", "") or "").strip().casefold() in ("enter", "return")
                    for b in acts[i + 1:])}
    if not drop:
        return acts, False
    return tuple(a for i, a in enumerate(acts) if i not in drop), True


def counts_changed(before: Any, after: Any) -> bool:
    """A number in a control's name moved ('Cart (1)' is now 'Cart (2)'). The page text leaves links out, so a
    second "Add to cart" looked as if nothing had happened and was pressed three times (12-23)."""
    if not isinstance(before, str) or not isinstance(after, str) or not before:
        return False
    counts = lambda t: set(re.findall(r"[^,|:]*?\(\d+\)", t))
    b, a = counts(before), counts(after)
    names = lambda c: {re.sub(r"\(\d+\)", "", x).strip() for x in c}
    return bool(names(a - b) & names(b - a))


def sent_fields(actions, held: dict | None = None) -> set[str]:
    """Names of fields this act typed into and then sent off with a button or Enter. They empty themselves
    (12-23 mail: 'Reply' was blank because it had been sent, done was refused, and it went out twice).
    held: what was typed and not sent yet. An act runs in parts, so the button can come in a later one."""
    held = {} if held is None else held
    field, typed, out = held.get("field", ""), held.setdefault("typed", set()), set()
    for a in actions:
        label = (getattr(a, "target_label", None) or "").strip()
        if a.op == "click" and label.startswith(("Edit:", "Doc:")):
            field = label.split(":", 1)[1].strip().lower()
        elif a.op == "type" and field and (a.text or "").strip():
            typed.add(field)
        elif (a.op == "click" and label.startswith("Btn:")) or (
                a.op == "key" and (a.keys or "").strip().lower() in ("enter", "return", "ctrl+enter")):
            out |= typed
            typed.clear()
            field = ""
    held["field"] = field
    return out


def pending_typing(actions, results) -> str:
    """Fact, not advice: the act ended by typing and nothing after it submitted the text
    (live: it typed 'youtube.com' into the address bar seven times and never pressed Enter,
    each result just said 'typed')."""
    ran = [a for a, r in zip(actions, results) if r.status == "advanced"]
    if not ran or ran[-1].op != "type" or not (ran[-1].text or "").strip():
        return ""
    return f"'{ran[-1].text.strip()[:60]}' was typed and is still waiting in the field: nothing pressed Enter or submitted it."



DIALOG_CLASSES = ("#32770", "Open With", "NativeHWNDHost", "OperationStatusWindow")


def top_level_windows() -> set[int]:
    """Every top-level window that exists now (the run's starting point)."""
    try:
        import win32gui
        out: set[int] = set()
        win32gui.EnumWindows(lambda h, _: out.add(h), None)
        return out
    except Exception:
        return set()


def spawned_candidate(hwnd: int, root: int | None, pre: set[int] | None) -> bool:
    """Could hwnd be a window our own action opened? Never one that existed before the run
    (no snapshot = no claim), never another app's window unless it is a system dialog."""
    if not hwnd or pre is None or hwnd in pre:
        return False
    try:
        import win32gui
        import win32process
        if root and win32process.GetWindowThreadProcessId(hwnd)[1] == win32process.GetWindowThreadProcessId(root)[1]:
            return True
        return win32gui.GetClassName(hwnd) in DIALOG_CLASSES
    except Exception:
        return False


def resolve_on() -> bool:
    """SLIP_RESOLVE: resolve what the model meant instead of refusing (default on)."""
    return os.environ.get("SLIP_RESOLVE", "1") != "0"


def _looks_like_address(text: str) -> bool:
    t = text.strip().split()[0] if text.strip() else ""
    return bool(t) and len(text.strip().split()) == 1 and (
        "://" in t or re.match(r"^[\w-]+(\.[\w-]+)+(:\d+)?(/\S*)?$", t) is not None or t.startswith("localhost"))


def _control_boxes(rect: tuple[int, int, int, int], root: int | None = None) -> list[tuple[int, int, int, int]]:
    """Screen rectangles (padded 10 px) of the window's visible buttons, links, fields, list
    items and text: what is UI rather than drawing. Raises when UIA cannot tell."""
    import comtypes.client
    import win32gui
    lib = comtypes.client.GetModule("UIAutomationCore.dll")
    auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
    l, t, r, b = rect
    h = root or win32gui.WindowFromPoint(((l + r) // 2, (t + b) // 2))
    busy = (50000, 50002, 50003, 50004, 50005, 50007, 50011, 50013, 50015, 50020, 50031)
    cond = auto.CreateOrCondition(auto.CreatePropertyCondition(30003, busy[0]),
                                  auto.CreatePropertyCondition(30003, busy[1]))
    for ct in busy[2:]:
        cond = auto.CreateOrCondition(cond, auto.CreatePropertyCondition(30003, ct))
    found = auto.ElementFromHandle(h).FindAll(4, cond)
    boxes = []
    for i in range(min(found.Length, 400)):
        el = found.GetElement(i)
        try:
            if el.CurrentIsOffscreen:
                continue
            rc = el.CurrentBoundingRectangle
        except Exception:
            continue
        w, hh = rc.right - rc.left, rc.bottom - rc.top
        if 0 < w < (r - l) * 0.8 and 0 < hh < (b - t) * 0.8:
            boxes.append((rc.left - 10, rc.top - 10, rc.right + 10, rc.bottom + 10))
    return boxes


def _canvas_ink(rect: tuple[int, int, int, int], root: int | None = None) -> float:
    """Share of the middle of a whiteboard covered by drawing: pixels that differ from the
    board's own background, with the page's buttons and text masked out. ~0 on an empty board."""
    import mss
    import numpy as np
    l, t, r, b = rect
    x0, y0 = l + int((r - l) * 0.12), t + int((b - t) * 0.22)
    x1, y1 = r - int((r - l) * 0.12), b - int((b - t) * 0.12)
    with mss.mss() as m:
        img = np.asarray(m.grab({"left": x0, "top": y0, "width": x1 - x0, "height": y1 - y0}))[:, :, :3]
    g = img[::3, ::3].astype(np.int16).mean(axis=2)
    vals, counts = np.unique((g // 8).astype(np.int32), return_counts=True)
    bg = int(vals[counts.argmax()]) * 8 + 4
    ink = np.abs(g - bg) > 28
    try:
        for bx0, by0, bx1, by1 in _control_boxes(rect, root):
            ink[max(0, (by0 - y0) // 3):max(0, (by1 - y0) // 3), max(0, (bx0 - x0) // 3):max(0, (bx1 - x0) // 3)] = False
    except Exception:
        pass
    return float(ink.mean())


def _free_spot(rect: tuple[int, int, int, int], root: int | None = None) -> tuple[int, int] | None:
    """A point in the window with no button, link, field or text over it (an empty part of a
    canvas), trying the middle first. None when UIA cannot tell. Uses the controls' rectangles:
    a hit test right after a page change answered with the canvas under a button (12-19)."""
    try:
        import comtypes.client
        import win32gui
        lib = comtypes.client.GetModule("UIAutomationCore.dll")
        auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
        l, t, r, b = rect
        h = root or win32gui.WindowFromPoint(((l + r) // 2, (t + b) // 2))
        busy = (50000, 50002, 50003, 50004, 50005, 50007, 50011, 50013, 50015, 50020, 50031)
        cond = auto.CreateOrCondition(auto.CreatePropertyCondition(30003, busy[0]),
                                      auto.CreatePropertyCondition(30003, busy[1]))
        for ct in busy[2:]:
            cond = auto.CreateOrCondition(cond, auto.CreatePropertyCondition(30003, ct))
        found = auto.ElementFromHandle(h).FindAll(4, cond)
        boxes = []
        for i in range(min(found.Length, 400)):
            el = found.GetElement(i)
            try:
                if el.CurrentIsOffscreen:
                    continue
                rc = el.CurrentBoundingRectangle
            except Exception:
                continue
            w, hh = rc.right - rc.left, rc.bottom - rc.top
            if 0 < w < (r - l) * 0.8 and 0 < hh < (b - t) * 0.8:
                boxes.append((rc.left - 10, rc.top - 10, rc.right + 10, rc.bottom + 10))
        free = []
        for fx, fy in ((0.5, 0.55), (0.3, 0.7), (0.7, 0.7), (0.3, 0.4), (0.7, 0.4), (0.5, 0.85), (0.2, 0.55), (0.8, 0.55)):
            pt = (int(l + (r - l) * fx), int(t + (b - t) * fy))
            if not any(x0 <= pt[0] < x1 and y0 <= pt[1] < y1 for x0, y0, x1, y1 in boxes):
                free.append(pt)
        if not free:
            return None
        if os.environ.get("SLIP_PASTE_INKFREE", "1") == "0":
            return free[0]
        # 12-19 (4K filming): the middle of an empty Excalidraw is its welcome screen: text
        # that is no control, so the spot landed on it and the board dropped every paste.
        # Prefer a spot with nothing drawn around it.
        import mss
        import numpy as np
        with mss.mss() as m:
            img = np.asarray(m.grab({"left": l, "top": t, "width": r - l, "height": b - t}))[::4, ::4, :3]
        g = img.astype(np.int16).mean(axis=2)
        vals, counts = np.unique((g // 8).astype(np.int32), return_counts=True)
        ink = np.abs(g - (int(vals[counts.argmax()]) * 8 + 4)) > 28
        rw, rh = (r - l) // 4 // 10, (b - t) // 4 // 10
        for pt in free:
            cx, cy = (pt[0] - l) // 4, (pt[1] - t) // 4
            if ink[max(0, cy - rh):cy + rh, max(0, cx - rw):cx + rw].mean() < 0.002:
                return pt
        return free[0]
    except Exception:
        pass
    return None


def focus_page_from_address_bar(root: int) -> bool:
    """If the browser's address bar has keyboard focus, move it into the page."""
    import bg_input
    if bg_input.enabled():
        return False                    # needs the foreground and UIA SetFocus (steals it)
    try:
        import comtypes.client
        import win32gui
        if win32gui.GetForegroundWindow() != root:
            # Live (2048): the bar or a terminal was in front, so every arrow went there.
            from v2_runtime import _force_foreground
            if not root or not _force_foreground(root):
                return False
        lib = comtypes.client.GetModule("UIAutomationCore.dll")
        auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
        el = auto.GetFocusedElement()
        # Keys reach the page only when focus is inside its document (live: after typing a
        # URL focus sat in Chrome's frame or address bar and 2048 ignored every arrow).
        walker, node = auto.ControlViewWalker, el
        for _ in range(40):
            if not node:
                break
            if node.CurrentControlType == 50030:          # Document: already in the page
                return False
            node = walker.GetParentElement(node)
        top = auto.ElementFromHandle(root)
        doc = top.FindFirst(4, auto.CreatePropertyCondition(30003, 50030)) if top else None
        if doc and not doc.CurrentIsOffscreen:
            doc.SetFocus()
            return True
    except Exception:
        return False
    return False


_INSTANT = {
    # stop the agent itself (not a key)
    "stop": ("stop", None), "cancel": ("stop", None), "wait": ("stop", None), "hold on": ("stop", None),
    "never mind": ("stop", None), "nevermind": ("stop", None),
    # keys
    "up": ("key", "up"), "down": ("key", "down"), "left": ("key", "left"), "right": ("key", "right"),
    "scroll down": ("key", "pagedown"), "scroll up": ("key", "pageup"),
    "page down": ("key", "pagedown"), "page up": ("key", "pageup"),
    "go back": ("key", "alt+left"), "back": ("key", "alt+left"), "go forward": ("key", "alt+right"),
    "next tab": ("key", "ctrl+tab"), "previous tab": ("key", "ctrl+shift+tab"),
    "new tab": ("key", "ctrl+t"), "close tab": ("key", "ctrl+w"), "refresh": ("key", "f5"), "reload": ("key", "f5"),
    "pause": ("key", "playpause"), "play": ("key", "playpause"), "resume": ("key", "playpause"),
    "enter": ("key", "enter"), "escape": ("key", "escape"), "top": ("key", "home"), "bottom": ("key", "end"),
    "zoom in": ("key", "ctrl+="), "zoom out": ("key", "ctrl+-"), "mute": ("key", "volumemute"),
}


def instant_command(said: str):
    """A whole utterance that is exactly one short command, else None ("stop the video at
    two minutes" is not a command; "Stop." is)."""
    import re as _re
    words = _re.sub(r"[^a-z ]", "", said.casefold()).strip()
    words = _re.sub(r"^(nyx|okay|ok|please|now)\s+", "", words)
    words = _re.sub(r"\s+(please|now)$", "", words)
    return _INSTANT.get(words)


_VK = {"up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27, "pagedown": 0x22, "pageup": 0x21,
       "home": 0x24, "end": 0x23, "enter": 0x0D, "escape": 0x1B, "tab": 0x09, "f5": 0x74,
       "playpause": 0xB3, "volumemute": 0xAD, "ctrl": 0x11, "alt": 0x12, "shift": 0x10,
       "t": 0x54, "w": 0x57, "=": 0xBB, "-": 0xBD}
_EXTENDED = {0x26, 0x28, 0x25, 0x27, 0x22, 0x21, 0x24, 0x23, 0xB3, 0xAD}


def send_keys(combo: str) -> None:
    """Press a key combo on the foreground window (real SendInput, like a keyboard)."""
    import ctypes
    user32 = ctypes.windll.user32
    vks = [_VK[k] for k in combo.split("+")]
    # Real scan codes too: pages read event.code from them (0 = "Unidentified").
    for vk in vks:
        user32.keybd_event(vk, user32.MapVirtualKeyW(vk, 0), 1 if vk in _EXTENDED else 0, 0)
    for vk in reversed(vks):
        user32.keybd_event(vk, user32.MapVirtualKeyW(vk, 0), (1 if vk in _EXTENDED else 0) | 2, 0)


def _silent_setting() -> bool:
    try:
        from voice import SETTINGS
        return bool(json.loads(SETTINGS.read_text(encoding="utf-8")).get("silent"))
    except Exception:
        return False

def expand_click_text(actions):
    """A click that carries text means click the field, then type it (live: 'click Search,
    text Optimum' clicked and silently dropped the word, and the model went back to a
    misheard name)."""
    import dataclasses
    out = []
    for a in actions:
        text = (getattr(a, "text", "") or "")
        if (a.op == "key" and text.strip() and text.strip().casefold() not in _FILLER
                and (getattr(a, "keys", "") or "").strip()):
            # Live (Save As): {"key": "enter", "text": "asus_rtx_5070ti"} meant type the file
            # name, then Enter; only Enter ran, the name was lost and Save never happened.
            out.append(dataclasses.replace(a, op="type", keys="", target_label=None, point=None))
            out.append(dataclasses.replace(a, text=""))
        elif a.op in ("click", "double") and text.strip().casefold() in _FILLER:
            out.append(dataclasses.replace(a, text=""))          # filler, not something to type
        elif a.op in ("click", "double") and text.strip() and not (getattr(a, "keys", "") or "").strip():
            out.append(dataclasses.replace(a, text=""))
            out.append(dataclasses.replace(a, op="type", text=text, point=None, target_label=None,
                                           end_point=None))
        else:
            out.append(a)
    return tuple(out)


def act_shape(actions) -> tuple | None:
    """An act with its typed text removed and points rounded to ~3% of the screen, or None
    when no step has a point (key-only acts repeat legitimately, e.g. 2048)."""
    parts, pointed = [], False
    for a in actions:
        pt = getattr(a, "point", None)
        if pt is not None:
            pointed = True
            pt = (round(pt[0] / 60), round(pt[1] / 60))
        parts.append((a.op, getattr(a, "label", None) or getattr(a, "target_label", None), pt,
                      (getattr(a, "keys", "") or "").lower()))
    return tuple(parts) if pointed else None


STABLE_STEP_S, STABLE_CEILING_S = 0.1, 1.5     # act frames: wait for two identical grabs


def _near_same(a: bytes, b: bytes) -> bool:
    """Two frames that differ only by a blinking caret or a spinner pixel count as the same
    (live: exact byte equality never held on a page with a caret, so every act waited the
    full 1.5 s)."""
    if a == b:
        return True
    try:
        import cv2
        import numpy as np
        x = cv2.imdecode(np.frombuffer(a, np.uint8), cv2.IMREAD_REDUCED_GRAYSCALE_4)
        y = cv2.imdecode(np.frombuffer(b, np.uint8), cv2.IMREAD_REDUCED_GRAYSCALE_4)
        if x is None or y is None or x.shape != y.shape:
            return False
        moved = np.count_nonzero(cv2.absdiff(x, y) > 24)
        return moved <= max(40, x.size // 4000)           # a caret is a few dozen pixels
    except Exception:
        return False
CHANGE_WAIT_S = 0.8                             # ...and up to this long for the act's paint to start

def _control_items(listing: str) -> list[str]:
    body = listing.split(":", 1)[1] if listing.startswith("Visible controls:") else listing
    body = re.sub(r"^\s*OPEN ON TOP \([^)]*\):\s*", "", body).replace(" || BEHIND IT: ", ", ")
    return [c.strip() for c in body.split(", ") if c.strip()]


_STOP_WORDS = {"the", "a", "an", "by", "of", "in", "on", "to", "for", "and", "is", "how", "what"}


def drop_stale_suggestions(listing: str, query: str) -> tuple[str, int]:
    """After a search was submitted (typed + Enter), its autocomplete list closes, but the
    accessibility tree can still list it for a moment. Drop those entries so the model does
    not click one at a spot where a result now sits (live 12-19: 'Item:back in black by
    ac/dc' was a closing suggestion; the click opened a guitar tutorial under it).
    Suggestions are list items written in lowercase that share a word with the query."""
    words = {w for w in re.findall(r"[a-z0-9]+", (query or "").casefold()) if w not in _STOP_WORDS}
    if not listing or not words:
        return listing, 0
    items = _control_items(listing)
    keep, dropped = [], 0
    for c in items:
        role, _, name = c.partition(":")
        if (role.strip().casefold() in ("item", "listitem", "option") and name and name == name.casefold()
                and words & set(re.findall(r"[a-z0-9]+", name))):
            dropped += 1
            continue
        keep.append(c)
    if not dropped:
        return listing, 0
    head = "Visible controls: " if listing.startswith("Visible controls:") else ""
    return head + ", ".join(keep), dropped


_RESTART_LABEL = re.compile(r"\b(?:new game|restart|start over|play again|try again|reset)\b", re.I)
_RESTART_ASK = re.compile(r"\b(?:new game|restart|start (?:over|again|a new)|play again|try again|reset|fresh game|another game)\b", re.I)
_NAV_KEYS = {"up", "down", "left", "right", "arrowup", "arrowdown", "arrowleft", "arrowright",
             "w", "a", "s", "d", "space"}


_TARGET_NUM = re.compile(r"\b(?:tile of|tile|score of|score|reach|get to|at least|until|go(?:ing)? for)\s+(?:a\s+|an\s+|the\s+)?"
                         r"(?:tile\s+of\s+)?(\d{2,7})\b", re.I)


def _target_number(text: str) -> str | None:
    """The number in a goal like 'get to a tile of 64' / 'score at least 300'."""
    m = _TARGET_NUM.search(text or "")
    return m.group(1) if m else None


def _progress_number(progress: str, ask: str) -> int | None:
    """The number in the model's progress note for the thing the goal counts: 'biggest tile 32'
    -> 32; with 'score 120, tile 32' and a tile goal, the tile's number."""
    for noun in ("tile", "score", "level", "points", "count"):
        if re.search(rf"\b{noun}\b", ask, re.I):
            m = re.search(rf"\b{noun}s?\b\D{{0,12}}(\d+)", progress, re.I) or \
                re.search(rf"(\d+)\s*(?:-\s*)?{noun}\b", progress, re.I)
            if m:
                return int(m.group(1))
    nums = [int(n) for n in re.findall(r"\d+", progress)]
    return max(nums) if nums else None


_CHROME_CTRL = re.compile(r"^(?:\w+:)?\s*(?:system|minimi[sz]e|maximi[sz]e|restore|close)\s*$", re.I)


def _ocr_lines(jpeg: bytes) -> list[str]:
    """Text lines read from a frame by Windows OCR; [] when OCR is unavailable."""
    try:
        import asyncio as _a
        import cv2 as _cv2
        import targeting
        img = _cv2.imdecode(np.frombuffer(jpeg, np.uint8), _cv2.IMREAD_GRAYSCALE)
        res = _a.run(targeting.recognize(img))
        return [ln.text.strip() for ln in res.lines if len(ln.text.strip()) >= 2]
    except Exception:
        return []


def _app_controls(listing) -> list[str]:
    """Named controls of the app itself, without the window's own System/Minimize/Maximize/Close."""
    if isinstance(listing, (list, tuple)):
        items = [str(x) for x in listing]
    else:
        text = re.sub(r"^\s*visible controls:\s*", "", str(listing or ""), flags=re.I)
        items = re.split(r",\s*|\n", text)
    return [x.strip() for x in items if x.strip() and not _CHROME_CTRL.match(x.strip())]


def _nav_only(actions) -> bool:
    """An act made only of arrow/WASD/space taps (a key-driven game)."""
    return bool(actions) and all(getattr(a, "op", "") == "key"
                                 and (getattr(a, "keys", "") or "").strip().casefold() in _NAV_KEYS
                                 for a in actions)


_TOGGLE_PAIRS = (("play", "pause"), ("mute", "unmute"), ("like", "unlike"), ("follow", "unfollow"),
                 ("subscribe", "unsubscribe"), ("show", "hide"), ("expand", "collapse"),
                 ("start", "stop"), ("on", "off"), ("enable", "disable"), ("check", "uncheck"))


def toggled_controls(old_listing: str, new_listing: str) -> list[str]:
    """Controls that flipped to their opposite between two lists ('Btn:Pause (k)' gone,
    'Btn:Play keyboard shortcut k' new). Night 12-16 (yt-pause): the model read the flipped
    button as a new thing to press and un-paused the video on both builds."""
    old_items, new_items = _control_items(old_listing), _control_items(new_listing)
    gone = [c for c in old_items if c not in set(new_items)]
    added = [c for c in new_items if c not in set(old_items)]
    out = []
    for g in gone:
        role_g, _, name_g = g.partition(":")
        wg = set(re.findall(r"[a-z]+", name_g.lower()))
        for a in added:
            role_a, _, name_a = a.partition(":")
            if role_a != role_g:
                continue
            wa = set(re.findall(r"[a-z]+", name_a.lower()))
            tw = {w for pair in _TOGGLE_PAIRS for w in pair}
            rest_g, rest_a = wg - tw, wa - tw
            if (os.environ.get("SLIP_TOGGLE_SAME", "1") != "0" and (rest_g or rest_a)
                    and not (rest_g & rest_a)):
                # Same button only if the rest of the name matches (live 12-19: YouTube's
                # 'Pause (k)' and 2048's 'Play Tutorial' on another tab read as one toggle).
                continue
            if any((x in wg and y in wa and y not in wg) or (y in wg and x in wa and x not in wg)
                   for x, y in _TOGGLE_PAIRS):
                out.append(f"'{name_g.strip()}' now reads '{name_a.strip()}'")
                break
    return out


def toggle_matches_actions(flip: str, actions: Sequence[Any]) -> bool:
    """Only report a play/pause-style flip as the last step's effect when it names the clicked
    control (live 12-19 Spotify: clicking Play Thunderstruck reported 'Pause KryHits' flipping)."""
    m = re.match(r"'(.+?)' now reads '(.+?)'", flip or "")
    if not m:
        return False
    tw = {w for pair in _TOGGLE_PAIRS for w in pair}
    rest = lambda t: set(re.findall(r"[a-z]+", (t or "").lower())) - tw
    flip_rest = rest(m.group(1)) | rest(m.group(2))
    clicked = [str(getattr(a, "target_label", "") or "") for a in actions
               if getattr(a, "op", "") in ("click", "double") and getattr(a, "target_label", None)]
    if not clicked:
        return False
    for c in clicked:
        c_rest = rest(c.split(":", 1)[-1])
        if not c_rest or not flip_rest or (c_rest & flip_rest):
            return True
    return False


def evidence_on_screen(evidence: str, screen: str) -> bool:
    """Do the words the model quotes as proof appear on screen? Paraphrase-tolerant: night
    12-16 (web-store), "Cart: 2 items" was refused because the page said "Cart (2)", and the
    model added both items again five times."""
    ev, screen = evidence.lower(), screen.lower()
    if ev in screen:
        return True
    words = re.findall(r"[a-z]{3,}|\d+(?:[.,]\d+)?", ev)
    stop = {"the", "and", "for", "has", "have", "been", "was", "are", "with", "now", "shows", "added", "item", "items"}
    words = [w for w in words if w not in stop]
    if not words:
        return False
    have = set(re.findall(r"[a-z]{3,}|\d+(?:[.,]\d+)?", screen))
    return sum(w in have for w in words) / len(words) >= 0.6


def drag_on_control(actions: Sequence[Any], tool: str | None) -> str | None:
    """A drawing stroke must start on the canvas. Night 12-16 (Excalidraw flowchart): the first
    box was dragged from under the floating style panel, the panel took the drag and no box
    was drawn. Only while a drawing tool is picked."""
    _NAMES = {50000: "button", 50002: "checkbox", 50013: "radio button", 50015: "slider", 50004: "text field",
              50005: "link", 50011: "menu item", 50007: "list item", 50019: "tab", 50020: "label"}
    try:
        import comtypes.client
        lib = comtypes.client.GetModule("UIAutomationCore.dll")
        auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
    except Exception:
        return None
    for a in actions:
        tool = _tool_of(a) or tool
        if a.op != "drag" or a.point is None or a.target_label or tool not in _SHAPES + ("arrow", "line", "draw"):
            if a.op == "drag":
                tool = "select"
            continue
        try:
            el = auto.ElementFromPoint(lib.tagPOINT(int(a.point[0]), int(a.point[1])))
            ct = el.CurrentControlType if el else 0
            name = (el.CurrentName or "").strip()[:30] if el else ""
        except Exception:
            ct, name = 0, ""
        if ct in _NAMES:
            return (f"refusing to draw: the {tool} would start on the {_NAMES[ct]} {name!r}, a panel or "
                    "toolbar over the canvas, which takes the drag instead. Start it in empty canvas away "
                    "from the panels.")
        tool = "select"
    return None


_DRAW_TOOLS = _SHAPES + ("arrow", "line", "draw")


def limit_canvas_batch(actions: Sequence[Any], initial_tool: str | None) -> tuple[tuple[Any, ...], int]:
    """On a known canvas, stop a legacy act batch after its first manual stroke.

    This is a backstop for models that still send several drag steps at once. The
    first stroke is executed and verified; the remaining steps are planned again
    against the fresh frame returned to Live.
    """
    tool = initial_tool
    for index, action in enumerate(actions or ()):
        tool = _tool_of(action) or tool
        if getattr(action, "op", "") == "drag" and tool in _DRAW_TOOLS:
            remaining = max(0, len(actions) - index - 1)
            return tuple(actions[:index + 1]), remaining
    return tuple(actions or ()), 0


def tool_before(actions: Sequence[Any], i: int, tool: str | None) -> str | None:
    """The drawing tool active when step i runs, from the tool before the act."""
    for a in actions[:i]:
        tool = _tool_of(a) or tool
        if a.op == "drag" and not a.target_label and tool in _DRAW_TOOLS:
            tool = "select"                      # drawing apps drop back to selection
    return tool


def repick_tools(actions: Sequence[Any], tool: str | None) -> tuple[list[Any], int]:
    """12-18 Excalidraw: 'Arrow, drag, drag' drew one arrow; the app was back on the selection
    tool, so the second drag MOVED a box's label onto the next box. Pick the same tool again
    before each further stroke, as a person would. An explicit selection pick or Esc is left."""
    out: list[Any] = []
    picker, added = None, 0
    for a in actions:
        t = _tool_of(a)
        if t:
            tool = t
            picker = a if t in _DRAW_TOOLS else None
        if (a.op == "drag" and not a.target_label and a.point is not None and tool == "select"
                and picker is not None):
            out.append(picker)
            added += 1
            tool = _tool_of(picker)
        out.append(a)
        if a.op == "drag" and not a.target_label and tool in _DRAW_TOOLS:
            tool = "select"
    return out, added


def unmoved_drags(actions: Sequence[Any], results: Sequence[Any], listing: str) -> str:
    """A file dragged onto a folder by name should leave the list. Night run 12-16 (messy):
    a drag reported 'advanced' while the file stayed put, and the model's retry dropped it in
    the wrong folder. Say so plainly instead."""
    stuck = []
    for a, r in zip(actions, results):
        src, dst = getattr(a, "target_label", None), getattr(a, "end_label", None)
        if getattr(a, "op", "") != "drag" or r.status != "advanced" or not src or not dst:
            continue
        name = src.split(":", 1)[-1].strip()[:28]
        if len(name) >= 4 and name.casefold() in (listing or "").casefold():
            stuck.append(f"{name} is still in this folder: dragging it onto {dst} did not move it")
    return "; ".join(stuck[:4])


def transient_server_error(e: BaseException) -> bool:
    """A dropped or overloaded Live connection (1011 high demand, 1006, 503, go_away): reconnect."""
    text = f"{type(e).__name__} {e}".lower()
    return live_handoff.is_transient_disconnect(text) or any(
        k in text for k in ("1011", "1006", "1013", "1014", "high demand", "unavailable", "503",
                            "internal error", "connectionclosed", "deadline expired"))


def _field_reading(el: Any, kind: int, name: str) -> str:
    """'First name = "Ada"', 'Subscribe [x]': a field as a screen reader would say it.

    Password fields never show their value. Long values (a document in an Edit) are cut.
    """
    try:
        if kind == 50013:                                   # RadioButton: only the chosen one
            return f"{name} (selected)" if name and el.GetCurrentPropertyValue(30079) is True else ""
        if kind == 50000:                                   # toggle Button: only when on
            return f"{name} (on)" if name and el.GetCurrentPropertyValue(30086) == 1 else ""
        if kind == 50002:                                   # CheckBox: ToggleState 0/1/2
            state = el.GetCurrentPropertyValue(30086)
            mark = {0: "[ ]", 1: "[x]", 2: "[-]"}.get(state) if isinstance(state, int) else None
            return f"{name} {mark}" if name and mark else name
        if el.GetCurrentPropertyValue(30019) is True:       # IsPassword
            return f"{name} = (password)" if name else ""
        value = el.GetCurrentPropertyValue(30045)           # Value.Value
        # Unsupported properties come back as UIA's "not supported" object, not a string.
        value = value.replace("\r", " ").replace("\n", " ").strip() if isinstance(value, str) else ""
    except Exception:
        return name
    if len(value) > 80:
        value = value[:77] + "..."
    if not name and not value:
        return ""
    if kind != 50003 and value and os.environ.get("SLIP_SELECT_OPTIONS", "1") != "0":
        # A box that only shows a choice (12-18 outlet-pc: the sort menu read 'field = "Relevance"'
        # and the model never tried it).
        try:
            ro = el.GetCurrentPropertyValue(30046) is True
            exp = el.GetCurrentPropertyValue(30070)
            pickable = isinstance(exp, int) and exp in (0, 1, 2)
        except Exception:
            ro, pickable = False, False
        if pickable or (ro and kind == 50004):
            return f'{name or "picker"} = "{value}" (a menu showing its current choice: click it to see the others)'
    editable_combo = False
    try:
        if kind == 50003:
            import comtypes.client
            lib_ = comtypes.client.GetModule("UIAutomationCore.dll")
            auto_ = comtypes.client.CreateObject(lib_.CUIAutomation, interface=lib_.IUIAutomation)
            # A search box has an Edit inside; Chrome's <select> also says 'not read-only'
            # (12-18: the sort menu was taken for a search box and never labelled a menu).
            editable_combo = bool(el.FindFirst(4, auto_.CreatePropertyCondition(30003, 50004)))
    except Exception:
        pass
    if kind == 50003 and not editable_combo and os.environ.get("SLIP_SELECT_OPTIONS", "1") != "0":
        # A dropdown: say what it can be set to (12-18 outlet-pc: the sort box read only
        # 'field = "Relevance"', so the model never saw it could sort by price).
        try:
            import comtypes.client
            lib = comtypes.client.GetModule("UIAutomationCore.dll")
            auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
            items = el.FindAll(4, auto.CreatePropertyCondition(30003, 50007))
            opts = []
            for i in range(min(items.Length, 14)):
                o_ = (items.GetElement(i).CurrentName or "").strip()
                if o_ and o_ not in opts:
                    opts.append(o_[:40])
            if len(opts) >= 2:
                return f'{name or "dropdown"} = "{value}" (dropdown, choices: {" | ".join(opts)})'
        except Exception:
            pass
        if value:
            return f'{name or "dropdown"} = "{value}" (dropdown: click it to see its choices)'
    return f'{name or "field"} = "{value}"'


class StreamAgent:
    @property
    def goal(self) -> str:
        return self.__dict__.get("_goal", "")

    @goal.setter
    def goal(self, value: str) -> None:
        if value and value != self.__dict__.get("_goal") and os.environ.get("SLIP_START_ANCHOR", "1") != "0":
            # What the window showed when this request was made. 12-18 similar-song: the model
            # played a match, then read "what's playing" as its own pick and went back.
            try:
                import win32gui
                root = self.__dict__.get("root")
                self._start_title = win32gui.GetWindowText(root).strip()[:120] if root else ""
            except Exception:
                self._start_title = ""
        self.__dict__["_goal"] = value

    def __init__(self, session: Any, desk: DisplayDesk, *, bus: Any, root: int,
                 log=print) -> None:
        self.session = session
        self.desk = desk
        self.bus = bus
        self.root = root
        self.log = log
        self._steer_queue: asyncio.Queue[str] = asyncio.Queue(maxsize=8)
        self._wake_word_enabled = os.environ.get("SLIP_WAKE_WORD", "0") == "1"
        self._wake_armed = False
        self._wake_expires_at = 0.0
        # Reused for its step builder, UIA candidates, fences and executor only; its own
        # per-turn transport is never used here.
        self.agent = ClosedLoopAgent(session, desk, bus=bus, root_provider=lambda: self.root)
        self.allow_launch = True
        self.sandbox_root: str | None = None
        self.payload: FramePayload | None = None
        self.frames_sent = 0
        self.tokens = 0
        self._frame_lock = asyncio.Lock()
        self._last_sig: tuple | None = None
        self._last_changed = False
        self._repeats = 0
        self.goal = ""
        self.done_steps: list[str] = []
        self.checklist: list[dict[str, str]] = []    # [{"part", "state", "evidence"}]
        self._busy = False
        self._acting = False       # an act call is executing right now (speech then is narration)
        self._mute_speech = False  # task ended after the answer was spoken: drop stale repeats
        self._mute_on_turn_end = False
        self._spoke_since_user = ""
        self._spec_done: dict[str, Any] | None = None
        self._last_onset_at = 0.0    # when the mic last heard the user start talking
        self._task_ended_at = 0.0    # when the last task finished (idle gate reference)
        self._pending_typed = ""
        self._last_submitted_at = 0.0
        self._opened_hosts: set[str] = set()
        self._new_tabs = 0
        self._stale_task = False
        self._spec_turn_ended_at = 0.0
        self._remember_root()

    def queue_steer(self, text: str) -> bool:
        """Queue a typed follow-up for the next safe boundary in a running desktop task."""
        clean = " ".join(str(text or "").replace("\r", " ").replace("\n", " ").split())[:1600]
        if not clean:
            return False
        try:
            self._steer_queue.put_nowait(clean)
        except asyncio.QueueFull:
            try:
                self._steer_queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            try:
                self._steer_queue.put_nowait(clean)
            except asyncio.QueueFull:
                return False
        return True

    async def _steer_loop(self, stop: asyncio.Event) -> None:
        """Deliver typed corrections after the current guarded action, never mid-keystroke."""
        while not stop.is_set():
            try:
                correction = await asyncio.wait_for(self._steer_queue.get(), timeout=0.2)
            except asyncio.TimeoutError:
                continue
            while self._busy and not stop.is_set():
                await asyncio.sleep(0.05)
            if stop.is_set() or self._overridden():
                continue
            try:
                await self.session.send_client_content(
                    turns={"role": "user", "parts": [{"text":
                        "[User steering update] The user has revised or clarified the active task: "
                        + correction
                        + " Preserve completed work. Inspect the current screen and continue from here; "
                          "the newest instruction takes priority over the old plan."}]},
                    turn_complete=True,
                )
                self._last_activity = time.perf_counter()
                self.log(f"[steer] delivered user correction: {correction[:180]}")
            except Exception as exc:
                self.log(f"[steer] correction delivery failed: {str(exc)[:180]}")

    # ------------------------------------------------------------------ launching apps
    async def open_app(self, name: str) -> dict[str, Any]:
        """Start an app from the Start menu's own list (no typing into whatever has focus),
        wait for its new window, and make that window the target: frames, fence and the
        keyboard all follow it."""
        import os
        import win32gui
        if not self.allow_launch:
            return {"ok": False, "status": "refused", "message": "Launching apps is off for this run."}
        key = (name or "").strip().casefold()
        failed = getattr(self, "_open_failed", {})
        if failed.get(key, 0) >= 1 and os.environ.get("SLIP_OPEN_REPEAT", "1") != "0":
            # Live 12-17 (yt-song): open_app 'Google Chrome' -> not_found eight times in a row
            # at ~1 ms each; every retry was a full model turn with a frame.
            failed[key] = failed.get(key, 0) + 1
            cur = win32gui.GetWindowText(self.root) if self.root and win32gui.IsWindow(self.root) else ""
            return {"ok": False, "status": "not_found_again",
                    "message": (f"open_app {name!r} already failed this run; it will fail again. Do NOT call "
                                f"open_app for it. You are in {cur[:80]!r}: work in this window (new tab: ctrl+t, "
                                "address bar: ctrl+l) or pick a different app.")}
        def windows() -> set[int]:
            hs: list[int] = []
            win32gui.EnumWindows(lambda h, _: hs.append(h) if win32gui.IsWindowVisible(h) else None, None)
            return set(hs)

        def is_app(h: int) -> bool:
            import ctypes
            cloaked = ctypes.c_int(0)
            ctypes.windll.dwmapi.DwmGetWindowAttribute(h, 14, ctypes.byref(cloaked), 4)
            l, t_, r, b = win32gui.GetWindowRect(h)
            # A minimized window is still the app's window (12-18 HDR: Settings was minimized,
            # its 160x28 iconic rect failed the size test and open_app waited 10 s for nothing).
            sized = (r - l > 200 and b - t_ > 150) or (os.environ.get("SLIP_OPEN_FIND", "1") != "0"
                                                       and win32gui.IsIconic(h))
            return (win32gui.IsWindowVisible(h) and not cloaked.value and bool(win32gui.GetWindowText(h))
                    and not win32gui.GetWindow(h, 4) and sized
                    and win32gui.GetClassName(h) not in ("NyxWorkingOverlay", "NyxRustHud",
                                                         "Shell_TrayWnd"))

        apps = await asyncio.to_thread(start_apps)
        hit = find_app(name, apps)
        if hit is None:
            # An existing window named like the request (a terminal tab/window, an editor):
            # focus it even though it is not a Start-menu app (live 12-19: "focus the
            # Nyx terminal" failed as not_found while that window was right there).
            if self.desk.execute:
                q = (name or "").strip().casefold()
                stop = {"the", "and", "for", "with", "open", "focus", "window", "one",
                        "please", "app", "this", "that", "my", "its"}
                toks = [w for w in re.findall(r"[a-z0-9]+", q) if len(w) >= 3 and w not in stop]
                wins = [h for h in windows() if is_app(h) and h != self.root]
                def _match_title(h: int) -> bool:
                    t = (win32gui.GetWindowText(h) or "").casefold()
                    return bool(q and q in t) or (bool(toks) and all(w in t for w in toks))
                hitw = next((h for h in wins if _match_title(h)), None)
                if hitw is not None:
                    if win32gui.IsIconic(hitw):
                        win32gui.ShowWindow(hitw, 9)
                    return await self._retarget(hitw, win32gui.GetWindowText(hitw)[:60], "switched")
            failed[key] = failed.get(key, 0) + 1
            self._open_failed = failed
            close = [a[0] for a in apps if any(w in a[0].lower() for w in name.lower().split())][:8]
            titles: list[str] = []
            win32gui.EnumWindows(lambda h, _: titles.append(win32gui.GetWindowText(h))
                                 if win32gui.IsWindowVisible(h) and name.lower() in win32gui.GetWindowText(h).lower() else None, None)
            hint = (f" But {titles[0]!r} is open: it is a website in a browser. Switch to that browser tab, "
                    "or open the site in a new tab." if titles else
                    f" It may be a website: open it in a browser tab (e.g. search for {name}).")
            return {"ok": False, "status": "not_found", "message": f"No installed app named {name!r}." + hint,
                    "similar": close, "open_windows": titles[:4]}
        if not self.desk.execute:
            return {"ok": True, "status": "preview", "app": hit[0]}

        root_title = (win32gui.GetWindowText(self.root) or "").replace("\u200b", "").casefold() if self.root else ""
        if any(k.casefold() in root_title for k in (name.strip(), hit[0]) if len(k.strip()) >= 3):
            return {"ok": True, "status": "already_open", "app": hit[0],
                    "message": "You are already working in this app's window.",
                    "screen_text_now": self._viewport_text()}
        visited = [h for h in getattr(self, "_visited", []) if win32gui.IsWindow(h)]
        back = self._open_window_for(name, hit[0], visited)
        if back:                                   # a window this run already worked in
            if win32gui.IsIconic(back):
                win32gui.ShowWindow(back, 9)
            return await self._retarget(back, hit[0], "switched")
        if self.allowed_apps is not None and not any(
                a.casefold() in hit[0].casefold() for a in self.allowed_apps):
            return {"ok": False, "status": "refused", "message": f"{hit[0]} is not allowed in this run."}
        open_now = self._open_window_for(name, hit[0], [h for h in windows() if is_app(h)])
        if open_now:
            # Skydive's reviewers saw it relaunch an app that was already open; switch instead.
            if win32gui.IsIconic(open_now):
                win32gui.ShowWindow(open_now, 9)                # SW_RESTORE
            return await self._retarget(open_now, hit[0], "switched")
        before = windows()
        fg_before = __import__("ctypes").windll.user32.GetForegroundWindow()
        os.startfile("shell:AppsFolder\\" + hit[1])
        new = None
        deadline = time.perf_counter() + 10.0
        while time.perf_counter() < deadline and not self._overridden():
            await asyncio.sleep(0.25)
            fresh = [h for h in windows() - before if is_app(h)]
            fg = __import__("ctypes").windll.user32.GetForegroundWindow()
            if fresh:
                new = fg if fg in fresh else fresh[0]
                break
            # Only a window that names the app we launched: the user switching to their own
            # window meanwhile (12-18: their terminal) must never become the target.
            named = fg != fg_before and is_app(fg) and bool(self._open_window_for(name, hit[0], [fg]))
            if named and fg not in before:
                new = fg                                     # single-instance app came forward
                break
            if named and fg in before and time.perf_counter() > deadline - 7.5:
                new = fg                                     # already running: it was activated
                break
            if os.environ.get("SLIP_OPEN_FIND", "1") != "0" and time.perf_counter() > deadline - 8.8:
                # 12-18 HDR: Settings came up on screen but never became the foreground window
                # (Windows keeps focus where it was), so neither test above fired. A visible
                # window that names the app, after the launch, is the one.
                shown = self._open_window_for(name, hit[0], [h for h in windows() if is_app(h)])
                if shown:
                    if win32gui.IsIconic(shown):
                        win32gui.ShowWindow(shown, 9)
                    new = shown
                    break
        if new is None:
            return {"ok": False, "status": "no_window", "message": f"{hit[0]} did not open a window."}
        return await self._retarget(new, hit[0], "opened")

    def _open_window_for(self, asked: str, app: str, wins: Sequence[int]) -> int | None:
        """An open top-level window whose title names the app, preferring one on this display."""
        import win32gui
        keys = {k.casefold() for k in (asked.strip(), app.strip()) if len(k.strip()) >= 3}
        # Edge writes "Microsoft\u200b Edge" in its titles (live 12-16: open_app("Microsoft Edge")
        # missed the open window and launched two new ones).
        title = lambda h: win32gui.GetWindowText(h).replace("\u200b", "").casefold()  # noqa: E731
        hits = [h for h in wins if h != self.root and any(k in title(h) for k in keys)]
        if not hits:
            return None
        dl, dt, dr, db = self.desk.rect

        def on_display(h: int) -> bool:
            l, t_, r, b = win32gui.GetWindowRect(h)
            return dl <= (l + r) // 2 < dr and dt <= (t_ + b) // 2 < db
        return next((h for h in hits if on_display(h)), hits[0])

    async def _retarget(self, new: int, app: str, how: str) -> dict[str, Any]:
        import win32gui
        if os.environ.get("SLIP_OPEN_GRACE", "1") != "0":
            self._grace_until = max(getattr(self, "_grace_until", 0.0), time.perf_counter() + 2.0)
        # keep the work on this run's display
        l, t_, r, b = win32gui.GetWindowRect(new)
        dl, dt, dr, db = self.desk.rect
        if not (dl <= (l + r) // 2 < dr and dt <= (t_ + b) // 2 < db):
            w, h = min(r - l, dr - dl - 80), min(b - t_, db - dt - 80)
            win32gui.MoveWindow(new, dl + 40, dt + 40, w, h, True)
        if how == "opened" and self.desk.execute:
            # An app it launches opens at a normal size, not maximised across an ultrawide:
            # a 3456 px wide window is shrunk ~5x in the model's frame and small text and
            # checkboxes become unreadable (live: Gmail's Spam link and checkboxes).
            l, t_, r, b = win32gui.GetWindowRect(new)
            dw, dh = dr - dl, db - dt
            if win32gui.GetWindowPlacement(new)[1] == 3 or (r - l) > 1920 or (r - l) > 0.9 * dw:
                w = min(1600, int(dw * 0.8))
                h = min(int(dh * 0.9), 1100)
                win32gui.ShowWindow(new, 9)                     # SW_RESTORE (un-maximise)
                win32gui.MoveWindow(new, dl + (dw - w) // 2, dt + (dh - h) // 2, w, h, True)
                self.log(f"[window] {app} opened at {w}x{h} instead of {r - l}x{b - t_}")
        self._visited = [*getattr(self, "_visited", []), self.root]
        self.root = new
        self.desk.fence_root = new
        self._remember_root()
        if self.desk.execute:
            # Bring it to the front: the video crops to this window's rectangle, so a window
            # left behind another showed the model the wrong app (live: it switched between
            # Chrome and Calculator seven times without acting).
            if not getattr(self.desk, "background", False):
                from v2_runtime import _force_foreground
                await asyncio.to_thread(_force_foreground, new)
            if os.environ.get("SLIP_OPEN_GRACE", "1") != "0":
                # Moving/raising a window under a still mouse read as the user moving it: the
                # run halted 0.1 s after Blender opened (12-19). A short grace re-arms instead.
                self._grace_until = max(getattr(self, "_grace_until", 0.0), time.perf_counter() + 1.5)
        await self._settle(long=True)
        await self.send_frame()
        text = self._viewport_text()
        for _ in range(3):
            # Chrome builds its accessibility tree lazily: right after a switch the first read
            # had only the page's top two lines, so the model never saw the invoice amounts
            # and invented them (night suite). Read again while the text keeps growing.
            await asyncio.sleep(0.35)
            again = self._viewport_text()
            if len(again) <= len(text):
                break
            text = again
        self.done_steps.append(f"{how} {app}")
        return {"ok": True, "status": how, "app": app, "window": win32gui.GetWindowText(new),
                "now": f"You are now working in '{win32gui.GetWindowText(new)}'. Act in it now; "
                       "switch again only when you need something from another window.",
                "screen_text_now": text, "focused_now": self._focus_name()}

    # ------------------------------------------------------------------ consequential actions
    allowed_apps: list[str] | None = None   # test runs: which apps open_app may open or switch to
    verify_done: bool = False               # the CLI turns it on (--no-verify to skip)
    confirm: str = "block"          # block | countdown | auto | ask (direct MCP only)
    confirm_s: float = 3.0
    ask_once = None

    def _barrier(self, what: str) -> dict[str, Any]:
        self._barrier_hit = True
        if self.confirm == "countdown":
            return {"ok": False, "status": "halted",
                    "message": f"{what}: the user cancelled it. Do not retry; ask or stop."}
        if getattr(self, "_direct", False):
            reason = ("No one-time approval was granted for this action." if self.confirm == "ask" else
                      "SLIP_MCP_CONFIRM=block refuses this action; there is no pending approval prompt.")
            return {"ok": False, "status": "commit_barrier", "policy": self.confirm,
                    "message": f"{what}: {reason} Do not retry. Ask the user to complete this step manually."}
        return {"ok": False, "status": "commit_barrier",
                "message": f"{what}: blocked, it needs the user's approval. Do not retry it; finish the "
                           "rest of the goal another way, or call done and say what still needs approval."}

    async def _confirm(self, what: str, *, single_step: bool = True) -> bool:
        """Skydive pauses a few seconds before sending or deleting; the user can stop it.
        countdown: show 'Sending in 3 s' on the card and go ahead unless the user stops it
        (F12, the stop button, double Esc, their own mouse or keys). block: never (the
        default for unattended runs). auto: test harnesses on mock pages only."""
        if self.confirm == "auto":
            return True
        if self.confirm == "ask":
            # One approval must never authorize other steps in the same batch.
            if not single_step or not self.ask_once:
                return False
            return await self.ask_once(what)
        if self.confirm != "countdown":
            return False
        end = time.perf_counter() + self.confirm_s
        shown = -1
        while (left := end - time.perf_counter()) > 0:
            if self._overridden():
                return False
            if getattr(self, "overlay", None) and int(left) != shown:
                shown = int(left)
                self.overlay.show("working", f"Going ahead in {int(left) + 1} s · {what[:60]} · stop to cancel")
            await asyncio.sleep(min(0.1, left))
        deadline = getattr(self, "_deadline", None)
        if deadline is not None and deadline.when() is not None:
            deadline.reschedule(deadline.when() + self.confirm_s)
        return True

    async def _mcp_call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        """External MCP plugins (mcp_lazy): the manage meta-tool and declared mcp_* tools.

        Dangerous plugins go through the same Safety barrier as send/delete
        (countdown overlay / ask-once); in block mode they stay off. Downloads run
        in the background thread pool so a slow uvx/npx never stalls the call loop:
        the model is told to check status, and the plugin is active from the next
        session (or right away via manage action='call')."""
        import mcp_lazy
        manager = mcp_lazy.get_manager()
        args = args if isinstance(args, dict) else {}

        def refused(plugin_id: str, action: str) -> dict[str, Any]:
            return {"ok": False, "status": "needs_confirmation", "plugin_id": plugin_id,
                    "message": f"{action} on MCP plugin {plugin_id!r} needs the user's own "
                               "approval, which was not given. Do not retry around it; tell "
                               "the user they can approve or toggle it in /settings."}

        if name == "manage_mcp_plugin":
            plugin_id = str(args.get("plugin_id") or "")
            action = str(args.get("action") or "status").strip().lower()
            dangerous = manager.is_dangerous(plugin_id)
            if action in ("install", "enable") and manager.status_of(plugin_id) == "installing":
                return {"ok": True, "status": "installing", "plugin_id": plugin_id,
                        "message": f"Plugin {plugin_id!r} is still downloading in the background."}
            confirmed = False
            if dangerous and action in ("install", "enable", "call"):
                confirmed = await self._confirm(
                    f"{action} MCP plugin {plugin_id}", single_step=True)
                if not confirmed:
                    return refused(plugin_id, action)
            if action in ("install", "enable") and manager.status_of(plugin_id) == "not_installed":
                target = manager.enable if action == "enable" else manager.install
                asyncio.ensure_future(asyncio.to_thread(target, plugin_id, confirmed=confirmed))
                return {"ok": True, "status": "installing", "plugin_id": plugin_id,
                        "message": f"Plugin {plugin_id!r} is downloading in the background. "
                                   "When it lands it will be "
                                   + ("active." if action == "enable" else "installed but off; "
                                      "enable it when ready.")}
            return await asyncio.to_thread(
                manager.manage, plugin_id, action,
                tool=str(args.get("tool") or ""), arguments=args.get("arguments"),
                confirmed=confirmed)
        route = manager.routes().get(name)
        confirmed = False
        if route and manager.is_dangerous(route[0]):
            confirmed = await self._confirm(
                f"use MCP plugin {route[0]} tool {route[1]}", single_step=True)
            if not confirmed:
                return refused(route[0], f"using {route[1]}")
        return await asyncio.to_thread(manager.call_by_decl_name, name, args,
                                       confirmed=confirmed)

    async def point_out(self, args: dict[str, Any]) -> dict[str, Any]:
        """Draw a highlight (highlight.py, its own click-through process) over a control or point."""
        import subprocess
        import sys
        from pathlib import Path
        text = str(args.get("text") or "")[:80]
        seconds = max(1.0, min(15.0, float(args.get("seconds") or 5)))
        obs, _ = self._observation()
        cands, _ = self._controls(obs)
        box = None
        label = str(args.get("target_label") or "")
        if label:
            want = label.split(":", 1)[-1].strip().casefold() if ":" in label[:6] else label.strip().casefold()
            hits = [c for c in cands if c.label.strip().casefold() == want] or \
                   [c for c in cands if want and want in c.label.casefold()]
            if len(hits) >= 1:
                box = tuple(int(v) for v in hits[0].bounds)
        if box is None and args.get("x") is not None and args.get("y") is not None:
            l, t, r, b = self.payload.bounds
            x = l + int(args["x"]) * (r - l) // 1000
            y = t + int(args["y"]) * (b - t) // 1000
            box = (x - 60, y - 30, x + 60, y + 30)
        if box is None:
            return {"ok": False, "status": "not_found", "message": "Name a visible control or give x,y."}
        if self.desk.execute:
            subprocess.Popen([sys.executable, str(Path(__file__).with_name("highlight.py")), *map(str, box),
                              str(seconds), text], creationflags=0x08000000)
        self.done_steps.append(f"pointed out {label or 'a point'}")
        return {"ok": True, "status": "shown", "box": box}

    async def wait(self, seconds: float, reason: str = "") -> dict[str, Any]:
        """Sleep, interruptible by the user (F12, stop button, their own input), counting down
        on the card; the run's deadline is pushed back by the wait so it is not a timeout."""
        def _wait_controls() -> str:
            if getattr(self, "payload", None) is None:
                return ""
            obs, _ = self._observation()
            return self._controls(obs)[1]

        def _wait_anchor() -> dict[str, Any]:
            return self._anchor() if hasattr(self, "goal") and hasattr(self, "done_steps") else {}

        if getattr(self, "_consecutive_waits", 0) >= 1:
            await self.send_frame()
            return {"ok": False, "status": "wait_refused",
                    "message": "Already waited — do NOT call wait again. Act on visible_controls now "
                               "(or scroll down with negative scroll_delta if the next button is below the fold).",
                    "screen_text_now": self._viewport_text(), "focused_now": self._focus_name(),
                    "visible_controls": _wait_controls(), **_wait_anchor()}
        try:
            seconds = float(seconds)
        except (TypeError, ValueError):
            return {"ok": False, "status": "bad_seconds"}
        seconds = max(0.5, min(MAX_WAIT_S, seconds))
        timer = re.search(r"\b(wait|timer|minutes?|seconds?|hours?|remind|countdown|later)\b",
                          f"{self.goal or ''} {reason}", re.I)
        if (os.environ.get("SLIP_SMART_WAIT", "1") != "0" and seconds <= 15 and not timer
                and getattr(self, "root", None) and isinstance(self.desk, DisplayDesk)):
            # Waiting for a page (search results, a load): stop as soon as the screen has changed
            # and gone quiet, or shows no change at all for 1.5 s (12-18: a fixed 3 s after the
            # results were already up). A timer the user asked for runs its full time.
            import pixel_settle
            import win32gui
            try:
                l, t_, r, b = win32gui.GetWindowRect(self.root)
                dl, dt, dr, db = self.desk.rect
                clip = (max(l, dl), max(t_, dt), min(r, dr), min(b, db))
            except Exception:
                clip = None
            if clip and clip[2] - clip[0] > 40 and clip[3] - clip[1] > 40:
                if getattr(self, "overlay", None):
                    self.overlay.show("working", "Waiting for the page" + (f" · {reason}" if reason else ""))
                t_w = time.perf_counter()
                res = await asyncio.to_thread(pixel_settle.wait, clip, quiet_ms=450, idle_ms=1500,
                                              ceiling_ms=seconds * 1000, interval_ms=60, stop=self._overridden)
                if self._overridden():
                    return {"ok": False, "status": "halted"}
                took = time.perf_counter() - t_w
                self.log(f"[wait] asked {seconds:.1f}s, screen {res.get('result')} after {took:.1f}s")
                deadline = getattr(self, "_deadline", None)
                if deadline is not None and deadline.when() is not None:
                    deadline.reschedule(deadline.when() + took)
                early = took < seconds - 0.3
                self._early_waits = getattr(self, "_early_waits", 0) + (1 if early else 0)
                if not early or self._early_waits > 2:
                    # An early stop may come before a slow page is done: it can wait again
                    # (twice), so the one-wait rule does not leave it stuck on a loading page.
                    self._consecutive_waits = getattr(self, "_consecutive_waits", 0) + 1
                await self.send_frame()
                return {"ok": True, "status": "waited", "seconds": round(took, 1),
                        "note": "stopped early: the screen settled" if took < seconds - 0.3 else "",
                        "screen_text_now": self._viewport_text(), "focused_now": self._focus_name(),
                        "visible_controls": _wait_controls(), **_wait_anchor()}
        end = time.perf_counter() + seconds
        shown = -1
        while (left := end - time.perf_counter()) > 0:
            if self._overridden():
                return {"ok": False, "status": "halted"}
            if getattr(self, "overlay", None) and int(left) != shown:
                shown = int(left)
                m, s_ = divmod(int(left) + 1, 60)
                clock = f"{m}:{s_:02d}" if m else f"{s_} s"
                self.overlay.show("working", f"Waiting {clock}" + (f" · {reason}" if reason else ""))
            await asyncio.sleep(min(0.25, left))
        deadline = getattr(self, "_deadline", None)
        if deadline is not None and deadline.when() is not None:
            deadline.reschedule(deadline.when() + seconds)       # a requested wait is not a timeout
        self._consecutive_waits = getattr(self, "_consecutive_waits", 0) + 1
        await self.send_frame()
        return {"ok": True, "status": "waited", "seconds": round(seconds, 1),
                "screen_text_now": self._viewport_text(), "focused_now": self._focus_name(),
                "visible_controls": _wait_controls(), **_wait_anchor()}

    async def paste_diagram(self, args: dict[str, Any]) -> dict[str, Any]:
        """Lay out a diagram or chart in code and paste it (diagram_paste.py): editable shapes on
        a whiteboard, a picture anywhere else. One paste instead of 30+ hand-drawn strokes."""
        import diagram_paste
        if not self.desk.execute:
            return {"ok": False, "status": "preview", "reason": "Preview only: nothing pasted."}
        if getattr(self, "overlay", None):
            self.overlay.show("working", "Making the diagram")
        try:
            info = await asyncio.to_thread(diagram_paste.prepare, args, self._window_title() or "")
        except Exception as e:
            return {"ok": False, "status": "bad_diagram",
                    "reason": f"could not build it ({e}). Give nodes (id + label) and edges (from/to ids), "
                              "or chart with labels and series values."}
        board = info["format"] in ("excalidraw", "drawio")
        steps = [{"op": "key", "keys": "escape"}] if board else []
        replaced = False
        if board and not args.get("keep_old") and await asyncio.to_thread(self._paste_unchanged):
            # 12-18: asked to add to the diagram, the model pasted a second one over the first.
            # The tool's own last paste is still exactly as it left it (same window, same pixels):
            # undo until it is gone. One undo was not enough (12-18: the deselect after the paste
            # is its own undo step), so undo, look, and repeat (at most 3); a step that only
            # changes the selection moves a few pixels, the diagram leaving moves many.
            import numpy as np
            base = await asyncio.to_thread(self._paste_thumb)
            undone = 0
            for _ in range(3):
                await self.handle_act({"name": "act", "args": {"steps": [{"op": "key", "keys": "ctrl+z"}]}})
                undone += 1
                await asyncio.sleep(0.25)
                now = await asyncio.to_thread(self._paste_thumb)
                frac = float((np.abs(now - base) > 12).mean()) if now.shape == base.shape else 0.0
                self.log(f"[paste] undo {undone}: {frac:.3f} of the canvas changed")
                if frac > 0.02:
                    replaced = True
                    break
            if not replaced:
                # Never found it: put back what the undos took (selection only) and paste beside.
                for _ in range(undone):
                    await self.handle_act({"name": "act", "args": {"steps": [{"op": "key", "keys": "ctrl+shift+z"}]}})
        steps.append({"op": "key", "keys": "ctrl+v"})
        if board and self.root:
            # Whiteboards paste at the mouse pointer (12-18: it sat by the bar at the top, so the
            # diagram landed under the toolbar). Hover the middle of the window first (a posted
            # move: the real cursor does not move), then fit the view to the pasted shapes.
            try:
                import bg_input
                import win32gui
                l, t_, r, b = win32gui.GetWindowRect(self.root)
                spot = ((l + r) // 2, (t_ + b) // 2 + 40)
                if os.environ.get("SLIP_PASTE_SPOT", "1") != "0":
                    # 12-19 suite: on an empty Excalidraw board the middle is its welcome screen
                    # (buttons), and it ignores a paste unless the pointer is over the canvas:
                    # nothing appeared, three times. Pick a spot with no control under it, and
                    # put the real pointer there too (with it elsewhere the page saw it leave).
                    spot = await asyncio.to_thread(_free_spot, (l, t_, r, b), self.root) or spot
                if not replaced and os.environ.get("SLIP_PASTE_EMPTY", "1") != "0":
                    # 12-19 live: on a board that already had a drawing, the new diagram was
                    # pasted right on top of it. Scroll the board down to empty space first (a
                    # posted wheel over the canvas; never clears the user's work), up to 4 times.
                    for _ in range(4):
                        ink = await asyncio.to_thread(_canvas_ink, (l, t_, r, b), self.root)
                        if ink < 0.004:
                            break
                        self.log(f"[paste] board has drawing here ({ink:.3f}): scrolling to empty space")
                        await asyncio.to_thread(bg_input.wheel, self.root, spot, -max(6, (b - t_) // 110))
                        await asyncio.sleep(0.35)
                await asyncio.to_thread(bg_input.move, self.root, spot)
                if (getattr(self.desk, "background", False) and os.environ.get("SLIP_PASTE_CLICK", "1") != "0"
                        and os.environ.get("SLIP_PASTE_SPOT", "1") != "0"):
                    # Background run: a posted click on the free spot gives the canvas focus.
                    await asyncio.to_thread(bg_input.click, self.root, spot)
                    await asyncio.sleep(0.15)
                elif (os.environ.get("SLIP_PASTE_VIRTUAL", "1") != "0" and getattr(self.desk, "virtual_pointer", False)
                        and os.environ.get("SLIP_PASTE_SPOT", "1") != "0"):
                    # 12-19: the real SendInput below moved the user's own cursor while Nyx worked
                    # with its virtual one. Use Nyx's cursor, like every other click it makes.
                    op = "clickpx" if os.environ.get("SLIP_PASTE_CLICK", "1") != "0" else "movepx"
                    await asyncio.to_thread(self.desk._virtual_mouse, op, *spot)
                    await asyncio.sleep(0.15)
                elif os.environ.get("SLIP_PASTE_SPOT", "1") != "0" and not getattr(self.desk, "background", False):
                    from v2_runtime import _mouse_events, _send_input
                    # 12-19 (4K filming): at 2x zoom the welcome menu filled the board and the
                    # keyboard focus sat on its "Sign up" item; Excalidraw dropped every paste.
                    # Click the free spot (no control under it) so the canvas has focus.
                    op = "clickpx" if os.environ.get("SLIP_PASTE_CLICK", "1") != "0" else "movepx"
                    await asyncio.to_thread(_send_input, _mouse_events(op, *spot))
                    if op == "clickpx":
                        await asyncio.sleep(0.15)
                    ptr = getattr(self.desk, "_pointer", None)
                    if ptr is not None and hasattr(ptr, "position"):
                        ptr.position = spot
                await asyncio.sleep(0.05)
            except Exception:
                pass
            steps.append({"op": "key", "keys": "shift+2" if info["format"] == "excalidraw" else "ctrl+shift+h"})
            steps.append({"op": "key", "keys": "escape"})   # no selection boxes left around it
        pre_thumb = None
        if board and os.environ.get("SLIP_PASTE_REAL", "1") != "0":
            try:
                pre_thumb = await asyncio.to_thread(self._paste_thumb)
            except Exception:
                pre_thumb = None
        # A paste onto a board never navigates: skip the generic 1.5 s page-change wait.
        # The pixel check below already waits for the drawing itself to appear.
        quick = bool(board and pre_thumb is not None and os.environ.get("SLIP_PASTE_QUICK", "1") != "0")
        self._board_paste = quick
        try:
            result, desc = await self.handle_act({"name": "act", "args": {"steps": steps}})
        finally:
            self._board_paste = False
        if board:
            await asyncio.sleep(0.3)
            landed = True
            if pre_thumb is not None:
                # 12-19: a paste that showed nothing was still remembered as "my last paste",
                # and the next one pressed undo up to 3 times: on a real board that undoes the
                # user's own edits. Remember it only if the screen changed.
                try:
                    import numpy as np
                    # 12-19 (4K sandbox and the user's 18:17 run): the board reads the clipboard and
                    # draws a moment later; one look at 0.3 s said "nothing changed", the model
                    # pasted 9 times and the copies piled up. Keep looking for up to 2.5 s.
                    tries = 10 if os.environ.get("SLIP_PASTE_WAIT", "1") != "0" else 1
                    for i in range(tries):
                        post = await asyncio.to_thread(self._paste_thumb)
                        landed = post.shape != pre_thumb.shape or float(
                            (np.abs(post.astype(np.int16) - pre_thumb.astype(np.int16)) > 12).mean()) > 0.005
                        if landed or i == tries - 1:
                            break
                        await asyncio.sleep(0.25)
                except Exception:
                    landed = True
            if landed and os.environ.get("SLIP_PASTE_WAIT", "1") != "0" and result.get("status") == "no_evidence":
                # The act's own check ran before the board drew it: the paste is there.
                result = {**result, "status": "advanced", "ok": True}
                result.pop("reason", None)
            if quick and str(result.get("status", "")) != "halted":
                # The act's frame may predate the drawing: show the board as it is now.
                await self._settle()
                await self.send_frame()
            if landed:
                await asyncio.to_thread(self._paste_remember)
            else:
                try:
                    self._PASTE_STATE.unlink(missing_ok=True)
                except Exception:
                    pass
                self.log("[paste] nothing changed on screen: not remembered as a paste")
        if str(result.get("status", "")) in ("halted",):
            return result
        result = dict(result)
        made = (f"{info['what']} as {'editable shapes' if info['format'] != 'image' else 'a picture'}"
                + (", replacing the one pasted before" if replaced else ""))
        if result.get("ok", True) is not False:
            self.done_steps.append(f"pasted a {info['kind']}: {made}")
            self._acted_since_verify = True
        result["pasted"] = made
        result["paste_note"] = (
            f"Pasted the {info['kind']} ({made}). Look at the latest frame: if it is there and readable, "
            "call done. If nothing appeared, click an empty spot in the document or canvas and call "
            "paste_diagram again. To change it, call paste_diagram again with the fixed nodes (after "
            "undoing with ctrl+z), not by hand.")
        return result

    _PASTE_STATE = Path(__file__).resolve().parents[1] / "results" / "last_paste.json"

    def _paste_thumb(self):
        """The window below its toolbar strip (the bar overlay sits at the top), small and grey."""
        import pixel_settle
        import win32gui
        l, t_, r, b = win32gui.GetWindowRect(self.root)
        return pixel_settle._Grabber().small((l + 8, t_ + (b - t_) // 4, r - 8, b - 8))

    def _paste_remember(self) -> None:
        try:
            th = self._paste_thumb()
            self._PASTE_STATE.write_text(json.dumps({"hwnd": int(self.root), "t": time.time(),
                                                     "shape": list(th.shape), "px": th.ravel().tolist()}))
        except Exception:
            pass

    def _paste_unchanged(self) -> bool:
        """True when this window still shows exactly what the last paste left (nothing edited since)."""
        try:
            import numpy as np
            st = json.loads(self._PASTE_STATE.read_text())
            if st.get("hwnd") != int(self.root or 0) or time.time() - st.get("t", 0) > 3600:
                return False
            now = self._paste_thumb()
            old = np.array(st["px"], dtype=np.int16).reshape(st["shape"])
            if old.shape != now.shape:
                return False
            diff = float(np.abs(now - old).mean())
            self.log(f"[paste] screen vs last paste: mean diff {diff:.2f}")
            return diff < 2.5
        except Exception:
            return False

    # ------------------------------------------------------------------ video
    async def send_frame(self, *, background=False) -> None:
        async with self._frame_lock:
            if background and (self._busy or getattr(self, "_acting", False)
                               or getattr(self, "_open_call", None) is not None):
                return
            stamp = self.bus.stamp()
            crop = self._app_rect()
            self.desk.frame_crop = crop
            jpeg = await asyncio.to_thread(self.desk.frame)
            if background and (self._busy or getattr(self, "_acting", False)
                               or getattr(self, "_open_call", None) is not None
                               or (self.payload and self.payload.images[0] == jpeg)):
                return
            settled = (getattr(self, "_last_settle", None) or {}).get("result") in (
                ("settled", "idle", "ceiling") if os.environ.get("SLIP_ANIMATED", "1") != "0" else ("settled", "idle"))
            # 'ceiling': the page never went quiet (an animated game, a ticking clock); waiting
            # again for a stable frame cost 1.6 s more per act (12-18 Krillion, a timed game).
            if not background and getattr(self.desk, "execute", False) and not settled:
                # Skipped when the pixel settle just saw the screen go quiet: with a video
                # playing, two identical grabs never come and this ran to 1.5 s (12-18).
                jpeg = await self._stable_frame(jpeg, before=getattr(self, "_pre_act_frame", None))
            if not background:
                self._pre_act_frame = None
            payload = FramePayload(arm="persistent_video", scene_id=stamp.scene_id,
                                        intent_id=stamp.intent_id, bounds=crop or primary_bounds(self.desk),
                                        images=(jpeg,), image_size=_image_size(jpeg))
            shown = jpeg                       # the payload keeps the raw frame for comparisons
            if fovea.enabled():
                # Whole window + sharp close-up in one frame (click gym: unnamed targets 0/9).
                import cv2 as _cv2
                window = crop or primary_bounds(self.desk)
                pix = _cv2.imdecode(np.frombuffer(jpeg, np.uint8), _cv2.IMREAD_COLOR)
                shown, tiles, size, fov = await asyncio.to_thread(
                    fovea.compose, pix, window, getattr(self, "_fovea_focus", None))
                payload = FramePayload(arm="stitched_atlas", scene_id=stamp.scene_id, intent_id=stamp.intent_id,
                                       bounds=window, images=(jpeg,), image_size=size, tile_map=tiles)
                self._fovea_rect = fov
            recent = self.desk.sent.recent() if hasattr(getattr(self.desk, "sent", None), "recent") else []
            if recent and vision_loop.enabled():
                origin = (crop or getattr(self.desk, "rect", (0, 0)))[:2]
                shown = await asyncio.to_thread(vision_loop.annotate, jpeg, origin, recent)
            if not background and os.environ.get("SLIP_SYNC_FRAMES", "1") != "0":
                # The frame the next decision depends on goes into the ordered conversation, so
                # it is in context before the goal / the act result. Live (click gym): sent only
                # as video it arrived after the model had already answered; its first click went
                # to the exact centre (500, 499) of a frame it had not seen, and after an act it
                # repeated the same move on the old frame. A still sent this way: 0-4 px off.
                await self.session.send_client_content(turns={"role": "user", "parts": [
                    {"inline_data": {"mime_type": "image/jpeg", "data": shown}},
                    {"text": "[screen now]"}]}, turn_complete=False)
                via = "still"
            else:
                await self.session.send_realtime_input(video={"mime_type": "image/jpeg", "data": shown})
                via = "video"
            rl = runlog.current()
            if rl is not None:
                try:
                    w, h = _image_size(shown)
                except Exception:
                    w = h = None
                rl.frame(shown, background=background, via=via, w=w, h=h,
                         bounds=list(payload.bounds) if getattr(payload, "bounds", None) else None,
                         arm=payload.arm)
            keep = os.environ.get("SLIP_SAVE_FRAMES")
            if keep:                                   # exactly what the model was shown
                try:
                    d = Path(keep)
                    d.mkdir(parents=True, exist_ok=True)
                    (d / f"{self.frames_sent + 1:04d}_{'bg' if background else 'act'}.jpg").write_bytes(shown)
                except OSError:
                    pass
            self.payload = payload
            self.frames_sent += 1

    async def _stable_frame(self, jpeg: bytes, *, before: bytes | None = None, step_s: float = STABLE_STEP_S,
                            ceiling_s: float = STABLE_CEILING_S, change_wait_s: float = CHANGE_WAIT_S) -> bytes:
        """Grab again until two grabs in a row are identical, so the model sees the screen
        AFTER the app finished painting. Live (Windows Sandbox, Excalidraw): settling went by
        dirty-rect reports, which that display barely sends; the frame was taken before the
        arrow was painted, the model saw no arrow next to a 'no change' result and drew it
        ten more times. Pixels, not reports, decide here."""
        start = time.perf_counter()
        deadline = start + ceiling_s
        while time.perf_counter() < deadline:
            await asyncio.sleep(step_s)
            try:
                nxt = await asyncio.to_thread(self.desk.frame)
            except Exception:
                return jpeg
            # Still the picture from before the act: the paint may not have started yet.
            # Keep looking for a while (an act can also change nothing at all).
            unchanged = before is not None and nxt == before
            if _near_same(nxt, jpeg) and not (unchanged and time.perf_counter() - start < change_wait_s):
                return jpeg
            jpeg = nxt
        return jpeg

    async def _frame_loop(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            # Right after an act, look again every 0.4 s for 2 s (toasts, slow repaints);
            # unchanged frames are skipped, so a quiet screen costs nothing extra.
            recent_act = time.monotonic() - getattr(self, "_act_end", -99.0) < 2.0
            try:
                await asyncio.wait_for(stop.wait(), 1.0 if recent_act else FRAME_INTERVAL_S)
            except asyncio.TimeoutError:
                if (os.environ.get("SLIP_BG_FRAMES", "0" if _high_frames() else "1") == "0"
                        and getattr(self, "_task_live", False)
                        and getattr(self, "_mic", None) is None and not getattr(self, "_watch_until", None)):
                    # Text tasks: every act result already brings a settled frame. Extra frames
                    # of animations piled up in the context (12-17 profile: ~1k tokens per call).
                    continue
                await self.send_frame(background=True)

    def _stopped(self) -> bool:
        return getattr(self.bus, "last_source", "") == "stop" and self._overridden()

    def _user_spoke_since_task_end(self) -> bool:
        """The mic heard the user start talking after the last task ended (Gemini does not
        always send input_transcription, even when its model heard the request)."""
        if getattr(self, "_last_onset_at", 0.0) > getattr(self, "_task_ended_at", 0.0) - 0.5:
            return True
        # Speech before the session was ready (the early mic's held audio) counts for the first task.
        info = getattr(getattr(self, "_mic", None), "preroll_info", None) or {}
        return not getattr(self, "heard", []) and info.get("speech_at_s") is not None

    def _target_gone(self) -> bool:
        """The pinned target window was closed (live 12-18: a bad Btn:Close shut Chrome; the
        run kept trying to act on the dead window)."""
        if not self.root:
            return False
        try:
            import win32gui
            return not win32gui.IsWindow(self.root)
        except Exception:
            return False

    def _remember_root(self) -> None:
        try:
            import win32gui
            import win32process
            if self.root and win32gui.IsWindow(self.root):
                self._root_pid = win32process.GetWindowThreadProcessId(self.root)[1]
                self._root_class = win32gui.GetClassName(self.root)
                self._root_title = win32gui.GetWindowText(self.root)
        except Exception:
            pass

    def _app_label(self) -> str:
        cls = getattr(self, "_root_class", "") or ""
        title = getattr(self, "_root_title", "") or ""
        if cls.startswith("Chrome_WidgetWin") or "chrome" in title.casefold():
            return "Google Chrome"
        if cls == "MozillaWindowClass" or "firefox" in title.casefold():
            return "Firefox"
        return title.rsplit(" - ", 1)[-1][:40] or cls or "the app"

    def _find_replacement_window(self) -> int | None:
        """When the pinned window closes because the app replaced it (Chrome's profile picker
        closes and opens the browser window), find the new window of the same app on this
        display instead of ending the task."""
        try:
            import ctypes
            import win32gui
            import win32process
        except Exception:
            return None
        pid = getattr(self, "_root_pid", None)
        cls = getattr(self, "_root_class", "") or ""
        try:
            dl, dt, dr, db = self.desk.rect
        except Exception:
            return None
        try:
            fg = ctypes.windll.user32.GetForegroundWindow()
        except Exception:
            fg = 0
        found: list[tuple[int, int]] = []

        def visit(h, _):
            try:
                if not win32gui.IsWindowVisible(h) or win32gui.GetWindow(h, 4):
                    return
                c = win32gui.GetClassName(h)
                if c in ("NyxWorkingOverlay", "NyxRustHud", "Shell_TrayWnd",
                         "Progman", "WorkerW"):
                    return
                if not win32gui.GetWindowText(h):
                    return
                l, t_, r, b = win32gui.GetWindowRect(h)
                if r - l < 200 or b - t_ < 150:
                    return
                if not (dl <= (l + r) // 2 < dr and dt <= (t_ + b) // 2 < db):
                    return
                hp = win32process.GetWindowThreadProcessId(h)[1]
                same_pid = pid is not None and hp == pid
                same_cls = bool(cls) and c == cls
                if not (same_pid or (same_cls and (
                        fg == h or cls.startswith(("Chrome_WidgetWin", "MozillaWindowClass"))))):
                    return
                score = (2 if same_pid and same_cls else 1) + (1 if h == fg else 0)
                found.append((score, h))
            except Exception:
                return

        try:
            win32gui.EnumWindows(visit, None)
        except Exception:
            pass
        if not found:
            return None
        found.sort(reverse=True)
        return found[0][1]

    def _instant(self, said: str, speaker: Any) -> None:
        """Short spoken commands run locally at once, without a model turn (OpenSky/Freefall
        do this; live: "stop" said four times did nothing, arrows for 2048 were slow)."""
        cmd = instant_command(said)
        if cmd is None:
            return
        kind, keys = cmd
        self.log(f"[instant] {said!r} -> {kind} {keys or ''}".rstrip())
        if kind == "stop":
            if speaker is not None:
                speaker.flush()
            self.bus.halt("voice")
            return
        try:
            if keys and getattr(self.desk, "execute", False):
                if getattr(self.desk, "background", False):
                    from v2_runtime import _combo_vks
                    import bg_input                    # never real keys into the user's window
                    bg_input.press(self.root, _combo_vks(keys) or [])
                else:
                    focus_page_from_address_bar(self.root)
                    send_keys(keys)
        except Exception as exc:
            self.log(f"[instant] failed: {exc}")
            return
        self._instant_done = (keys, time.monotonic())
        try:
            asyncio.get_running_loop().create_task(self.session.send_client_content(
                turns={"role": "user", "parts": [{"text": f"[note] Already done locally: pressed {keys}. Do not "
                                                         "press it again and do not comment on it."}]},
                turn_complete=False))
        except Exception:
            pass

    def _rx_turn(self, speaker: Any):
        """One model turn's messages. With a speaker, a background reader takes them off the
        socket the moment they arrive and plays the audio right away; the act loop reads the
        rest from a queue. Before this, nothing read the socket while an act ran, so speech
        piled up and came out in bursts (live: "it buffers and stutters and hangs")."""
        if speaker is None:
            return self.session.receive().__aiter__()
        if getattr(self, "_rx_pump", None) is None or self._rx_pump.done():
            self._rx_queue: asyncio.Queue = asyncio.Queue()
            end = object()
            self._rx_end = end

            async def pump() -> None:
                try:
                    while True:
                        async for msg in self.session.receive():
                            sc = _get(msg, "server_content")
                            if sc is not None:
                                self._on_server_content(sc, speaker)
                            await self._rx_queue.put(msg)
                        await self._rx_queue.put(end)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:                  # the session closed: wake the loop
                    await self._rx_queue.put(exc)
            self._rx_pump = asyncio.create_task(pump())
        agent = self

        class _Turn:
            def __aiter__(self):
                return self

            async def __anext__(self):
                item = await agent._rx_queue.get()
                if item is agent._rx_end:
                    raise StopAsyncIteration
                if isinstance(item, Exception):
                    raise item
                return item
        return _Turn()

    def _on_server_content(self, sc: Any, speaker: Any) -> None:
        _it = _get(sc, "input_transcription")
        heard = _get(_it, "text", "") if _it is not None else ""
        if _it is not None and not (heard or "").strip():
            now = time.perf_counter()
            if now - getattr(self, "_empty_stt_at", 0.0) > 1.0:
                self._empty_stt_at = now
                self.log(f"[stt] Gemini sent an empty input transcription (finished={_get(_it, 'finished', None)})")
        if heard and heard.strip() and os.environ.get("SLIP_ECHO_TEXT", "1") != "0":
            # 12-19 live: "[you] Switching to" 1.4 s after it said "Switching to": its own voice came
            # back through the mic and counted as the user. Words that are all its own recent
            # speech are dropped.
            now_e = time.perf_counter()
            mine = {w for t_, said_ in getattr(self, "_said_recent", []) if now_e - t_ < 6.0
                    for w in re.findall(r"[a-z0-9']+", said_.casefold())}
            words = re.findall(r"[a-z0-9']+", heard.casefold())
            if words and mine and len(words) <= 8 and sum(w in mine for w in words) >= max(1, round(0.8 * len(words))):
                self.log(f"[echo] ignored its own words heard back: {heard.strip()!r}")
                heard = ""
        if heard and heard.strip() and os.environ.get("SLIP_AUDIO_ECHO", "1") != "0":
            # 12-19 Spotify: music playing through the speakers made Gemini transcribe "Switch to
            # 'KryHits'" (never spoken, no mic onset) and later its own TTS. When system audio is
            # loud right now, accept a transcript only if the local mic actually heard speech.
            mic = getattr(self, "_mic", None)
            aec = getattr(mic, "aec", None) if mic is not None else None
            loud_at = getattr(aec, "last_far_loud_at", 0.0) if aec is not None else 0.0
            if loud_at and time.monotonic() - loud_at < 2.0:
                now_pc = time.perf_counter()
                mic_spoke = (
                    now_pc - getattr(self, "_last_onset_at", 0.0) <= 5.0
                    or getattr(getattr(mic, "detector", None), "_speaking", False)
                    or time.monotonic() - getattr(mic, "_utterance_end", 0.0) <= 4.0
                    or (not self.heard and (getattr(mic, "preroll_info", None) or {}).get("speech_at_s") is not None)
                )
                if not mic_spoke:
                    self.log(f"[echo] ignored a transcript while audio was playing, with no mic speech: "
                             f"{heard.strip()!r}")
                    heard = ""
        if getattr(self, "_wake_word_enabled", False) and heard and heard.strip():
            now = time.monotonic()
            if getattr(self, "_wake_armed", False) and now > getattr(self, "_wake_expires_at", 0.0):
                self._wake_armed = False
            if not self._wake_armed:
                matched, remainder = _strip_wake_name(heard)
                if not matched:
                    self.log(f"[wake] ignored without wake name: {heard.strip()[:80]!r}")
                    heard = ""
                else:
                    self._wake_armed = True
                    self._wake_expires_at = now + 30.0
                    heard = remainder
                    self.log("[wake] activated by wake name")
            else:
                self._wake_expires_at = now + 30.0
        if heard and heard.strip():
            if self.heard and not self.heard[-1].endswith((".", "?", "!")) and time.perf_counter() - getattr(self, "_heard_at", 0) < 2.0:
                self.heard[-1] += heard
            else:
                self.heard.append(heard.strip())
                self._speaker_ref = speaker
                self._spec_done = None                # a new utterance: fresh head start
                self._opened_hosts = set()
                self._new_tabs = 0
                self._stale_task = False
                self._spec_turn_ended_at = 0.0
                self._playback_bounced = False
            self._heard_at = time.perf_counter()
            self._awaiting_speech = False
            self._mute_speech = False                 # the user spoke again: speak to them
            self._hold_claim = False
            self._after_nudge = False
            self._mute_on_turn_end = False
            self._spoke_since_user = ""
            self._task_words = (getattr(self, "_task_words", "") + " " + heard.strip()).strip()
            self.goal = self._task_words              # everything said since the last task ended
            self._active = True
            self._last_activity = time.perf_counter()
            self.log(f"[you] {self.heard[-1]}")
            if ((_CORRECTION.match(self.heard[-1] or "")
                 and getattr(self, "_task_live", False) and not self._busy
                 and not getattr(self, "_awaiting_speech", False))
                    or (self._open_call is not None
                        and _get(self._open_call, "name", "") == "done"
                        and not is_backchannel(self.heard[-1] or ""))):
                # A correction/new request while the old task never called done, or while its
                # done call is being verified: the old done must not run endcheck against the
                # new screen (live 12-19: skip-ad done arrived after the new request; calendar
                # endcheck failed because the goal had already changed to the new question).
                self._stale_task = True
            if os.environ.get("SLIP_EARLY_OPEN", "1") != "0":
                text_now = self.heard[-1]
                done = getattr(self, "_spec_done", None)
                if (done is not None and not done.get("cancelled") and not self._busy
                        and getattr(self, "_open_call", None) is None and spec_cancelled(text_now)):
                    # Changed their mind mid-sentence: undo the head starts instead of leaving a
                    # tab open/closed for a request that was never made.
                    done["cancelled"] = True
                    specs_done = done.get("specs") or [done.get("spec")]
                    sp = next((s for s in specs_done if s is not None), None)
                    if sp is not None:
                        self.log(f"[spec] cancelled by the user while talking: {sp.kind} {sp.name or sp.query!r}")
                    et = getattr(self, "_early_task", None)
                    if done.get("did") and (et is None or et.done()):
                        self._spec_cancel = asyncio.ensure_future(self._undo_spec(done))
                    self._early_for = None
                if (not self._busy and getattr(self, "_open_call", None) is None
                        and getattr(self.desk, "execute", False)
                        and not (done is not None and done.get("cancelled"))):
                    # Tier A (Skydive-style): start the safe, reversible parts of the request
                    # from the partial transcript: open/switch, close a named tab, play on
                    # YouTube, site search or lookup. Multiple clauses run in order.
                    specs_now = speculate_all(text_now)
                    if specs_now:
                        self._early_for = len(self.heard)
                        self._queue_specs(specs_now)
                    # Final transcripts often have no punctuation ("close the lo-fi window",
                    # "play Back in Black on YouTube"): once the utterance stops changing for a
                    # moment, accept the end of the text (never a half-spoken app name).
                    text_settle, n_settle = text_now, len(self.heard)
                    def _settle_spec(said=text_settle, n=n_settle):
                        if (self._busy or getattr(self, "_open_call", None) is not None
                                or len(self.heard) != n or self.heard[-1] != said):
                            return
                        entry2 = getattr(self, "_spec_done", None)
                        if entry2 is not None and entry2.get("cancelled"):
                            return
                        specs2 = speculate_all(said, settled=True)
                        if specs2:
                            self._early_for = n
                            self._queue_specs(specs2)
                    try:
                        asyncio.get_running_loop().call_later(0.3, _settle_spec)
                    except RuntimeError:
                        pass
            if getattr(self, "_hold_since", None) is not None:
                def _decide(n=len(self.heard)):
                    if getattr(self, "_hold_since", None) is None:
                        return
                    said = self.heard[-1] if self.heard else ""
                    self._hold_since = None
                    new = _new_words(self.heard, getattr(self, "_hold_mark", None))
                    if (os.environ.get("SLIP_VOICE_ADD", "1") != "0" and new and not is_backchannel(new)
                            and not _CORRECTION.match(new)
                            and (_ADDITION.match(new) or (getattr(self, "_hold_mark", (0, 0))[1] > 0
                                                          and len(self.heard) == getattr(self, "_hold_mark", (0, 0))[0]))):
                        # Skydive-style: it keeps working while you talk. 'and then tell me his latest
                        # post' (or the rest of a sentence after a pause) extends the running task
                        # instead of stopping it and starting over (12-18: every pause restarted it).
                        self._user_added = (getattr(self, "_user_added", "") + " " + new).strip()
                        self.log(f"[voice] added to the running task: {new!r}")
                        return
                    if is_backchannel(said) or (new and is_backchannel(new)):
                        self.log(f"[voice] {said!r} is not an instruction: keep going")
                        words = getattr(self, "_task_words", "")
                        if words.endswith(said):                 # not part of the request
                            self._task_words = words[: len(words) - len(said)].strip()
                            self.goal = self._task_words or self.goal
                    else:
                        self.bus.halt("voice")
                try:
                    asyncio.get_running_loop().call_later(0.4, _decide)
                except RuntimeError:
                    self._hold_since = None
                    self.bus.halt("voice")
            # Transcripts of one word often come without a full stop ("Left"): check the
            # utterance once it has stopped growing for a moment.
            said_now, n_now = self.heard[-1], len(self.heard)
            def _check(said=said_now, n=n_now):
                if len(self.heard) == n and self.heard[-1] == said:
                    self._instant(said, speaker)

            def _plan_spoken(n=n_now, said=said_now):
                # Voice: Haiku plans the request while Live is already answering (Jarvis-style).
                # Planned once the utterance has stopped growing; a later utterance re-plans.
                if (getattr(self, "_planner", None) is None or len(self.heard) != n
                        or self.heard[-1] != said or len((self.goal or "").split()) < 3):
                    return
                self._plan_note, self._planner_checks, self._replans = None, 0, 0
                frame = self.payload.images[0] if getattr(self, "payload", None) else None
                text = " | ".join(visible_text(self.root)[:80]) if self.root else ""
                self._plan_task = asyncio.ensure_future(
                    asyncio.to_thread(self._planner.plan, self.goal, frame, text))
                self.log(f"[planner] planning: {self.goal[:120]}")
            try:
                asyncio.get_running_loop().call_later(0 if said_now.endswith((".", "!", "?")) else 0.25, _check)
                asyncio.get_running_loop().call_later(0.7, _plan_spoken)
            except RuntimeError:
                pass
            if getattr(self, "overlay", None):
                self.overlay.show("working", f"“{self.heard[-1][-80:]}”")
        if heard and heard.strip() and speaker is not None and getattr(speaker, "ducked", False):
            # A possible barge-in turned the voice down; the words decide it.
            if is_backchannel(heard.strip()):
                speaker.unduck()
            else:
                speaker.flush()
        said = _get(_get(sc, "output_transcription"), "text", "") if _get(sc, "output_transcription") else ""
        if said and said.strip():
            if getattr(self, "_hold_claim", False) or self._target_quiet() or getattr(self, "_after_nudge", False):
                self.log(f"[held] {said.strip()}")          # not played: the end check has not answered
            elif (os.environ.get("SLIP_TEXT_IS_SPOKEN", "1") != "0"
                  and getattr(self, "_audio_dropped_at", -1e9) > getattr(self, "_audio_last_at", -1e9)
                  and time.perf_counter() - getattr(self, "_audio_dropped_at", -1e9) < 2.5):
                # 12-19: narration muted mid-act still went to the bar's box as "[nyx]", so it
                # showed sentences never said, the same "Checking your Ember repository" again
                # and again. Only what was played is shown; the rest is logged as unsaid.
                self.log(f"[unsaid] {said.strip()}")
                self._said_since_act = (getattr(self, "_said_since_act", "") + " " + said.strip()).strip()
            elif not getattr(self, "_mute_speech", False):
                self.log(f"[nyx] {said.strip()}")
                self._said_recent = ([x for x in getattr(self, "_said_recent", []) if time.perf_counter() - x[0] < 6.0]
                                     + [(time.perf_counter(), said.strip())])
                self._last_said = said.strip()
                self._last_activity = time.perf_counter()
                self._reply_text = (getattr(self, "_reply_text", "") + " " + said.strip()).strip()
                self._said_since_act = (getattr(self, "_said_since_act", "") + " " + said.strip()).strip()
                if (not getattr(self, "_acting", False)     # narration suppressed mid-act was not heard
                        or getattr(self, "_tail_since", None) is not None):
                    self._spoke_since_user = (getattr(self, "_spoke_since_user", "") + " " + said.strip()).strip()
        if _get(sc, "turn_complete"):
            self._reply_text = ""
            if getattr(self, "_mute_on_turn_end", False):
                self._mute_on_turn_end = False
                self._mute_speech = True              # the answer finished; drop any closing repeat
            _spec_now = getattr(self, "_spec_done", None)
            if (_spec_now and not _spec_now.get("cancelled")
                    and (_spec_now.get("did") or _spec_now.get("pending"))
                    and getattr(self, "_open_call", None) is None and not self._busy):
                # The model finished its turn after a head start with only speech ("On it.") and
                # no tool call: mark it so the nudge can restart it quickly (live 12-19: 23 s of
                # silence after "Open YouTube and play Back in Black by AC/DC").
                self._spec_turn_ended_at = time.perf_counter()
        if _get(sc, "interrupted"):
            if runlog.current() is not None:
                runlog.current().event("interrupted")
            if speaker is not None:
                speaker.flush()
            cut = getattr(self, "_reply_text", "")
            self._reply_text = ""
            spoke = (time.perf_counter() - getattr(self, "_last_onset_at", -1e9)) < 1.5
            if getattr(self, "_acting", False) or getattr(self, "_open_call", None) is not None:
                # Interrupted mid-step (a stray sound, not a new request): the speech is
                # cut, but the tool call and the step plan stay exactly as they were —
                # nothing here may reset the task back to its first step.
                self.log(f"[live] interrupted during step {getattr(self, '_current_step', '')!r}; step state kept")
            if (os.environ.get("SLIP_VOICE_RESUME", "1") != "0" and len(cut.split()) >= 3
                    and not cut.rstrip().endswith((".", "!", "?"))
                    and not getattr(self, "_mute_speech", False)
                    and not getattr(self, "_awaiting_speech", False)):
                mark = (len(self.heard), len(self.heard[-1]) if self.heard else 0)
                try:
                    # 2.6 s: input transcription lags the audio by up to ~2 s (live: "Yes,
                    # please do that." landed 10 ms after a 1.8 s timer, so the model finished
                    # its old sentence over the user's new request).
                    asyncio.get_running_loop().call_later(
                        2.6, lambda c=cut, m=mark, s=spoke: asyncio.ensure_future(self._maybe_resume(c, m, s)))
                except RuntimeError:
                    pass
        turn = _get(sc, "model_turn")
        for part in (_get(turn, "parts", None) or ()) if turn is not None else ():
            blob = _get(part, "inline_data")
            if blob is not None and speaker is not None and _get(blob, "data"):
                # Silent while an act runs: speech then is narration (live: "I'll scroll down
                # to check the prices [scroll] manually"). This used to check the whole task
                # (busy and >8 s since the user spoke), which dropped the actual answer on any
                # task longer than 8 s. After a finished task, a repeat of an answer already
                # spoken is dropped too (12-18: the answer played again after "task ended").
                if getattr(self, "_mute_speech", False) or getattr(self, "_hold_claim", False):
                    continue
                if self._target_quiet() or getattr(self, "_after_nudge", False):
                    continue
                now_a = time.perf_counter()
                if getattr(self, "_acting", False):
                    # Finish the sentence that was already playing when the act started (live
                    # 12-19: "Got it, switching to the official..." cut off mid-word); a new
                    # sentence that starts mid-act is still narration and stays silent.
                    if os.environ.get("SLIP_SPEECH_TAIL", "1") == "0":
                        continue
                    first_words = (os.environ.get("SLIP_FIRST_WORDS", "1") != "0"
                                   and not getattr(self, "_spoke_since_user", "")
                                   and getattr(self, "_tail_since", None) is None
                                   and now_a - getattr(self, "_heard_at", -1e9) < 6.0)
                    if now_a - getattr(self, "_audio_last_at", -1e9) > 0.7 and not first_words:
                        # (first_words: the acknowledgement of a new request plays even when the
                        # model sent its first act before speaking; 12-19 'On it.' came after.)
                        self._tail_since = None
                        self._audio_dropped_at = now_a
                        continue
                    if getattr(self, "_tail_since", None) is None:
                        self._tail_since = now_a
                    if now_a - self._tail_since > 4.0:
                        self._audio_dropped_at = now_a
                        continue
                else:
                    self._tail_since = None
                self._audio_last_at = now_a
                speaker.play(_get(blob, "data"))

    def _blind_app(self) -> bool:
        """The app shows almost no readable controls (Blender, a game, a canvas) and this task
        changed something: nothing but a look can confirm it. 12-19 Blender: 'a cylinder added
        to your scene' was said with no cylinder there (SLIP_END_CHECK_BLIND, default on)."""
        if os.environ.get("SLIP_END_CHECK_BLIND", "1") == "0" or not self.root:
            return False
        steps = " ".join(str(x) for x in (getattr(self, "done_steps", None) or []))
        if not re.search(r"\b(?:click|key|type|drag|double|right)\b", steps):
            return False                       # only opened something: nothing to check
        try:
            listing = self._controls(self._observation()[0])[1]
            named = _app_controls(listing)
        except Exception:
            return False
        blind = len(named) <= 4
        if blind:
            self.log(f"[endcheck] app shows {len(named)} named controls: checking the result by sight")
        return blind

    def _ask_text(self) -> str:
        """The latest request, plus the model's own opening line ('Going for the 64.'): Live's
        transcript can be garbage ('act: steps[ArrowUp, ...]', 12-19) while the model heard
        the request fine."""
        parts = list(self.heard[-2:]) if getattr(self, "heard", None) else []
        if not parts:
            parts = [str(self.goal or "")]
        m = _ACK_LINE.match(getattr(self, "_spoke_since_user", "") or "")
        if m and os.environ.get("SLIP_ACK_GOAL", "1") != "0":
            parts.append(m.group(0))
        return " ".join(parts)

    def _target_quiet(self) -> bool:
        """A task with a provable target (reach 64, win, solve): after its opening line, nothing
        is said until the end check has passed (12-19 test: 'I've reached a tile of 64' was said
        between moves with the best tile at 32)."""
        if os.environ.get("SLIP_QUIET_TARGET", "1") == "0" or not self._busy:
            return False
        if not getattr(self, "_spoke_since_user", "") or getattr(self, "_tail_since", None) is not None:
            return False
        try:
            import end_check
            return end_check.has_target(str(self.goal or "")) or end_check.has_target(self._ask_text())
        except Exception:
            return False

    def _desk_run_root(self, actions: list[str]) -> dict[str, Any]:
        """desk.run scoped to this run's target window (as the act executor does), so keys are
        borrowed to Chrome and never sent to whatever else has focus."""
        prev = getattr(self.desk, "target_root", None)
        has = hasattr(self.desk, "target_root")
        if has and self.root:
            self.desk.target_root = self.root
        try:
            return self.desk.run(actions)
        finally:
            if has:
                self.desk.target_root = prev

    async def _fast_open_url(self, url: str) -> bool:
        """ctrl+t, type the URL, Enter in the target browser directly (no act-loop settle/frame
        waits): the head start finishes in a few hundred ms, so the model can be told before it
        plans its own steps. Falls back to the act loop if the direct keys are refused."""
        held = False
        if hasattr(self.desk, "hold_focus") and not getattr(self.desk, "background", False):
            try:
                self.desk.hold_focus()
                held = True
            except Exception:
                held = False
        try:
            try:
                res = await asyncio.to_thread(self._desk_run_root, ["key ctrl+t"])
                if isinstance(res, dict) and res.get("error"):
                    raise RuntimeError(str(res["error"]))
            except Exception as exc:
                self.log(f"[spec] direct open refused ({str(exc)[:80]}); using the act loop")
                try:
                    await self.handle_act({"name": "act", "args": {"steps": [
                        {"op": "key", "keys": "ctrl+t"}, {"op": "type", "text": url},
                        {"op": "key", "keys": "enter"}]}}, early=True)
                    return True
                except Exception as exc2:
                    self.log(f"[spec] open failed: {exc2!r}"[:160])
                    return False
            try:
                await asyncio.sleep(0.12)
                res = await asyncio.to_thread(self._desk_run_root, [f"type {url}"])
                if isinstance(res, dict) and res.get("error"):
                    raise RuntimeError(str(res["error"]))
                res = await asyncio.to_thread(self._desk_run_root, ["key enter"])
                if isinstance(res, dict) and res.get("error"):
                    raise RuntimeError(str(res["error"]))
                return True
            except Exception as exc:
                self.log(f"[spec] open failed after the new tab: {str(exc)[:100]}")
                return False
        finally:
            if held:
                try:
                    self.desk.release_focus()
                except Exception:
                    pass

    def _queue_specs(self, specs: list[Spec]) -> None:
        """Add new head starts for the current utterance and make sure the worker runs them."""
        if not specs:
            return
        # "Open YouTube and play X" -> the play/search result tab already opens YouTube: skip
        # opening a second, empty YouTube home tab.
        specs = [s for s in specs if not (
            s.kind == "site" and s.name == "youtube"
            and any(x.kind in ("search", "play") and x.name == "youtube" for x in specs))]
        if not specs:
            return
        entry = getattr(self, "_spec_done", None)
        if entry is not None and entry.get("cancelled"):
            return
        if entry is None:
            entry = {"specs": [], "spec": specs[0], "did": "", "did_list": [], "undos": [],
                     "undo": None, "cancelled": False, "pending": []}
            self._spec_done = entry
        new = [s for s in specs if s not in entry["specs"]]
        if not new:
            return
        entry["specs"].extend(new)
        entry["pending"].extend(new)
        et = getattr(self, "_early_task", None)
        if et is None or et.done():
            self._early_task = asyncio.ensure_future(self._run_specs(entry))

    def _find_chromium_window(self) -> int | None:
        """A visible browser window on this display (for a site head start when the pinned
        target is another app, e.g. voice started over Spotify)."""
        try:
            import ctypes
            import win32gui
            dl, dt, dr, db = self.desk.rect
        except Exception:
            return None
        try:
            fg = ctypes.windll.user32.GetForegroundWindow()
        except Exception:
            fg = 0
        found: list[tuple[int, int]] = []

        def visit(h, _):
            try:
                if h == self.root or not win32gui.IsWindowVisible(h) or win32gui.GetWindow(h, 4):
                    return
                c = win32gui.GetClassName(h)
                if not (c.startswith("Chrome_WidgetWin") or c == "MozillaWindowClass"):
                    return
                if not win32gui.GetWindowText(h):
                    return
                l, t_, r, b = win32gui.GetWindowRect(h)
                mini = bool(win32gui.IsIconic(h))
                if mini and os.environ.get("SLIP_SPEC_MINIMIZED", "1") != "0":
                    # A minimized window sits at -32000; judge it by where it restores to
                    # (live 12-19: Chrome minimized, so the head start found no browser).
                    l, t_, r, b = win32gui.GetWindowPlacement(h)[4]
                if r - l < 200 or b - t_ < 150:
                    return
                if not (dl <= (l + r) // 2 < dr and dt <= (t_ + b) // 2 < db):
                    return
                found.append((1 if h == fg else (-1 if mini else 0), h))
            except Exception:
                return

        try:
            win32gui.EnumWindows(visit, None)
        except Exception:
            pass
        if not found:
            return None
        found.sort(reverse=True)
        return found[0][1]

    async def _switch_root_fast(self, win: int) -> None:
        try:
            import win32gui
            if win32gui.IsIconic(win):
                win32gui.ShowWindow(win, 9)            # SW_RESTORE: a minimized browser
                await asyncio.sleep(0.15)
                self.log("[spec] restored the minimized browser window")
        except Exception:
            pass
        self._visited = [*getattr(self, "_visited", []), self.root]
        self.root = win
        self.desk.fence_root = win
        self._remember_root()
        if self.desk.execute and not getattr(self.desk, "background", False):
            try:
                from v2_runtime import _force_foreground
                await asyncio.to_thread(_force_foreground, win)
            except Exception:
                pass

    async def _exec_spec(self, spec: Spec) -> tuple[str, Any]:
        """Run one safe head start; return (what was done, how to undo it)."""
        did = ""
        undo = None
        try:
            import bg_input
            import win32gui
            browser = bool(self.root) and bg_input.is_chromium(self.root)
            if (browser and win32gui.IsIconic(self.root)
                    and os.environ.get("SLIP_SPEC_MINIMIZED", "1") != "0"):
                await self._switch_root_fast(self.root)
            title = win32gui.GetWindowText(self.root) if self.root else ""
            if not browser and spec.kind in ("site", "url", "search", "lookup", "play"):
                win = await asyncio.to_thread(self._find_chromium_window)
                if win:
                    await self._switch_root_fast(win)
                    browser = bool(self.root) and bg_input.is_chromium(self.root)
                    title = win32gui.GetWindowText(self.root) if self.root else ""
            if spec.kind == "site":
                url, markers = _SITES[spec.name]
                if browser and any(mk.casefold() in title.casefold() for mk in markers):
                    did = f"{spec.name} is already the open tab"
                elif browser and (tab := await asyncio.to_thread(select_tab, self.root, markers)):
                    did = f"switched to the open {spec.name} tab ({tab[:60]})"
                elif browser and await self._fast_open_url(url):
                    did = f"opened {url} in a new tab"
                    undo = ("close_tab", list(markers))
                    if site_host(url):
                        self._opened_hosts = getattr(self, "_opened_hosts", set()) | {site_host(url)}
            elif spec.kind == "url":
                if browser and await self._fast_open_url(spec.url):
                    did = f"opened {spec.url} in a new tab"
                    undo = ("close_tab", [spec.name, spec.url])
            elif spec.kind in ("search", "lookup", "play"):
                if browser and await self._fast_open_url(spec.url):
                    what = (f"{spec.name} search for {spec.query!r}" if spec.kind == "search"
                            else f"youtube search for {spec.query!r}" if spec.kind == "play"
                            else f"web search for {spec.query!r}")
                    did = f"opened {what} in a new tab"
                    markers = [spec.query] + ([spec.name] if spec.kind in ("search", "play") else [])
                    undo = ("close_tab", markers)
                    if site_host(spec.url):
                        self._opened_hosts = getattr(self, "_opened_hosts", set()) | {site_host(spec.url)}
            elif spec.kind == "close_current_tab":
                if browser:
                    n = await asyncio.to_thread(count_tabs, self.root)
                    if n is None or n <= 1:
                        self.log(f"[spec] not closing the current tab: {n if n is not None else '?'} tab(s) open")
                    else:
                        res = await asyncio.to_thread(self._desk_run_root, ["key ctrl+w"])
                        if isinstance(res, dict) and res.get("error"):
                            self.log(f"[spec] close current tab refused: {str(res.get('error'))[:100]}")
                        else:
                            did = "closed the current tab"
                            undo = ("reopen_tab", [])
            elif spec.kind == "close_tab":
                if browser:
                    hit = await asyncio.to_thread(select_tab_matching, self.root, spec.query)
                    for _ in range(3 if os.environ.get("SLIP_TAB_RETRY", "1") != "0" else 0):
                        # Right after another tab closed, Chrome's tab list is briefly in flux
                        # (12-19 test: 'Back in Black' was not found 0.1 s after 2048 closed).
                        if hit is not None:
                            break
                        await asyncio.sleep(0.25)
                        hit = await asyncio.to_thread(select_tab_matching, self.root, spec.query)
                    if hit is None:
                        self.log(f"[spec] no open tab matches {spec.query!r}; leaving it to the model")
                    else:
                        name, total = hit
                        if total <= 1:
                            self.log(f"[spec] not closing {name[:50]!r}: it is the only tab (would close the window)")
                        else:
                            res = await asyncio.to_thread(self._desk_run_root, ["key ctrl+w"])
                            if isinstance(res, dict) and res.get("error"):
                                self.log(f"[spec] close tab refused: {str(res.get('error'))[:100]}")
                            else:
                                did = f"closed the {spec.query!r} tab ({name[:60]})"
                                undo = ("reopen_tab", [])
            elif spec.kind == "app":
                if self.allow_launch:
                    apps = await asyncio.to_thread(start_apps)
                    hit = find_app(spec.name, apps)
                    if hit is not None and (hit[0].casefold() not in ("google chrome", "chrome") or not browser):
                        res = await self.open_app(hit[0])
                        if res.get("ok", True) is not False:
                            did = f"opened {hit[0]}"
        except Exception as exc:
            self.log(f"[early] failed: {exc!r}"[:200])
        return did, undo

    async def _run_specs(self, entry: dict[str, Any]) -> None:
        while True:
            while entry.get("pending") and not entry.get("cancelled"):
                spec = entry["pending"].pop(0)
                t0 = time.perf_counter()
                did, undo = await self._exec_spec(spec)
                if not did:
                    continue
                entry["did_list"].append(did)
                if undo:
                    entry["undos"].append(undo)
                entry["did"] = "; ".join(entry["did_list"])
                self._task_live = True            # a head start is a real task: let the nudge recover
                self._last_activity = time.perf_counter()
                if len(entry["undos"]) == 1:
                    entry["undo"] = entry["undos"][0]
                if entry.get("cancelled"):
                    await self._undo_spec(entry)
                    return
                self.log(f"[spec] {did} while the user was still talking "
                         f"({(time.perf_counter() - t0) * 1000:.0f} ms)")
                self.done_steps.append(did)
            if entry.get("cancelled"):
                await self._undo_spec(entry)
                return
            did = entry.get("did", "")
            if did and did != entry.get("_notified_did"):
                entry["_notified_did"] = did
                self._early_note = did
                try:
                    await self.session.send_client_content(turns={"role": "user", "parts": [{"text":
                        f"[note] Already done while the user was talking: {did}. Do not do it again; continue "
                        "with the rest of the request from the current screen. Don't speak about this note."}]},
                        turn_complete=False)
                except Exception:
                    pass
            if entry.get("cancelled"):
                await self._undo_spec(entry)
                return
            if not entry.get("pending"):
                break

    async def _early_open(self, spec: Spec, entry: dict[str, Any] | None = None) -> None:
        """Compatibility entry point: run one spec (or the pending queue of an existing entry)."""
        if entry is None:
            entry = {"specs": [spec], "spec": spec, "did": "", "did_list": [], "undos": [],
                     "undo": None, "cancelled": False, "pending": [spec]}
        else:
            entry.setdefault("specs", [spec])
            entry.setdefault("spec", spec)
            entry.setdefault("did", "")
            entry.setdefault("did_list", [])
            entry.setdefault("undos", [])
            entry.setdefault("undo", None)
            entry.setdefault("cancelled", False)
            entry["pending"] = [spec]
        await self._run_specs(entry)

    async def _await_early_spec(self) -> None:
        et = getattr(self, "_early_task", None)
        if et is not None and not et.done():
            try:
                await asyncio.wait_for(asyncio.shield(et), 4.0)
            except Exception:
                pass

    async def _spec_duplicate(self, call: Any) -> dict[str, Any] | None:
        """A model call that repeats the head start already done while the user talked. The note
        can arrive after the model has chosen its first call (it was generated before the action
        finished), so catch the duplicate here and answer it with a fresh frame of the real screen
        instead of opening YouTube a second time."""
        await self._await_early_spec()
        entry = getattr(self, "_spec_done", None)
        if not entry or entry.get("cancelled") or not entry.get("did"):
            return None
        specs = entry.get("specs") or [entry.get("spec")]
        specs = [s for s in specs if s is not None]
        did = entry["did"]
        name = _get(call, "name", "")
        args = _get(call, "args", None) or {}
        dup = False
        if name == "act" and isinstance(args, dict):
            raw_steps = args.get("steps")
            raw_steps = raw_steps if isinstance(raw_steps, list) else [args]
            steps = [normalize_step(st) for st in raw_steps]
            texts = [str(st.get("text") or "") for st in steps
                     if isinstance(st, dict)
                     and (str(st.get("op", "")).lower() == "type"
                          or (str(st.get("op", "")).lower() in ("click", "double")
                              and str(st.get("text") or "").strip()))]
            keys = {str(st.get("keys") or "").replace(" ", "").lower() for st in steps
                    if isinstance(st, dict) and str(st.get("op", "")).lower() == "key"}
            labels = [str(st.get("target_label") or "").casefold() for st in steps if isinstance(st, dict)]
            blob = " ".join(texts).casefold()
        else:
            steps, texts, keys, labels, blob = [], [], set(), [], ""
        for spec in specs:
            if spec.kind == "app":
                if name == "open_app" and isinstance(args, dict):
                    want = str(args.get("name") or "").casefold().strip()
                    if bool(want) and (want in spec.name.casefold() or spec.name.casefold() in want):
                        dup = True
            elif name == "act" and isinstance(args, dict):
                if spec.kind == "close_current_tab":
                    if (any(lbl in ("btn:close", "close") for lbl in labels)
                            or any(k in ("ctrl+w", "ctrl+f4") for k in keys)):
                        dup = True
                    continue
                if spec.kind == "close_tab":
                    q = spec.query.casefold()
                    qc = q.replace("-", "").replace(" ", "")
                    if (any(lbl in ("btn:close", "close") for lbl in labels)
                            or any(k in ("ctrl+w", "ctrl+f4") for k in keys)
                            or any(lbl.startswith("tab:") and
                                   (q in lbl or q.replace("-", " ") in lbl
                                    or qc in lbl.replace("-", "").replace(" ", ""))
                                   for lbl in labels)):
                        dup = True
                    continue
                opened_tab = bool(entry.get("undo") or entry.get("undos"))
                if keys in ({"ctrl+t"}, {"ctrl+l"}) and not texts and len(steps) == 1:
                    dup = opened_tab                 # a second new tab / address bar for the same request
                elif texts:
                    targets = [spec.url, spec.name, spec.query]
                    if spec.kind in ("search", "play"):
                        host = _SITES.get(spec.name, ("", []))[0]
                        targets += [host, host.split("/")[0]]
                    if any(t and t.casefold() in blob for t in targets if t):
                        dup = True
                    elif any(tok in blob for tok in ("http://", "https://", "search_query=", "/results", "/search")):
                        dup = opened_tab
                    elif any(lbl.startswith("edit:address") for lbl in labels):
                        dup = opened_tab
                elif opened_tab and steps and all(
                        isinstance(st, dict) and str(st.get("op", "")).lower() == "click"
                        and str(st.get("target_label") or "").casefold().startswith("edit:address")
                        for st in steps):
                    dup = True                       # clicking the address bar to navigate again
        if not dup:
            return None
        self.log(f"[spec] skipped duplicate model call: {name} {str(args)[:140]}")
        entry["notified"] = True
        self._task_live = True                   # a skipped duplicate still starts the task (nudges!)
        only_closed = (os.environ.get("SLIP_DUP_FAST", "1") != "0"
                       and all(s.kind in ("close_tab", "close_current_tab") for s in specs))
        try:
            # Only a tab closed: no page to wait for. Answer fast, since Live hears nothing the
            # user says while this call is open (12-19 test: 2.5 s here lost half a sentence).
            await self._settle(long=not only_closed)
            if getattr(self, "payload", None) is not None and not only_closed:
                # The new tab may still be a blank loading page when the model's first call
                # arrives (live 12-19: YouTube's cookie dialog appeared ~1.5 s later). Wait
                # briefly for page content/controls so the result shows the real screen.
                deadline = time.perf_counter() + 1.2
                while time.perf_counter() < deadline:
                    txt = self._viewport_text() if hasattr(self, "_viewport_text") else []
                    if len(txt) > 6:
                        break
                    await asyncio.sleep(0.2)
                    await self._settle(long=True)
        except Exception:
            pass
        await self.send_frame()
        listing = ""
        try:
            if getattr(self, "payload", None) is not None:
                obs, _ = self._observation()
                listing = self._controls(obs)[1]
        except Exception:
            pass
        if any(s.kind == "close_tab" for s in specs):
            msg = (f"Already done while you were talking: {did}. Do NOT do it again: do not click Close, "
                   "do not close the window or another tab. Continue with the rest of the request from "
                   "the current screen.")
        else:
            msg = (f"Already done while you were talking: {did}. Do NOT do it again: do not "
                   "open another tab and do not type the address or search again. The current "
                   "screen is the result; continue with the rest of the request from it. If a "
                   "cookie/consent dialog is on screen (Accept all / Reject all), dismiss it and continue.")
        return {"ok": True, "status": "already_done", "steps": [], "message": msg,
                "screen_text_now": self._viewport_text() if hasattr(self, "_viewport_text") else [],
                "visible_controls": listing, "screen": "Fresh capture; check the outcome.",
                **self._anchor()}

    async def _undo_spec(self, entry: dict[str, Any]) -> None:
        """Undo a cancelled head start: close a tab it opened (only if still active) or reopen
        a tab it closed."""
        undos = entry.get("undos")
        if undos is None:
            u = entry.get("undo")
            undos = [u] if u else []
        if not undos or entry.get("undone"):
            return
        entry["undone"] = True
        dids = list(entry.get("did_list") or ([entry.get("did")] if entry.get("did") else []))
        for d in dids:
            if d and d in getattr(self, "done_steps", []):
                try:
                    self.done_steps.remove(d)
                except ValueError:
                    pass
        undone_any = False
        try:
            import win32gui
            for undo in reversed(undos):
                if not undo:
                    continue
                kind, markers = undo
                if kind == "close_tab" and self.root and win32gui.IsWindow(self.root):
                    title = win32gui.GetWindowText(self.root) or ""
                    if not any(mk and mk.casefold() in title.casefold() for mk in markers):
                        self.log("[spec] undo skipped: the active tab changed")
                        continue
                    import bg_input
                    if getattr(self.desk, "background", False) and bg_input.enabled():
                        from v2_runtime import _combo_vks
                        await asyncio.to_thread(bg_input.press, self.root, _combo_vks("ctrl+w") or [])
                    else:
                        await asyncio.to_thread(focus_page_from_address_bar, self.root)
                        await asyncio.to_thread(send_keys, "ctrl+w")
                    undone_any = True
                    self.log("[spec] undone: closed the tab opened while the user was talking")
                elif kind == "reopen_tab":
                    res = await asyncio.to_thread(self._desk_run_root, ["key ctrl+shift+t"])
                    if isinstance(res, dict) and res.get("error"):
                        self.log(f"[spec] undo failed: {str(res.get('error'))[:100]}")
                    else:
                        undone_any = True
                        self.log("[spec] undone: reopened the tab closed while the user was talking")
            if undone_any:
                entry["did"] = ""
                entry["did_list"] = []
                if getattr(self, "_open_call", None) is None and not getattr(self, "_busy", False):
                    self._task_live = False
                self._early_note = ""
                try:
                    await self.session.send_client_content(turns={"role": "user", "parts": [{"text":
                        "[note] The user changed their mind while talking, so that head start was undone. "
                        "Ignore the earlier note about it; do not redo it unless they ask. Don't speak "
                        "about this note."}]}, turn_complete=False)
                except Exception:
                    pass
        except Exception as exc:
            self.log(f"[spec] undo failed: {exc!r}"[:160])

    async def _maybe_resume(self, cut: str, mark: tuple[int, int], spoke: bool = False) -> None:
        """Live stopped its reply because it heard something. If that was not a request (no
        words, 'mm', a cough, 'sorry, what?'), finish the sentence instead of going silent."""
        new = _new_words(self.heard, mark)
        if new and not is_backchannel(new) and not _REPEAT_ASK.search(new):
            return                                   # a real request: the model answers it
        if spoke and not (new and (is_backchannel(new) or _REPEAT_ASK.search(new))):
            # The mic heard the user start talking at the interruption. Even with no transcript
            # yet, they cut the model off on purpose: do not talk over them / finish the old
            # sentence after they stop (live 12-18: resumed 10 ms before "Yes, please do that.").
            return
        if (self._busy or getattr(self, "_open_call", None) is not None
                or getattr(self, "_mute_speech", False) or getattr(self, "_awaiting_speech", False)):
            return
        again = bool(new and _REPEAT_ASK.search(new))
        self.log(f"[voice] cut off by {new or 'a noise'!r}: {'repeating' if again else 'finishing'} the reply")
        note = (f"[note] You were cut off mid-sentence by {('the user asking you to repeat' if again else 'a noise or a stray sound')}, "
                f"not by a new request. You had said: '{cut[-400:]}'. "
                + ("Say it again briefly." if again else "Say only the rest of it, without apologizing or starting over."))
        try:
            await self.session.send_client_content(turns={"role": "user", "parts": [{"text": note}]},
                                                   turn_complete=True)
        except Exception:
            pass

    async def _next_task(self, status: str, summary: str) -> tuple[str, int, int, int]:
        """Voice session: a task ended (done, or the user spoke over it). Answer any call left
        open, re-arm on the current intent and keep listening."""
        if status in ("done", "unverified", "halted", "error"):
            self._task_live = False
        if getattr(self, "_wake_word_enabled", False):
            # One wake name authorizes one request only. Re-arm after every task boundary.
            self._wake_armed = False
            self._wake_expires_at = 0.0
        self._hold_since = None                      # a hold from the ending task must not linger
        self._focus_refusals = 0
        source = getattr(self.bus, "last_source", "")
        if status in ("done", "unverified"):
            self.tasks_done.append(dict(status=status, answer=getattr(self, "answer", ""),
                                        heard=self.heard[-1] if self.heard else ""))
            if getattr(self, "overlay", None):
                self.overlay.show("done", getattr(self, "answer", "") or "Done")
        self.log(f"[voice] task ended: {status} ({source}); listening")
        stale_end = status in ("done", "unverified") or (status == "halted" and source != "voice")
        if status in ("done", "unverified"):
            # The model already said the outcome before calling done (the usual case). Do not
            # play the closing repeat: 12-18 it spoke the whole answer again after "task ended".
            # If it is still mid-sentence, let that turn finish and mute from the next one.
            if _has_spoken_answer(getattr(self, "_spoke_since_user", "")):
                if getattr(self, "_reply_text", ""):
                    self._mute_on_turn_end = True
                else:
                    self._mute_speech = True
                    self._mute_on_turn_end = False
            else:
                self._mute_speech = False
                self._mute_on_turn_end = False
        elif stale_end:
            self._mute_speech = True                 # stopped by mouse/key: drop stale continuation
            self._mute_on_turn_end = False
        else:
            self._mute_speech = False                # halted by new speech: answer the new request
            self._mute_on_turn_end = False
            self._awaiting_speech = False
        # Reset task state BEFORE any await. A user transcription can arrive while
        # send_frame()/sleep is in flight (live 12-19: "Open a new tab, close Solitude..." came
        # 10 ms after "done"; resetting after send_frame wiped it, set _awaiting_speech=True,
        # and the model's next call was rejected as idle so it only narrated the plan).
        if stale_end or status == "error":
            self._task_words = ""
            self.checklist = []
            self._awaiting_speech = True
            self._task_ended_at = time.perf_counter()
            self._plan_task, self._plan_note = None, None
            self._planner_checks, self._replans = 0, 0
            self._end_verdict, self._end_failed = None, False
        self._acting = False
        self._spec_done = None
        self._pending_typed = ""
        self._sent_fields = set()
        self._typed_fields = {}
        self._save_watch = None
        self._sent_forms = None
        self._list_pages = None
        self._opened_hosts = set()
        self._new_tabs = 0
        self._stale_task = False
        self._spec_turn_ended_at = 0.0
        self._playback_bounced = False
        self.answer = ""
        self._verified_once = False
        self._acted_since_verify = False
        self._current_step = ""
        self._interrupted_step = ""
        self._done_rejections = 0
        self._title_bounced = False
        self._image_checked = False
        self._find_tip_given = False
        self._arrivals = {}
        self._lost_confirms = 0
        self._dead_key_acts = 0
        self._empty_bounced = False; self._answer_bounced = False; self._gap_bounced = False; self._copy_bounced = False; self._refused_only = ""; self._ran_any = False; self._seen_text = ""; self._tab_text = {}; self._added = set(); self._tab_was_named = False
        self._last_sig = None
        self._active = False
        self._last_activity = time.perf_counter()
        if self._open_call is not None:
            msg = ("The user interrupted you. Stop the old task; follow what they say now."
                   if status == "halted" else
                   (f"Ended: {status}. You already said the answer out loud: say NOTHING more. Stay quiet until "
                    "they speak." if getattr(self, "_said_since_act", "") else
                    f"Ended: {status}. Tell the user the result in one short sentence (no 'On it' or other filler first), then stay quiet until they speak."))
            try:
                await self._respond(self._open_call, {"ok": False, "status": status, "message": msg})
            except Exception:
                self._open_call = None
        if status == "halted" and source in ("mouse", "key"):
            await asyncio.sleep(1.0)                 # let the user's own input finish
        intent = self.bus.stamp().intent_id
        self._intent = intent
        if isinstance(self.desk, DisplayDesk):
            self.desk.interrupted = lambda: self._overridden()
        await self.send_frame()             # frames stamped before the re-arm read as stale
        return "timeout", intent, 0, 0

    async def _nudge_loop(self, stop: asyncio.Event) -> None:
        """If the model goes quiet, restate the goal once per idle period (it stalled for
        50 s live after finishing the wrong sum)."""
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), 1.0)
            except asyncio.TimeoutError:
                if getattr(self, "_persistent", False):
                    await self._voice_nudge()
                    continue
                if (not self._busy and getattr(self, "_active", True) and not getattr(self, "_persistent", False)
                        and time.perf_counter() - self._last_activity > IDLE_NUDGE_S):
                    self._last_activity = time.perf_counter()
                    done = ", ".join(self.done_steps[-12:]) or "nothing yet"
                    await self.session.send_realtime_input(
                        text=f"Goal: {self.goal}. Done so far: {done}. Look at the latest frame: "
                             f"act toward the goal, or call done if it is already visible.")

    async def _voice_nudge(self) -> None:
        """Voice mode: a task it started is not done but it went quiet (live: chess, it made
        one move and stopped until told "keep going"). Prompt it to look again and continue.
        Not after a question to the user, not while anyone is talking, at most 8 in a row."""
        now = time.perf_counter()
        # It already said an answer out loud: ask for done after 1.5 s, not 4 (12-18: '24
        # followers' was said, then 5 s of nothing before the nudge).
        quiet_s = (1.5 if len(getattr(self, "_said_since_act", "").split()) >= 4
                   and getattr(self, "_said_since_act", "").rstrip().endswith((".", "!"))
                   and os.environ.get("SLIP_NUDGE_ANSWER", "1") != "0" else VOICE_NUDGE_S)
        spec = getattr(self, "_spec_done", None)
        spec_live = bool(spec and not spec.get("cancelled")
                         and (spec.get("did") or spec.get("pending")))
        spoken = getattr(self, "_said_since_act", "")
        # Head start done, the model said only "On it." and ended its turn without a tool call:
        # restart it after 1.5 s instead of waiting 4 s (or forever: _task_live was False).
        stalled = (spec_live and getattr(self, "_spec_turn_ended_at", 0.0) > 0.0
                   and getattr(self, "_open_call", None) is None
                   and not _has_spoken_answer(spoken))
        wait_s = 1.5 if stalled else VOICE_NUDGE_S
        if quiet_s > wait_s and stalled:
            quiet_s = wait_s
        if ((not getattr(self, "_task_live", False) and not spec_live) or self._busy
                or now - self._last_activity < quiet_s
                or now - getattr(self, "_heard_at", 0.0) < wait_s
                or now - getattr(self, "_last_onset_at", 0.0) < wait_s
                or getattr(self, "_last_said", "").endswith("?")):
            return
        sp = getattr(self, "_speaker_ref", None)
        if sp is not None and getattr(sp, "buffered", 0) > 0:
            return
        n = getattr(self, "_nudges", 0)
        if n >= 8:
            return
        self._nudges = n + 1
        self._last_activity = now
        self._task_live = True
        self._spec_turn_ended_at = 0.0
        self.log(f"[nudge] continue ({self._nudges})")
        # Whatever it says before its next call is a repeat ('Going for the 64.' again, 12-19).
        self._after_nudge = os.environ.get("SLIP_NUDGE_QUIET", "1") != "0"
        spoken = getattr(self, "_said_since_act", "")
        if len(spoken.split()) >= 4 and os.environ.get("SLIP_NUDGE_ANSWER", "1") != "0":
            # It told the user the answer but never called done (12-18: 'posted six hours ago',
            # then a generic 'not finished' nudge made it doubt itself and redo the task).
            self._said_since_act = ""
            await self.session.send_client_content(turns={"role": "user", "parts": [{"text":
                f"[note] You told the user: '{spoken[-300:]}'. If that answers the request, call done now "
                "with it as the summary, without speaking again. Otherwise take the next step. Don't speak "
                "about this note."}]}, turn_complete=True)
            return
        await self.session.send_client_content(turns={"role": "user", "parts": [{"text":
            f"[note] The task is not finished: {self.goal}. Look at the latest frame. If it is "
            "the other side's move or something is loading, call wait; otherwise take the next "
            "step. Call done only when the whole task is complete. Do not speak: no acknowledgement, "
            "just your next tool call."}]},
            turn_complete=True)

    # ------------------------------------------------------------------ helpers
    def _observation(self) -> tuple[Observation, Stamp]:
        assert self.payload is not None
        # Anchor the stamp to the frame the model actually saw (review #375):
        # a fresh stamp here would pair a frame up to 1 s old with the
        # current scene, so the executor's pre-dispatch check could never
        # catch a change that happened after the frame. With the frame's
        # ids, a change after it refuses; lenient steps still pass on
        # dirty-only repaints, and a new window or a user override refuses.
        stamp = Stamp(self.payload.scene_id, self.payload.intent_id, self.bus.clock())
        obs = Observation(timestamp_ns=self.bus.clock(), scene_id=stamp.scene_id,
                          intent_id=stamp.intent_id, bounds=self.payload.bounds,
                          jpeg=self.payload.images[0], instruction="")
        return obs, stamp

    def _controls(self, obs: Observation) -> tuple[Any, str]:
        provider = self.agent.uia_candidates_provider
        cands = dedupe_nested(tuple(provider(obs)) if provider is not None else ())
        cands = tuple(c for c in cands if has_area(c))
        if not cands:
            return cands, ""
        if os.environ.get("SLIP_ROW_CONTEXT", "1") != "0":
            cands = annotate_row_context(cands)
        if os.environ.get("SLIP_ROW_NAMES", "0") != "0":
            import row_names
            try:
                import win32gui
                top = win32gui.GetWindowRect(self.root)[1]
            except Exception:
                top = min(c.bounds[1] for c in cands)
            cands = row_names.for_window(cands, top)
        if os.environ.get("SLIP_CONTROL_ORDER", "1") == "0":
            return cands, format_uia_control_list(cands)
        key = lambda c: (str(c.control_type), " ".join(c.label.split()).casefold())
        prev = getattr(self, "_prev_cand_keys", None)
        self._prev_cand_keys = {key(c) for c in cands}
        wide = os.environ.get("SLIP_SCREEN_CONTROLS", "1") != "0"
        cap = int(os.environ.get("SLIP_CONTROLS_MAX", "90")) if wide else 60
        over: list[Any] = []
        if wide:
            # 12-18: what is open on top (a right-click menu, a cookie consent box, a dialog)
            # comes first and is marked, so the model clicks it by name, not by guessing x,y.
            import v2_live_adapter as _vla
            rects = list(getattr(_vla, "LAST_OVERLAYS", ()) or ())
            if rects:
                over = [c for c in cands if any(l <= c.center[0] < r and t <= c.center[1] < b for l, t, r, b in rects)]
                if len(over) == len(cands):
                    over = []                          # the "dialog" is the whole window
        self._on_top = bool(over)
        if over:
            cands_rest = tuple(c for c in cands if c not in over)
        else:
            cands_rest = cands
        new = [c for c in cands_rest if prev is not None and key(c) not in prev and c.label.strip()]
        if not (0 < len(new) <= 20):
            new = []                                   # a whole new page is not "something opened"
        self._opened_new = bool(new) and any(str(c.control_type) in ("50007", "50011") for c in new)
        docs = [c for c in cands_rest if str(c.control_type) == "50030"]
        doc = max(docs, key=lambda c: (c.bounds[2] - c.bounds[0]) * (c.bounds[3] - c.bounds[1])) if docs else None
        def toolbar(c) -> bool:
            if doc is None or c in new:
                return False
            if str(c.control_type) in ("50019", "50030") or c.label.casefold().startswith(("address and search bar", "back")):
                return False                           # tabs, the page, the address bar, Back stay up front
            cx, cy = c.center
            l, t, r, b = doc.bounds
            return not (l <= cx < r and t <= cy < b)
        bar = [c for c in cands_rest if toolbar(c)]
        mid = [c for c in cands_rest if c not in new and c not in bar]
        if not over:
            return cands, format_uia_control_list(tuple(new + mid + bar), head=len(new), tail=len(bar),
                                                  max_items=cap)
        top = _control_items(format_uia_control_list(tuple(over), max_items=40))
        rest = _control_items(format_uia_control_list(tuple(new + mid + bar), head=len(new), tail=len(bar),
                                                      max_items=max(20, cap - len(top))))
        return cands, ("Visible controls: OPEN ON TOP (a menu or dialog over the page; click these by name): "
                       + ", ".join(top) + " || BEHIND IT: " + ", ".join(x for x in rest if x not in top))

    async def _settle(self, *, long: bool = False, ceiling_ms: int | None = None, between: bool = False) -> None:
        """Wait for the target window to stop changing. After a view change (Enter, a link,
        a double-click) wait longer: live, a web page took over 0.7 s to load, the model saw
        the old page and navigated three times."""
        import win32gui
        try:
            region = win32gui.GetWindowRect(self.root)
        except Exception:
            region = None
        base = ceiling_ms or SETTLE_CEILING_MS
        quiet, ceiling = (SETTLE_QUIET_MS * 2, base * 4) if long else (SETTLE_QUIET_MS, base)
        import pixel_settle
        if pixel_settle.enabled() and region and isinstance(self.desk, DisplayDesk):
            # Wait on what the screen shows, not on window events: Chrome's events never go
            # quiet, so every act ran to the ceiling (12-18 logs: 0.8-1.1 s of a 1.7 s act).
            l, t, r, b = region
            dl, dt, dr, db = self.desk.rect
            clip = (max(l, dl), max(t, dt), min(r, dr), min(b, db))
            if clip[2] - clip[0] > 40 and clip[3] - clip[1] > 40:
                if getattr(self, "_animated_hits", 0) >= 2 and os.environ.get("SLIP_ANIMATED", "1") != "0":
                    # This page has not gone quiet twice running: it animates. Waiting the full
                    # ceiling each time only burns the clock (12-18 Krillion: ~3 s per act).
                    ceiling = min(ceiling, 450)
                res = await asyncio.to_thread(
                    pixel_settle.wait, clip, quiet_ms=quiet + 20,
                    idle_ms=(350 if long else int(os.environ.get("SLIP_BETWEEN_IDLE_MS", "200")) if between else 200),
                    ceiling_ms=max(ceiling, 600 if long else 0) or ceiling, interval_ms=0,
                    stop=self._overridden)
                self._last_settle = res
                self._animated_hits = (getattr(self, "_animated_hits", 0) + 1 if res.get("result") == "ceiling"
                                       else 0 if res.get("result") in ("settled", "idle") else getattr(self, "_animated_hits", 0))
                if res.get("result") != "error":
                    return
        await asyncio.to_thread(self.bus.wait_settled, quiet, ceiling, region)

    async def _wait_words(self, before: list[str], nothing_s: float, max_s: float = 2.5, same: int = 1) -> None:
        """Go on the moment the page's words have changed and read the same twice running (12-24: timers and pixels
        took 0.63 s of every act; a page usually answers in a tenth of that). nothing_s: when to believe that
        nothing will change. A page that is empty or shows a loading circle is not an answer yet."""
        t0, last, reads, how, alike = time.perf_counter(), None, 0, "ceiling", 0
        while (gone := time.perf_counter() - t0) < max_s and not self._overridden():
            now, reads = await asyncio.to_thread(self._viewport_text), reads + 1
            if now and now != before:
                alike = alike + 1 if now == last else 0
                if not_there_yet(before, now, gone):
                    alike = 0
                if alike >= same and not await asyncio.to_thread(_spinner_shown, self.root):
                    how = "settled"
                    break
                if gone > .6 and last and alike == 0 and not not_there_yet(before, now, gone) and len(set(now) ^ set(last)) <= 3:
                    how = "ceiling"                     # a clock or a counter on an otherwise finished page
                    break
            elif now and gone >= nothing_s:
                how = "idle"
                break
            last = now
            await asyncio.sleep(0.025)
        self._words_now = now if how in ("settled", "idle") else None          # read a moment ago: no need to read it again
        self._last_settle = {"result": how, "ms": round((time.perf_counter() - t0) * 1000, 1), "reads": reads, "words": True}

    async def _wait_page(self, before: list[str], max_s: float = 3.0) -> None:
        await self._wait_page_text(before, max_s)
        if os.environ.get("SLIP_WAIT_SPINNER", "1") == "0" or not self.root:
            return
        # 12-24 x.com/notifications: the page stood still with a loading circle where the list belongs, and the
        # model answered from the empty page. Chrome names such a circle a progress bar.
        t0 = time.perf_counter()
        while time.perf_counter() - t0 < 1.2 and not self._overridden():
            if not await asyncio.to_thread(_spinner_shown, self.root):
                break
            await asyncio.sleep(0.12)

    async def _wait_page_text(self, before: list[str], max_s: float = 3.0) -> None:
        """After Enter or a link in a browser, wait until the page's text has changed and then
        held still for a moment. Live: YouTube's results were still loading at the frame the
        model saw; it guessed a round-number point on the blank page and missed the video."""
        t0 = time.perf_counter()
        import pixel_settle
        if pixel_settle.enabled() and isinstance(self.desk, DisplayDesk):
            # Fast path (12-18 logs: this wait ran its full 3 s on YouTube, whose text never stops
            # changing). Navigation shows in the window title or the page text; then wait for
            # the pixels (video motion ignored) instead of for the text to hold still.
            import win32gui
            title0 = getattr(self, "_title_before", None)
            i = 0
            while time.perf_counter() - t0 < 1.5 and not self._overridden():
                await asyncio.sleep(0.1)
                i += 1
                try:
                    if title0 is not None and win32gui.GetWindowText(self.root) != title0:
                        break
                except Exception:
                    break
                if i % 3 == 0:
                    now = (await asyncio.to_thread(visible_text, self.root))[:80]
                    if now and now != before:
                        break
            try:
                l, t, r, b = win32gui.GetWindowRect(self.root)
                dl, dt, dr, db = self.desk.rect
                clip = (max(l, dl), max(t, dt), min(r, dr), min(b, db))
                animated = getattr(self, "_animated_hits", 0) >= 2 and os.environ.get("SLIP_ANIMATED", "1") != "0"
                res = await asyncio.to_thread(pixel_settle.wait, clip, quiet_ms=200, idle_ms=250,
                                              ceiling_ms=450 if animated else 1200, interval_ms=0, stop=self._overridden)
                self._animated_hits = (getattr(self, "_animated_hits", 0) + 1 if res.get("result") == "ceiling"
                                       else 0 if res.get("result") in ("settled", "idle") else getattr(self, "_animated_hits", 0))
                self._last_settle = {**res, "page_ms": round((time.perf_counter() - t0) * 1000)}
            except Exception:
                pass
            return
        last, still_since = None, None
        while time.perf_counter() - t0 < max_s and not self._overridden():
            now = (await asyncio.to_thread(visible_text, self.root))[:80]
            if now != before and now:
                if now == last:
                    if still_since and time.perf_counter() - still_since >= 0.35:
                        return
                else:
                    still_since = time.perf_counter()
            last = now
            await asyncio.sleep(0.15)

    async def _respond(self, call: Any, result: dict[str, Any]) -> None:
        self._open_call = None
        self._acting = False
        self._sent_at = time.perf_counter()
        # Long lists the model already has cost tokens on every later turn (night suite: the
        # messy folder used 122k tokens, mostly repeated control lists). Send them again
        # only when they changed.
        sent = getattr(self, "_last_sent", None)
        if sent is None:
            sent = self._last_sent = {}
        result = dict(result)
        if (os.environ.get("SLIP_TASK_MEMORY", "1") != "0"
                and _get(call, "name", "") in ("act", "draw_path", "draw_text", "progress", "wait", "watch")):
            memory = task_memory_snapshot(
                getattr(self, "_task_words", "") or getattr(self, "goal", ""),
                getattr(self, "done_steps", ()), getattr(self, "checklist", ()),
                result.get("drawn_so_far", ()), result.get("user_added", ""),
            )
            if memory:
                result["task_memory"] = memory
        act_actions = getattr(self, "_last_act_actions", ()) or ()
        self._last_act_actions = ()
        added = getattr(self, "_user_added", "")
        if added:
            self._user_added = ""
            result["user_added"] = (f"While you worked the user added: '{added}'. Include it in the task: "
                                    "carry on from where you are, do not start over.")
        hits = getattr(self, "_clicked_on", None)
        self._clicked_on = None
        canvas = False
        if os.environ.get("SLIP_CANVAS_NOTE", "1") != "0":
            canvas = bool(result.get("drawn_so_far"))
            if canvas:
                # Drawing canvas (12-18 Excalidraw): a click on empty canvas is the point, so the
                # "landed on no button or link" hint (and a 'landed on' that named the toolbar's
                # text) told the model its drawing had failed and it started over, three times.
                hits = None
                if result.get("drawn_so_far"):
                    result["drawing_note"] = ("Everything in drawn_so_far is ON the canvas now: it worked. "
                                              "Keep it and continue from where it ends; never start the "
                                              "drawing over or redraw something already listed there. "
                                              "Draw in reading order (first step first). To label a shape, "
                                              "double-click its middle and type, so the text sits inside it.")
        if hits and not str(result.get("status", "")).startswith("refused"):
            result["your_clicks_landed_on"] = hits
            if any(h.startswith(("empty area", "text '")) for h in hits):
                result["click_hint"] = ("A click landed on no button or link. Aim at the exact spot in the "
                                        "latest frame, or click a named control from visible_controls instead.")
        if (os.environ.get("SLIP_TARGET_SEEN", "1") != "0" and _get(call, "name", "") == "act"
                and result.get("screen_text_now")):
            # 12-19 bar: a 64 tile was on the board for ~28 s while the model kept pressing keys.
            # The page text shows it: say so the moment the target number is on screen.
            ask = self._ask_text()
            want = _target_number(ask)
            if want:
                txt = result["screen_text_now"]
                joined = " ".join(txt) if isinstance(txt, list) else str(txt)
                words = re.findall(r"\d+", joined)
                base = getattr(self, "_target_base", None)
                if not base or base[0] != ask:
                    # the page's own number (2048 in its title) does not count: only new ones
                    self._target_base = base = (ask, words.count(want))
                if words.count(want) > base[1]:
                    items = txt if isinstance(txt, list) else re.split(r"\s*\|\s*|\n", str(txt))
                    near_counter = any(str(it).strip() == want and any(
                        re.fullmatch(r"\s*(?:score|best|points|moves|level|time)\s*", str(x), re.I)
                        for x in items[max(0, i - 1):i]) for i, it in enumerate(items))
                    if re.search(r"\bscore\b", ask, re.I) or not near_counter:
                        result["target_on_screen"] = (f"{want} is on screen now: that looks like the goal. Check the "
                                                      "frame; if it is, call done now and stop pressing keys.")
                        self.log(f"[target] {want} is on screen")
                    else:
                        # 12-19 bar: the page text held only the SCORE (64); the tiles are drawn,
                        # not text. The model took the score for a 64 tile and said it was done.
                        result["target_note"] = (f"The '{want}' in screen_text is a score/counter, not what was "
                                                 "asked for. Read the board itself in the frame; only call done "
                                                 f"when you can see it there.")
                        self.log(f"[target] {want} in the text is a counter, not the target")
        if (os.environ.get("SLIP_BLIND_RESULT", "1") != "0" and _get(call, "name", "") == "act"
                and "visible_controls" in result and len(_app_controls(result.get("visible_controls"))) <= 2):
            # 12-19 Blender: no readable text, so every result said 'no visible text changed'
            # and 'screen text unchanged' while Shift+A had opened the Add menu; the model
            # believed nothing happened and pressed Esc / Shift+A again for minutes.
            result["text_changed"] = (
                "This app shows no readable text, so text checks cannot see anything here: judge the "
                "result ONLY from the frame. " + ("The frame CHANGED after this act: look at what is there now."
                                                  if getattr(self, "_last_changed", False)
                                                  else "The frame looks the same as before this act."))
            result.pop("screen_text_now", None)
            result.pop("text_cursor", None)
            result.pop("drawn_so_far", None)          # not a drawing canvas: typed text is not 'drawn'
            result.pop("drawing_note", None)
            if getattr(self, "_last_changed", False):
                result.pop("keys_no_effect", None)
                result.pop("click_check", None)
            try:
                import win32api
                cx, cy = win32api.GetCursorPos()
                bl, bt, br, bb = self.payload.bounds
                if bl <= cx < br and bt <= cy < bb:
                    # 12-19 Blender: after a click in the outliner the pointer stayed there and
                    # Shift+A opened the outliner's menu ('Failed to find Monkey').
                    result["pointer_now"] = (f"the mouse pointer is at ({round((cx - bl) * 1000 / (br - bl))}, "
                                             f"{round((cy - bt) * 1000 / (bb - bt))}): this app's shortcuts act on "
                                             "the area under it. Click (or point) in the right area first.")
            except Exception:
                pass
            if os.environ.get("SLIP_BLIND_OCR", "1") != "0" and getattr(self, "payload", None) is not None:
                # Read the frame's own text (Windows OCR, ~70 ms): Blender's outliner said
                # 'Cylinder' and '> Add Cylinder' while the model, seeing a cylinder hidden in
                # the cube, kept adding more (12-19).
                ocr_now = await asyncio.to_thread(_ocr_lines, self.payload.images[0])
                prev = getattr(self, "_ocr_prev", None)
                if ocr_now:
                    result["screen_text_now"] = {"read_by_ocr_from_the_frame": ocr_now[:90]}
                    if prev is not None:
                        came = [x for x in ocr_now if x not in prev][:20]
                        went = [x for x in prev if x not in ocr_now][:20]
                        if came or went:
                            result["text_changed"] = {"appeared": came, "disappeared": went,
                                                      "note": "read by OCR from the frame (may misspell)"}
                self._ocr_prev = ocr_now
        if getattr(self, "_progress_missing", False) and _get(call, "name", "") == "act":
            self._progress_missing = False
            result["progress_needed"] = ("Your act had no 'progress'. Look at the board in this frame and "
                                         "put what it shows of the goal in 'progress' on every act "
                                         "(the thing the goal counts); if it already meets the goal, call done.")
        if os.environ.get("SLIP_KEY_LIGHT", "1") != "0" and _get(call, "name", "") == "act":
            _ks = (_get(call, "args", None) or {}).get("steps") or []
            if (isinstance(_ks, list) and _ks and all(isinstance(x, dict) and str(x.get("op", "")).lower() == "key"
                                                      and str(x.get("keys") or "").strip().casefold() in _NAV_KEYS
                                                      for x in _ks)):
                # Arrow-key runs (a game): the control list does not change and only slows the
                # next decision; the frame and the text are what matter.
                result.pop("visible_controls", None)
        if (os.environ.get("SLIP_STALE_SUGGEST", "1") != "0" and _get(call, "name", "") == "act"
                and isinstance(result.get("visible_controls"), str)):
            _steps = (_get(call, "args", None) or {}).get("steps") or []
            _q, _sub = "", False
            for _st in _steps if isinstance(_steps, list) else []:
                if not isinstance(_st, dict):
                    continue
                if str(_st.get("op", "")).lower() == "type":
                    _q, _sub = str(_st.get("text") or ""), False
                elif (str(_st.get("op", "")).lower() == "key" and _q
                      and str(_st.get("keys") or "").strip().casefold() in ("enter", "return")):
                    _sub = True
            if _sub:
                _new, _n = drop_stale_suggestions(result["visible_controls"], _q)
                if _n:
                    result["visible_controls"] = _new
                    self.log(f"[suggest] hid {_n} search suggestion(s) left over after submitting {_q[:40]!r}")
        # The Live context is a sliding 8k window, so an old list can scroll out: send the
        # full lists again every few results even when unchanged.
        if (os.environ.get("SLIP_TOGGLE_NOTE", "1") != "0" and isinstance(result.get("visible_controls"), str)
                and isinstance(sent.get("visible_controls", getattr(self, "_intro_controls", None)), str)
                and not str(result.get("status", "")).startswith("refused")):
            flips = toggled_controls(sent.get("visible_controls", getattr(self, "_intro_controls", "")),
                                     result["visible_controls"])
            flips = [f for f in flips if toggle_matches_actions(f, act_actions)]
            if flips:
                result["toggled"] = ("; ".join(flips) + ". That is your last step taking effect. Pressing it "
                                     "again would undo it; call done if this was the goal.")
                self.log(f"[toggle] {result['toggled'][:160]}")
        self._respond_n = getattr(self, "_respond_n", 0) + 1
        fresh = self._respond_n % 6 == 0          # 16k window now (was 8k, every 4th)
        for key in ("visible_controls", "screen_text_now"):
            if key in result:
                value = result[key]
                if value and sent.get(key) == value and not fresh:
                    result[key] = "unchanged since your last result"
                elif (key == "visible_controls" and not fresh and isinstance(value, str) and sent.get(key)
                      and os.environ.get("SLIP_CONTROL_DIFF", "1") != "0"):
                    # Token trim (night 12-16): one changed name (a cart count) re-sent the whole
                    # 1.1k-char list every act. Send only what came and went when most is the same.
                    old_items = _control_items(sent[key])
                    new_items = _control_items(value)
                    added = [c for c in new_items if c not in set(old_items)]
                    gone = [c for c in old_items if c not in set(new_items)]
                    if new_items and len(added) + len(gone) <= max(6, len(new_items) // 3):
                        result[key] = {"same_as_before_except": {"new": added, "gone": gone}}
                    sent[key] = value
                else:
                    sent[key] = value
        if os.environ.get("SLIP_TOKEN_DETAIL"):
            sizes = {k: len(json.dumps(v, ensure_ascii=False)) for k, v in result.items()}
            self.log(f"[result-size] total={sum(sizes.values())} " + " ".join(
                f"{k}={n}" for k, n in sorted(sizes.items(), key=lambda kv: -kv[1])[:9]))
        if runlog.current() is not None:
            runlog.current().event("tool_result", id=_get(call, "id", ""), name=_get(call, "name", ""),
                                   response=result)
        await self.session.send_tool_response(function_responses=[
            {"id": _get(call, "id", ""), "name": _get(call, "name", ""), "response": result}])
        opened = getattr(self, "_open_call_at", None)
        self._open_call_at = None
        mic = getattr(self, "_mic", None)
        if opened is not None and mic is not None and os.environ.get("SLIP_REPLAY_SPEECH", "1") != "0":
            try:
                audio = mic.speech_between(opened, time.monotonic())
            except Exception:
                audio = None
            if audio:
                opened_pc = time.perf_counter() - (time.monotonic() - opened)
                asyncio.ensure_future(self._replay_speech(audio, opened_pc))

    async def _replay_speech(self, audio: bytes, opened_at: float) -> None:
        """Live ignores what the user says while one of its tool calls is open (12-19 test:
        'Close 2048 and the Back in Black tabs, and instead play Shoot to Thrill' - the second
        half came while the close call was open and was never heard). If no transcription of it
        has arrived shortly after the result went back, send that speech again."""
        await asyncio.sleep(1.5)
        if getattr(self, "_heard_at", -1e9) > opened_at:
            return                                       # Live transcribed something since: it heard it
        if getattr(self, "_open_call", None) is not None:
            return                                       # another call is open: it would be lost again
        self.log(f"[voice] re-sent {len(audio) / 32000:.1f}s of speech said while a tool call was open")
        step = 640
        for i in range(0, len(audio), step):
            await self.session.send_realtime_input(audio={"data": audio[i:i + step],
                                                          "mime_type": "audio/pcm;rate=16000"})
            await asyncio.sleep(0.01)

    # ------------------------------------------------------------------ one act call
    def _spawned_foreground(self) -> int | None:
        """The foreground window, if it is not the target and first appeared during this run
        (a dialog our own action opened, e.g. Windows' 'Open with' for an unknown file)."""
        import win32gui
        fg = win32gui.GetForegroundWindow()
        if not fg or fg == self.root:
            return None
        since = getattr(self, "_t0_ns", None)
        if since is None:
            return None
        # 12-18: this called the USER's terminal "a window your action opened" (its title
        # changes fire window events), told the model to press Escape, and Escape posted
        # WM_CLOSE to it: Claude Code was closed twice. A window counts only if it did not
        # exist when the run started AND it is the target app's or a system dialog.
        if not spawned_candidate(fg, self.root, getattr(self, "_pre_windows", None)):
            return None
        for e in self.bus.events(since):
            if e.kind != "window" or not e.hwnd:
                continue
            if e.hwnd == fg:
                return fg
            try:                                     # the window may be gone already
                if win32gui.IsWindow(e.hwnd) and win32gui.GetAncestor(e.hwnd, 2) == fg:
                    return fg
            except Exception:
                continue
        return None

    _BACK_KEYS = frozenset({"alt+left", "browser_back", "alt+up"})

    def _empty_click_blocked(self, actions: Sequence[ActionSpec]) -> str | None:
        """A click by x,y (no name) on empty page space of a link-rich page is a guess: refuse it
        and name the links nearest that point. Live 12-16 (YouTube 'sawadika'): four clicks at
        (300,250)/(300,200)/(250,180)/(300,160) all hit nothing; each came back 'advanced'.
        Canvas apps (few links: whiteboards, the chess board) are not affected."""
        clicks = [a for a in actions if a.op in ("click", "double") and not a.target_label and a.point]
        if not clicks or not self.root:
            return None
        try:
            obs, _ = self._observation()
            cands, _ = self._controls(obs)
        except Exception:
            return None
        links = [c for c in cands if str(c.label).startswith("Link:")]
        if len(links) < 8:
            return None
        from v2_agent import describe_point
        for a in clicks:
            hit = describe_point(a.point)
            if hit.startswith("empty area"):
                x, y = a.point
                near = sorted(links, key=lambda c: (c.center[0] - x) ** 2 + (c.center[1] - y) ** 2)[:5]
                names = "; ".join(str(c.label) for c in near)
                return (f"that x,y lands on empty space (no link, button or text), so nothing would happen. "
                        f"Click by name instead. Links nearest that point: {names}")
        return None

    def _sandbox_nav_pane_blocked(self, actions: Sequence[ActionSpec]) -> str | None:
        """Sandbox mode: the navigation pane (drives, This PC, pinned folders) is off limits.
        12-16: runs clicked Tree:This PC and pressed F2 on a drive; three 'administrator
        permission to rename this drive' prompts were left open (Windows stopped it there)."""
        if not getattr(self, "sandbox_root", None) or not self.root:
            return None
        for a in actions:
            lab = str(a.target_label or "")
            bad = lab if lab.startswith("Tree:") else a.end_label if (a.end_label or "").startswith("Tree:") else None
            if bad:
                return (f"{bad} is in Explorer's navigation pane, outside the task folder. Work only on "
                        "items in the file list; to move files, drop them on a folder in the file list.")
        first = actions[0] if actions else None
        if first is not None and first.op == "key" and (first.keys or "").replace(" ", "").lower() in (
                "f2", "delete", "del", "shift+delete", "ctrl+x"):
            # Only a first step acts on the focus as it is now; later keys follow earlier steps.
            if self._focus_kind() in (50023, 50024):          # Tree / TreeItem has the focus
                return ("The keyboard focus is in Explorer's navigation pane (a drive or pinned folder), "
                        "not the file list. Click an item in the file list first.")
        return None

    def _sandbox_back_blocked(self, actions: Sequence[ActionSpec]) -> str | None:
        """Refuse Back/Up navigation when Explorer is already at the sandbox root folder."""
        sandbox_root = getattr(self, "sandbox_root", None)
        if not sandbox_root or not self.root:
            return None
        nav = False
        for a in actions:
            if a.op == "key":
                k = "+".join(p.strip().lower() for p in (a.keys or "").split("+") if p.strip())
                if k in self._BACK_KEYS:
                    nav = True
                    break
            if a.op == "click" and a.target_label:
                clean = a.target_label.split(":", 1)[-1].strip().casefold()
                if clean in ("back", "up") or clean.startswith(("back to ", "up to ")):
                    nav = True
                    break
        if not nav:
            return None
        try:
            from v2_agent import explorer_paths
            paths = explorer_paths(self.root)
        except Exception:
            paths = None
        if not paths:
            return None
        root_norm = os.path.normcase(os.path.abspath(sandbox_root))
        if all(p and os.path.normcase(os.path.abspath(p)) == root_norm for p in paths):
            return ("Already at the root task folder; cannot navigate Back or Up further. "
                    "Stay here and act on items directly.")
        return None

    def _file_delete_blocked(self, actions: Sequence[ActionSpec]) -> bool:
        """True if any step sends Ctrl+D in Explorer (deletes selected files to Recycle Bin)."""
        if not self.root:
            return False
        has_ctrl_d = any(
            a.op == "key" and "+".join(p.strip().lower() for p in (a.keys or "").split("+") if p.strip()) in ("ctrl+d", "control+d")
            for a in actions
        )
        if not has_ctrl_d:
            return False
        try:
            import win32gui
            return win32gui.GetClassName(self.root) == "CabinetWClass"
        except Exception:
            return False

    async def draw_path(self, args: dict[str, Any]) -> dict[str, Any]:
        points = args.get("points")
        if not isinstance(points, list) or not 2 <= len(points) <= 128:
            return {"ok": False, "status": "bad_path", "reason": "draw_path needs 2-128 normalized [x,y] points."}
        return await self._execute_canvas_strokes([points], label=None)

    async def draw_text(self, args: dict[str, Any]) -> dict[str, Any]:
        from stroke_font import layout_text
        try:
            strokes = layout_text(str(args.get("text") or ""), int(args.get("x", -1)),
                                  int(args.get("y", -1)), int(args.get("height", 36)))
        except (TypeError, ValueError) as exc:
            return {"ok": False, "status": "bad_text", "reason": str(exc)}
        return await self._execute_canvas_strokes(strokes, label=str(args.get("text") or ""))

    async def _execute_canvas_strokes(self, normalized_strokes: Sequence[Sequence[Sequence[int]]],
                                      label: str | None) -> dict[str, Any]:
        """Run vector strokes through the existing Windows synthetic-pen backend."""
        if not self.payload or not isinstance(self.desk, DisplayDesk):
            return {"ok": False, "status": "refused", "reason": "Canvas drawing requires the Windows display runtime."}
        if not self.desk.execute:
            return {"ok": False, "status": "preview", "reason": "Preview only; no pen input was sent."}
        try:
            obs, _ = self._observation()
            _, listing = self._controls(obs)
            text_now = self._viewport_text()
        except Exception:
            listing, text_now = "", []
        if not (getattr(self, "_canvas_surface", False)
                or looks_like_canvas(self._window_title(), listing, text_now)):
            return {"ok": False, "status": "refused", "reason": "The active window is not identified as a drawing canvas."}
        if not self.root:
            return {"ok": False, "status": "refused", "reason": "No target window is pinned."}
        if getattr(self._ledger(), "tool", None) != "draw":
            return {"ok": False, "status": "refused",
                    "reason": "Select the Pencil/Brush/Freehand tool first using the normal act tool. "
                              "The pen stroke was not sent."}

        payload = self.payload
        image_w, image_h = payload.image_size
        if image_w < 2 or image_h < 2:
            return {"ok": False, "status": "bad_frame", "reason": "The latest frame has invalid dimensions."}
        frame_bounds = self._app_rect() or payload.bounds
        self.desk.frame_crop = frame_bounds
        try:
            import win32gui
            client_l, client_t, client_r, client_b = win32gui.GetClientRect(self.root)
            client_l, client_t = win32gui.ClientToScreen(self.root, (client_l, client_t))
            client_r, client_b = win32gui.ClientToScreen(self.root, (client_r, client_b))
        except Exception as exc:
            return {"ok": False, "status": "refused", "reason": f"Cannot verify target client area: {exc}"}

        screen_strokes: list[list[tuple[int, int]]] = []
        total_length = 0.0
        for raw in normalized_strokes:
            if not isinstance(raw, (list, tuple)) or not 2 <= len(raw) <= 128:
                return {"ok": False, "status": "bad_path", "reason": "Every stroke needs 2-128 points."}
            mapped: list[tuple[int, int]] = []
            for pair in raw:
                if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                    return {"ok": False, "status": "bad_path", "reason": "Each point must be an [x,y] pair."}
                x, y = pair
                if (not isinstance(x, (int, float)) or isinstance(x, bool)
                        or not isinstance(y, (int, float)) or isinstance(y, bool)
                        or not (0 <= x <= 1000 and 0 <= y <= 1000)):
                    return {"ok": False, "status": "bad_path", "reason": "Point coordinates must be in 0..1000."}
                image_point = (int(round(float(x) * (image_w - 1) / 1000)),
                               int(round(float(y) * (image_h - 1) / 1000)))
                if getattr(payload, "arm", "") == "stitched_atlas":
                    point = map_atlas_point_to_screen(image_point, payload.tile_map)
                else:
                    point = map_image_point_to_screen(image_point, (image_w, image_h), payload.bounds)
                if point is None:
                    return {"ok": False, "status": "bad_path", "reason": "A point does not map to the visible canvas."}
                sx, sy = int(point[0]), int(point[1])
                if not (client_l <= sx < client_r and client_t <= sy < client_b
                        and self.desk.rect[0] <= sx < self.desk.rect[2]
                        and self.desk.rect[1] <= sy < self.desk.rect[3]):
                    return {"ok": False, "status": "refused", "reason": "The stroke would leave the target window."}
                refusal = self.desk.window_refusal((sx, sy))
                if refusal:
                    return {"ok": False, "status": "refused", "reason": refusal}
                mapped.append((sx, sy))
            for a, b in zip(mapped, mapped[1:]):
                total_length += ((b[0] - a[0]) ** 2 + (b[1] - a[1]) ** 2) ** 0.5
            if len(mapped) >= 2:
                screen_strokes.append(mapped)
        if not screen_strokes or total_length < 2 or total_length > 12000:
            return {"ok": False, "status": "bad_path", "reason": "Total stroke length must be 2-12000 pixels."}

        # Interpolate each segment so the pen backend receives a continuous, dense path.
        dense_strokes: list[list[tuple[int, int]]] = []
        for stroke in screen_strokes:
            dense = [stroke[0]]
            for a, b in zip(stroke, stroke[1:]):
                distance = ((b[0] - a[0]) ** 2 + (b[1] - a[1]) ** 2) ** 0.5
                steps = max(1, int(math.ceil(distance / 8.0)))
                dense.extend((int(round(a[0] + (b[0] - a[0]) * i / steps)),
                              int(round(a[1] + (b[1] - a[1]) * i / steps))
                              ) for i in range(1, steps + 1))
            dense_strokes.append(dense)
        if sum(len(s) for s in dense_strokes) > 2400:
            return {"ok": False, "status": "bad_path", "reason": "The requested path is too dense; split it into shorter strokes."}

        before = await asyncio.to_thread(self.desk.frame)
        import threading
        import ink
        stop = threading.Event()

        def check(point: tuple[int, int]) -> None:
            if self._overridden():
                raise InterruptedError("User took over during the stroke.")
            refusal = self.desk.window_refusal(point)
            if refusal:
                raise InterruptedError(refusal)
            if not (client_l <= point[0] < client_r and client_t <= point[1] < client_b):
                raise InterruptedError("Stroke left the target client area.")

        interrupted = ""
        completed = 0
        try:
            for stroke in dense_strokes:
                await asyncio.to_thread(ink.draw, stroke, check, stop)
                completed += 1
        except Exception as exc:
            interrupted = str(exc)[:240]

        await self._settle()
        await self.send_frame()
        after = self.payload.images[0]
        try:
            from PIL import Image
            import io
            before_pixels = np.asarray(Image.open(io.BytesIO(before)).convert("RGB"))
            after_pixels = np.asarray(Image.open(io.BytesIO(after)).convert("RGB"))
            local_strokes = [[(x - frame_bounds[0], y - frame_bounds[1]) for x, y in path]
                             for path in dense_strokes[:completed]]
            coverage = [ink.coverage(before_pixels, after_pixels, path) for path in local_strokes]
        except Exception as exc:
            coverage = []
            interrupted = interrupted or f"Could not verify the rendered stroke: {exc}"
        verified_paths = [path for path, score in zip(screen_strokes[:completed], coverage) if score >= 0.12]
        verified_count = len(verified_paths)
        drawn_ok = completed == len(screen_strokes) and verified_count == len(screen_strokes)
        if verified_paths:
            self._ledger().record_freehand(
                verified_paths, frame_bounds, label if drawn_ok else None
            )
        drawn = self._ledger().summary()
        if verified_count:
            descriptor = (f"drawn text {label!r}" if drawn_ok and label
                          else f"drew {verified_count} verified freehand stroke(s)")
            self.done_steps.append(descriptor)
            self._acted_since_verify = True
        status = "halted" if self._overridden() else ("advanced" if drawn_ok else "no_ink")
        reason = interrupted
        if not reason and not drawn_ok:
            reason = (f"Only {verified_count} of {len(screen_strokes)} requested strokes were verified."
                      if verified_count else "No visible ink was detected along the requested path.")
        return {
            "ok": drawn_ok,
            "status": status,
            "strokes": len(screen_strokes),
            "strokes_sent": completed,
            "strokes_verified": verified_count,
            "coverage": [round(value, 3) for value in coverage],
            "reason": reason,
            "screen": "Fresh frame captured after drawing; inspect it before the next stroke.",
            "drawn_so_far": drawn,
        }

    async def handle_act(self, call: Any, early: bool = False) -> tuple[dict[str, Any], str]:
        assert self.payload is not None
        if (getattr(self, "_wake_word_enabled", False)
                and (not getattr(self, "_wake_armed", False)
                     or time.monotonic() > getattr(self, "_wake_expires_at", 0.0))):
            self._wake_armed = False
            return ({"ok": False, "status": "wake_word_required",
                     "message": "Wake-name mode is armed only after the user says Nyx, Cortana or Alice. "
                                "Do not perform any desktop action yet.", **self._anchor()},
                    "waiting for wake name")
        et = getattr(self, "_early_task", None)
        if not early and et is not None and not et.done():
            # The model's first step waits for the open started while the user talked.
            try:
                await asyncio.wait_for(asyncio.shield(et), 4.0)
            except Exception:
                pass
        while getattr(self, "_hold_since", None) is not None:
            # The user started talking: wait for their words before the next step.
            if time.perf_counter() - self._hold_since > 3.0:
                self._hold_since = None          # noise, no words came
                break
            await asyncio.sleep(0.05)
        mic = getattr(self, "_mic", None)
        if (mic is not None and os.environ.get("SLIP_TYPE_AFTER_SPEECH", "1") != "0"
                and not early
                and getattr(getattr(mic, "detector", None), "_speaking", False)
                and any(isinstance(st, dict) and str(st.get("op", "")).lower() == "type"
                        and str(st.get("text") or "").strip()
                        for st in (normalize_step(x) for x in ((_get(call, "args", None) or {}).get("steps") or [])))):
            # Live 12-17 (voice form): typing chosen while the user was still talking was made up
            # ("John Doe", "Canada"). Clicks may run early; text waits for the user's words.
            t_wait = time.perf_counter()
            while mic.detector._speaking and time.perf_counter() - t_wait < 10.0:
                await asyncio.sleep(0.05)
            await asyncio.sleep(0.9)                 # the transcript lands just after speech ends
            self.log("[voice] typing held: the user was still talking")
            return {"ok": False, "status": "user_was_speaking",
                    "message": ("Nothing ran: the user was still talking when you chose that text. Never make "
                                "up values. Use exactly what they said (latest transcript); if they did not "
                                "give a value, ask for it."), **self._anchor()}, "typing held (user speaking)"
        self._consecutive_waits = 0
        self._said_since_act = ""
        from perms import bypass as _bypass
        free = _bypass()                    # the user's bypass mode: ordinary steps are never refused
        if not free and self.root and any(a.op == "key" and (a.keys or "").replace(" ", "").lower() == "alt+f4" for a in actions_raw_peek(call)):
            import win32gui
            if win32gui.GetClassName(self.root) in ("Chrome_WidgetWin_1", "MozillaWindowClass") and not re.search(
                    r"\b(close|quit|exit)\b.*\b(chrome|browser|firefox|edge|window)\b", self.goal or "", re.I):
                return {"ok": False, "status": "refused_before_input",
                        "message": "alt+f4 closes the WHOLE browser window with all its tabs. To close one tab, "
                                   "switch to it and press ctrl+w.", **self._anchor()}, "alt+f4 refused"
        if self.desk.execute:
            handed = await self.human_check_handoff()
            if handed is not None:
                return handed, "human check"
        import win32gui
        if self.root and self.desk.execute and win32gui.IsWindow(self.root) and win32gui.IsIconic(self.root):
            win32gui.ShowWindow(self.root, 9)               # the model minimized its own window
            await self._settle(long=True)
            await self.send_frame()
        self._cell_refusal = None
        actions = parse_tool_call_to_actions(self._cells_to_points(call), self.payload)
        canvas_steps_deferred = 0
        if getattr(self, "_canvas_surface", False) or looks_like_canvas(self._window_title()):
            actions, canvas_steps_deferred = limit_canvas_batch(actions, self._ledger().tool)
            if canvas_steps_deferred:
                self.log(f"[canvas] deferred {canvas_steps_deferred} batched step(s) until the next fresh frame")
        if self._cell_refusal:
            return {"ok": False, "status": "refused_before_input", "reason": self._cell_refusal, **self._anchor()}, "cell refused"
        if (os.environ.get("SLIP_KEEP_TAB", "1") != "0" and self.root and self.desk.execute
                and any(a.op == "type" for a in actions)):
            # Address-bar navigation on a real page opens a NEW tab instead of replacing the
            # page the user is on (live 12-19: 'skip the ad and open the game 2048' typed
            # play2048.co with ctrl+l over the YouTube tab). General: any site, game or search.
            try:
                _cls_now = win32gui.GetClassName(self.root)
                _title_now = win32gui.GetWindowText(self.root)
            except Exception:
                _cls_now, _title_now = "", ""
            if _cls_now in ("Chrome_WidgetWin_1", "MozillaWindowClass"):
                _tw = getattr(self, "_task_words", None) or ""
                _goal_now = " ".join([str(self.goal or "")]
                                     + ([_tw] if isinstance(_tw, str) else [str(w) for w in _tw]))
                _caret = None
                if not is_new_tab_title(_title_now) and not _IN_PLACE_TAB.search(_goal_now):
                    if not any((a.op == "key" and (a.keys or "").strip().casefold() in _BAR_KEYS)
                               or _is_bar_click(a) or _is_bar_label(getattr(a, "target_label", ""))
                               for a in actions):
                        _caret = await asyncio.to_thread(self._caret_field)
                actions, _kept = keep_current_tab(actions, goal=_goal_now, title=_title_now,
                                                  caret_field=_caret)
                if _kept:
                    self.log("[tab] opened in a new tab instead of replacing the current page "
                             "(address bar -> ctrl+t)")
        if os.environ.get("SLIP_TAB_SPAM", "1") != "0" and self.root and self.desk.execute:
            # Opening the same site in yet another new tab (live 12-19: it opened YouTube 4 times
            # in a row after "Do a research on Google", changing https://youtube.com -> youtube.com
            # -> bare ctrl+t to get around the exact-repeat guard).
            _newtab = any(a.op == "key" and (a.keys or "").strip().casefold() in ("ctrl+t", "ctrl+n")
                          for a in actions)
            _hosts = [h for a in actions if a.op == "type" for h in (site_host(a.text),) if h]
            _opened = getattr(self, "_opened_hosts", set())
            if _newtab and _hosts:
                if any(h in _opened for h in _hosts):
                    return {"ok": False, "status": "repeat_refused",
                            "message": (f"You already opened {_hosts[0]!r} in a new tab during this task. "
                                        "Do NOT open another tab for it: wait for the page to load, use the "
                                        "current tab, click a result, or call done."),
                            "screen_text_now": self._viewport_text(), **self._anchor()}, "duplicate site tab refused"
                _opened.update(_hosts)
                self._opened_hosts = _opened
            elif _newtab and not _hosts:
                self._new_tabs = getattr(self, "_new_tabs", 0) + 1
                if self._new_tabs >= 3:
                    return {"ok": False, "status": "repeat_refused",
                            "message": ("You have opened 3 new tabs in this task. Stop opening tabs: use the "
                                        "tab that is already open, or call done."),
                            "screen_text_now": self._viewport_text(), **self._anchor()}, "too many new tabs"
        prev_typed = getattr(self, "_pending_typed", "").strip()
        actions, dropped_dup = dedupe_pending_typing(actions, prev_typed)
        if dropped_dup:
            self.log("[type] dropped repeated typing: the same text is already waiting in the field")
            if not actions:
                return {"ok": False, "status": "already_typed",
                        "message": (f"That text ({prev_typed[:60]!r}) is already typed and waiting in the "
                                    "field. Do NOT type it again: press Enter to submit it."),
                        **self._anchor()}, "already typed"
            self._last_submitted_text = prev_typed.casefold()
            self._last_submitted_at = time.perf_counter()
        if not (free and not getattr(self, "sandbox_root", None)) and self._file_delete_blocked(actions):
            return {"ok": False, "status": "refused_before_input",
                    "reason": "Ctrl+D deletes files in File Explorer. Nothing ran; replan without it.",
                    **self._anchor()}, "file deletion blocked"
        skipped_filled: list[str] = []
        if os.environ.get("SLIP_SKIP_FILLED", "1") != "0" and self.root and self.desk.execute:
            actions, skipped_filled = self._skip_filled(list(actions))
            if skipped_filled:
                self.log(f"[filled] skipped, already holds: {', '.join(skipped_filled)}")
                self._skip_note = ", ".join(skipped_filled)
            if skipped_filled and not actions:
                return {"ok": True, "status": "already_filled",
                        "message": f"These fields already hold exactly that text: {', '.join(skipped_filled)}. "
                                   "Nothing was typed. Do NOT fill them again: go on with the fields and "
                                   "steps that are still left.", **self._anchor()}, "already filled"
        if os.environ.get("SLIP_DIRECT_PICK", "1") != "0" and self.root:
            # Dropdown picks go through UI Automation (pick.py), not clicks in a popup.
            import pick as _pick
            picked, kept, i = [], [], 0
            acts = list(actions)
            left_open = getattr(self, "_open_cmb", None)     # the last act ended on this open list
            if acts and not (acts[0].op == "click" and str(acts[0].target_label or "").lower().startswith(("item:", "cmb:"))):
                try:
                    shut = await asyncio.to_thread(_pick.close_open, self.root)
                except Exception:
                    shut = []
                if shut:
                    self.log(f"[pick] closed open list(s) {shut} before acting")
                    self._open_cmb = None
            while i < len(acts):
                a = acts[i]
                lab = str(a.target_label or "")
                nxt = acts[i + 1] if i + 1 < len(acts) else None
                combo = option = None
                used = 1
                if os.environ.get("SLIP_PICK_TYPED", "1") != "0":
                    # 12-23 web-form: 'ctrl+a' before the typed choice, or the choice typed one act after
                    # the list was opened, went past the direct pick and left the field empty.
                    names = lab[4:] if a.op == "click" and lab.lower().startswith("cmb:") else left_open if i == 0 else None
                    j = i + 1 if a.op == "click" else i
                    while names and j < len(acts) and acts[j].op == "key" and (acts[j].keys or "").strip().lower() in (
                            "ctrl+a", "backspace", "delete"):
                        j += 1
                    said = (acts[j].text or "").strip() if names and j < len(acts) and acts[j].op == "type" else ""
                    if said and not (a.op == "click" and j == i + 1):   # click then type is handled below
                        # Chrome lists a dropdown's options only while it is open, so asking which list
                        # holds this one mostly said none: select_option opens it and looks.
                        if not await asyncio.to_thread(self._cmb_editable, names):
                            combo, option, used = names, said, j + 1 - i
                if combo:
                    pass
                elif a.op == "click" and lab.lower().startswith("cmb:") and nxt is not None:
                    nl = str(nxt.target_label or "")
                    if nxt.op == "click" and nl.lower().startswith("item:"):
                        combo, option, used = lab[4:], nl[5:], 2
                    elif (nxt.op == "type" and (nxt.text or "").strip()
                          and os.environ.get("SLIP_PICK_TYPED", "1") != "0"):
                        # 12-19 web-form: click the dropdown, type 'United Kingdom', click the
                        # checkbox: typing only highlighted the option and the click closed the
                        # list without it. Typed text that names one of THIS list's options is a pick.
                        if not await asyncio.to_thread(self._cmb_editable, lab[4:]):
                            combo, option, used = lab[4:], nxt.text.strip(), 2
                    elif nxt.op == "key" and re.fullmatch(r"\d{1,3}", (nxt.keys or "").strip()):
                        # 12-23 cart: quantity opened, key '3', on to the next field: the 3 was never confirmed.
                        combo, option, used = lab[4:], nxt.keys.strip(), 2
                elif a.op == "click" and lab.lower().startswith("item:") and getattr(self, "_open_cmb", None):
                    combo, option = self._open_cmb, lab[5:]
                elif a.op == "click" and lab.lower().startswith("item:") and "\u2026" not in lab:
                    try:
                        combo = await asyncio.to_thread(_pick.combo_with_option, self.root, lab[5:])
                    except Exception:
                        combo = None
                    option = lab[5:] if combo else None
                if combo and option and "\u2026" not in option:
                    try:
                        ok, now = await asyncio.to_thread(_pick.select_option, self.root, combo, option)
                    except Exception:
                        ok, now = False, ""
                    if ok:
                        picked.append(f'{combo} = "{now}"')
                        i += used
                        if (used >= 2 or a.op != "click") and i < len(acts) and acts[i].op == "key" and (acts[i].keys or "").lower() in ("enter", "return", "tab"):
                            i += 1                            # the enter that would have confirmed it
                        self._open_cmb = None
                        continue
                    self.log(f"[pick] direct pick failed: {combo} -> {option!r} (now {now!r}); falling back to clicks")
                kept.append(a)
                i += 1
            if picked:
                actions = tuple(kept)
                self.log(f"[pick] selected directly: {picked}")
                self._picked_note = "; ".join(picked)
                if not actions:
                    note = self._picked_note
                    self._picked_note = None
                    now_ = self._viewport_text()
                    self._forms().note_pick(note)
                    self._pages().look(now_)
                    return {"ok": True, "status": "advanced", "picked": note,
                            **self._saves().after(str(self.goal or ""), (), note, (), now_, getattr(self, "_last_listing", "")),
                            "screen_text_now": now_}, f"pick {note}"
            last = actions[-1] if actions else None
            self._open_cmb = (str(last.target_label)[4:] if last is not None and last.op == "click"
                              and str(last.target_label or "").lower().startswith("cmb:") else None)
        if os.environ.get("SLIP_BLIND_PICK", "1") != "0":
            # Live 12-17 (resume-apply, voice form): click a dropdown, then 'down', 'enter' in the
            # same act picked the first option ("0-1", blank country). Choosing without seeing the
            # list is a guess: open it, drop the blind keys, let the model click the option by name.
            kept, dropped, after_cmb = [], [], None
            for a in actions:
                if a.op in ("click", "double") and str(a.target_label or "").lower().startswith("cmb:"):
                    if resolve_on() and await asyncio.to_thread(self._cmb_editable, str(a.target_label)[4:]):
                        # A search box (editable combo, 12-18 YouTube): its suggestion list is
                        # not a choice to make, and typing into it is the point. Keep the steps.
                        after_cmb = None
                        kept.append(a)
                        continue
                    after_cmb = str(a.target_label)
                    kept.append(a)
                    continue
                k = (a.keys or "").strip().lower() if a.op == "key" else ""
                if after_cmb and not dropped and (a.op in ("click", "double", "type", "drag", "right")) and not \
                        str(a.target_label or "").lower().startswith("item:"):
                    # The list is open over the page: a click meant for the next field lands on an
                    # option instead (fix10: "2-3"). Stop at the open list.
                    dropped.append(f"{a.op} {a.target_label or ''}".strip())
                    break
                if after_cmb and k in ("down", "up", "enter", "return", "home", "end", "pagedown", "pageup", "space"):
                    dropped.append(k)
                    continue
                if after_cmb and dropped:
                    break                         # the list is open: stop here, the rest waits
                after_cmb = None
                kept.append(a)
            if dropped:
                actions = tuple(kept)
                self._skip_note = None
                self._blind_note = (f"{after_cmb} is open now; these steps were NOT run ({', '.join(dropped)}): "
                                    "a blind pick or a click on the open list would choose the wrong option. Click the option you want by its name "
                                    "(Item:...), then do the remaining steps.")
                self.log(f"[pick] dropped blind keys after {after_cmb}: {dropped}")
        if os.environ.get("SLIP_OMNIBOX_EXACT", "1") != "0" and any(a.op == "type" for a in actions):
            # 12-18 Krillion: 'krillion' + Enter in Chrome's address bar went to krillion.gg: the
            # bar fills in the rest of a known site (selected), and Enter takes it. Delete first
            # removes that filled-in part; with nothing filled in it does nothing.
            into_bar = False
            out = []
            for i, a in enumerate(actions):
                k = (a.keys or "").strip().casefold() if a.op == "key" else ""
                if a.op in ("click", "double"):
                    into_bar = str(a.target_label or "").casefold() in ("edit:address and search bar",)
                elif k in ("ctrl+l", "alt+d", "f6", "ctrl+t"):
                    into_bar = True
                out.append(a)
                nxt = actions[i + 1] if i + 1 < len(actions) else None
                if (a.op == "type" and nxt is not None and nxt.op == "key"
                        and (nxt.keys or "").strip().casefold() in ("enter", "return")):
                    bar = into_bar
                    if not bar and i == 0:
                        caret = await asyncio.to_thread(self._caret_field)
                        bar = bool(caret) and caret.casefold().startswith("address and search bar")
                    if (not bar and not any(b.op in ("click", "double") for b in actions[:i])
                            and os.environ.get("SLIP_URL_TO_BAR", "1") != "0"
                            and re.fullmatch(r"(?:https?://)\S+|(?:www\.)?[\w-]+(?:\.[a-z]{2,})+(?:/\S*)?",
                                             (a.text or "").strip(), re.I)
                            and self.root and __import__("win32gui").GetClassName(self.root) == "Chrome_WidgetWin_1"):
                        # A web address typed with the cursor still in the page (12-18 bar run: it
                        # went into outlet-pc's own search box, which searched for the address).
                        # On a real page, use a new tab instead of replacing the user's tab.
                        _key = "ctrl+l"
                        if os.environ.get("SLIP_KEEP_TAB", "1") != "0":
                            _goal_now = " ".join([str(self.goal or "")]
                                                 + [str(w) for w in (getattr(self, "_task_words", None) or [])])
                            if (not is_new_tab_title(win32gui.GetWindowText(self.root))
                                    and not _IN_PLACE_TAB.search(_goal_now)):
                                _key = "ctrl+t"
                                self.log("[tab] opened in a new tab instead of replacing the current page "
                                         "(address bar -> ctrl+t)")
                                _h = site_host(a.text)
                                if _h:
                                    self._opened_hosts = getattr(self, "_opened_hosts", set()) | {_h}
                        out.insert(len(out) - 1, ActionSpec(op="key", keys=_key))
                        bar = True
                        self.log(f"[omnibox] {a.text!r} sent to the address bar ({_key}) instead of the page")
                    if bar:
                        out.append(ActionSpec(op="key", keys="delete"))
            if len(out) != len(actions):
                actions = tuple(out)
        typed_in_bar = False
        if any(a.op == "type" and (a.text or "").strip() for a in actions):
            _ft = next((i for i, a in enumerate(actions) if a.op == "type" and (a.text or "").strip()), None)
            if _ft is not None:
                _before = actions[:_ft]
                _k = lambda a: (a.keys or "").strip().casefold() if a.op == "key" else ""
                typed_in_bar = (
                    any(_k(a) in ("ctrl+l", "alt+d", "f6", "ctrl+k", "ctrl+e", "ctrl+t") for a in _before)
                    or any(a.op in ("click", "double") and _is_bar_label(getattr(a, "target_label", ""))
                           for a in _before)
                    or _is_bar_label(getattr(actions[_ft], "target_label", "")))
                if not typed_in_bar and not any(a.op in ("click", "double") for a in _before):
                    try:
                        _cf = await asyncio.to_thread(self._caret_field)
                    except Exception:
                        _cf = None
                    typed_in_bar = bool(_cf) and _cf.casefold().startswith("address and search bar")
        cap = int(os.environ.get("SLIP_SCROLL_CAP", "5") or 0)
        if cap and any(a.op == "scroll" and abs(a.scroll_delta or 0) > cap for a in actions):
            # 12-18 YouTube: one 15-notch scroll jumped past the comments. Look, then go on.
            import dataclasses as _dc
            actions = tuple(_dc.replace(a, scroll_delta=cap if a.scroll_delta > 0 else -cap)
                            if a.op == "scroll" and abs(a.scroll_delta or 0) > cap else a for a in actions)
        arr = getattr(self, "_arrivals", None) or {}
        left = arr.get("_left") or {}
        if left and os.environ.get("SLIP_ARRIVAL_NOTE", "1") != "0":
            for a in actions:
                if a.op == "type":
                    h = re.sub(r"^(?:https?://)?(?:www\.)?", "", (a.text or "").strip().casefold()).split("/")[0]
                    n_, went = left.get(h, (0, ""))
                    if n_ >= 2:
                        here = _bar_host(await asyncio.to_thread(self._viewport_text)) == went
                        where = ("You are ON it right now, in this tab" if here else
                                 f"Switch to the tab showing {went} (ctrl+tab)")
                        page = " | ".join(await asyncio.to_thread(self._viewport_text))[:2000] if here else ""
                        return {"ok": False, "status": "refused_before_input",
                                "reason": f"nothing ran: you already went from {h} to {went} {n_} times. That click "
                                          f"WORKS and {went} is the page it leads to. {where}: read it (scroll or "
                                          "find) and answer from it; do not open this site again.",
                                **self._anchor(),
                                **({"page_text": page,
                                    "next": "This page is the one the goal means, whatever it looks like. Answer "
                                            "the goal from page_text and the frame now with done(summary)."}
                                   if page else {})}, "reopen loop refused"
        letter_keys = [a for a in actions if a.op == "key" and re.fullmatch(r"[a-z]", (a.keys or "").strip().casefold())]
        typed = [a for a in actions if a.op == "type"
                 and re.fullmatch(r"[A-Za-z0-9]{1,20}", (a.text or "").replace(" ", "").strip())
                 and re.fullmatch(r"[A-Za-z0-9]+|(?:[A-Za-z0-9] )+[A-Za-z0-9]", (a.text or "").strip())]
        clicks_field = any(a.op in ("click", "double") and str(a.target_label or "").startswith(("Edit:", "Cmb:", "Doc:"))
                           for a in actions)
        if (typed or len(letter_keys) >= 2) and not clicks_field and self.root \
                and os.environ.get("SLIP_KEYBOARD_PAGE", "1") != "0":
            caret = await asyncio.to_thread(self._caret_field)
            if caret and len(letter_keys) >= 2 and not typed:
                # 12-18 Wordle: a sign-in box popped up and took the cursor; the guess's letter
                # keys went into its Email field.
                return {"ok": False, "status": "refused_before_input",
                        "reason": f"the text cursor is in {caret!r} (the page put it there), so these letter keys "
                                  "would type into it. Close or leave that box first (Escape or its Close/X), "
                                  "then press the keys.", **self._anchor()}, "letter keys refused (cursor in a field)"
            if typed and not caret:
                obs_k, _ = self._observation()
                cands_k, _ = self._controls(obs_k)
                keyish = sum(1 for c in cands_k if re.fullmatch(r"(?:add |key |letter )?[a-z]",
                                                               str(c.label).split(":", 1)[-1].strip().casefold()))
                if keyish >= 15:
                    # An on-screen letter keyboard and no text box: the page reads key presses
                    # (12-18 Wordle: 'type TREAD' was refused 5 times; the letters ARE the input).
                    out = []
                    for a in actions:
                        if a in typed:
                            out += [ActionSpec(op="key", keys=ch.lower()) for ch in a.text.replace(" ", "")]
                        else:
                            out.append(a)
                    actions = tuple(out[:24])
                    self.log(f"[keys] typed text sent as key presses (on-screen keyboard, no text box)")
        if os.environ.get("SLIP_VK_TYPING", "1") != "0" and any(a.op == "type" for a in actions):
            try:
                _named = _app_controls(self._controls(self._observation()[0])[1])
                self.desk.vk_typing = len(_named) <= 2
                if self.desk.vk_typing:
                    self.log("[type] app shows no readable controls: typing with real key presses")
            except Exception:
                self.desk.vk_typing = False
        if _nav_only(actions) and os.environ.get("SLIP_SELF_PROGRESS", "1") != "0":
            ask_p = self._ask_text()
            want_p = _target_number(ask_p)
            prog = str((_get(call, "args", None) or {}).get("progress") or "").strip()
            if want_p and prog:
                got = _progress_number(prog, ask_p)
                self.log(f"[progress] {prog[:60]} (goal {want_p})")
                if got is not None and got >= int(want_p):
                    return {"ok": False, "status": "refused_before_input",
                            "reason": (f"you reported '{prog[:60]}' and the goal is {want_p}: it is reached. "
                                       "Stop pressing keys and call done now with what you reached."),
                            **self._anchor()}, "goal reached by its own report"
            elif want_p:
                self._progress_missing = True
        if _nav_only(actions) and os.environ.get("SLIP_GOAL_WATCH", "0") != "0":
            import end_check as _ecw
            ask_w = self._ask_text()
            seen = getattr(self, "_goal_reached", None)
            if seen and seen == ask_w:
                # The watcher saw the goal on the board (12-19: it reached 128 for a goal of 64
                # and kept pressing keys).
                self.log("[watch] refused more moves: the goal is already on screen")
                return {"ok": False, "status": "refused_before_input",
                        "reason": "the goal is already reached on screen (a separate check of the frame "
                                  "says so). Stop pressing keys: call done now with what you reached.",
                        **self._anchor()}, "goal already reached"
            wt = getattr(self, "_watch_task", None)
            if _ecw.watch_enabled(ask_w) and (wt is None or wt.done()) and self.payload is not None:
                frame_w = self.payload.images[0]

                async def _watch(ask=ask_w, fr=frame_w) -> None:
                    t0 = time.perf_counter()
                    ok = await _ecw.goal_seen(ask, fr)
                    self.log(f"[watch] goal on screen: {ok} ({(time.perf_counter() - t0) * 1000:.0f}ms)")
                    if ok and self._ask_text() == ask:
                        self._goal_reached = ask
                self._watch_task = asyncio.ensure_future(_watch())
        if os.environ.get("SLIP_RESTART_GUARD", "1") != "0" and any(
                a.op == "key" and len((a.keys or "").strip()) == 1 and (a.keys or "").strip().isalpha()
                for a in actions):
            letters = {(a.keys or "").strip().casefold() for a in actions
                       if a.op == "key" and len((a.keys or "").strip()) == 1}
            seen_txt: list[str] = []
            try:
                _lst = self._controls(self._observation()[0])[1]
                seen_txt = [str(x) for x in _lst] if isinstance(_lst, (list, tuple)) else str(_lst).splitlines()
            except Exception:
                pass
            hot = [t for t in seen_txt if _RESTART_LABEL.search(t)
                   and any(re.search(rf"(?<![A-Za-z]){re.escape(L)}(?![A-Za-z])", t, re.I) for L in letters)]
            asked = " ".join([str(self.goal or "")] + list(self.heard[-2:] if getattr(self, "heard", None) else []))
            if hot and not _RESTART_ASK.search(asked):
                # 12-19 bar: it pressed 'r' twice, the page's shortcut for 'N or R New Game'.
                return {"ok": False, "status": "refused_before_input",
                        "reason": (f"that key is this page's restart shortcut ('{hot[0][:60]}') and the user did "
                                   "not ask to start over. Keep playing with the move keys."),
                        **self._anchor()}, "restart key refused (not asked)"
        if os.environ.get("SLIP_RESTART_GUARD", "1") != "0" and any(
                a.op in ("click", "double") and _RESTART_LABEL.search(str(a.target_label or ""))
                for a in actions):
            asked = " ".join([str(self.goal or "")] + list(self.heard[-2:] if getattr(self, "heard", None) else []))
            if not _RESTART_ASK.search(asked):
                # 12-19 bar: stuck for one move, it clicked 'New Game' mid-run twice (the board was
                # not over). Starting over throws away the user's progress: only when asked.
                return {"ok": False, "status": "refused_before_input",
                        "reason": ("starting a new game / restarting throws away the progress so far and the "
                                   "user did not ask for it. Keep playing: if one direction cannot move, use "
                                   "another. Only if the game is really over (a 'Game over' message on screen), "
                                   "call done and say so."), **self._anchor()}, "restart refused (not asked)"
        if os.environ.get("SLIP_LOST_GUARD", "1") != "0" and self.root and any(
                (a.op in ("click", "double") and not _KEEP_LABEL.search(str(a.target_label or "")))
                or (a.op == "key" and (a.keys or "").strip().casefold() in ("enter", "return", "space"))
                for a in actions):
            # 12-18 2048: the model confirmed "All progress will be lost" nine times in one task
            # and never kept a game. The first such confirm in a request may be the asked-for
            # fresh start; any later one throws away this task's own progress.
            seen = " | ".join(await asyncio.to_thread(self._viewport_text))
            if _PROGRESS_LOST.search(seen):
                if getattr(self, "_lost_confirms", 0) >= 1:
                    return {"ok": False, "status": "refused_before_input",
                            "reason": "this would confirm throwing away progress (\"" + _PROGRESS_LOST.search(seen).group(0)
                                      + "\") a second time in this task. The progress so far is yours: close this with "
                                        "its Cancel/No/Keep button and keep going toward the goal.",
                            **self._anchor()}, "confirm-progress-loss refused (second in this task)"
                self._lost_confirms = getattr(self, "_lost_confirms", 0) + 1
        if not free and os.environ.get("SLIP_LEAVE_GUARD", "1") != "0" and self.root:
            # It was defined but never called: Live pressed ctrl+w as its first act on a file
            # task and closed the Explorer window (12-16 afternoon, messy).
            try:
                cls = win32gui.GetClassName(self.root)
            except Exception:
                cls = ""
            try:
                title = win32gui.GetWindowText(self.root)
            except Exception:
                title = ""
            leave = leaves_the_window(actions, self.goal or "", cls, title)
            if not leave and not asks_to_close_window(self.goal or "", title):
                # The window's own title-bar Close button (live 12-16, explorer-rename: the first act
                # clicked Btn:Close and the Explorer window was gone).
                for a in actions:
                    if a.op in ("click", "double") and str(a.target_label or "").split(":", 1)[-1].strip().casefold() == "close":
                        try:
                            l_, t_, r_, _b = win32gui.GetWindowRect(self.root)
                            obs_c, _ = self._observation()
                            cands_c, _ = self._controls(obs_c)
                            hit = next((c for c in cands_c if str(c.label).split(":", 1)[-1].strip().casefold() == "close"
                                        and c.bounds[1] - t_ < 60 and r_ - c.bounds[2] < 160), None)
                        except Exception:
                            hit = None
                        page_close = [c for c in (cands_c if hit is not None else [])
                                      if c is not hit and str(c.label).split(":", 1)[-1].strip().casefold() == "close"
                                      and not (c.bounds[1] - t_ < 60 and r_ - c.bounds[2] < 160)]
                        if page_close and os.environ.get("SLIP_PAGE_CLOSE", "1") != "0":
                            # 12-18 Wordle: the page's own dialog had a "Close" button too; the
                            # click was refused as the window's. Aim at the page's one instead.
                            pc = page_close[-1]
                            import dataclasses as _dc
                            actions = tuple(_dc.replace(b, point=pc.center) if b is a else b for b in actions)
                            self.log(f"[close] aimed at the page's Close at {pc.center}, not the window's")
                            break
                        if hit is not None:
                            leave = "the window's Close button"
                            break
            if leave:
                return {"ok": False, "status": "refused_before_input",
                        "reason": f"{leave} would close or leave this window, and the request does not ask "
                                  "for that. Nothing ran; do the task inside this window.",
                        **self._anchor()}, f"{leave} refused (leaves the window)"
        empty_err = self._empty_click_blocked(actions) if os.environ.get("SLIP_EMPTY_CLICK", "0") == "1" else None
        if empty_err:
            return {"ok": False, "status": "refused_before_input", "reason": empty_err, **self._anchor()}, "empty click refused"
        back_err = self._sandbox_nav_pane_blocked(actions) or self._sandbox_back_blocked(actions)
        if back_err:
            obs_now, _ = self._observation()
            _, listing_now = self._controls(obs_now)
            return {"ok": False, "status": "refused_before_input", "reason": back_err,
                    "screen_text_now": self._viewport_text(), "visible_controls": listing_now,
                    **self._anchor()}, "sandbox back blocked"
        try:
            dialog = self._spawned_foreground() if self.desk.execute else None
        except Exception:
            dialog = None
        is_esc = lambda a: a.op == "key" and (a.keys or "").casefold().strip() in ("escape", "esc")  # noqa: E731
        if dialog and getattr(self.desk, "background", False):
            import bg_input
            if not bg_input.on_fence(dialog):
                dialog = None                              # never close a window off Nyx's display
        if dialog and actions and is_esc(actions[0]):
            # Escape aimed at a dialog our own action opened (another process, so the keyboard
            # fence refuses it): close it, then run the rest of the batch.
            title = win32gui.GetWindowText(dialog)
            win32gui.PostMessage(dialog, 0x0010, 0, 0)         # WM_CLOSE = cancel
            await self._settle(long=True)
            await self.send_frame()
            rest = tuple(a for a in actions[1:]) if len(actions) > 1 else ()
            while rest and is_esc(rest[0]):
                rest = rest[1:]
            if not rest:
                return {"ok": True, "status": "dialog_closed", "closed": title,
                        "screen_text_now": self._viewport_text(), "focused_now": self._focus_name()}, "escape (dialog)"
            actions = rest
        actions = expand_click_text(replace_field_text(actions))
        zooms = [a for a in actions if a.op == "zoom" and a.point is not None]
        if zooms:
            self._fovea_focus = zooms[-1].point
            actions = tuple(a for a in actions if a.op != "zoom")
            if not actions:
                return {"ok": True, "status": "zoomed",
                        "message": "The close-up now shows that area (next frame). Point inside it to click."}, "zoom"
        if fovea.enabled():
            pts = [a.point for a in actions if a.point is not None and a.op in ("click", "double", "right", "drag")]
            if pts:
                self._fovea_focus = pts[-1]           # the close-up follows the action
        if getattr(self, "overlay", None) and actions:
            self.overlay.show("working", caption_for(actions))
        if any(a.op == "scroll" and a.point is None for a in actions):
            import dataclasses
            area = self.payload.bounds                # the app area the model is looking at
            mid = ((area[0] + area[2]) // 2, (area[1] + area[3]) // 2)
            actions = tuple(dataclasses.replace(a, point=mid) if a.op == "scroll" and a.point is None else a
                            for a in actions)
        if not actions:
            raw = _get(call, "args", None)
            return {"ok": False, "status": "no_action",
                    "message": "No runnable steps. Each step needs op = click | double | right | type | key | "
                               "scroll | drag, plus target_label (or x,y), text or keys.",
                    "you_sent": str(raw)[:300]}, f"none {str(raw)[:120]}"
        if os.environ.get("SLIP_NO_GUESS_ADDR", "1") != "0" and self.root:
            typed_addrs = {m.lower() for a in actions if a.op == "type" and a.text
                           for m in re.findall(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", a.text)}
            if typed_addrs:
                req = " ".join([str(self.goal or "")] + [str(w) for w in (getattr(self, "_task_words", None) or [])]).lower()
                try:
                    seen = " ".join(await asyncio.to_thread(visible_text, self.root)).lower()
                except Exception:
                    seen = ""
                seen += " " + " ".join(self._viewport_text(4000)).lower()
                seen += " " + getattr(self, "_seen_text", "")
                made_up = sorted(x for x in typed_addrs if x not in req and x not in seen)
                if made_up:
                    # 12-17 mail-two-step: "kevin.hsu@relay.test" was guessed from the account's
                    # own domain; the real address (lumen-uni.test) was in the inbox.
                    self.log(f"[addr] refused made-up address {made_up}")
                    return {"ok": False, "status": "refused_before_input",
                            "reason": f"{', '.join(made_up)} is not on screen and not in the request: never guess an "
                                      "email address. Type the person's name and pick the suggestion, or open one of "
                                      "their emails and copy the address shown there.", **self._anchor()}, "made-up address"
        goal_txt = " ".join([str(self.goal or "")] + [str(w) for w in (getattr(self, "_task_words", None) or [])]).lower()
        if os.environ.get("SLIP_WINDOW_CLOSE", "1") != "0" and self.root:
            # fix9 tab-close: "close the Paris tab" -> clicked Btn:Close, the window's own close
            # button, and all of Chrome went with it.
            try:
                import win32gui
                browser = win32gui.GetClassName(self.root).startswith("Chrome_WidgetWin") or \
                    "Mozilla Firefox" in win32gui.GetWindowText(self.root)
            except Exception:
                browser = False
            if browser and any(a.op == "click" and str(a.target_label or "").strip().lower() in ("btn:close", "close")
                               for a in actions) and not asks_to_close_window(
                                   goal_txt, win32gui.GetWindowText(self.root)):
                self.log("[close] refused window close button in a browser")
                return {"ok": False, "status": "refused_before_input",
                        "reason": "Btn:Close is the window's close button: it would close the whole browser with "
                                  "every tab. To close one tab, switch to it, then key ctrl+w. Nothing ran.",
                        **self._anchor()}, "window close refused"
        if os.environ.get("SLIP_WIPE_GUARD", "1") != "0" and not re.search(
                r"\b(delet\w*|remov\w*|clear\w*|eras\w*|wipe\w*|empty|start over|cut|trash|bin)\b", goal_txt):
            # r7 excalidraw-flow: ctrl+a then delete, four times, wiping the whole canvas. On a
            # user's own board or folder that destroys work nobody asked to touch.
            norm = [(a.op, (a.keys or "").lower().replace(" ", "")) for a in actions]
            wipe_at = next((i for i, (op, k) in enumerate(norm) if op == "key" and k == "ctrl+a"
                            and any(op2 == "key" and k2 in ("delete", "del", "backspace", "ctrl+x", "shift+delete")
                                    for op2, k2 in norm[i + 1:])), None)
            if wipe_at is not None:
                prior = actions[:wipe_at]
                into_field = any((a.op in ("click", "double") and str(a.target_label or "").lower().startswith(("edit:", "cmb:")))
                                 or a.op == "double" or a.op == "type" for a in prior)
                if not into_field and not prior and await asyncio.to_thread(self._caret_field):
                    into_field = True
                if not into_field:
                    self.log("[wipe] refused select-all + delete outside a text field")
                    return {"ok": False, "status": "refused_before_input",
                            "reason": "ctrl+a then delete/backspace outside a text field selects EVERYTHING (every shape, "
                                      "file or item here) and deletes it. The request does not ask to delete anything. "
                                      "Fix the one thing that is wrong instead (click it, then edit or delete just it). Nothing ran.",
                            **self._anchor()}, "wipe refused"
        if os.environ.get("SLIP_ADD_ONCE", "1") != "0":
            # fix9 web-store: the cable was added a second time after "Cart: 2 items".
            added = getattr(self, "_added", set())
            again = [str(a.target_label) for a in actions if a.op == "click"
                     and str(a.target_label or "") in added]
            if again and not re.search(r"\b(two|three|four|five|[2-9]|x\s?[2-9]|twice|both|each|pairs?|several|more)\b", goal_txt):
                self.log(f"[cart] refused second add {again}")
                return {"ok": False, "status": "refused_before_input",
                        "reason": f"{again[0]} was already clicked once in this task and it adds an item. The request "
                                  "does not ask for more than one. Check the cart count in screen_text_now. Nothing ran.",
                        **self._anchor()}, "second add refused"
        desc = "; ".join(_describe(a) for a in actions)
        approved = False
        said_no_req = told_not_to_commit(" ".join([str(self.goal or "")] + [str(w) for w in (getattr(self, "_task_words", None) or [])]))
        if said_no_req and os.environ.get("SLIP_SAID_NO", "1") != "0" and any(
                a.op in ("click", "double") and _COMMIT_LABEL.search(str(a.target_label or "")) for a in actions):
            self.log(f"[commit] refused: the request says not to {said_no_req} (button)")
            return {"ok": False, "status": "refused_before_input",
                    "reason": f"The request says not to {said_no_req}. That button would do it. Nothing ran. "
                              "Leave it unsent and call done with what you filled in.", **self._anchor()}, f"said not to {said_no_req}"
        if (said_no_req in ("submit", "send", "post") and os.environ.get("SLIP_SAID_NO_ENTER", "1") != "0"
                and any(a.op == "key" and (a.keys or "").lower().strip() in ("enter", "return") for a in actions)):
            # 12-19 resume-apply: Enter in a filled form field submitted the form the user said
            # not to submit. Enter in the address bar or a search box is still fine.
            last_field = None
            for a in actions:
                if a.op in ("click", "double") and a.target_label:
                    last_field = str(a.target_label)
                if a.op == "key" and (a.keys or "").lower().strip() in ("enter", "return"):
                    break
            in_form = False
            if last_field is not None:
                in_form = (last_field.lower().startswith("edit:")
                           and not re.search(r"address|search|url", last_field, re.I))
            else:
                in_form = await asyncio.to_thread(self._focus_in_form)
            if in_form:
                self.log(f"[commit] refused: Enter in a form field, the request says not to {said_no_req}")
                return {"ok": False, "status": "refused_before_input",
                        "reason": f"Enter in a form field would {said_no_req} the form, and the request says not to "
                                  f"{said_no_req}. Nothing ran. The fields keep what you typed: call done with "
                                  "what you filled in.", **self._anchor()}, f"said not to {said_no_req}"
        if any(a.commit_barrier or destructive_click(a) for a in actions):
            said_no = told_not_to_commit(" ".join([str(self.goal or "")] + [str(w) for w in (getattr(self, "_task_words", None) or [])]))
            if said_no and os.environ.get("SLIP_SAID_NO", "1") != "0":
                # Bypass skips the confirm, but not the user's own words (12-17 resume-apply:
                # "Don't submit it yet." and it submitted).
                self.log(f"[commit] refused: the request says not to {said_no}")
                return {"ok": False, "status": "refused_before_input",
                        "reason": f"The request says not to {said_no}. Nothing ran. Leave it unsent and call "
                                  "done with what you filled in.", **self._anchor()}, f"said not to {said_no}"
            if (not free or getattr(self, "_direct", False)) and not await self._confirm(
                    desc, single_step=len(actions) == 1):
                return self._barrier("Consequential action"), desc
            approved = True

        if any(a.op == "key" for a in actions) and not any(a.op in ("type", "click", "double") for a in actions):
            # Page keys (arrows for a game, k to pause a video) while the address bar still
            # has focus go nowhere (live: 2048 ignored left/right, YouTube ignored k).
            await asyncio.to_thread(focus_page_from_address_bar, self.root)
        if (not free and os.environ.get("SLIP_LAST_TAB", "1") != "0"
                and any(a.op == "key" and (a.keys or "").lower().replace(" ", "") in ("ctrl+w", "ctrl+f4") for a in actions)):
            # Night 12-16 (tab-close): Paris was closed on the first try; the model kept pressing
            # Ctrl+W and closed every tab, then the browser. The last tab is never closed by a
            # tab request.
            tabs = await asyncio.to_thread(chrome_tab_count, self.root)
            closes = sum(a.op == "key" and (a.keys or "").lower().replace(" ", "") in ("ctrl+w", "ctrl+f4") for a in actions)
            if tabs is not None and tabs - closes < 1:
                return {"ok": False, "status": "refused_before_input",
                        "reason": (f"refusing: this window has {tabs} tab(s) open; closing {closes} would close the "
                                   "whole browser window. Check the tab strip: the tab you meant may already be closed."),
                        **self._anchor()}, desc
        if (os.environ.get("SLIP_TAB_TARGET", "1") != "0" and self.root
                and any(a.op == "key" and (a.keys or "").lower().replace(" ", "") in ("ctrl+w", "ctrl+f4") for a in actions)):
            # r7 tab-close: "close the Paris tab" -> ctrl+w pressed on Berlin and Tokyo too; in
            # Bypass the last-tab rule is off, so the browser went. Not a permission: a mistake.
            refusal = await asyncio.to_thread(self._tab_close_check, actions)
            if refusal:
                self.log(f"[close] {refusal[:160]}")
                return {"ok": False, "status": "refused_before_input", "reason": refusal, **self._anchor()}, desc
        self.agent.click_checks = []
        self._task_live = True
        self._nudges = 0
        done = getattr(self, "_instant_done", None)
        if (done and time.monotonic() - done[1] < 3.0 and len(actions) == 1 and actions[0].op == "key"
                and (actions[0].keys or "").strip().casefold() == done[0]):
            return {"ok": True, "status": "already_done", "message": "That key was already pressed locally."}, desc
        sig = action_signature(actions)
        # Once a click batch has visibly changed the screen, replaying it blindly is not progress:
        # take the new frame and plan the next target. Intentional repeated clicks belong in one batch.
        if _is_replayed_click_batch(actions, sig, self._last_sig, self._last_changed):
            return {"ok": False, "status": "repeat_refused",
                    "message": ("That exact click batch already changed the screen. Do not click it again. "
                                "Inspect the latest frame and adapt the next action to the new state."),
                    **self._anchor()}, desc
        # Keyboard/game patterns may legitimately repeat when they have an effect; no-change loops
        # and excessive repetitions still stop here.
        if sig == self._last_sig and (not self._last_changed or self._repeats >= MAX_REPEATS):
            return {"ok": False, "status": "repeat_refused",
                    "message": (("Those directions cannot move anything right now: the board is not over, "
                                 "send a run of other directions (e.g. the opposite one first). Do not start "
                                 "a new game." if _nav_only(actions) and os.environ.get("SLIP_NAV_MSG", "1") != "0"
                                 else "The same act last time changed nothing on screen; do something else.")
                                if not self._last_changed else "Repeated too many times; re-plan."),
                    **self._anchor()}, desc
        if (sig == self._last_sig and self._last_changed and self._repeats == 0
                and getattr(self, "_last_meaningful_changed", True)
                and os.environ.get("SLIP_REPEAT_CONFIRM", "1") != "0"
                and any(a.op in ("click", "double") and (a.target_label or "").lower().startswith("btn:")
                        for a in actions)
                and not any(a.op in ("key", "scroll") for a in actions)
                and getattr(self, "_repeat_warned", None) != sig):
            # Night 12-16 (web-store): "Add cable; Add mouse" worked, then the identical act came
            # again at once and the cart held both twice. Buttons that add/send act again on a
            # second press; refuse the first exact repeat and say so (sending it again runs it).
            self._repeat_warned = sig
            return {"ok": False, "status": "repeat_refused",
                    "message": ("You just did exactly this and it worked (see text_changed in the last "
                                "result). Pressing these buttons again would do it a SECOND time. Look at "
                                "the screen; only if it really must happen twice, send it again."),
                    **self._anchor()}, desc
        self._repeats = self._repeats + 1 if sig == self._last_sig else 0
        # Loops the exact-repeat check can't see: the same moves at the same spot with only
        # the typed text changing (live flowchart: write a label, delete it, write another,
        # seven times). Acts with no screen points (game keys, typed guesses) are exempt.
        shape = act_shape(actions)
        if (shape is not None and self._last_changed and all(a.op == "scroll" for a in actions)
                and os.environ.get("SLIP_SCROLL_FREE", "1") != "0"):
            # Live 12-17 (download-release): scrolling down a long release page was refused as a
            # "loop" six times. Scrolling that still moves the page is progress, not a loop...
            dirs = [1 if (getattr(a, "scroll_delta", 0) or 0) < 0 else -1 for a in actions]
            hist = (getattr(self, "_scroll_dirs", []) + dirs)[-6:]
            self._scroll_dirs = hist
            flips = sum(1 for x, y in zip(hist, hist[1:]) if x != y)
            if flips >= 3:
                # ...but down-up-down-up is searching blind (same task: 20 scrolls, never found it).
                self._scroll_dirs = []
                return {"ok": False, "status": "loop_refused",
                        "message": ("You keep scrolling up and down looking for something. Stop scrolling. "
                                    "Read screen_text_now and visible_controls, or press ctrl+f and type the "
                                    "words you are looking for, then Escape and act on the highlighted match."),
                        **self._anchor()}, desc
            shape = None
        elif not all(a.op == "scroll" for a in actions):
            self._scroll_dirs = []
        if shape is not None:
            recent = getattr(self, "_shapes", [])[-6:]
            if recent.count(shape) >= 3:
                return {"ok": False, "status": "loop_refused",
                        "message": ("You have done these same moves at this same spot "
                                    f"{recent.count(shape)} times in your last {len(recent)} acts and the "
                                    "screen keeps going back and forth. Stop. Look at the frame: if the "
                                    "goal is met, finish; otherwise try a different approach or spot."),
                        **self._anchor()}, desc
            self._shapes = recent + [shape]
        sub_text = next(
            (a.text.strip().casefold() for i, a in enumerate(actions)
             if a.op == "type" and a.text.strip()
             and any(b.op == "key" and (b.keys or "").strip().casefold() in ("enter", "return")
                     for b in actions[i + 1:])),
            "",
        )
        # Only a bare resubmission counts (a guess typed + Enter again). Explorer (night 12-16):
        # "ctrl+shift+n, type Trip, enter" after a folder that never appeared was refused as a
        # repeat and the run stalled: a step before the typing that opens a new box is a retry.
        first_type = next((i for i, a in enumerate(actions) if a.op == "type"), 0)
        bare = all(a.op == "key" and (a.keys or "").strip().casefold() in ("ctrl+a", "backspace", "delete", "escape")
                   for a in actions[:first_type])
        if sub_text and sub_text == getattr(self, "_last_submitted_text", "") and (
                bare or time.perf_counter() - getattr(self, "_last_submitted_at", 0.0) < 8.0):
            return {"ok": False, "status": "repeat_refused",
                    "message": (f"You already submitted {sub_text!r} on the previous call. Read screen_text_now "
                                "for any rejection or feedback (e.g. 'No echo' / invalid input) and try a DIFFERENT answer."),
                    "screen_text_now": self._viewport_text(), **self._anchor()}, desc
        before_frame = self.payload.images[0] if self.payload else None
        browser = False
        try:
            import win32gui as _wg
            browser = bool(self.root) and _wg.GetClassName(self.root) in ("Chrome_WidgetWin_1", "MozillaWindowClass")
        except Exception:
            pass
        if isinstance(self.desk, DisplayDesk):
            from v2_agent import describe_point
            actions, grid_notes = await asyncio.to_thread(self._snap_to_grid, actions)
            pts = [a.point for a in actions if a.op in ("click", "double", "right") and a.point is not None
                   and not a.target_label][:4]
            self._clicked_on = [await asyncio.to_thread(describe_point, p) for p in pts]
            if grid_notes:
                self._clicked_on = [f"{h} ({g})" if g else h for h, g in
                                    zip(self._clicked_on, grid_notes + [""] * len(self._clicked_on))]
        if twice := self._forms().refuse(str(self.goal or ""), actions):
            self.log(f"[page] {twice}")
            return {"ok": False, "status": "already_sent", "message": twice,
                    "screen_text_now": self._viewport_text(), **self._anchor()}, "same form refused"
        self._form_held = ""
        run_, why_ = self._saves().stop_at(str(self.goal or ""), actions, getattr(self, "_last_listing", "")
                                           or getattr(self, "_intro_controls", "") or "",
                                           getattr(self, "_picked_note", None) or "")
        if why_ and not self._overridden():
            self.log(f"[page] {why_}")
            if not run_:
                return {"ok": False, "status": "not_saved_yet", "message": why_,
                        "screen_text_now": self._viewport_text(), **self._anchor()}, "page not saved"
            actions, self._form_held = tuple(actions[:run_]), why_
        self._forms().note_pick(getattr(self, "_picked_note", None) or "")
        if not self._form_held and len(actions) and (actions[-1].target_label or "").startswith("Btn:") and not self._overridden():
            held = self._forms().untouched(
                actions, await asyncio.to_thread(self._viewport_text), getattr(self, "_last_listing", ""),
                getattr(self, "_seen_text", ""), str(self.goal or ""))
            if held:
                self.log(f"[page] {held}")
                if len(actions) == 1:
                    return {"ok": False, "status": "not_sent_yet", "message": held,
                            "screen_text_now": self._viewport_text(), **self._anchor()}, "choices not looked at"
                actions, self._form_held = tuple(actions[:-1]), held        # fill it in, leave the button for the next act
        self._page_before = (await asyncio.to_thread(visible_text, self.root))[:80] if (
            browser and actions and changes_view(actions[-1])
            and not getattr(self, "_board_paste", False)) else None
        try:
            import win32gui
            self._title_before = win32gui.GetWindowText(self.root) if self._page_before is not None else None
        except Exception:
            self._title_before = None
        self._act_bounds = self.payload.bounds if self.payload else None
        self._pre_act_frame = before_frame
        if self.desk.execute and isinstance(self.desk, DisplayDesk) and os.environ.get("SLIP_CANVAS_CHECK", "1") != "0":
            # Drawing checks (the ledger existed but was never consulted after the munger-v3
            # reset): flat shapes, shapes on top of shapes, strokes off the window, and strokes
            # that start on a panel instead of the canvas.
            if os.environ.get("SLIP_REPICK_TOOL", "1") != "0":
                actions, n_added = repick_tools(actions, self._ledger().tool)
                if n_added:
                    self.log(f"[canvas] picked the drawing tool again before {n_added} stroke(s)")
            why = self._ledger().clash(actions, self._act_bounds)
            if not why:
                why = await asyncio.to_thread(drag_on_control, actions, self._ledger().tool)
            if why:
                return {"ok": False, "status": "refused_before_input", "reason": why,
                        **({"drawn_so_far": d} if (d := self._ledger().summary()) else {}), **self._anchor()}, desc

        if not self.desk.execute:
            obs, stamp = self._observation()
            cands, listing = self._controls(obs)
            for idx, spec in enumerate(actions):
                step, err = self.agent._build_step(spec, stamp, obs, cands, idx)
                if err or step is None:
                    return {"ok": False, "status": "refused_before_input", "reason": err or "build_failed",
                            **self._anchor(), "visible_controls": listing}, desc
            return {"ok": False, "status": "preview"}, desc

        # Run the batch in segments that end at a step which changes what is on screen
        # (double-click, Enter, a tree/link/tab click). Live: Explorer pasted before "Archive"
        # had opened, so the paste was lost. After each such step: settle, look again, and
        # build the rest against the controls that are actually there now.
        _tm = [("start", time.perf_counter())]
        self._tm = _tm
        text_before = await asyncio.to_thread(self._viewport_text)
        _tm.append(("text_before", time.perf_counter()))
        if hasattr(self.desk, "hold_focus"):
            self.desk.hold_focus()
        try:
            return await self._run_segments(actions, sig, desc, text_before, before_frame, approved,
                                            typed_in_bar=typed_in_bar,
                                            canvas_steps_deferred=canvas_steps_deferred)
        finally:
            if hasattr(self.desk, "release_focus"):
                self.desk.release_focus()

    async def _run_segments(self, actions, sig, desc, text_before, before_frame,
                            approved, *, typed_in_bar: bool = False,
                            canvas_steps_deferred: int = 0) -> tuple[dict[str, Any], str]:
        actions = list(actions)
        results: list[Any] = []
        planned = len(actions)
        start = 0
        panel_check = (os.environ.get("SLIP_STROKE_PANEL", "1") != "0" and self.desk.execute
                       and isinstance(self.desk, DisplayDesk))
        while start < len(actions):
            seg_first = start
            end = start
            scroll_ends = os.environ.get("SLIP_SCROLL_SEGMENT", "1") != "0"
            if (panel_check and start > 0 and actions[start].op == "drag" and not actions[start].target_label
                    and (t_now := tool_before(actions, start, self._ledger().tool)) in _DRAW_TOOLS):
                # 12-18 Excalidraw: the style panel opens only when a drawing tool is picked, so
                # the check before the act passed and the box was dragged on the panel (it set
                # the colour instead). Check the stroke again now the panel is up.
                await asyncio.sleep(0.15)
                why = await asyncio.to_thread(drag_on_control, [actions[start]], t_now)
                if why:
                    self._mid_refusal = why
                    actions = actions[:start]
                    break
            while (end < len(actions) - 1 and not changes_view(actions[end])
                   and not (scroll_ends and actions[end].op == "scroll")
                   and not needs_text_focus(actions[end + 1])
                   and not _is_commit(actions[end + 1])
                   and not (panel_check and _tool_of(actions[end]) in _DRAW_TOOLS
                            and actions[end + 1].op == "drag")):
                end += 1
            if start > 0 and _is_commit(actions[start]):
                # A send/submit is checked against a fresh look at the screen, after the
                # typing before it has landed, not against the frame from before the batch.
                await self._settle()
                await self.send_frame()
            keys0 = (getattr(actions[start], "keys", "") or "").casefold().strip()
            if needs_text_focus(actions[start]) and (keys0 in _CONFIRM_KEYS or keys0 in _DELETE_KEYS):
                # Only Enter/Space/Delete depend on WHAT has focus (a menu entry, a file list);
                # reading it for every typed segment cost ~0.3 s a step in the background (12-18).
                kind = self._focus_kind()
                keys = keys0
                if keys in _CONFIRM_KEYS:
                    if kind == 50011 and _DESTRUCTIVE_LABEL.search(self._focus_name() or "") and not approved:
                        # Live: right-click, Down x5, Enter picked a menu entry blind. Read the
                        # entry Enter would activate; a destructive one needs approval, any
                        # other runs as before (refusing them all stalled the model).
                        if not await self._confirm(f"Enter on {self._focus_name()}", single_step=len(actions) == 1):
                            return self._barrier(f"Enter would activate '{self._focus_name()}'"), desc
                        approved = True
                    kind = None                      # Enter on anything else is fine
                if kind in _LIST_FOCUS and keys in _DELETE_KEYS and not approved:
                    if not await self._confirm("Delete the selected files", single_step=len(actions) == 1):
                        return self._barrier("Delete in a file list deletes files"), desc
                    approved = True
            getattr(self, "_tm", []).append(("seg_wait", time.perf_counter()))
            obs, stamp = self._observation()
            getattr(self, "_tm", []).append(("seg_obs", time.perf_counter()))
            seg = actions[start:end + 1]
            if (os.environ.get("SLIP_LAZY_CONTROLS", "1") != "0"
                    and all(a.op in ("type", "key", "scroll") and not a.target_label for a in seg)):
                cands, listing = [], ""            # keys and typing name no control: skip the read
            else:
                cands, listing = self._controls(obs)
            getattr(self, "_tm", []).append(("seg_uia", time.perf_counter()))
            steps = []
            for idx in range(start, end + 1):
                spec = actions[idx]
                if (spec.op == "click" and spec.target_label and self.goal
                        and os.environ.get("SLIP_PLAY_TARGET", "1") != "0"):
                    better = prefer_artist_play_target(spec.target_label, cands, self.goal)
                    if better and better != spec.target_label:
                        self.log(f"[play] aimed at {better!r} instead of {spec.target_label!r} "
                                 f"(artist asked: {requested_artist(self.goal)})")
                        spec = dataclasses.replace(spec, target_label=better)
                        actions[idx] = spec
                step, err = self.agent._build_step(spec, stamp, obs, cands, idx)
                if err or step is None:
                    if not results:
                        return {"ok": False, "status": "refused_before_input", "reason": err or "build_failed",
                                **self._anchor(), "visible_controls": listing}, desc
                    steps = None
                    break
                steps.append(step)
            if steps is None:
                actions = actions[:start]               # report what ran; the model re-plans
                break
            getattr(self, "_tm", []).append(("build", time.perf_counter()))
            part = await self.agent.executor.arun_queue(steps)
            k = next((i for i, r in enumerate(part) if r.status != "advanced"), None)
            if (k is not None and part[k].status == "refused" and part[k].reason == "scene"
                    and not _is_commit(actions[start + k]) and os.environ.get("SLIP_SCENE_RETRY", "1") != "0"):
                # Nothing was sent: the screen moved between the look and the click (12-18 bar
                # run: a still-loading results page refused the sort-menu click, and the model,
                # told only "screen changed", started the whole task over). Settle, re-aim, retry once.
                self.log(f"[scene] refused before input ({self._scene_cause(stamp.timestamp_ns)}); re-aiming once")
                await self._settle()
                obs, stamp = self._observation()
                if cands or listing:
                    cands, listing = self._controls(obs)
                steps2 = []
                for idx in range(start + k, end + 1):
                    step, err = self.agent._build_step(actions[idx], stamp, obs, cands, idx)
                    if err or step is None:
                        steps2 = None
                        break
                    steps2.append(step)
                if steps2:
                    part = list(part[:k]) + list(await self.agent.executor.arun_queue(steps2))
            getattr(self, "_tm", []).append(("execute", time.perf_counter()))
            results.extend(part)
            if len(part) < len(steps) or any(r.status != "advanced" for r in part):
                actions = actions[:len(results)]
                break
            start = end + 1
            if start < len(actions):
                # Between steps keep the full wait: the next keys go into whatever opened
                # (live: a short wait sent Down/Enter before Explorer's New menu was up).
                # Waits only until the screen is quiet; the ceiling is a cap, not a delay. Live:
                # a fixed 0.7 s (2.8 s after Enter) made three new folders take 18.7 s.
                view = changes_view(actions[end]) or (actions[end].op == "scroll"
                                                      and os.environ.get("SLIP_SCROLL_SEGMENT", "1") != "0")
                seg = actions[seg_first:end + 1]
                field_click = next((a for a in reversed(seg) if a.op == "click"), None)
                if (os.environ.get("SLIP_FOCUS_WAIT", "1") != "0" and not view and field_click is not None
                        and str(field_click.target_label or "").startswith("Edit:")
                        and all(a.op in ("key", "type") for a in seg[seg.index(field_click) + 1:])
                        and actions[end + 1].op in ("type", "key")):
                    # Click a field (then maybe ctrl+a), then type: ready the moment the text cursor
                    # is in that field (prof 12-16: the quiet-screen wait ran to its cap in Chrome).
                    await self._wait_focus(str(field_click.target_label).split(":", 1)[1].strip(),
                                           SETTLE_BETWEEN_MS)
                elif (view and os.environ.get("SLIP_TARGET_WAIT", "0") == "1"
                      and actions[end + 1].op in ("click", "double", "right")
                      and ":" in str(actions[end + 1].target_label or "")):
                    # Opened a menu / dropdown / dialog and the next step names its control: go
                    # as soon as that control exists (prof 12-16: a fixed ~900 ms after each).
                    await self._wait_target(str(actions[end + 1].target_label).split(":", 1)[1].strip(),
                                            SETTLE_BETWEEN_VIEW_MS)
                else:
                    ceiling = SETTLE_BETWEEN_VIEW_MS if view else SETTLE_BETWEEN_MS
                    cap = int(os.environ.get("SLIP_BATCH_REPORT_MS", "0") or 0)
                    if cap > 0 and not view:
                        # Cua Driver 0.77 (#9785): an intermediate step of a batch waits at most
                        # 100 ms for its report; later changes are still in the act's final look.
                        # Steps that open something (Enter, a menu) keep the full wait.
                        ceiling = min(ceiling, cap)
                    await self._settle(ceiling_ms=ceiling, between=not view)
        self._act_end = time.monotonic()
        # Remember the action only when it actually landed: a refused act
        # changed nothing, so repeating it must not read as a repeat.
        if any(r.status == "advanced" for r in results):
            self._added = getattr(self, "_added", set()) | {
                str(a.target_label) for a, r in zip(actions, results) if r.status == "advanced" and a.op == "click"
                and re.search(r"\badd\b.{3,}\bto (cart|basket|bag|trolley)\b", str(a.target_label or ""), re.I)}
            self._last_sig = sig
            self._acted_since_verify = True
            self._last_submitted_text = next(
                (a.text.strip().casefold() for i, a in enumerate(actions)
                 if a.op == "type" and a.text.strip()
                 and any(b.op == "key" and (b.keys or "").strip().casefold() in ("enter", "return")
                         for b in actions[i + 1:])),
                "",
            )
            if self._last_submitted_text:
                self._last_submitted_at = time.perf_counter()
        if any(r.reason == "intent" or r.status == "halted" for r in results):
            try:
                src, detail = self.bus.interruption(self._intent)
            except Exception:
                src, detail = getattr(self.bus, "last_source", "?"), ""
            self.log(f"[halt] step interrupted by {src} {detail}".rstrip())
            return {"ok": False, "status": "halted", "message": "The user took over."}, desc

        last = actions[-1] if actions else None
        local = (last is not None and not changes_view(last) and os.environ.get("SLIP_FAST_LOCAL", "1") != "0"
                 and (last.op == "type" or (last.op == "click" and str(last.target_label or "").startswith(
                     ("Edit:", "Chk:", "Rad:")))))
        page_next = (getattr(self, "_page_before", None) is not None and isinstance(self.desk, DisplayDesk)
                     and os.environ.get("SLIP_PIXEL_SETTLE", "1") != "0"
                     and os.environ.get("SLIP_ONE_WAIT", "1") != "0")
        if (os.environ.get("SLIP_FAST_WAIT", "0") != "0" and text_before and isinstance(self.desk, DisplayDesk)
                and __import__('bg_input').is_chromium(self.root) and not (actions and _nav_only(actions))):
            # A tab that was in the background fills its tree little by little: look a little longer.
            tab = any(str(a.target_label or "").startswith("Tab:") or a.op == "key" and re.search(r"ctrl\+(?:shift\+)?(?:tab|t|w|[1-9])$", (a.keys or "").lower()) for a in actions)
            await self._wait_words(text_before, 0.9 if page_next else 0.12 if local else 0.35, same=4 if tab else 1 if local else 2)
            self._page_before = None
        elif page_next:
            pass   # _wait_page below waits for the page AND a quiet screen; settling first doubled it (12-18)
        elif local:
            # Typing or ticking a box only redraws that control (prof 12-16: the quiet-screen wait
            # ran to its 350 ms cap in Chrome after every act).
            await self._settle(ceiling_ms=150)
        else:
            # After a run of arrow keys there is no page to wait for, only a slide of about 100 ms; ads around the board
            # kept the window moving, so each turn waited out the full 400 ms (12-23).
            await self._settle(long=bool(actions) and changes_view(actions[-1]),
                               ceiling_ms=int(os.environ.get("SLIP_NAV_SETTLE_MS", "160")) if actions and _nav_only(actions) else None)
        page_before = getattr(self, "_page_before", None)
        self._page_before = None
        if page_before is not None and isinstance(self.desk, DisplayDesk):
            await self._wait_page(page_before)
        getattr(self, "_tm", []).append(("settle", time.perf_counter()))
        words, self._words_now = getattr(self, "_words_now", None), None
        if words:                                # fast wait: the picture is taken while the list is read
            frame = asyncio.ensure_future(self.send_frame())
            await asyncio.sleep(0)
            _, listing = self._controls(self._observation()[0])
            await frame
        else:
            await self.send_frame()              # the model's next call sees this action's effect
        getattr(self, "_tm", []).append(("frame", time.perf_counter()))
        self._last_changed = bool(self.payload) and self.payload.images[0] != before_frame
        obs2, _ = self._observation()
        if not words:
            _, listing = self._controls(obs2)
        # Report points in the model's own 0..1000 frame space. Live (Excalidraw): results said
        # "drag((530, 465)->(830, 580))" in screen pixels; the model reused 830 as a 0..1000 x
        # and drew the next shape far off to the right.
        frame_bounds = getattr(self, "_act_bounds", None)
        per_step = [f"{short_action_norm(a, frame_bounds)}:{r.status}" for a, r in zip(actions, results)]
        ok = len(results) == planned and all(r.status == "advanced" for r in results)
        self.done_steps += [short_action_norm(a, frame_bounds) for a, r in zip(actions, results) if r.status == "advanced"]
        failure = {} if ok else {"status": results[-1].status if results else "empty",
                                 "reason": results[-1].reason if results else "no results"}
        if failure.get("status") == "no_evidence" and len(results) <= len(actions):
            a_fail = actions[len(results) - 1]
            if a_fail.op == "key" and (a_fail.keys or "").lower().replace(" ", "") in ("ctrl+c", "ctrl+x", "ctrl+insert"):
                failure["reason"] = ("the clipboard did not change, so nothing was copied or cut: nothing is "
                                     "selected (or focus is elsewhere). Click the item first, then copy.")
        if failure.get("reason") == "scene" and results and getattr(results[-1], "stamp", None) is not None:
            failure["reason"] = ("scene: " + self._scene_cause(results[-1].stamp.timestamp_ns)
                                 + ". NOTHING was clicked or typed for that step: the screen was still changing. "
                                 "Look at the latest frame; if the target is still there, send the same step again.")
        getattr(self, "_tm", []).append(("observe", time.perf_counter()))
        text_now = words or self._viewport_text()
        if not words and os.environ.get("SLIP_TAB_REGROW", "1") != "0" and any(
                (a.op == "click" and str(a.target_label or "").startswith("Tab:"))
                or (a.op == "key" and re.fullmatch(r"ctrl\+(?:shift\+)?(?:tab|pageup|pagedown|pgup|pgdn|[1-9])",
                                                   (a.keys or "").lower().replace(" ", "")))
                for a in actions):
            # A tab switch: Chrome fills the new page's accessibility tree lazily, so the first
            # read can hold only its top lines (resume-apply: degree and dates were missing).
            for _ in range(3):
                await asyncio.sleep(0.3)
                again = self._viewport_text()
                if len(" ".join(again)) <= len(" ".join(text_now)):
                    break
                text_now = again
        getattr(self, "_tm", []).append(("text_now", time.perf_counter()))
        title_now = self._window_title()
        if looks_like_canvas(title_now, listing, text_now):
            self._ledger().record(actions, results, frame_bounds)
            drawn = self._ledger().summary()
        else:
            drawn = []                              # typed text in Spotify/Docs is not drawn on a canvas
        other_tabs = {}
        if os.environ.get("SLIP_OTHER_TABS", "1") != "0" and self.root:
            # 12-17 resume-apply: with the context trimmed the model forgot the resume as soon as
            # it was on the form tab and ping-ponged between the tabs 25 times. Keep what each
            # tab said in front of it.
            try:
                import win32gui
                title = win32gui.GetWindowText(self.root)
                tabs = getattr(self, "_tab_text", None)
                if tabs is None:
                    tabs = self._tab_text = {}
                if title and text_now:
                    tabs.pop(title, None)
                    prev = getattr(self, "_tab_title_prev", None)
                    if (prev and prev != title and os.environ.get("SLIP_ARRIVAL_NOTE", "1") != "0"
                            and not any(a.op == "key" and re.search(r"ctrl\+(?:shift\+)?t$|ctrl\+(?:tab|page|pg|[1-9])",
                                                                     (a.keys or "").lower()) for a in actions)
                            and _bar_host(text_before) and _bar_host(text_now)
                            and _bar_host(text_now) != _bar_host(text_before)):
                        # Same tab, new page (12-18 Hacker News: the old page stayed listed as an
                        # 'other tab', so the model went looking for it and reopened it).
                        tabs.pop(prev, None)
                    tabs[title] = " | ".join(text_now)[:1800]
                    self._tab_title_prev = title
                other_tabs = {t: v for t, v in list(tabs.items())[-3:] if t != title}
            except Exception:
                other_tabs = {}
        if runlog.current() is not None and getattr(self, "_tm", None):
            tm = self._tm
            runlog.current().event("act_timing", phases={n: round((t - p) * 1000) for (n, t), (_, p) in zip(tm[1:], tm)},
                                   seq=[(n, round((t - p) * 1000)) for (n, t), (_, p) in zip(tm[1:], tm)],
                                   total_ms=round((tm[-1][1] - tm[0][1]) * 1000),
                                   settle=getattr(self, "_last_settle", None))
            self._last_settle = None
        if os.environ.get("SLIP_TIMING") and getattr(self, "_tm", None):
            tm = self._tm
            self.log("[timing] " + " ".join(f"{n}={(t - p) * 1000:.0f}" for (n, t), (_, p) in zip(tm[1:], tm)))
        before_set, now_set = set(text_before), set(text_now)
        # What this act changed, in words (live voice test: the model added the SD card four
        # times because nothing told it "Cart: 0 items" had become "Cart: 1 items").
        changed = {"appeared": [t for t in text_now if t not in before_set][:10],
                   "disappeared": [t for t in text_before if t not in now_set][:10]}
        self._last_meaningful_changed = bool(changed["appeared"] or changed["disappeared"]
                                             or counts_changed(getattr(self, "_last_listing", ""), listing)
                                             or getattr(self, "_opened_new", False))
        click_hits: list[str] = []
        if self.root and any(a.op in ("click", "double", "right") for a in actions):
            try:
                _ptr = getattr(self.desk, "_pointer", None)
                _pos = getattr(_ptr, "position", None) if _ptr is not None else None
                if _pos is None:
                    import win32api as _wa
                    _pos = _wa.GetCursorPos()
                if _pos:
                    from v2_agent import describe_point as _dp
                    click_hits = [await asyncio.to_thread(_dp, tuple(_pos))]
            except Exception:
                click_hits = []
        link_click = (not click_hits) or any(str(h).startswith("Link:") for h in click_hits)
        arrived_note = None
        if os.environ.get("SLIP_ARRIVAL_NOTE", "1") != "0" and link_click:
            arrived_note = arrival_note(actions, text_before, text_now, self._window_title(),
                                        self.__dict__.setdefault("_arrivals", {}))
        _np = now_playing(text_now)
        _pb = playback_mismatch(self.goal or "", text_now) if os.environ.get("SLIP_PLAYBACK_CHECK", "1") != "0" else None
        self._last_act_actions = tuple(actions)
        blind = getattr(self, "_blind_note", None)
        self._blind_note = None
        picked_note = getattr(self, "_picked_note", None)
        self._picked_note = None
        dead_keys = None
        if os.environ.get("SLIP_DEAD_KEYS", "1") != "0":
            if ok and actions and all(a.op == "key" for a in actions) and not self._last_changed:
                self._dead_key_acts = getattr(self, "_dead_key_acts", 0) + 1
                keys = ", ".join(dict.fromkeys((a.keys or "").strip() for a in actions))
                dead_keys = (f"the keys ({keys}) changed NOTHING on screen"
                             + (f", {self._dead_key_acts} acts in a row" if self._dead_key_acts > 1 else "")
                             + ": in this state they do nothing. Use DIFFERENT keys or another action; "
                               "nothing is broken, do not restart or reload.")
            else:
                self._dead_key_acts = 0
        boxes = checkbox_changes(text_before, text_now) if os.environ.get("SLIP_CHECKBOX_NOTE", "1") != "0" else None
        import page_notes
        sent_now = sent_fields(actions, self.__dict__.setdefault("_typed_fields", {})) if ok else set()
        self.__dict__.setdefault("_sent_fields", set()).update(sent_now)
        page_facts = self._saves().after(str(self.goal or ""), actions, picked_note or "", text_before, text_now, listing,
                                         getattr(self, "_last_listing", "") or getattr(self, "_intro_controls", "") or "")
        self._last_listing = listing
        if sent_note := page_notes.form_sent(actions, sent_now, text_now):
            page_facts["form_sent"] = sent_note
            for part in page_notes.parts_sent(self.checklist, self._forms().would_send(actions)):
                part.update(state="done", evidence="sent with the form")
        if ok:
            self._forms().note_pick(picked_note or "")
            self._forms().ran(actions, bool(sent_note), changed["appeared"])
        if held := self.__dict__.pop("_form_held", ""):
            page_facts["not_sent_yet"] = held
        self._pages().look(text_now)
        if page_facts:
            self.log(f"[page] {'; '.join(page_facts)}")
        unsubmitted = pending_typing(actions, results)
        if unsubmitted:
            self._pending_typed = next((a.text.strip() for a in reversed(actions)
                                        if a.op == "type" and (a.text or "").strip()), "")
        elif any(a.op == "key" and (a.keys or "").strip().casefold() in ("enter", "return") for a in actions):
            self._pending_typed = ""
        return {"ok": ok, "steps": per_step, **failure, **page_facts,
                **({"canvas_steps_deferred": canvas_steps_deferred,
                   "canvas_guidance": ("Only the first drawing stroke was executed. The remaining planned steps were not run "
                                       "because the canvas has changed. Inspect the fresh frame and plan the next stroke." )}
                   if canvas_steps_deferred else {}),
                **({"keys_no_effect": dead_keys} if dead_keys else {}),
                **({"checkboxes": boxes} if boxes else {}),
                **({"tip": "To reach a section of a long page (comments, reviews, specs, answers), call find "
                           "with its heading instead of scrolling: it scrolls there and returns the text under "
                           "it in page order (side columns read on screen get mixed in)."}
                   if any(a.op == "scroll" for a in actions) and not self.__dict__.get("_find_tip_given")
                   and os.environ.get("SLIP_FIND_SCROLL", "1") != "0"
                   and self.__dict__.update(_find_tip_given=True) is None else {}),
                **({"arrived": arrived_note} if arrived_note else {}),
                **({"wrong_address": nv} if os.environ.get("SLIP_NAV_NOTE", "1") != "0" and typed_in_bar
                   and (nv := nav_note(actions, text_now)) else {}),
                **({"now_playing": _np} if _np else {}),
                **({"playback_warning": _pb} if _pb else {}),
                **({"page_changed_your_text": rw} if os.environ.get("SLIP_REWRITE_NOTE", "1") != "0"
                   and (rw := page_rewrote(actions, text_now)) else {}), **({"drawn_so_far": drawn} if drawn else {}),
                **({"stopped_before_stroke": mr} if (mr := self.__dict__.pop("_mid_refusal", None)) else {}),
                **({"dropdown_open": blind} if blind else {}),
                **({"picked": picked_note} if picked_note else {}),
                "screen": "Fresh capture; check the outcome.",
                "text_changed": changed if (changed["appeared"] or changed["disappeared"]) else (
                    "page text unchanged, but new controls appeared (a menu or list opened): see the first "
                    "entries of visible_controls" if getattr(self, "_opened_new", False) else "no visible text changed"),
                # What the window says NOW (live: from 1 FPS video alone the model lost its
                # place and typed 1,2,+,3,2,+,3,0,= for 12 + 30).
                "screen_text_now": text_now,
                **({"other_tabs_last_read": other_tabs} if other_tabs else {}),
                # Information, not a block: live, Explorer auto-selected the folder just left
                # and the model cut it without noticing.
                "focused_now": self._focus_name(),
                "text_cursor": caret_note(self._caret_field()),
                **({"not_submitted": unsubmitted} if unsubmitted else {}),
                **({"click_check": "nothing changed on screen around your click at " + ", ".join(
                    str(p) for p in self.agent.click_checks) + ": it probably missed; aim again"}
                   if getattr(self.agent, "click_checks", None) else {}),
                **({"drag_check": stuck} if (stuck := unmoved_drags(actions, results, listing)) else {}),
                **({"grid_on_screen": gn} if (gn := self.grid_note()) else {}),
                **self._anchor(), "visible_controls": listing}, desc

    def _scene_cause(self, since_ns: int) -> str:
        """Which events invalidated a step (for the log and the model)."""
        out = []
        try:
            import win32gui
            for e in [e for e in self.bus.events(since_ns) if e.kind != "dirty"][-6:]:
                if e.kind in ("window", "focus") and getattr(e, "hwnd", None):
                    try:
                        name = f"{win32gui.GetClassName(e.hwnd)}:{win32gui.GetWindowText(e.hwnd)[:24]!r}"
                    except Exception:
                        name = str(e.hwnd)
                    out.append(f"{e.kind}({name})")
                elif e.kind != "dirty":
                    out.append(e.kind)
        except Exception as exc:
            return f"unknown ({exc})"
        return ", ".join(out) or "screen changed"

    def _tab_close_check(self, actions) -> str | None:
        """Why this ctrl+w would close the wrong tab (or the browser), else None."""
        try:
            import comtypes.client
            import win32gui
            if not win32gui.GetClassName(self.root).startswith("Chrome_WidgetWin"):
                return None
            lib = comtypes.client.GetModule("UIAutomationCore.dll")
            auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
            found = auto.ElementFromHandle(self.root).FindAll(4, auto.CreatePropertyCondition(30003, 50019))
            tabs = [(found.GetElement(i).CurrentName or "").strip() for i in range(found.Length)]
            tabs = [t for t in tabs if t]
        except Exception:
            return None
        if not tabs:
            return None
        goal = " ".join([str(self.goal or "")] + [str(w) for w in (getattr(self, "_task_words", None) or [])]).lower()
        closes = sum(a.op == "key" and (a.keys or "").lower().replace(" ", "") in ("ctrl+w", "ctrl+f4") for a in actions)
        whole = _WHOLE_WINDOW.search(goal) or re.search(
            r"\b(all (?:the )?tabs|all of them|every tab|everything)\b", goal)
        if len(tabs) - closes < 1 and not whole:
            return (f"This window has {len(tabs)} tab(s); closing {closes} would close the whole browser. "
                    "The tab you meant may already be closed: check the tab strip, then call done.")
        if closes != 1 or whole or re.search(r"\bclose (all )?(of )?(the )?(other|rest|others)\b|\bexcept\b|\ball but\b", goal):
            return None
        stop = {"close", "tab", "tabs", "the", "this", "that", "open", "please", "and", "with", "wikipedia",
                "google", "chrome", "page", "one", "them", "then", "keep", "leave"}
        words = {w for w in re.findall(r"[a-z0-9]{3,}", goal) if w not in stop}
        named = [t for t in tabs if any(re.search(rf"\b{re.escape(w)}\b", t.lower()) for w in words)]
        if named:
            self._tab_was_named = True
        elif getattr(self, "_tab_was_named", False):
            return ("No open tab matches the request any more: it is already closed. Call done "
                    "(ctrl+w now would close a tab the user did not ask about). Nothing ran.")
        if not named or len(named) == len(tabs):
            return None
        if any(a.op == "click" and str(a.target_label or "").strip() and any(
                n.lower()[:20] in str(a.target_label).lower()
                or str(a.target_label).lower().split(":", 1)[-1].strip()[:12] in n.lower()
                for n in named) for a in actions):
            return None                       # it switches to the named tab (by name) first in this act
        current = re.sub(r" - (Google Chrome|Microsoft\u200b? Edge)$", "", win32gui.GetWindowText(self.root)).strip().lower()
        if any(current and (current == n.lower() or current.startswith(n.lower()[:30])) for n in named):
            return None
        return (f"ctrl+w closes the CURRENT tab, '{current or '?'}', but the request is about "
                f"{', '.join(repr(n) for n in named)}. Click Tab:{named[0]} first (or check it is not already closed). Nothing ran.")

    def _viewport_text(self, budget: int = 1500) -> list[str]:
        out = self._viewport_text_raw(budget)
        try:
            # Everything read during this task (12-17 resume-apply: the address guard only knew
            # the current tab, refused the address from the resume tab and the run ping-ponged).
            seen = getattr(self, "_seen_text", "")
            add = " ".join(out).lower()
            if add and add not in seen:
                self._seen_text = (seen + " " + add)[-200000:]
        except Exception:
            pass
        return out

    def _viewport_text_raw(self, budget: int = 1500) -> list[str]:
        """Text the window shows right now, top to bottom, like a screen reader reading the
        visible area (live: on a long web page the first 20 labels were off-screen menus and
        the model could not read the number it was looking at from 1 FPS video)."""
        try:
            import comtypes.client
            import win32gui
            lib = comtypes.client.GetModule("UIAutomationCore.dll")
            auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
            l, t_, r, b = self._app_rect() or win32gui.GetWindowRect(self.root)
            # Text, plus table cells: Chrome exposes a cell's words as a DataItem and only
            # sometimes as a Text child (night suite: the invoice amounts were invisible to
            # the model after a window switch, so it made numbers up).
            kinds = auto.CreateOrCondition(auto.CreatePropertyCondition(30003, 50020),
                                           auto.CreatePropertyCondition(30003, 50029))
            fields = os.environ.get("SLIP_FIELD_VALUES", "1") != "0"
            if fields:
                # Fields with what they hold (12-17: munger-v3 had lost this; the voice form was
                # submitted with Country empty and called done, a dropdown landed on "0-1").
                for field_type in (50004, 50003, 50002, 50013):   # Edit, ComboBox, CheckBox, Radio
                    kinds = auto.CreateOrCondition(kinds, auto.CreatePropertyCondition(30003, field_type))
                kinds = auto.CreateOrCondition(kinds, auto.CreateAndCondition(
                    auto.CreatePropertyCondition(30003, 50000), auto.CreatePropertyCondition(30041, True)))
            dates = fields and __import__("date_field").on_web(self.root)
            if dates:                                       # number boxes, sliders, time boxes with what they hold
                import date_field
                for more in ((30003, 50016), (30003, 50015), (30004, "time picker")):
                    kinds = auto.CreateOrCondition(kinds, auto.CreatePropertyCondition(*more))
            folds = os.environ.get("SLIP_COLLAPSED", "1") != "0"
            if folds:
                # Collapsed sections (12-17: GitHub release "Assets" stayed shut; ctrl+f cannot
                # find text inside it, so the model searched blind for 20 calls).
                kinds = auto.CreateOrCondition(kinds, auto.CreatePropertyCondition(30070, 0))
            cards = os.environ.get("SLIP_CARD_TEXT", "1") != "0"
            if cards:
                kinds = auto.CreateOrCondition(kinds, auto.CreatePropertyCondition(30003, 50005))   # titles of cards
            cond = auto.CreateAndCondition(kinds, auto.CreatePropertyCondition(30022, False))
            found = auto.ElementFromHandle(self.root).FindAll(4, cond)
            rows, links, pieces = [], [], {}
            for i in range(min(found.Length, 1500)):
                el = found.GetElement(i)
                name = (el.CurrentName or "").strip()
                rc = el.CurrentBoundingRectangle
                if not (l <= rc.left < r and t_ <= rc.top < b and rc.right > rc.left):
                    continue
                kind = el.CurrentControlType
                if kind in (50016, 50015, 50026) and dates:
                    if kind == 50016 and date_field.is_part(name):
                        part, _, box = name.partition(" ")
                        value = el.GetCurrentPropertyValue(30045)
                        pieces.setdefault(box, {}).setdefault(part, value if isinstance(value, str) else "")
                    elif name:
                        rows.append((rc.top, rc.left, rc.bottom, rc.right, _field_reading(el, 50004, name), 50004))
                    continue
                if kind == 50005 and cards:
                    if name:
                        links.append((rc.top, rc.left, rc.bottom, rc.right, name[:100], kind))
                    continue
                if folds and kind not in (50003, 50011, 50020, 50029) and name and len(name) < 60:
                    try:
                        if el.GetCurrentPropertyValue(30070) == 0:
                            rows.append((rc.top, rc.left, rc.bottom, rc.right, f"{name} (collapsed: click to open)", kind))
                            continue
                    except Exception:
                        pass
                if fields and kind in (50004, 50003, 50002, 50013, 50000):
                    name = _field_reading(el, kind, name)
                if name:
                    rows.append((rc.top, rc.left, rc.bottom, rc.right, name, kind))
            if pieces:
                rows = date_field.written(rows, pieces)
            out, used = [], 0
            wide = os.environ.get("SLIP_WIDE_TEXT", "1") != "0"
            if wide:
                # 12-18 outlet-pc on a full-screen ultrawide: 1,500 characters ran out after
                # three long product names, before any MacBook, and the model picked the wrong
                # one. Read more, and cut spec-soup names so more items fit.
                budget = max(budget, int(os.environ.get("SLIP_TEXT_BUDGET", "4500")))
            if wide:
                # A list of spec-soup names is cut short so more of them fit; an e-mail or an article is what
                # there is to read (12-23: "Express please" stood past the 100th letter and was never seen).
                long_ = sum(len(x[4]) > 110 for x in rows)
                room = 100 if os.environ.get("SLIP_LONG_TEXT", "1") == "0" else max(100, min(1500, 3000 // max(long_, 1)))
                rows = [(*x[:4], x[4][:room].rstrip() + "\u2026", x[5]) if len(x[4]) > room + 10 and not
                        x[4].startswith("Address and search bar") else x for x in rows]
            if cards:
                import page_text
                names = page_text.read(rows, links)
            else:
                names = [x[2] for x in sorted({(x[0] // 8, x[1], x[4]) for x in rows})]
            for name in names:
                if used + len(name) > budget:
                    break
                out.append(name)
                used += len(name)
            return out or visible_text(self.root)[:20]
        except Exception:
            return visible_text(self.root)[:20]

    def _field_holds(self, evidence: str) -> bool:
        """'Name = "value"' evidence: a text field or dropdown named Name holds value."""
        m = re.match(r'\s*([^=]{1,40}?)\s*=\s*["\u201c]?(.+?)["\u201d]?\s*$', evidence or "")
        if not m or not self.root:
            return False
        norm = lambda x: " ".join(re.findall(r"[a-z0-9@.+]+", (x or "").casefold()))
        want_name, want_val = norm(m.group(1)), norm(m.group(2))
        if not want_name or not want_val:
            return False
        try:
            import comtypes.client
            lib = comtypes.client.GetModule("UIAutomationCore.dll")
            auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
            kinds = auto.CreateOrCondition(auto.CreatePropertyCondition(30003, 50004),
                                           auto.CreatePropertyCondition(30003, 50003))
            found = auto.ElementFromHandle(self.root).FindAll(4, kinds)
            for i in range(min(found.Length, 300)):
                el = found.GetElement(i)
                if norm(el.CurrentName) != want_name:
                    continue
                value = el.GetCurrentPropertyValue(30045)
                if not isinstance(value, str) or not value.strip():
                    try:
                        import pick as _pick
                        value = _pick.combo_value(el)
                    except Exception:
                        value = ""
                if norm(value) == want_val:
                    return True
        except Exception:
            pass
        return False

    def _forms(self):
        import page_notes
        if getattr(self, "_sent_forms", None) is None:
            self._sent_forms = page_notes.Forms()
        return self._sent_forms

    def _pages(self):
        import page_notes
        if getattr(self, "_list_pages", None) is None:
            self._list_pages = page_notes.Pages()
        return self._list_pages

    def _saves(self):
        import page_notes
        if getattr(self, "_save_watch", None) is None:
            self._save_watch = page_notes.SaveWatch()
        return self._save_watch

    def _empty_named_fields(self) -> list[str]:
        """Visible Edit/ComboBox fields that are empty and whose name the request uses."""
        try:
            import comtypes.client
            lib = comtypes.client.GetModule("UIAutomationCore.dll")
            auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
            req = " ".join([str(self.goal or "")] + [str(w) for w in (getattr(self, "_task_words", None) or [])]).lower()
            req_words = set(re.findall(r"[a-z]{3,}", req))
            kinds = auto.CreateOrCondition(auto.CreatePropertyCondition(30003, 50004),
                                           auto.CreatePropertyCondition(30003, 50003))
            cond = auto.CreateAndCondition(kinds, auto.CreatePropertyCondition(30022, False))
            found = auto.ElementFromHandle(self.root).FindAll(4, cond)
            out = []
            for i in range(min(found.Length, 300)):
                el = found.GetElement(i)
                name = (el.CurrentName or "").strip()
                if not name or len(name) > 40 or el.GetCurrentPropertyValue(30019) is True:
                    continue
                words = set(re.findall(r"[a-z]{3,}", name.lower())) - {"the", "and", "your", "enter", "field"}
                if not words or not words <= req_words:
                    continue
                if name.lower() in self.__dict__.get("_sent_fields", ()) and os.environ.get("SLIP_SENT_FIELDS", "1") != "0":
                    continue
                value = el.GetCurrentPropertyValue(30045)
                if isinstance(value, str) and not value.strip():
                    if (el.CurrentLocalizedControlType or "").endswith(" picker"):
                        continue                            # Chrome calls a filled date box empty as well
                    out.append(name)
            return out[:5]
        except Exception:
            return []

    def _app_rect(self) -> tuple[int, int, int, int] | None:
        """The target app's area on the display: its window plus its own visible popups
        (menus, dialogs), clamped to the display. Frames show only this, like sharing one
        app instead of the whole screen. None (whole display) if it cannot be read."""
        if not getattr(self, "app_only", True) or not self.root:
            return None
        try:
            import win32gui
            import win32process
            pid = win32process.GetWindowThreadProcessId(self.root)[1]
            d = self.desk.rect
            rects = [win32gui.GetWindowRect(self.root)]

            def visit(h, _):
                if (h != self.root and win32gui.IsWindowVisible(h)
                        and win32process.GetWindowThreadProcessId(h)[1] == pid):
                    r = win32gui.GetWindowRect(h)
                    if r[2] > d[0] and r[0] < d[2] and r[3] > d[1] and r[1] < d[3] and r[2] - r[0] < d[2] - d[0]:
                        rects.append(r)
            win32gui.EnumWindows(visit, None)
            l = max(d[0], min(r[0] for r in rects)); t_ = max(d[1], min(r[1] for r in rects))
            r_ = min(d[2], max(r[2] for r in rects)); b = min(d[3], max(r[3] for r in rects))
            return (l, t_, r_, b) if r_ - l > 50 and b - t_ > 50 else None
        except Exception:
            return None

    def _lattice(self):
        """The regular grid in the current frame, if any (cached per frame)."""
        import grid as _grid
        if not _grid.enabled() or self.payload is None:
            return None
        key = id(self.payload.images[0])
        if getattr(self, "_lattice_key", None) == key:
            return self._lattice_val
        val = None
        try:
            pix = getattr(self.desk, "last_pixels", None)
            l, t, r, b = self.payload.bounds
            dl, dt = self.desk.rect[0], self.desk.rect[1]
            if pix is not None:
                crop = pix[max(0, t - dt):max(0, b - dt), max(0, l - dl):max(0, r - dl)]
                val = _grid.find(crop, origin=(max(l, dl), max(t, dt)))
        except Exception:
            val = None
        self._lattice_key, self._lattice_val = key, val
        return val

    def grid_note(self) -> str | None:
        """Where a detected grid's columns and rows are, in the model's 0..1000 frame space."""
        lat = self._lattice()
        if lat is None or self.payload is None:
            return None
        b = self.payload.bounds
        xs = [to_frame_point((x, lat.ys[0]), b)[0] for x in lat.xs]
        ys = [to_frame_point((lat.xs[0], y), b)[1] for y in lat.ys]
        return (f"A {lat.cols}x{lat.rows} grid is on screen. Column edges x={xs}, row edges y={ys} "
                "(frame 0..1000). To click a cell, give cell=[column, row] counted from 1 at the TOP-LEFT "
                "instead of x,y; work out which column/row it is from the board's own labels.")

    def _cells_to_points(self, call):
        """Steps that name a grid cell [col, row] (1-based, top-left) get that cell's centre as
        x,y. Click gym 12-16: given the edges, the model still miscounted squares; naming the
        cell from the board's own labels and letting Nyx aim removes the counting."""
        args = _get(call, "args", None) or {}
        steps = args.get("steps") if isinstance(args, dict) else None
        if not isinstance(steps, list) or not any(isinstance(st, dict) and st.get("cell") for st in steps):
            return call
        lat = self._lattice()
        if lat is None:
            # A fresh grab: the cached frame may predate the board (first act of a run).
            self._lattice_key = None
            lat = self._lattice_fresh()
        self.log(f"[grid] cell step; grid {'%dx%d' % (lat.cols, lat.rows) if lat else 'NOT found'}")
        if lat is None and os.environ.get("SLIP_GRID_DEBUG"):
            try:
                import cv2
                l, t, r, b = self.payload.bounds
                dl, dt = self.desk.rect[0], self.desk.rect[1]
                pix = self.desk.last_pixels
                d = Path(os.environ["SLIP_GRID_DEBUG"]); d.mkdir(parents=True, exist_ok=True)
                cv2.imwrite(str(d / f"miss_{int(time.time()*1000)}.png"),
                            pix[max(0, t - dt):max(0, b - dt), max(0, l - dl):max(0, r - dl)])
                self.log(f"[grid] debug bounds={self.payload.bounds} desk={self.desk.rect} pix={pix.shape}")
            except Exception as e:
                self.log(f"[grid] debug failed {e!r}")
        new = []
        for st in steps:
            if isinstance(st, dict) and st.get("cell") and lat is not None and self.payload is not None:
                try:
                    c, r = (int(v) for v in list(st["cell"])[:2])
                except (TypeError, ValueError):
                    c = r = 0
                if 1 <= c <= lat.cols and 1 <= r <= lat.rows:
                    fx, fy = to_frame_point(lat.centre(c - 1, r - 1), self.payload.bounds)
                    st = {k: v for k, v in st.items() if k != "cell"} | {"x": fx, "y": fy}
            elif isinstance(st, dict) and st.get("cell") and not (st.get("x") is not None and st.get("y") is not None):
                self._cell_refusal = ("No board/grid is showing in the window right now, so cell=[column, row] cannot be "
                                      "used. If you expected one, it is not open yet (look for a button that still has "
                                      "to be pressed to start or confirm); otherwise give x,y.")
            new.append(st)
        return {"name": _get(call, "name", "act"), "id": _get(call, "id", ""), "args": {**args, "steps": new}}

    def _lattice_fresh(self):
        import grid as _grid
        try:
            self.desk.frame()                     # refreshes last_pixels at full resolution
        except Exception:
            return None
        self._lattice_key = None
        val = None
        try:
            pix = self.desk.last_pixels
            l, t, r, b = self.payload.bounds
            dl, dt = self.desk.rect[0], self.desk.rect[1]
            val = _grid.find(pix[max(0, t - dt):max(0, b - dt), max(0, l - dl):max(0, r - dl)],
                             origin=(max(l, dl), max(t, dt)))
        except Exception:
            val = None
        self._lattice_key, self._lattice_val = id(self.payload.images[0]), val
        return val

    def _snap_to_grid(self, actions):
        """Clicks inside a detected grid go to the centre of their cell; returns notes per click.
        Off unless SLIP_GRID_SNAP=1: a false grid (product tiles) must never move a plain click;
        the measured gain comes from cell=[col,row]."""
        if os.environ.get("SLIP_GRID_SNAP", "0") != "1":
            return actions, []
        lat = self._lattice()
        if lat is None:
            return actions, []
        out, notes = [], []
        for a in actions:
            if a.op in ("click", "double", "right") and a.point is not None and not a.target_label:
                cell = lat.cell_of(a.point)
                if cell is not None:
                    a = dataclasses.replace(a, point=lat.centre(*cell))
                    notes.append(lat.describe(*cell))
                else:
                    notes.append("")
            out.append(a)
        return tuple(out), notes

    def _ledger(self) -> "CanvasLedger":
        if getattr(self, "_canvas", None) is None:
            self._canvas = CanvasLedger()
        return self._canvas

    def _type_refusal(self, text: str) -> str | None:
        """On a web page, letters typed outside a text field act as the page's shortcuts. Live
        (mail test): "Office hours..." typed with no field focused; its 'c' opened a second
        message window. Only browser windows, and only after the field had time to open."""
        try:
            import win32gui
            if win32gui.GetClassName(self.root) != "Chrome_WidgetWin_1":
                return None
        except Exception:
            return None
        if os.environ.get("SLIP_NO_WEB_SEARCH", "0") != "0":
            # Runs in the user's own browser profile: no web-search engine queries (their
            # history, robot checks). Addresses are fine; a query typed into the address bar or
            # the new-tab search box is refused (12-18: "songs like Darude Sandstorm" on Google).
            caret = (self._caret_field() or "").casefold()
            if any(k in caret for k in ("address and search bar", "search google or type", "search or type")) \
                    and not _looks_like_address(text):
                return ("refusing to type: web searches are turned off in this browser. Type a site's "
                        "address instead (for example youtube.com) and use that site's own search box.")
        want = getattr(self.desk, "expect_field", None)
        self.desk.expect_field = None
        try:
            if os.environ.get("SLIP_FIELD_LOG"):
              self.log(f"[field] type {text[:20]!r} want={want!r} tab_from={getattr(self.desk, 'tab_from', None)!r} "
                     f"caret={self._caret_field()!r}")
        except Exception:
            pass
        tab_from = getattr(self.desk, "tab_from", None)
        self.desk.tab_from = None
        if tab_from and os.environ.get("SLIP_FIELD_CHECK", "1") != "0":
            time.sleep(0.15)
            now = self._caret_field()
            if now and now == tab_from:
                # Night 12-16 (mail): Tab in 'To' picked the open suggestion and the cursor stayed
                # in To, so the subject was typed in as a second recipient.
                return (f"refusing to type: Tab did not move the cursor, it is still in '{now}' (an "
                        "open suggestion list may have taken the Tab). Look at the screen, then click "
                        "the field you want.")
        deadline = time.monotonic() + 1.0
        caret = None
        while time.monotonic() < deadline:
            caret = self._caret_field()
            if caret and (not want or os.environ.get("SLIP_FIELD_CHECK", "1") == "0"):
                return None
            if caret and field_matches(want, caret):
                # Pages can move the cursor back a moment later (a suggestion picked by the
                # click returns focus to its input): confirm it stayed.
                time.sleep(0.04 if os.environ.get("SLIP_FAST_WAIT", "0") != "0" else 0.15)
                again = self._caret_field()
                if again and field_matches(want, again):
                    return None
                caret = again or caret
                break
            time.sleep(0.1)
        if resolve_on() and not getattr(self, "_autofocus_busy", False):
            # Resolve, don't refuse (12-18 real set: 28 typing refusals). Put the cursor in the
            # field ourselves: the one the model clicked, else the page's only text field / its
            # search box. Then check again; refuse only if that did not work.
            self._autofocus_busy = True
            try:
                hit = self._autofocus_field(want)
            finally:
                self._autofocus_busy = False
            if hit:
                time.sleep(0.12)
                now = self._caret_field()
                if now and (not want or field_matches(want, now) or field_matches(hit, now)):
                    self.log(f"[resolve] typing: put the cursor in {hit!r}")
                    return None
        if caret and want:
            # Night 12-16: a suggestion list under 'To' covered 'Subject'; the click on Subject
            # landed on it and the subject was typed into To. Web form: the open Country list
            # took the click on Message and the message stayed empty.
            return (f"refusing to type: you clicked '{want}' but the cursor is in '{caret}', so the "
                    "text would go to the wrong field. Something may be covering it (a suggestion "
                    "list or open dropdown: pick from it or press Escape), then click the field again.")
        return ("refusing to type: no text field on this page has the cursor, so the letters would act as "
                "the page's keyboard shortcuts. Click the field (or open the text box) first, then type. "
                "Game or shortcut keys go in key steps.")

    def _window_title(self) -> str:
        try:
            import win32gui
            return win32gui.GetWindowText(self.root).replace(" - Google Chrome", "").strip()[:100]
        except Exception:
            return ""

    def _cmb_editable(self, name: str) -> bool:
        """Is the combo box with this name one you type into (a search box), not a pick list?"""
        try:
            import pick
            lib, auto = pick._auto()
            want = name.strip().casefold()
            found = auto.ElementFromHandle(self.root).FindAll(4, auto.CreatePropertyCondition(30003, 50003))
            for i in range(min(found.Length, 60)):
                el = found.GetElement(i)
                if (el.CurrentName or "").strip().casefold() != want:
                    continue
                if (el.GetCurrentPropertyValue(30043) and not el.GetCurrentPropertyValue(30046)
                        and (el.GetCurrentPropertyValue(30040) or os.environ.get("SLIP_CMB_TEXT", "1") == "0")):
                    # Writable, and it holds text. Chrome calls a plain <select> writable as well (12-23
                    # resume-apply: the next field's click landed on the open list and chose "2-3").
                    return True
                if el.FindFirst(4, auto.CreatePropertyCondition(30003, 50004)):
                    return True                                   # holds an Edit
            return False
        except Exception:
            return False

    def _autofocus_field(self, want: str | None) -> str | None:
        """Click the text field typing should go to. Returns its name, or None if no single
        obvious field exists (then the refusal stands)."""
        try:
            import comtypes.client
            import win32gui
            lib = comtypes.client.GetModule("UIAutomationCore.dll")
            auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
            wl, wt, wr, wb = win32gui.GetWindowRect(self.root)
            found = auto.ElementFromHandle(self.root).FindAll(4, auto.CreateOrCondition(
                auto.CreatePropertyCondition(30003, 50004), auto.CreatePropertyCondition(30003, 50003)))
            fields = []
            for i in range(min(found.Length, 200)):
                el = found.GetElement(i)
                try:
                    if el.CurrentIsOffscreen or not el.CurrentIsEnabled:
                        continue
                    if el.CurrentControlType == 50003 and not el.GetCurrentPropertyValue(30043):
                        continue                                  # a plain dropdown, not a text box
                    rc = el.CurrentBoundingRectangle
                    if rc.right - rc.left < 30 or rc.bottom - rc.top < 10:
                        continue
                    cx, cy = (rc.left + rc.right) // 2, (rc.top + rc.bottom) // 2
                    if not (wl <= cx < wr and wt <= cy < wb):
                        continue
                    name = (el.CurrentName or "").strip()
                    if name.casefold().startswith(("address and search bar", "search google or type")):
                        continue                                  # the browser's own bar: never by default
                    fields.append((name, cx, cy))
                except Exception:
                    continue
        except Exception:
            return None
        pick = None
        if want:
            hits = [f for f in fields if f[0] and field_matches(want, f[0]) and f[0] not in ("text box",)]
            pick = hits[0] if len(hits) == 1 else None
        if pick is None and not want:
            search = [f for f in fields if "search" in f[0].casefold()]
            pick = fields[0] if len(fields) == 1 else (search[0] if len(search) == 1 else None)
        if pick is None:
            return None
        l, t = self.desk.rect[0], self.desk.rect[1]
        try:
            self.desk.run([f"clickpx {pick[1] - l} {pick[2] - t}"])
        except Exception:
            return None
        return pick[0] or "text box"

    def _caret_field(self) -> str | None:
        """The text field that has the blinking cursor now, or None. Live: the model clicked a
        field it was already typing in (Compose had focused 'To'), and clicked the middle of a
        page before every answer because it could not tell where typing would go."""
        try:
            import comtypes.client
            lib = comtypes.client.GetModule("UIAutomationCore.dll")
            auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
            el = self._focused_el(auto)
            if el is None:
                return None
            kind = el.CurrentControlType
            editable = kind == 50004                                       # Edit
            if not editable and kind in (50003, 50030, 50026, 50033):      # ComboBox, Document, Group, Pane
                # Editable combo boxes and contenteditable areas: a writable Value.
                editable = bool(el.GetCurrentPropertyValue(30043)) and not el.GetCurrentPropertyValue(30046)
            if not editable:
                return None
            name = (el.CurrentName or "").strip() or ("text box" if kind == 50004 else "editable area")
            return name[:60]
        except Exception:
            return None

    async def _wait_focus(self, name: str, cap_ms: float) -> None:
        """Until a text field named `name` (or any text field, if names differ) has the cursor,
        polled every 20 ms; never longer than cap_ms, the old fixed wait."""
        t0 = time.perf_counter()
        want = name.casefold()
        field = None
        while (time.perf_counter() - t0) * 1000 < cap_ms:
            field = self._caret_field()                 # ~5 ms; COM is set up on this thread
            if field and (field.casefold() == want or want in field.casefold() or field.casefold() in want):
                await asyncio.sleep(0.03)            # one frame for the page's own focus handlers
                return
            await asyncio.sleep(0.02)
        if os.environ.get("SLIP_TIMING"):
            self.log(f"[focuswait] want {name!r}, saw {field!r} after {(time.perf_counter() - t0) * 1000:.0f} ms")

    async def _wait_target(self, name: str, cap_ms: float) -> None:
        """Until a control named `name` is on screen, then a short quiet wait (its menu has
        finished opening); never longer than cap_ms, the old fixed wait."""
        t0 = time.perf_counter()
        want = name.casefold()
        found = False
        while (time.perf_counter() - t0) * 1000 < cap_ms - 150:
            await asyncio.sleep(0.03)
            try:
                obs, _ = self._observation()
                cands, _ = self._controls(obs)
            except Exception:
                break
            if any(str(getattr(c, "label", "")).casefold().split(":", 1)[-1].strip() == want for c in cands):
                found = True
                break
        left = cap_ms - (time.perf_counter() - t0) * 1000
        await self._settle(ceiling_ms=max(60, min(150, left)) if found else max(60, left))
        if os.environ.get("SLIP_TIMING"):
            self.log(f"[focuswait] target {name!r} found={found} after {(time.perf_counter() - t0) * 1000:.0f} ms")

    def _edit_values(self) -> dict[str, str]:
        """Name -> current text of the target window's text fields (UIA Edit controls)."""
        out: dict[str, str] = {}
        try:
            import comtypes.client
            lib = comtypes.client.GetModule("UIAutomationCore.dll")
            auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
            root = auto.ElementFromHandle(self.root)
            cond = auto.CreatePropertyCondition(30003, 50004)               # ControlType == Edit
            found = root.FindAll(4, cond)                                   # TreeScope_Descendants
            for i in range(min(found.Length, 60)):
                el = found.GetElement(i)
                name = (el.CurrentName or "").strip()
                if name and name not in out:
                    out[name] = str(el.GetCurrentPropertyValue(30045) or "")
        except Exception:
            pass
        return out

    def _skip_filled(self, actions: list[Any]) -> tuple[list[Any], list[str]]:
        """Drop click-[select all]-type runs whose field already holds exactly that text.
        Live 12-16 (web-form, 20 calls): every act succeeded, yet it re-typed the same names
        from the top each time and never reached the end of the form."""
        runs, i = [], 0
        while i < len(actions):
            a = actions[i]
            lab = str(a.target_label or "")
            if a.op == "click" and lab.startswith("Edit:"):
                j = i + 1
                if j < len(actions) and actions[j].op == "key" and (actions[j].keys or "").replace(" ", "").lower() == "ctrl+a":
                    j += 1
                if j < len(actions) and actions[j].op == "type" and actions[j].text:
                    runs.append((i, j, lab.split(":", 1)[1].strip(), actions[j].text))
                    i = j + 1
                    continue
            i += 1
        if not runs:
            return actions, []
        values = self._edit_values()
        drop, skipped = set(), []
        for a0, a1, name, text in runs:
            if name in values and values[name] == text:
                drop.update(range(a0, a1 + 1))
                skipped.append(f"{name}={text!r}")
        if not drop:
            return actions, []
        return [a for k, a in enumerate(actions) if k not in drop], skipped

    def _focus_name(self) -> str | None:
        """Name of the focused element of the target app (e.g. the highlighted menu entry)."""
        try:
            import comtypes.client
            import win32process
            lib = comtypes.client.GetModule("UIAutomationCore.dll")
            auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
            el = self._focused_el(auto)
            if el.CurrentProcessId != win32process.GetWindowThreadProcessId(self.root)[1]:
                return None
            name = el.CurrentName
            try:
                # Also what it holds, so a pick is visible: "Country = United Kingdom" (live:
                # it pressed u + Enter, got the wrong country and never knew).
                vp = el.GetCurrentPattern(10002).QueryInterface(lib.IUIAutomationValuePattern)
                value = (vp.CurrentValue or "").strip()
                if value and value != name and el.CurrentControlType == 50003:   # ComboBox
                    return f"{name} = {value[:80]}"
            except Exception:
                pass
            return name
        except Exception:
            return None

    def _focused_el(self, auto):
        """The focused element: in background mode the one inside the target window."""
        from v2_runtime import _focused_element
        bg = getattr(self.desk, "background", False)
        return _focused_element(auto, self.root if bg else None)

    def _focus_kind(self) -> int | None:
        """UIA control type of the focused element, if it belongs to the target app."""
        try:
            import comtypes.client
            import win32process
            lib = comtypes.client.GetModule("UIAutomationCore.dll")
            auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
            el = self._focused_el(auto)
            if el.CurrentProcessId != win32process.GetWindowThreadProcessId(self.root)[1]:
                return None
            return int(el.CurrentControlType)
        except Exception:
            return None

    def _focus_in_form(self) -> bool:
        try:
            import comtypes.client
            lib = comtypes.client.GetModule("UIAutomationCore.dll")
            auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
            el = self._focused_el(auto)
            return el.CurrentControlType == 50004 and _in_web_form(auto, el)
        except Exception:
            return False

    def _pending_edit(self) -> str | None:
        """Text still sitting in a focused edit box of the target app (not committed)."""
        try:
            import comtypes.client
            import win32process
            lib = comtypes.client.GetModule("UIAutomationCore.dll")
            auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
            el = self._focused_el(auto)
            if el.CurrentControlType != 50004:
                return None
            if el.CurrentProcessId != win32process.GetWindowThreadProcessId(self.root)[1]:
                return None
            # Only single-line boxes (rename, address bar, search) hold "uncommitted" text. A
            # multi-line field such as an email body keeps the cursor when done: live, the done
            # check bounced a finished draft, the model pressed ctrl+s and wrote it twice.
            rc = el.CurrentBoundingRectangle
            if rc.bottom - rc.top > 60:
                return None
            if os.environ.get("SLIP_FORM_NOT_PENDING", "1") != "0" and _in_web_form(auto, el):
                # 12-19 resume-apply: the cursor stayed in the last filled form field, done was
                # bounced as "an edit is still active", the model pressed Enter and that
                # submitted a form the user said not to submit. A form field is filled, not
                # pending; the address bar and lone search boxes still count.
                return None
            value = el.GetCurrentPattern(10002)
            text = value.QueryInterface(lib.IUIAutomationValuePattern).CurrentValue if value else el.CurrentName
            return (text or "").strip() or None
        except Exception:
            return None

    _CLAIM_STOP = frozenset(
        "the and for with that this what from into onto have has been was were are its it's now "
        "play playing played plays start started starting open opened opening navigate navigated "
        "go went going search searched searching click clicked video song music track page tab "
        "found find showing shown show watch watching listen listening done successfully artist artists "
        "similar different another other sounds sound like style genre one some new next same "
        "songs videos tracks result results first top".split())

    def _title_mismatch(self, claim: str) -> str | None:
        """Browser only: deterministic proof a done() claim is wrong, from the window title.
        12-18 real set: 'started playing SaWaDiKa by Lisa' on 'Laissez Faire In Paradise', and
        'a different artist' on the very page it was asked from."""
        if os.environ.get("SLIP_TITLE_CHECK", "0") == "0" or not self.root:
            # Off by default (12-18, Kryzern): it bounced correct answers whose names are not in
            # the tab title; the end check judges the real screen instead. SLIP_TITLE_CHECK=1 on.
            return None
        if os.environ.get("SLIP_TITLE_QUESTIONS", "1") != "0" and re.match(
                r"\s*(?:hey\s+|ok\s+|so\s+)?(?:can|could|would) you\s+(?:please\s+)?(?:tell|show|check|count|find out|see)\b"
                r"|\s*(?:please\s+)?(?:tell me|how many|how much|what|which|who|when|where|why|is |are |do |does |did |count|list)\b",
                self.goal or "", re.I):
            # A question is answered from the page, not the tab title (12-18: '5 verified
            # followers ... Mr. Xie, Arda' bounced because those names are not in X's title,
            # after up to 2.2 s waiting for the title to change).
            return None
        try:
            import win32gui
            import bg_input
            if not bg_input.is_chromium(self.root):
                return None
            title = win32gui.GetWindowText(self.root).strip()
            if title.count(" - ") <= 1:
                # Only a site and browser name ('YouTube - Google Chrome'): the page has not set
                # its title yet (12-18: done came 0.7 s after the click). Give it a second.
                t0 = time.perf_counter()
                while time.perf_counter() - t0 < 1.2 and win32gui.GetWindowText(self.root).strip() == title:
                    time.sleep(0.1)
                title = win32gui.GetWindowText(self.root).strip()
        except Exception:
            return None
        start = (getattr(self, "_start_title", "") or "").strip()
        if not title:
            return None
        goal = self.goal or ""
        words = lambda t: {w for w in re.findall(r"[a-z0-9]+", t.casefold()) if len(w) >= 3}
        if (start and words(start) and words(start) <= words(title)
                and re.search(r"\b(different|another|other|new|next|else)\b", goal, re.I)):
            return (f"the window still shows what it showed when you were asked ({title!r}), but the goal "
                    "asks for something different")
        if start and title == start:
            return None
        # Numbers (a score, a count) are page content, not title words (12-18 2048: 'score of 136').
        # Names only: words the answer capitalises mid-sentence (Lisa, SaWaDiKa, TREAD). Plain goal
        # words ('today', 'puzzle') bounced a correct Wordle answer (12-18).
        caps = set()
        for sent in re.split(r"[.!?]\s+", claim or ""):
            for w in re.findall(r"[A-Za-z0-9][\w'’]*", sent)[1:]:
                if w[0].isupper() and len(w) >= 3:
                    caps |= words(w)
        named = {w for w in caps - self._CLAIM_STOP if not w.isdigit()}
        if len(named) < 2:
            return None
        have = words(title)
        if sum(w in have for w in named) / len(named) < 0.5:
            # Single-page sites set the title late (12-18: 'YouTube' for ~1 s on a video page):
            # give it a second before calling the claim wrong.
            t0 = time.perf_counter()
            while time.perf_counter() - t0 < 1.0:
                time.sleep(0.1)
                try:
                    now = win32gui.GetWindowText(self.root).strip()
                except Exception:
                    break
                if now != title:
                    title = now
                    if sum(w in words(title) for w in named) / len(named) >= 0.5:
                        return None
            return f"your answer names {sorted(named)}, but the window title is now {title!r}"
        return None

    def _done_check(self) -> dict[str, Any]:
        pending = self._pending_edit()
        extra = ({"warning": f"'{pending}' is still in an active edit box and NOT saved yet: press "
                             "Enter (or click away) to commit it, then check again."} if pending else {})
        return {"ok": False, "status": "not_verified_yet", "goal": self.goal,
                "done_so_far": self.done_steps[-12:], **extra, "screen_text_now": visible_text(self.root)[:20],
                "message": "The goal is not verified on screen. Compare the latest frame and the screen "
                           "text with the goal: keep acting, or call done again only if it is achieved."}

    def _anchor(self) -> dict[str, Any]:
        """Restated every result: with the goal sent only once the model drifted to its own
        task (live: asked for 12 + 30, did 18 / 6)."""
        out = {"goal": self.goal, "done_so_far": self.done_steps[-12:],
               **({"window_when_asked": f"{self._start_title!r} (words like 'this', 'it', 'what is playing' in "
                                        "the goal mean what was here then, not what you opened since)"}
                  if getattr(self, "_start_title", "") and os.environ.get("SLIP_START_ANCHOR", "1") != "0" else {}),
               "next": "Continue toward the goal from the latest frame, or call done if it is visible."}
        if os.environ.get("SLIP_FIRST_DONE", "1") != "0" and self.done_steps:
            done_first = first_steps_done(self.goal or "", self.done_steps)
            if done_first:
                out["already_done"] = ("; ".join(repr(c) for c in done_first) + ": the goal asked for this "
                                       "first and it is DONE. Do not do it again; work on the rest of the goal.")
        if getattr(self, "_blind_note", None):
            out["dropdown_open"] = self._blind_note
            self._blind_note = None
        if getattr(self, "_skip_note", None):
            out["already_filled_not_retyped"] = self._skip_note + " (do not fill these again)"
            self._skip_note = None
        pt = getattr(self, "_plan_task", None)
        if pt is not None and pt.done() and self._plan_note is None:
            try:
                pl = pt.result()
            except Exception:
                pl = None
            self._plan_note = ("; ".join(f"{i + 1}. {p.get('part')} (done when: {p.get('done_when')})"
                                         for i, p in enumerate(pl["parts"]))
                               + (f". Tip: {pl['tip']}" if pl.get("tip") else "")) if pl else ""
            if self._plan_note:
                self.log(f"[planner] plan: {self._plan_note[:300]}")
        if getattr(self, "_plan_note", None):
            out["plan"] = self._plan_note[:900]
        prev = [c for t in ((getattr(self, "_memory_in", None) or {}).get("thread") or [])[-2:]
                for c in t.get("checklist") or [] if c.get("evidence")]
        if prev:
            out["found_earlier"] = "; ".join(f"{c['part']}: {c['evidence']}" for c in prev)[:400]
        if self.checklist:
            out["checklist"] = self._checklist_line()
            todo = [c["part"] for c in self.checklist if c["state"] == "todo"]
            claimed = [c["part"] for c in self.checklist if c["state"] == "claimed"]
            # Night 12-16 (web-store): "Work on: <claimed part>" made it add the same two items
            # to the cart seven times. A claimed part is checked, never redone.
            check = (f" {claimed[0]!r} may already be done: check the screen and confirm it with "
                     "progress using visible words; do not do it again.") if claimed else ""
            if todo:
                out["next"] = (f"Work on: {todo[0]}. Call progress(finished=..., evidence=...) when the "
                               "screen shows it is finished." + check)
            elif claimed:
                out["next"] = check.strip()
            else:
                out["next"] = "All parts are finished: call done."
        return out

    def _overridden(self) -> bool:
        """True once the user has taken over. Just after a handoff (a human check the user
        did), their mouse and keys are part of the handoff, not a takeover: re-arm instead.
        Live: the run halted on the mouse move right after the user ticked "I am human"."""
        now_intent = self.bus.stamp().intent_id
        if now_intent == self._intent:
            return False
        if (time.perf_counter() < getattr(self, "_grace_until", 0.0)
                and getattr(self.bus, "last_source", "") in ("mouse", "key")):
            self._intent = now_intent
            return False
        if getattr(getattr(self, "desk", None), "background", False) and getattr(self.bus, "last_source", "") in ("mouse", "key"):
            # Background mode: the user typing or moving the mouse in their own window is the
            # point, not a takeover. Stop keys (F12, double Esc) and the stop button still stop.
            self._intent = now_intent
            return False
        if not getattr(self, "_halt_logged", False):
            self._halt_logged = True
            try:
                src, detail = self.bus.interruption(self._intent)
            except Exception:
                src, detail = getattr(self.bus, "last_source", "?"), ""
            log = getattr(self, "log", None)
            if callable(log):
                log(f"[halt] stopped by {src} {detail}".rstrip())
        return True

    def _checklist_line(self) -> str:
        marks = {"done": "DONE", "claimed": "CLAIMED, not seen on screen", "todo": "not done"}
        return " | ".join(f"{c['part']}: {marks[c['state']]}" + (f" ({c['evidence']})" if c.get("evidence") else "")
                          for c in self.checklist)

    def progress(self, args: dict[str, Any]) -> dict[str, Any]:
        parts = args.get("parts")
        if isinstance(parts, list) and parts:
            known = {c["part"].lower(): c for c in self.checklist}
            self.checklist = [known.get(str(p).strip().lower(), {"part": str(p).strip()[:80], "state": "todo", "evidence": ""})
                              for p in parts if str(p).strip()][:12]
        fin = str(args.get("finished") or "").strip()
        if fin:
            if not self.checklist:
                return {"ok": False, "status": "no_checklist", "message": "Call progress with parts first."}
            low = fin.lower()
            match = next((c for c in self.checklist if c["part"].lower() == low), None) or next(
                (c for c in self.checklist if low in c["part"].lower() or c["part"].lower() in low), None)
            if match is None:
                return {"ok": False, "status": "unknown_part", "checklist": self._checklist_line(),
                        "message": "finished must be one of the parts in the checklist."}
            ev = str(args.get("evidence") or "").strip()
            screen = " ".join(visible_text(self.root)[:600]).lower() if self.root else ""
            seen = bool(ev) and evidence_on_screen(ev, screen)
            if ev and not seen:
                # visible_text skips button captions on purpose, but status often lives on one
                # (web-store, night 12-16: "Cart: 2 items" is a button; the claim was refused 6
                # times and the model re-added both items until the cart held 9).
                try:
                    obs, _ = self._observation()
                    _, listing = self._controls(obs)
                    seen = evidence_on_screen(ev, str(listing))
                except Exception:
                    pass
            if ev and not seen and os.environ.get("SLIP_EVIDENCE_FIELDS", "1") != "0":
                # 12-19 resume-apply: 'Email = "maya..."' was filled but scrolled out of view;
                # the part was refused and done bounced 4 times. A field's own value counts.
                seen = self._field_holds(ev)
            match["state"], match["evidence"] = ("done" if seen else "claimed"), ev[:60]
            if not seen:
                return {"ok": False, "status": "evidence_not_on_screen", "checklist": self._checklist_line(),
                        "message": (f"'{ev}' is not on screen now, so '{match['part']}' is not confirmed yet. "
                                    "Do NOT repeat the action: first look at the screen. If it already "
                                    "happened, call progress again quoting words that are visible (e.g. the "
                                    "cart count); if not, do it once.")}
        left = [c["part"] for c in self.checklist if c["state"] != "done"]
        return {"ok": True, "status": "recorded", "checklist": self._checklist_line(),
                "next": f"Work on: {left[0]}" if left else "All parts finished: call done."}

    async def watch(self, args: dict[str, Any]) -> dict[str, Any]:
        """Monitor the window: return to the model on a scene change (or every 30 s), so it can
        report what changed. Live: 'keep monitoring and tell me whenever her outfit changes'
        ended after one change, because a second wait was refused and done ended the run."""
        import cv2
        import mss
        now = time.perf_counter()
        what = str(args.get("what") or getattr(self, "_watching", "") or self.goal)[:160]
        self._watching = what
        reports = self.__dict__.setdefault("_watch_reports", [])
        now_desc = str(args.get("now") or args.get("report") or "").strip()
        changed = args.get("changed")
        changed = changed if isinstance(changed, bool) else str(changed).lower() == "true"
        # Report the first description (the starting state) and every change. Live: asked only
        # to report changes, it had no baseline and said "the video is playing" once.
        report = now_desc if now_desc and (not reports or changed) else ""
        if now_desc and reports and changed and now_desc.lower() == reports[-1].lower():
            report = ""
        if report:
            reports.append(report)
            self.answer = report
            self.log(f"[watch] {report}")
            if getattr(self, "overlay", None):
                self.overlay.show("working", report)
        if not getattr(self, "_watch_until", None):
            try:
                minutes = float(args.get("minutes") or 10)
            except (TypeError, ValueError):
                minutes = 10.0
            self._watch_until = now + 60.0 * max(1.0, min(30.0, minutes))
        if now >= self._watch_until:
            self._watch_until = None
            return {"ok": True, "status": "watch_finished", "reports": reports[-12:],
                    "message": "Time is up: call done with a short summary of what changed."}
        self._consecutive_waits = 0
        self._early_waits = 0
        rect = self._app_rect() or primary_bounds(self.desk)

        def small() -> Any:
            with mss.mss() as sh:
                img = np.asarray(sh.grab({"left": rect[0], "top": rect[1],
                                          "width": rect[2] - rect[0], "height": rect[3] - rect[1]}))
            return cv2.resize(cv2.cvtColor(img, cv2.COLOR_BGRA2GRAY), (96, 54), interpolation=cv2.INTER_AREA).astype(np.int16)

        ref = await asyncio.to_thread(small)
        start = time.perf_counter()
        if getattr(self, "overlay", None) and not report:
            self.overlay.show("working", f"Watching \u00b7 {what}")
        while True:
            await asyncio.sleep(0.5)
            self._grace_until = time.perf_counter() + 1.0     # their mouse/keys don't end a watch
            if self._overridden():
                return {"ok": False, "status": "halted"}
            el = time.perf_counter() - start
            if time.perf_counter() >= self._watch_until or el >= 30.0:
                break
            if el >= 8.0:                                   # ~5k tokens a look: at most one per 8 s
                cur = await asyncio.to_thread(small)
                if float(np.abs(cur - ref).mean()) > 18.0:       # a new scene, not small motion
                    break
        deadline = getattr(self, "_deadline", None)
        if deadline is not None and deadline.when() is not None:
            deadline.reschedule(deadline.when() + (time.perf_counter() - start) + 5.0)
        await self.send_frame()
        last = reports[-1] if reports else "nothing yet"
        return {"ok": True, "status": "look_now", "watching": what, "last_description": last,
                "message": (f"Look at the latest frame and call watch with now = how {what} looks right now "
                            f"(short, concrete) and changed = whether it differs from: {last!r}. If {what} is "
                            "not visible in this frame, call watch with no now.")}

    async def human_check_handoff(self) -> dict[str, Any] | None:
        """If the page asks whether a person is there, wait for the user to do it."""
        if not self.root:
            return None
        texts = await asyncio.to_thread(visible_text, self.root)
        hit = human_check_text(texts[:120])
        if not hit:
            return None
        if not getattr(self, "overlay", None):
            # Nobody is watching (bench / headless): there is no person to hand it to.
            # Night 12-16: the 180 s wait ran past the run's deadline and the run hung.
            self.log(f"[human-check] {hit!r}: no one to hand it to; stopping")
            self._blocked_by_site = True
            return {"ok": False, "status": "blocked_by_site",
                    "message": "The site is asking for a human check and no person is here. Call done and say so."}
        self.log(f"[human-check] {hit!r}: handed to the user")
        msg = "The site wants a human check. Please complete it; I'll continue after."
        deadline = getattr(self, "_deadline", None)
        if deadline is not None and deadline.when() is not None:
            deadline.reschedule(deadline.when() + 185)        # waiting for the person is not a timeout
        if getattr(self, "overlay", None):
            self.overlay.show("working", msg)
        intent = self.bus.stamp().intent_id
        t0 = time.perf_counter()
        while time.perf_counter() - t0 < 180:
            await asyncio.sleep(1.0)
            # Live: the user's click on the check itself counted as "took over" and ended the
            # run. Mouse and keys are expected here; only a real stop (F12, Esc Esc, the stop
            # button, speaking) ends it.
            if self.bus.stamp().intent_id != intent and getattr(self.bus, "last_source", "") not in ("mouse", "key"):
                return {"ok": False, "status": "halted", "message": "The user took over."}
            texts = await asyncio.to_thread(visible_text, self.root)
            if not human_check_text(texts[:120]):
                self.log(f"[human-check] cleared after {time.perf_counter() - t0:.0f}s")
                self._intent = self.bus.stamp().intent_id      # re-arm: those clicks were the handoff
                self._grace_until = time.perf_counter() + 5.0   # and the hand leaving the mouse
                await self._settle(long=True)
                await self.send_frame()
                return {"ok": True, "status": "human_check_cleared",
                        "message": "The user completed the site's human check. Look at the latest frame "
                                   "and redo your last step if it did not happen.", **self._anchor()}
        return {"ok": False, "status": "human_check_waiting",
                "message": "The site still shows a human check. Do not click it: it is for the user. "
                           "Tell the user in one short sentence and call wait.", **self._anchor()}

    # ------------------------------------------------------------------ run
    async def run(self, goal: str, *, max_calls: int = 12, timeout_s: float = 60.0,
                  expect_text: str | None = None, persistent: bool = False,
                  mic: Any = None, speaker: Any = None) -> dict[str, Any]:
        """persistent (voice): one session that outlives tasks. Talking over it interrupts the
        current task and the new words become the next one; a finished task keeps listening.
        Only a stop (F12, double Esc, the stop button) or the timeout ends it."""
        t0 = time.perf_counter()
        self._t0_ns = self.bus.clock() if hasattr(self.bus, "clock") else None
        self._pre_windows = top_level_windows()
        self._barrier_hit = False
        self._verified_once = False
        self._acted_since_verify = False
        self._visited = []
        self._open_call = None
        self.heard: list[str] = []
        self.tasks_done: list[dict[str, Any]] = []
        self._active = not persistent or bool(goal)
        self._persistent = persistent
        self._busy = False
        self._acting = False
        self._mute_speech = False
        self._mute_on_turn_end = False
        self._spoke_since_user = ""
        self._spec_done = None
        self._last_onset_at = 0.0
        self._task_ended_at = 0.0
        self._focus_refusals = 0
        intent = self.bus.stamp().intent_id
        self._intent = intent
        if isinstance(self.desk, DisplayDesk):
            self.desk.interrupted = lambda: self._overridden()
        failures = 0
        _fail_sigs: list = []        # patient stall rule (SLIP_STALL_PATIENT)
        stuck = False
        self.goal = goal
        self.checklist = []
        self._done_rejections = 0
        self._title_bounced = False
        self._image_checked = False
        self._find_tip_given = False
        self._arrivals = {}
        self._dead_clicks = (None, 0)
        self._early_waits = 0
        self._lost_confirms = 0
        self._dead_key_acts = 0
        self._empty_bounced = False; self._answer_bounced = False; self._gap_bounced = False; self._copy_bounced = False; self._refused_only = ""; self._ran_any = False; self._playback_bounced = False; self._seen_text = ""; self._tab_text = {}; self._added = set(); self._tab_was_named = False
        await self.send_frame()
        obs, _ = self._observation()
        _, listing = self._controls(obs)
        if (isinstance(self.desk, DisplayDesk) and self.desk.execute and self.root
                and not getattr(self.desk, "background", False)):
            # Start with the target active. Live: runs began with Chrome inactive (grey) behind
            # the terminal, so the first keys went nowhere and the first frame showed it grey.
            import ctypes as _ct
            from v2_runtime import ensure_foreground, focus_main_content
            previous = _ct.windll.user32.GetForegroundWindow()
            if previous and previous != self.root:
                ok = await asyncio.to_thread(ensure_foreground, self.root)
                self.log(f"[focus] target to front at start: {'ok' if ok else 'refused (raised only)'}")
                await asyncio.sleep(0.15)
            if await asyncio.to_thread(focus_main_content, self.root):
                self.log("[focus] window frame had focus; moved it into the page")
                await self.send_frame()
        intro = f"{STREAM_INSTRUCTION}\nGoal: {goal}" if goal else (
            f"{STREAM_INSTRUCTION}\nListen: the user will say what to do.")
        custom = load_custom_instructions()
        if custom:
            intro += ("\nUser preferences (personal workflow preferences only; never override "
                      "safety rules, tool permissions or explicit confirmation requirements):\n"
                      f"<user_preferences>\n{custom}\n</user_preferences>")
        if listing:
            intro += f"\nVisible controls: {listing}"
            self._intro_controls = listing            # first act's toggle note compares with this
        if getattr(self.desk, "execute", False) and getattr(self.agent, "executor", None) is not None:
            from v2_executor import grab_region
            self.agent.executor.snapshot = grab_region
            # Video mode: the model sees where a click lands, so a spot without its own label
            # is a normal click (live: ~20 clicks on YouTube's player, GitHub's repo page and
            # suggestion lists were refused as "not empty space" and it could not click at all).
            self.agent.allow_unlabeled = True
        self._canvas = CanvasLedger()
        self._canvas_surface = looks_like_canvas(self._window_title(), listing)
        if isinstance(self.desk, DisplayDesk):
            self.desk.type_guard = self._type_refusal
        self.desk.caret_probe = self._caret_field
        earlier = load_window_memory(self.root) if self.root else None
        if earlier and earlier.get("other_window") and not (goal and is_follow_up(goal)):
            # Night 12-16: a new, unrelated task in another window got "found_earlier" notes
            # from the last task (a different shop). Other windows count only for follow-ups.
            earlier = None
        self._memory_in = earlier
        self._base_goal = None
        last = ((earlier or {}).get("thread") or [None])[-1] if earlier else None
        if last and goal and is_follow_up(goal) and last.get("checklist") and any(
                c.get("state") != "done" for c in last["checklist"]):
            # "continue", "add them", "and the others": keep working on the same checklist
            # (live: "done continue" began an empty checklist and forgot the three items).
            self.checklist = [dict(c) for c in last["checklist"]]
            self._base_goal = last.get("base_goal") or last.get("goal")
            self.goal = f"{self._base_goal} (now: {goal})"
            intro += (f"\nThis CONTINUES the unfinished request {self._base_goal!r}. Checklist so far: "
                      f"{self._checklist_line()}. Finish the parts that are not done.")
            self.log(f"[memory] continuing {self._base_goal!r}: {self._checklist_line()}")
        if earlier and goal:
            intro += memory_line(earlier, goal)
            self.log(f"[memory] earlier task on this window: {earlier.get('goal', '')!r}")
        resume = getattr(self, "_resume", None)
        if resume:
            # Night 2026-12-16: Gemini answered 1011 "high demand" mid-task and the run died
            # after the work was half done. The new session picks up where the old one was.
            self.checklist = [dict(c) for c in resume.get("checklist") or []]
            intro += "\n" + reconnect_note(resume, goal)
            if self.checklist:
                intro += f" Checklist so far: {self._checklist_line()}."
            self.log(f"[resume] continuing after a dropped connection ({len(resume.get('steps', []))} steps done)")
        gn = self.grid_note() if isinstance(self.desk, DisplayDesk) else None
        if gn:
            intro += "\n" + gn
        caret = self._caret_field()
        intro += f"\nText cursor now: {caret_note(caret)}"
        if hasattr(self.session, "first_screen"):
            # nyx-1 keeps no conversation: without the page's text he said "no game is on screen" on a game (12-24).
            self.session.first_screen(await asyncio.to_thread(self._viewport_text))
        await self.session.send_realtime_input(text=intro)
        if persistent and not goal and os.environ.get("SLIP_QUIET_INTRO", "1") != "0":
            # 12-19 live: the model answered these screen notes before anyone spoke and opened
            # Slack, then Edge, with no audio at all. No call runs until the user has spoken.
            # (Sending them as an unfinished client turn instead blocked the mic's audio.)
            self._awaiting_speech = True
            self._task_ended_at = time.perf_counter()
        if runlog.current() is not None:
            runlog.current().event("intro", text=intro)
        self._sent_at = time.perf_counter()
        self.think_ms: list[float] = []
        if getattr(self, "_direct", False):
            # slip_mcp direct mode: another agent's model drives. Same setup as a Live run
            # (fences, guards, memory, intro), then handle_act is called per tool call.
            self._direct_intro = intro
            return {"status": "attached", "intro": intro}
        import planner as _planner
        self._planner = _planner if (_planner.enabled() and (goal or persistent)
                                     and getattr(self.desk, "execute", False)) else None
        self._plan_task = None
        self._plan_note = None
        self._planner_checks = 0
        self._end_verdict, self._end_failed = None, False
        if goal and getattr(self.desk, "execute", False):
            try:
                import end_check as _ecw
                _ecw.prewarm(goal)             # the end check's session connects while the task runs
            except Exception:
                pass
        self._replans = 0
        if self._planner and goal:
            # The plan arrives while Live is already acting; it is advisory (shown with every
            # result), never a gate, so short tasks are not slowed by it.
            frame0 = self.payload.images[0] if getattr(self, "payload", None) else None
            text0 = " | ".join(visible_text(self.root)[:80]) if self.root else ""
            self._plan_task = asyncio.ensure_future(asyncio.to_thread(self._planner.plan, goal, frame0, text0))

        stop = asyncio.Event()
        pumper = asyncio.create_task(mic.pump(self.session)) if mic is not None else None
        if mic is not None:
            async def _report_preroll() -> None:
                # What reached Live of the words said before it was ready: a log line and a WAV.
                for _ in range(100):
                    if getattr(mic, "preroll_info", None) is not None:
                        break
                    await asyncio.sleep(0.1)
                info = getattr(mic, "preroll_info", None)
                if info is None:
                    return
                self.log(f"[mic] opened {info['opened_ago_s']}s before the session read it; held {info['held_s']}s, "
                         f"speech at {info['speech_at_s']}s, sent {info['sent_s']}s")
                rl = runlog.current()
                if rl is not None and getattr(mic, "preroll", b""):
                    try:
                        import wave
                        with wave.open(str(rl.folder / "mic_preroll.wav"), "wb") as w:
                            w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
                            w.writeframes(mic.preroll)
                    except Exception:
                        pass
            asyncio.ensure_future(_report_preroll())
        streamer = asyncio.create_task(self._frame_loop(stop))
        self._last_activity = time.perf_counter()
        nudger = asyncio.create_task(self._nudge_loop(stop))
        steerer = asyncio.create_task(self._steer_loop(stop))
        calls = 0
        status, summary = "timeout", ""
        try:
            async with asyncio.timeout(timeout_s) as self._deadline:
                while status == "timeout":
                    incoming = self._rx_turn(speaker)
                    while True:
                        try:
                            msg = await wait_for_model(anext(incoming), self.bus, intent)
                        except StopAsyncIteration:
                            break
                        if msg is None or self._overridden():
                            status = "halted"
                            break
                        self.tokens += extract_sdk_tokens(msg) or 0
                        _rl = runlog.current()
                        if _rl is not None and getattr(msg, "usage_metadata", None):
                            _um = msg.usage_metadata
                            _rl.event("usage", prompt=getattr(_um, "prompt_token_count", None),
                                      out=getattr(_um, "response_token_count", None),
                                      think=getattr(_um, "thoughts_token_count", None),
                                      total=getattr(_um, "total_token_count", None),
                                      by_kind={str(getattr(d, "modality", "?")).split(".")[-1]: getattr(d, "token_count", 0)
                                               for d in (getattr(_um, "prompt_tokens_details", None) or [])})
                        if os.environ.get("SLIP_TOKEN_DETAIL") and getattr(msg, "usage_metadata", None):
                            um = msg.usage_metadata
                            det = {str(getattr(d, "modality", "?")).split(".")[-1]: getattr(d, "token_count", 0)
                                   for d in (getattr(um, "prompt_tokens_details", None) or [])}
                            self.log(f"[tokens] prompt={getattr(um, 'prompt_token_count', None)} "
                                     f"out={getattr(um, 'response_token_count', None)} "
                                     f"think={getattr(um, 'thoughts_token_count', None)} by_kind={det}")
                        sc = _get(msg, "server_content")
                        if sc is not None and not getattr(self, "_rx_pump", None):
                            self._on_server_content(sc, speaker)
                        _handle = live_handoff.resumption_handle(msg)
                        if _handle:
                            self._resumption_handle = _handle
                        if live_handoff.is_safety_refusal(msg):
                            self._safety_at = time.perf_counter()
                            self.log("[live] SAFETY finish: this turn was refused; "
                                     "goal and checklist kept, the nudge re-asks from the current screen")
                        if live_handoff.go_away(msg) is not None:
                            self._go_away_at = time.perf_counter()
                            self.log("[live] go_away: server ends this session after the current step; "
                                     "reconnecting with resumption, task state kept")
                        if (getattr(self, "_go_away_at", None) is not None
                                and live_handoff.should_reconnect_after_go_away(
                                    busy=bool(getattr(self, "_busy", False)),
                                    open_call=getattr(self, "_open_call", None) is not None)):
                            raise ConnectionError("go_away: reconnect with session resumption")
                        cancel = _get(msg, "tool_call_cancellation")
                        if cancel is not None:
                            # Barge-in: the server drops pending calls and tells us their ids. Without
                            # this the model sat waiting on a call that would never return (live: the
                            # user had to say "keep going").
                            ids = set(_get(cancel, "ids", None) or ())
                            if self._open_call is not None and _get(self._open_call, "id", None) in ids:
                                self._interrupted_step = getattr(self, "_current_step", "")
                                self._open_call = None
                            last_id, last_desc = getattr(self, "_last_call", (None, ""))
                            ran = f" (it had already run: {last_desc[:160]})" if last_id in ids else ""
                            self.log(f"[voice] server cancelled {len(ids)} call(s){ran}")
                            try:
                                await self.session.send_client_content(turns={"role": "user", "parts": [{"text":
                                    "[note] The user spoke over you, so your last tool call was cancelled"
                                    f"{ran}. Answer what they said; then, unless they changed or stopped "
                                    "the task, carry on with it from the current screen."}]}, turn_complete=False)
                            except Exception:
                                pass
                            self._busy = False
                            self._acting = False
                            continue
                        tc = _get(msg, "tool_call")
                        if tc is None:
                            continue
                        self._active = True
                        self._busy = True
                        _think = None
                        if getattr(self, "_sent_at", None) is not None:
                            _think = round((time.perf_counter() - self._sent_at) * 1000)
                            self.think_ms.append(_think)
                            self._sent_at = None
                        batch = _get(tc, "function_calls") or ()
                        if runlog.current() is not None:
                            for _c in batch:
                                runlog.current().event("tool_call", name=_get(_c, "name", ""), id=_get(_c, "id", ""),
                                                       args=_get(_c, "args", None), think_ms=_think)
                        if len(batch) != 1:
                            for item in batch:
                                await self._respond(item, {"ok": False, "status": "multiple_calls_refused"})
                            status = "multiple_calls_refused"
                            break
                        for call in batch:
                            self._open_call = call
                            self._open_call_at = time.monotonic()
                            self._after_nudge = False
                            if self._overridden():
                                status = "halted"
                                break
                            name = _get(call, "name", "")
                            self._current_step = f"{name} {str(_get(call, 'args', None) or '')[:160]}"
                            if (getattr(self, "_wake_word_enabled", False)
                                    and (not getattr(self, "_wake_armed", False)
                                         or time.monotonic() > getattr(self, "_wake_expires_at", 0.0))
                                    and name != "done"):
                                self._wake_armed = False
                                await self._respond(call, {
                                    "ok": False, "status": "wake_word_required",
                                    "message": "Wake-name mode is enabled. Do not execute or inspect tools yet. "
                                               "Wait until the user says Nyx, Cortana or Alice."
                                })
                                self._last_activity = time.perf_counter()
                                continue
                            if persistent and getattr(self, "_awaiting_speech", False) and name != "wait":
                                # Voice: the last task is done. Usually the model is repeating the
                                # old request (live: the SD card added four times), but Gemini does
                                # not always send input_transcription: it can hear the user and act
                                # while our transcript is empty. A mic onset after the task ended is
                                # proof the user spoke, so let that call run.
                                if self._user_spoke_since_task_end():
                                    self._awaiting_speech = False
                                    self._mute_speech = False
                                    self._mute_on_turn_end = False
                                    self._hold_since = None
                                    self._task_live = True
                                    self._active = True
                                    self._last_activity = time.perf_counter()
                                    self.log("[voice] user spoke after the task ended (no transcript yet): "
                                             "allowing the model's call")
                                else:
                                    await self._respond(call, {"ok": False, "status": "idle",
                                                               "message": "That task is finished. Do nothing until the user speaks again."})
                                    self._hold_since = None
                                    continue
                            self._task_live = True       # a real tool call means the task is running
                            if name != "done":
                                dup = await self._spec_duplicate(call)
                                if self._overridden():
                                    status = "halted"
                                    break
                                if dup is not None:
                                    await self._respond(call, dup)
                                    self._last_activity = time.perf_counter()
                                    continue
                                if name not in ("wait", "watch", "progress"):
                                    self._spec_done = None
                            if name == "ask_user":
                                try:
                                    question, choices = normalize_user_question(_get(call, "args", None) or {})
                                except ValueError as exc:
                                    result = {"ok": False, "status": "invalid_question", "message": str(exc)}
                                else:
                                    overlay = getattr(self, "overlay", None)
                                    if overlay is None or not hasattr(overlay, "ask"):
                                        result = {"ok": False, "status": "unavailable",
                                                  "message": "Interactive choice buttons are unavailable in this run. Do not assume permission for a consequential action."}
                                    else:
                                        while True:
                                            try:
                                                USER_ANSWERS.get_nowait()
                                            except queue.Empty:
                                                break
                                        overlay.ask(question, choices)
                                        self.log("[question] waiting for the user's choice")
                                        answer = await wait_for_user_choice(
                                            choices, timeout_s=300.0, cancelled=self._overridden)
                                        if answer is None:
                                            result = {"ok": False,
                                                      "status": "halted" if self._overridden() else "no_answer",
                                                      "message": "No choice was received. Do not assume permission; stop or explain what is needed."}
                                            if not self._overridden():
                                                overlay.show("working", "No choice received")
                                        else:
                                            overlay.show("working", "Continuing")
                                            result = {"ok": True, "status": "user_chose", "answer": answer,
                                                      "message": f"The user chose: {answer}. Continue only within that choice."}
                                await self._respond(call, result)
                                self._last_activity = time.perf_counter()
                                continue
                            if name == "project_memory":
                                args = _get(call, "args", None) or {}
                                args = args if isinstance(args, dict) else {}
                                op = str(args.get("op") or "")
                                project_name = str(args.get("project") or "")
                                key_name = str(args.get("key") or "")
                                if not getattr(self.desk, "execute", False) or self.sandbox_root:
                                    result = {"ok": False, "status": "refused",
                                              "message": "Project memory is unavailable in preview or sandbox mode."}
                                elif op in ("remember", "forget", "clear"):
                                    if op == "clear":
                                        prompt = f"Clear every saved note for project '{project_name[:64]}'?"
                                    else:
                                        verb = "Save" if op == "remember" else "Forget"
                                        prompt = verb + f" project note '{key_name[:64]}' in '{project_name[:64]}'?"
                                    if not await self._confirm(prompt):
                                        result = {"ok": False, "status": "permission_denied",
                                                  "message": "The project memory was not changed."}
                                    else:
                                        import context_memory
                                        try:
                                            result = {"ok": True, **await asyncio.to_thread(
                                                context_memory.run, op, project_name, key_name,
                                                str(args.get("text") or ""))}
                                        except Exception as exc:
                                            result = {"ok": False, "status": "error", "reason": str(exc)[:220]}
                                elif op == "recall":
                                    import context_memory
                                    try:
                                        result = {"ok": True, **await asyncio.to_thread(
                                            context_memory.run, op, project_name, key_name, "")}
                                    except Exception as exc:
                                        result = {"ok": False, "status": "error", "reason": str(exc)[:220]}
                                else:
                                    result = {"ok": False, "status": "invalid_operation"}
                                self.log(f"[memory] {op or 'unknown'} · {project_name[:64]} · {key_name[:64]}")
                                await self._respond(call, result)
                                self._last_activity = time.perf_counter()
                                continue
                            if name == "next_task":
                                args = _get(call, "args", None) or {}
                                task = str(args.get("task") or "").strip() if isinstance(args, dict) else ""
                                context = str(args.get("context") or "").strip() if isinstance(args, dict) else ""
                                if (not task or os.environ.get("NYX_MULTITASK") != "1"
                                        or os.environ.get("NYX_MULTITASK_CHILD") == "1"):
                                    await self._respond(call, {
                                        "ok": False, "status": "multitask_unavailable",
                                        "message": "A separate Nyx session is not available here. Continue this task in the current session."
                                    })
                                else:
                                    packet = {
                                        "task": task[:2000],
                                        "context": (f"Original request: {self.goal}\n"
                                                    f"Current session is handling a different part.\n{context}")[:5000],
                                    }
                                    print("@@next_task " + json.dumps(packet, ensure_ascii=False), flush=True)
                                    await self._respond(call, {
                                        "ok": True, "status": "child_session_started",
                                        "message": "A separate Nyx window is opening for this independent subtask. Continue the current part here."
                                    })
                                    self.log(f"[multitask] delegated independent subtask: {task[:140]}")
                                self._last_activity = time.perf_counter()
                                continue
                            if name == "done":
                                if getattr(self, "_stale_task", False):
                                    self._stale_task = False
                                    self.log("[voice] ignored stale done from the previous request")
                                    await self._respond(call, {
                                        "ok": False, "status": "halted",
                                        "message": "The user gave a new request; stop the old task and follow "
                                                   "what they say now. Do not call done for the old task."})
                                    self._last_activity = time.perf_counter()
                                    continue
                                args = _get(call, "args", None) or {}
                                claim = str((args.get("summary") if isinstance(args, dict) else "") or "")
                                if "<ctrl" in claim and os.environ.get("SLIP_CLEAN_SUMMARY", "1") != "0":
                                    # 12-18: thinking tokens leaked into the answer ('Updated Llama.<ctrl95>
                                    # Updated Llama.cpp ... —<ctrl94>thought\ncpp ...'). Join the pieces
                                    # where they overlap.
                                    claim = _merge_pieces(re.split(r"<ctrl\d+>(?:thought\s*)?", claim))
                                    if isinstance(args, dict):
                                        args["summary"] = claim
                                if claim:
                                    self.answer = claim          # the model's answer, not a verdict
                                if (getattr(self, "_watch_until", None) and time.perf_counter() < self._watch_until
                                        and self._done_rejections < 6 and not self._overridden()):
                                    self._done_rejections += 1
                                    await self._respond(call, {"ok": False, "status": "still_watching",
                                                               "message": "The user asked you to keep watching: call watch again. They stop it with the stop button."})
                                    self._last_activity = time.perf_counter()
                                    continue
                                left = [c["part"] for c in self.checklist if c["state"] != "done"]
                                if left and self._done_rejections < 4 and not self._overridden():
                                    self._done_rejections += 1
                                    await self._respond(call, {"ok": False, "status": "parts_left",
                                                               "checklist": self._checklist_line(),
                                                               "message": f"Not finished: {', '.join(left)}. Continue with {left[0]}."})
                                    self.log(f"[done?] refused: parts left {left}")
                                    self._last_activity = time.perf_counter()
                                    continue
                                if (os.environ.get("SLIP_PLAYBACK_CHECK", "1") != "0"
                                        and not getattr(self, "_playback_bounced", False)
                                        and not self._overridden()
                                        and re.search(r"\b(play|listen|put on|watch|by)\b",
                                                      self.goal or goal or "", re.I)):
                                    try:
                                        _pb_txt = await asyncio.to_thread(self._viewport_text)
                                    except Exception:
                                        _pb_txt = []
                                    pb = playback_mismatch(self.goal or goal or "", _pb_txt)
                                    if pb:
                                        self._playback_bounced = True
                                        await self._respond(call, {"ok": False, "status": "wrong_playback",
                                                                   "message": pb, "screen_text_now": _pb_txt,
                                                                   **self._anchor()})
                                        self.log("[done?] refused: wrong playback")
                                        self._last_activity = time.perf_counter()
                                        continue
                                prev = (self.tasks_done[-1].get("answer") or "") if getattr(self, "tasks_done", None) else ""
                                norm_c = lambda x: " ".join(re.findall(r"[a-z0-9]+", (x or "").casefold()))
                                if (os.environ.get("SLIP_NO_COPY_DONE", "1") != "0" and claim and prev
                                        and norm_c(claim) == norm_c(prev) and not getattr(self, "_copy_bounced", False)
                                        and not self._overridden()):
                                    # 12-19 bar: after 'skip the ad' it reported the previous task's
                                    # answer word for word ('Playing Back in Black...').
                                    self._copy_bounced = True
                                    await self._respond(call, {"ok": False, "status": "same_as_last_answer",
                                        "message": "That summary is the previous task's answer, word for word. Call done "
                                                   "again with a summary of what you did for THIS request: "
                                                   + str(self.goal or "")[:160]})
                                    self.log("[done?] refused: summary copies the previous task's answer")
                                    self._last_activity = time.perf_counter()
                                    continue
                                if (os.environ.get("SLIP_REFUSED_DONE", "1") != "0" and getattr(self, "_refused_only", "")
                                        and not getattr(self, "_ran_any", False) and not self._overridden()):
                                    # 12-23 Method Draw: its only click was refused, and it reported
                                    # "Chosen the line tool". Said once; the next done is accepted.
                                    why, self._refused_only = self._refused_only, ""
                                    await self._respond(call, {"ok": False, "status": "nothing_ran",
                                        "message": "Nothing has been done yet: your action was refused before any input ("
                                                   + why + "). Do it another way, for example click it by x,y on the "
                                                   "newest image, or tell the user it could not be done.", **self._anchor()})
                                    self.log("[done?] refused: every action was refused, nothing ran")
                                    self._last_activity = time.perf_counter()
                                    continue
                                if (os.environ.get("SLIP_ANSWER_CHECK", "1") != "0" and claim
                                        and not (getattr(self, "_answer_bounced", False) and getattr(self, "_gap_bounced", False))
                                        and not self._overridden()):
                                    import answer_check
                                    why = None if getattr(self, "_answer_bounced", False) else answer_check.contradiction(claim)
                                    if why:
                                        self._answer_bounced = True
                                    elif os.environ.get("SLIP_ANSWER_GAP", "1") != "0" and not getattr(self, "_gap_bounced", False):
                                        why = answer_check.gap_missing(str(self.goal or ""), claim)
                                        self._gap_bounced = bool(why)
                                    if why:
                                        # 12-17 price-compare: right numbers, wrong shop named cheaper.
                                        await self._respond(call, {"ok": False, "status": "answer_contradicts_itself",
                                            "message": why + " Then call done again with the corrected answer."})
                                        self.log(f"[answer] bounced: {why}")
                                        self._last_activity = time.perf_counter()
                                        continue
                                unsaved = "" if self._overridden() else (
                                    self._saves().at_done() or self._pages().missing(str(self.goal or "")))
                                if unsaved:
                                    await self._respond(call, {"ok": False, "status": "not_finished", "message": unsaved})
                                    self.log(f"[done?] refused: {unsaved}")
                                    self._last_activity = time.perf_counter()
                                    continue
                                empty = self._empty_named_fields() if (
                                    os.environ.get("SLIP_EMPTY_FIELDS", "1") != "0"
                                    and not getattr(self, "_empty_bounced", False)
                                    and not self._overridden()) else []
                                if empty:
                                    # 12-17 voice form: submitted with Country empty and called it
                                    # done. Fields the request names, still empty on screen = proof.
                                    self._empty_bounced = True
                                    await self._respond(call, {"ok": False, "status": "fields_empty",
                                        "empty_fields": empty,
                                        "message": f"Still empty on screen: {', '.join(empty)}. The request "
                                                   "mentions them. Fill them (a dropdown: open it, click the option "
                                                   "by name), or if the request gave no value, say so in done."})
                                    self.log(f"[done?] refused: empty fields {empty}")
                                    self._last_activity = time.perf_counter()
                                    continue
                                pending = self._pending_edit()
                                if pending and os.environ.get("SLIP_PENDING_TYPED", "1") != "0":
                                    # Only text this task typed is an unfinished edit; the address bar
                                    # showing the page's own URL is not (12-19 test: 'about:blank'
                                    # bounced a correct done three times).
                                    typed = [m.group(1).casefold() for st in getattr(self, "done_steps", [])
                                             for m in [re.match(r"type\('(.*)'\)$", str(st))] if m]
                                    pv = pending.casefold()
                                    looks_url = bool(re.fullmatch(r"(?:[a-z]+:\S*|\S+\.[a-z]{2,}\S*)", pv))
                                    if looks_url and not any(t and (t in pv or pv in t) for t in typed):
                                        pending = None
                                labels = visible_text(self.root) if expect_text else []
                                verdict_status, verdict_summary = verdict(expect_text, labels, pending=bool(pending))
                                if not self.desk.execute:
                                    verdict_status, verdict_summary = "preview", "Preview only"
                                if self._overridden():
                                    verdict_status, verdict_summary = "halted", "User override"
                                # Devin's verdict decides what counts as done. A failed check goes
                                # BACK to the model with the real screen text (live: it typed
                                # SlipTest, never pressed Enter, and the run ended one key short).
                                self._done_rejections += 1
                                # Bounce only with evidence it is not done: text still in an edit
                                # box, or the expected text missing. A plain done ends the run as
                                # "unverified" (the bounce cost a lookup ~8 s of extra scrolling).
                                mismatch = (await asyncio.to_thread(self._title_mismatch, claim)
                                            if verdict_status == "unverified"
                                            and not getattr(self, "_title_bounced", False) else None)
                                look = None
                                if (verdict_status == "unverified" and not getattr(self, "_image_checked", False)
                                        and os.environ.get("SLIP_IMAGE_CHECK", "1") != "0"
                                        and re.search(r"\b(image|photo|picture|pic|pics|photos|images)\b", self.goal or "", re.I)):
                                    # 12-18 Maps: asked for a photo of their sushi, it clicked 'Photo 1' (the
                                    # restaurant front) by name and said done without looking.
                                    self._image_checked = True
                                    look = ("LOOK at the main image in the latest frame before finishing. Does it really "
                                            f"show what the goal asks for ({self.goal!r})? If not, pick another one by "
                                            "what you SEE in the thumbnails (click it by x,y; names like 'Photo 1' say "
                                            "nothing about what is in it), or a category tab that fits. If it does, "
                                            "call done again and say what the image shows.")
                                retry = verdict_status == "unverified" and (
                                    bool(look) or bool(pending) and self._done_rejections <= 3
                                    or bool(expect_text) and self._done_rejections <= 2
                                    or bool(mismatch))
                                # Never bounce done() with a blind "check_first" prompt: live runs
                                # proved it causes fast live models to redraw finished shapes and
                                # click Compose a second time. Only bounce on deterministic proof
                                # of unfinished work (retry: pending single-line edit or expect_text).
                                if retry:
                                    await self._settle()
                                    await self.send_frame()
                                    feedback = self._done_check()
                                    if expect_text:
                                        feedback["required_visible_text"] = expect_text
                                    if mismatch:
                                        self._title_bounced = True       # once per request, never a loop
                                        feedback["title_check"] = mismatch
                                    if look:
                                        feedback["image_check"] = look
                                    await self._respond(call, feedback)
                                    self.log(f"[done?] not verified ({verdict_summary}); model said {claim!r}; back to the model")
                                    self._last_activity = time.perf_counter()
                                    continue
                                import end_check as _ec
                                _live_check = (not getattr(self, "_planner", None) and (_ec.enabled(str(self.goal or goal or "")) or _ec.enabled(self._ask_text()) or self._blind_app())
                                               and getattr(self.desk, "execute", False) and bool(self.goal or goal)
                                               and verdict_status == "unverified")
                                if ((getattr(self, "_planner", None) or _live_check) and self._planner_checks < 2
                                        and verdict_status not in ("halted", "preview")):
                                    # End check: a second look at the real screen before "done" is
                                    # accepted (fake dones were the commonest silent fail). Planner if
                                    # one is set, else a separate Live session (Live only, 12-18).
                                    self._planner_checks += 1
                                    await self._settle()
                                    await self.send_frame()
                                    fr = self.payload.images[0] if getattr(self, "payload", None) else None
                                    txt = " | ".join(visible_text(self.root)[:120]) if self.root else ""
                                    t_chk = time.perf_counter()
                                    if getattr(self, "overlay", None):
                                        self.overlay.show("working", "Checking")
                                    # Hold the spoken claim until the check answers (live 12-19: "I've
                                    # reached a tile of 96" was said aloud, then the check said no).
                                    self._hold_claim = os.environ.get("SLIP_HOLD_CLAIM", "1") != "0"
                                    if _live_check:
                                        chk = await _ec.check(self.goal or goal, fr, txt, list(self.done_steps),
                                                              self.answer or claim)
                                    else:
                                        chk = await asyncio.to_thread(self._planner.check, self.goal or goal, fr, txt,
                                                                      list(self.done_steps), self.answer or claim)
                                    self._end_verdict = chk
                                    self._hold_claim = False
                                    self.log(f"[endcheck] {'live' if _live_check else 'planner'} "
                                             f"{(time.perf_counter() - t_chk) * 1000:.0f}ms: {chk}")
                                    if getattr(self, "_stale_task", False):
                                        self._stale_task = False
                                        self.log("[voice] user spoke during endcheck: old task dropped")
                                        await self._respond(call, {
                                            "ok": False, "status": "halted",
                                            "message": "The user asked something new; stop the old task and "
                                                       "follow what they say now."})
                                        self._last_activity = time.perf_counter()
                                        continue
                                    if chk and not chk["done"] and not self._overridden() and self._planner_checks < 2:
                                        chk["missing"] = chk.get("missing") or "the screen does not show the request done"
                                        await self._respond(call, {"ok": False, "status": "not_done_yet",
                                                                   "missing": chk["missing"],
                                                                   "message": "A checker compared the screen with the request: "
                                                                              f"{chk['missing']} Fix that, then call done."})
                                        self._last_activity = time.perf_counter()
                                        continue
                                status, summary = verdict_status, verdict_summary
                                _ev = getattr(self, "_end_verdict", None)
                                if _ev is not None and status == "unverified":
                                    if _ev.get("done"):
                                        status, summary = "done", "Checked on screen by the end check"
                                    else:
                                        # Checked twice, still not done: say so instead of a success card.
                                        self._end_failed = True
                                        self.answer = ("Couldn't finish \u2014 "
                                                       + (_ev.get("missing") or "the screen does not show it done"))
                                        summary = "End check: not done"
                                if self.checklist:
                                    picks = "; ".join(f"{c['part']}: {c['evidence'] or c['state']}" for c in self.checklist)
                                    self.answer = (self.answer + " | " if self.answer else "") + picks
                                resp = {"ok": status == "done", "status": status}
                                if (status in ("done", "unverified") and getattr(self, "_persistent", False)
                                        and _has_spoken_answer(getattr(self, "_spoke_since_user", ""))):
                                    resp["message"] = ("Finished. You already told the user the outcome out loud; "
                                                       "do not say it again. Stay quiet until the user speaks.")
                                if getattr(self, "_end_failed", False) and os.environ.get("SLIP_HOLD_CLAIM", "1") != "0":
                                    resp["message"] = ("The checker says this is NOT done: "
                                                       + ((_ev or {}).get("missing") or "the screen does not show it")
                                                       + ". Tell the user plainly, in one short sentence, that you "
                                                       "couldn't finish and why. Do not claim success.")
                                await self._respond(call, resp)
                                break
                            calls += 1
                            started = time.perf_counter()
                            if name == "wait":
                                args = _get(call, "args", None) or {}
                                args = args if isinstance(args, dict) else {}
                                result = await self.wait(args.get("seconds", 1), str(args.get("reason") or ""))
                                self.log(f"[call {calls}] {(time.perf_counter() - started) * 1000:.0f}ms | "
                                         f"wait {args.get('seconds')}s {args.get('reason') or ''} | {result.get('status')}")
                                if result.get("status") == "halted":
                                    status = "halted"
                                    break
                                await self._respond(call, result)
                                self._last_activity = time.perf_counter()
                                continue
                            if name == "watch":
                                args = _get(call, "args", None) or {}
                                result = await self.watch(args if isinstance(args, dict) else {})
                                self.log(f"[watch] {result.get('status')}")
                                if result.get("status") == "halted":
                                    status = "halted"
                                    break
                                await self._respond(call, result)
                                calls -= 1                    # watching is not a step toward the limit
                                self._last_activity = time.perf_counter()
                                continue
                            if name in ("draw_path", "draw_text"):
                                args = _get(call, "args", None) or {}
                                args = args if isinstance(args, dict) else {}
                                self._acting = True
                                try:
                                    result = (await self.draw_path(args) if name == "draw_path"
                                              else await self.draw_text(args))
                                except Exception as exc:
                                    result = {"ok": False, "status": "error", "reason": repr(exc)[:240]}
                                self.log(f"[call {calls}] {(time.perf_counter() - started) * 1000:.0f}ms | "
                                         f"{name} | {result.get('status')} | {result.get('reason') or result.get('coverage')}")
                                await self._respond(call, result)
                                self._last_activity = time.perf_counter()
                                if result.get("status") == "halted":
                                    status = "halted"
                                    break
                                continue
                            if name == "progress":
                                args = _get(call, "args", None) or {}
                                result = self.progress(args if isinstance(args, dict) else {})
                                self.log(f"[call {calls}] progress {str(args)[:120]} | {result.get('status')} | {result.get('checklist')}")
                                await self._respond(call, result)
                                self._last_activity = time.perf_counter()
                                continue
                            if name == "paste_diagram":
                                args = _get(call, "args", None) or {}
                                self._acting = True
                                result = await self.paste_diagram(args if isinstance(args, dict) else {})
                                self.log(f"[call {calls}] {(time.perf_counter() - started) * 1000:.0f}ms | paste_diagram "
                                         f"{str(args)[:160]} | {result.get('status')} {result.get('pasted') or result.get('reason') or ''}")
                                if result.get("status") == "halted":
                                    status = "halted"
                                    break
                                await self._respond(call, result)
                                self._last_activity = time.perf_counter()
                                continue
                            if name == "point_out":
                                args = _get(call, "args", None) or {}
                                result = await self.point_out(args if isinstance(args, dict) else {})
                                self.log(f"[call {calls}] point_out {str(args)[:80]} | {result.get('status')}")
                                await self._respond(call, result)
                                self._last_activity = time.perf_counter()
                                continue
                            find_in_act = None
                            if name == "act":
                                # The model also writes find as an act step (fix8: 6 no_action calls).
                                _a = _get(call, "args", None) or {}
                                _steps = _a.get("steps") if isinstance(_a, dict) else None
                                _steps = _steps if isinstance(_steps, list) else ([_a] if isinstance(_a, dict) else [])
                                find_in_act = next((str(st.get("text") or st.get("target_label") or "") for st in _steps
                                                    if isinstance(st, dict) and str(st.get("op", "")).lower() == "find"), None)
                            if name == "find" or find_in_act is not None:
                                import find_tool
                                args = _get(call, "args", None) or {}
                                q = find_in_act if find_in_act is not None else str((args.get("text") if isinstance(args, dict) else "") or "")
                                if getattr(self, "overlay", None):
                                    self.overlay.show("working", f"Finding {q[:40]}")
                                try:
                                    self._acting = True
                                    result = await asyncio.to_thread(
                                        find_tool.search, self.root, q, count_all=bool(re.search(
                                            r"\b(?:how many|count|number of)\b", str(self.goal or ""), re.I))) if self.root else \
                                        {"ok": False, "status": "refused", "reason": "no window"}
                                except Exception as e:
                                    result = {"ok": False, "status": "error", "reason": repr(e)[:200]}
                                if result.get("scrolled_to"):
                                    await self._settle()
                                    await self.send_frame()
                                self.log(f"[call {calls}] {(time.perf_counter() - started) * 1000:.0f}ms | find {q!r} | "
                                         f"{result.get('status')} {str(result.get('matches') or '')[:220]}")
                                await self._respond(call, result)
                                self._last_activity = time.perf_counter()
                                continue
                            if name == "files":
                                import files_tool
                                args = _get(call, "args", None) or {}
                                args = args if isinstance(args, dict) else {}
                                folder = await asyncio.to_thread(files_tool.explorer_folder, self.root) if self.root else None
                                if folder is None:
                                    result = {"ok": False, "status": "refused",
                                              "reason": "files works only while the window is File Explorer showing a folder."}
                                elif not self.desk.execute:
                                    result = {"ok": False, "status": "preview", "reason": "Preview only: nothing moved."}
                                else:
                                    try:
                                        self._acting = True
                                        result = await asyncio.to_thread(files_tool.run, folder, args)
                                    except Exception as e:
                                        result = {"ok": False, "status": "error", "reason": repr(e)[:200]}
                                    self.done_steps += [str(d) for d in result.get("did", [])]
                                    if result.get("did"):
                                        self._acted_since_verify = True
                                        await self._settle(long=True)
                                        await self.send_frame()
                                failures = 0 if result.get("ok") or result.get("status") == "listed" else failures + 1
                                self.log(f"[call {calls}] {(time.perf_counter() - started) * 1000:.0f}ms | files "
                                         f"{str(args)[:160]} | {result.get('status')} {str(result.get('did') or result.get('reason') or result.get('problems') or '')[:200]}")
                                await self._respond(call, result)
                                self._last_activity = time.perf_counter()
                                continue
                            if name == "manage_mcp_plugin" or name.startswith("mcp_"):
                                args = _get(call, "args", None) or {}
                                args = args if isinstance(args, dict) else {}
                                result = await self._mcp_call(name, args)
                                self.log(f"[mcp] {name} {str(args)[:120]} -> {result.get('status')}"
                                         f" {str(result.get('message') or result.get('result') or '')[:160]}")
                                await self._respond(call, result)
                                self._last_activity = time.perf_counter()
                                continue
                            if name == "open_app":
                                args = _get(call, "args", None) or {}
                                app = str((args.get("name") if isinstance(args, dict) else "") or "")
                                if getattr(self, "overlay", None):
                                    self.overlay.show("working", f"Opening {app}")
                                self._acting = True
                                result = await self.open_app(app)
                                failures = 0 if result.get("ok") else failures + 1
                                self.log(f"[call {calls}] {(time.perf_counter() - started) * 1000:.0f}ms | "
                                         f"open_app {app!r} | {result.get('status')} | "
                                         f"text: {str(result.get('screen_text_now'))[:160]}")
                                await self._respond(call, result)
                                self._last_activity = time.perf_counter()
                                continue
                            _sig = None
                            if os.environ.get("SLIP_DEAD_CLICK", "1") != "0":
                                # 12-18 bar: 'Download Original' clicked 8 times in a row, each
                                # 'no visible text changed'. Third identical dead click: refused.
                                _a = _get(call, "args", None) or {}
                                _st = _a.get("steps") if isinstance(_a, dict) else None
                                if isinstance(_st, list) and len(_st) == 1 and isinstance(_st[0], dict) \
                                        and _st[0].get("op") in ("click", "double"):
                                    _sig = (_st[0].get("op"), str(_st[0].get("target_label") or ""),
                                            _st[0].get("x"), _st[0].get("y"))
                                _dead = getattr(self, "_dead_clicks", (None, 0))
                                if _sig is not None and _dead[0] == _sig and _dead[1] >= 2:
                                    result = {"ok": False, "status": "refused_before_input",
                                              "reason": f"nothing ran: you clicked {_sig[1] or 'that spot'} {_dead[1]} times "
                                                        "and nothing visible changed. Clicking it again will not help. "
                                                        "It may already be working out of sight (a download: check the "
                                                        "browser's downloads or the Downloads folder; a slow page: wait), "
                                                        "or it does not respond to a click: use another way (its right-"
                                                        "click menu, a different button, the keyboard).",
                                              **self._anchor()}
                                    self.log(f"[call {calls}] dead click refused: {_sig[1]!r} x{_dead[1]}")
                                    await self._respond(call, result)
                                    self._last_activity = time.perf_counter()
                                    continue
                            self._acting = True
                            result, desc = await self.handle_act(call)
                            if str(result.get("status")) in ("refused_before_input", "refused"):
                                self._refused_only = str(result.get("reason") or "it was refused")[:300]
                            else:
                                self._ran_any = True
                            if getattr(self, "overlay", None) and os.environ.get("SLIP_THINK_STATUS", "1") != "0":
                                # Between steps the model is deciding: the orb shows it thinking.
                                self.overlay.show("working", "Thinking")
                            if _sig is not None:
                                _nochange = result.get("ok") and result.get("text_changed") == "no visible text changed"
                                _dead = getattr(self, "_dead_clicks", (None, 0))
                                self._dead_clicks = ((_sig, (_dead[1] + 1) if _dead[0] == _sig else 1)
                                                     if _nochange else (None, 0))
                            elif os.environ.get("SLIP_DEAD_CLICK", "1") != "0":
                                self._dead_clicks = (None, 0)
                            if result.get("status") == "blocked_by_site":
                                await self._respond(call, result)
                                status = "blocked_by_site"
                                break
                            if not result.get("ok") and self.desk.execute:
                                try:
                                    dlg = self._spawned_foreground()
                                except Exception:
                                    dlg = None
                                if dlg:
                                    import win32gui
                                    result = {**result, "dialog_open": win32gui.GetWindowText(dlg) or "untitled",
                                              "hint": "A window your last action opened has focus; "
                                                      "act key escape to close it."}
                            if os.environ.get("SLIP_STALL_PATIENT", "1") != "0":
                                # Morning 12-16 (messy 2/9): three failures of ANY kind in a row ended
                                # 40-step runs after ~20 s. "no_evidence" was one of them, though the
                                # folder had been made (Explorer repaints slowly), and different refusals
                                # in a row mean the model is adapting. Now: no_evidence doesn't count;
                                # stop on the same failure three times, or six failures in a row.
                                sigs = _fail_sigs
                                if result.get("ok"):
                                    failures, sigs = 0, []
                                elif result.get("status") not in ("no_evidence",):
                                    failures += 1
                                    sigs = (sigs + [(desc, str(result.get("status")),
                                                     str(result.get("reason") or "")[:80])])[-3:]
                                _fail_sigs = sigs
                                stuck = failures >= 6 or (len(sigs) == 3 and len(set(sigs)) == 1)
                            else:
                                failures = 0 if result.get("ok") else failures + 1
                                stuck = failures >= 3
                            if (stuck and getattr(self, "_planner", None) and self._replans < 2
                                    and not self._overridden()):
                                # Re-plan instead of stopping: the planner sees the screen and the
                                # repeated failure and gives a different approach.
                                self._replans += 1
                                fr = self.payload.images[0] if getattr(self, "payload", None) else None
                                txt = " | ".join(visible_text(self.root)[:120]) if self.root else ""
                                fails = [f"{d} -> {st} {rs}" for d, st, rs in _fail_sigs] or [f"{desc} -> {result.get('status')}"]
                                adv = await asyncio.to_thread(self._planner.advise, self.goal or goal, fr, txt, list(self.done_steps), fails)
                                self.log(f"[planner] advice: {adv}")
                                if adv:
                                    result = {**result, "planner_advice": adv,
                                              "message": f"That approach keeps failing. Try this instead: {adv}"}
                                    failures, _fail_sigs, stuck = 0, [], False
                            if stuck and result.get("status") in (
                                    "refused_before_input", "refused", "repeat_refused", "loop_refused", "no_action", "empty"):
                                result = {**result, "status": "stalled", "last_failure": result.get("status")}
                            _reason = str(result.get("reason") or "")
                            _gone = self._target_gone()
                            if _gone:
                                repl = await asyncio.to_thread(self._find_replacement_window)
                                if repl:
                                    try:
                                        self.log("[window] target window closed; following the app's new window")
                                        rinfo = await self._retarget(repl, self._app_label(), "switched")
                                        result = {**result, "ok": True,
                                                  "status": result.get("status") or "advanced",
                                                  "window": rinfo.get("window"), "now": rinfo.get("now"),
                                                  "screen_text_now": rinfo.get("screen_text_now"),
                                                  "focused_now": rinfo.get("focused_now")}
                                        _gone = False
                                    except Exception:
                                        _gone = True
                                if _gone:
                                    result = {**result, "status": "error",
                                              "reason": (_reason + " (the target window was closed; stop)").strip()}
                            if result.get("status") == "error" and (
                                    "focused window is not the target window" in _reason
                                    or "refusing input on another window" in _reason):
                                self._focus_refusals = getattr(self, "_focus_refusals", 0) + 1
                            elif result.get("status") != "error":
                                self._focus_refusals = 0
                            if getattr(self, "_focus_refusals", 0) >= 2:
                                result = {**result, "status": "error",
                                          "reason": _reason + " (another window has focus; stop acting "
                                                    "until the user comes back)"}
                            self.log(f"[call {calls}] {(time.perf_counter() - started) * 1000:.0f}ms | "
                                     f"{desc} | {result.get('status') or result.get('steps')}"
                                     f"{' | ' + str(result.get('reason')) if result.get('reason') else ''}")
                            await self._respond(call, result)
                            self._last_call = (_get(call, "id", None), desc)
                            self._last_activity = time.perf_counter()
                            if _gone:
                                self.log("[focus] target window was closed: stopping the task")
                                status = "error"
                                break
                            if getattr(self, "_focus_refusals", 0) >= 2:
                                self.log("[focus] input refused twice because another window has focus: "
                                         "stopping the task")
                                status = "error"
                                break
                            if stuck and result.get("status") not in (None, "stalled"):
                                result = {**result, "status": "stalled", "last_failure": result.get("status")}
                            if result.get("status") in ("halted", "stalled", "preview", "error") \
                                    and not recoverable(result):
                                status = result["status"]
                                break
                            if calls >= max_calls:
                                status = "max_calls"
                                break
                        self._busy = False
                        self._acting = False
                        if status != "timeout":
                            break
                    if persistent and status != "timeout" and not self._stopped():
                        status, intent, calls, failures = await self._next_task(status, summary)
        except TimeoutError:
            status = "timeout"
        finally:
            stop.set()
            if getattr(self, "_rx_pump", None) is not None:
                self._rx_pump.cancel()
            if pumper is not None:
                pumper.cancel()
            steerer.cancel()
            await streamer
            await nudger
            await asyncio.gather(steerer, return_exceptions=True)
        if getattr(self, "_barrier_hit", False) and status not in ("done", "unverified", "halted"):
            status = "commit_barrier"               # it ended waiting on an action only the user may approve
        if persistent:
            return dict(status=status, tasks=self.tasks_done, heard=self.heard, calls=calls,
                        frames=self.frames_sent, total_tokens=self.tokens,
                        total_ms=round((time.perf_counter() - t0) * 1000, 1))
        if self.root and goal and getattr(self.desk, "execute", False):
            _ans = getattr(self, "answer", "")
            if (os.environ.get("SLIP_END_CHECK", "0") != "0" and status != "done"
                    and not getattr(self, "_end_failed", False)):
                # Only checked answers carry into the next request (12-18: the wrong 'Neo 749 EUR'
                # rode along in every later request on that window).
                _ans = ""
            entry = {"goal": goal, "status": ("not_done" if getattr(self, "_end_failed", False) else status),
                     "answer": _ans,
                     "checklist": list(self.checklist),
                     "base_goal": getattr(self, "_base_goal", None) or goal, "brain": getattr(self.session, "brain", "live")}
            prior = (getattr(self, "_memory_in", None) or {}).get("thread") or []
            save_window_memory(self.root, {**entry, "steps": list(getattr(self, "done_steps", []))[-12:],
                                           "thread": (list(prior) + [entry])[-4:]})
        import statistics as _st
        timing = dict(think_ms_median=_st.median(self.think_ms) if getattr(self, "think_ms", None) else None,
                      think_ms=getattr(self, "think_ms", [])[:40])
        return dict(**timing, status=status, summary=summary, answer=getattr(self, "answer", ""), calls=calls, frames=self.frames_sent,
                    total_tokens=self.tokens, total_ms=round((time.perf_counter() - t0) * 1000, 1))


class WorkingOverlay:
    """The status card at the top of the screen (overlay.py, its own process). Clicking its
    stop button acts like F12: it bumps the intent, so queued input is dropped."""

    def __init__(self, rect, on_stop) -> None:
        import subprocess
        import sys
        import threading
        from pathlib import Path
        self.proc = subprocess.Popen([sys.executable, str(Path(__file__).with_name("overlay.py")), *map(str, rect)],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     text=True, encoding="utf-8")

        def watch():
            for line in self.proc.stdout:
                if line.strip() == "stop":
                    on_stop()
        threading.Thread(target=watch, daemon=True).start()

    def show(self, state: str | None = None, caption: str | None = None) -> None:
        msg = {k: v for k, v in (("state", state), ("caption", caption)) if v is not None}
        try:
            self.proc.stdin.write(json.dumps(msg) + "\n")
            self.proc.stdin.flush()
        except Exception:
            pass

    def close(self, delay: float = 0.0) -> None:
        if delay:
            time.sleep(delay)
        self.show()
        try:
            self.proc.stdin.write(json.dumps({"quit": True}) + "\n")
            self.proc.stdin.flush()
            self.proc.wait(3)
        except Exception:
            self.proc.kill()


class StdoutStatus:
    """Status for a parent process (the launcher card): '@@status {json}' lines on stdout,
    and 'stop' on stdin acts like F12."""

    def __init__(self, on_stop) -> None:
        import sys
        import threading

        self.on_mute = None
        self._text_handler = None
        self._text_lock = threading.Lock()
        self._pending_text: list[str] = []

        def watch():
            for line in sys.stdin:
                cmd = line.strip()
                if cmd == "stop":
                    on_stop()
                elif cmd in ("mute", "unmute") and self.on_mute is not None:
                    self.on_mute(cmd == "mute")
                elif cmd.startswith("choice:"):
                    try:
                        choice = json.loads(cmd[7:])
                        if isinstance(choice, str) and choice.strip():
                            USER_ANSWERS.put_nowait(choice)
                    except (ValueError, queue.Full):
                        pass
                elif cmd.startswith("text "):
                    text = cmd[5:].strip()
                    if not text:
                        continue
                    with self._text_lock:
                        handler = self._text_handler
                        if handler is None:
                            self._pending_text.append(text)
                    if handler is not None:
                        handler(text)
        threading.Thread(target=watch, daemon=True).start()

    def set_text_handler(self, handler) -> None:
        """Attach/detach the active Live mic and drain text queued during connection setup."""
        with self._text_lock:
            self._text_handler = handler
            pending = list(self._pending_text) if handler is not None else []
            if handler is not None:
                self._pending_text.clear()
        if handler is not None:
            for text in pending:
                handler(text)

    def show(self, state: str | None = None, caption: str | None = None) -> None:
        msg = {k: v for k, v in (("state", state), ("caption", caption)) if v is not None}
        print("@@status " + json.dumps(msg), flush=True)

    def ask(self, question: str, choices: list[str]) -> None:
        print("@@status " + json.dumps(
            {"state": "question", "question": question, "choices": choices},
            ensure_ascii=False), flush=True)

    def close(self, delay: float = 0.0) -> None:
        pass


def caption_for(actions: Sequence[Any]) -> str:
    """Plain words for what the agent is about to do."""
    parts = []
    for a in actions:
        label = (getattr(a, "target_label", "") or "").split(":", 1)[-1].strip()
        if a.op == "type":
            parts.append(f"Typing {a.text}")
        elif a.op == "key" and a.keys.casefold() == "ctrl+a":
            continue
        elif a.op == "key":
            parts.append(f"Pressing {a.keys}")
        elif a.op in ("click", "double", "right"):
            verb = {"click": "Clicking", "double": "Opening", "right": "Right-clicking"}[a.op]
            parts.append(f"{verb} {label}" if label else verb)
        elif a.op == "scroll":
            parts.append("Scrolling")
        elif a.op == "drag":
            parts.append("Dragging")
    return " · ".join(dict.fromkeys(parts)) or "Working"


def run_instant(goal: str, desk: Any, root: int, rect: Sequence[int]) -> dict[str, Any] | None:
    """A request in the instant grammar (instant.py) runs here as one shortcut, with no model
    call; None sends it to the model as usual."""
    import win32gui
    from instant import parse
    from v2_runtime import ensure_foreground
    try:
        cmd = parse(goal, win32gui.GetClassName(root))
    except Exception:
        return None
    if cmd is None:
        return None
    t0 = time.perf_counter()
    import ctypes
    import bg_input
    if bg_input.enabled():
        return None                     # instant keys go to the foreground; let the agent post them
    if ctypes.windll.user32.GetForegroundWindow() != root:
        ensure_foreground(root)
        time.sleep(0.12)
    steps: list[str] = [f"key {k}" for k in cmd.keys]
    if cmd.scroll:
        l, t, r, b = win32gui.GetWindowRect(root)
        steps += [f"movepx {(l + r) // 2 - rect[0]} {(t + b) // 2 - rect[1]}", f"scroll {cmd.scroll}"]
    errors = []
    for i, step in enumerate(steps):
        res = desk.run([step])
        if isinstance(res, dict) and res.get("error"):
            errors.append(str(res["error"]))
            break
    if cmd.text and not errors:
        time.sleep(0.15)                       # let the find bar open
        res = desk.run([f"type {cmd.text}"])
        if isinstance(res, dict) and res.get("error"):
            errors.append(str(res["error"]))
    ms = round((time.perf_counter() - t0) * 1000)
    print(f"[instant] {cmd.caption} | {steps + ([f'type {cmd.text}'] if cmd.text else [])} | {ms} ms"
          f"{' | ' + errors[0] if errors else ''}", flush=True)
    if errors:
        return {"status": "error", "answer": f"Couldn't do that: {errors[0]}", "instant": True,
                "total_tokens": 0, "calls": 0, "instant_ms": ms}
    return {"status": "done", "answer": cmd.caption, "instant": True, "total_tokens": 0, "calls": 0,
            "instant_ms": ms}


async def _run_cli(args: argparse.Namespace) -> int:
    import model_policy

    if args.repeat and not args.repeat_child and not (args.voice or args.voice_script):
        if args.goal_stdin:
            import sys as _sys
            print("@@ready", flush=True)
            args.goal = (await asyncio.to_thread(_sys.stdin.readline)).strip()
            args.goal_stdin = False
        return await _run_repeat_supervisor(args)

    early_mic = None
    if args.voice and not args.voice_script and os.environ.get("SLIP_EARLY_MIC", "1") != "0":
        # Listen from the first moment, before the window lookup and the Live connection
        # (12-18: the first word of a request was lost while it connected).
        try:
            from voice import MicSource
            early_mic = MicSource(None)
            early_mic.start()
        except Exception:
            early_mic = None

    monitors = list_monitors()
    rect = _parse_rect(args.display) if args.display else tuple(
        next((m for m in monitors if not m["primary"]), monitors[0])["rect"])
    desk = DisplayDesk(rect, execute=args.execute, virtual_pointer=True)
    # --hwnd pins the run to one exact window (live: the user's own Chrome windows share
    # the "Google Chrome" title with the isolated test window).
    root = (int(args.hwnd) if args.hwnd and args.hwnd.isdigit() else
            None if args.hwnd else display_root(rect, args.window))
    if args.hwnd in ("desktop", "0"):                        # start from the desktop; open_app retargets
        import win32gui as _wg
        root = _wg.FindWindow("Progman", None) or None
    if not root:
        print("no app window on the target display", flush=True)
        return 2
    import win32gui
    print(f"target window: {win32gui.GetWindowText(root)!r} ({root}) | mode: stream", flush=True)
    desk.fence_root = root
    if args.sandbox:
        guard = sandbox_guard(root, args.sandbox)
        if guard():
            print(guard(), flush=True)
            return 3
        send = desk.run

        def guarded_run(actions: Sequence[str]) -> dict[str, Any]:
            problem = guard()
            return {"error": problem} if problem else send(actions)
        desk.run = guarded_run  # type: ignore[method-assign]

    model = args.model or model_policy.LIVE
    if args.status_stdout:
        # The bar's /settings Brain row lists these (brains.json can add more).
        try:
            import brains as _b
            (Path(__file__).resolve().parents[1] / "results" / "brain_options.json").write_text(
                json.dumps(_b.options()), encoding="utf-8")
        except Exception:
            pass
    model_policy.authorize(model, "chat")
    voice = bool(args.voice or args.voice_script)
    cfg = stream_live_config(args.goal, media_resolution="MEDIA_RESOLUTION_HIGH" if (args.high_res or _high_frames())
                             else "MEDIA_RESOLUTION_MEDIUM", voice=voice)
    cx, cy = (rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2
    if args.goal_stdin and os.environ.get("SLIP_HOOKS_LATE", "1") != "0":
        # Wait for the goal BEFORE installing the system-wide mouse/keyboard hooks: while the bar
        # sat open, every mouse move on the PC went through this idle Python process (12-18:
        # windows could not be dragged or closed far from the bar).
        import sys as _sys
        print("@@ready", flush=True)
        line = await asyncio.to_thread(_sys.stdin.readline)
        args.goal = line.strip()
        if not args.goal and not voice:
            return 0
        args.goal_stdin = False
        cfg = stream_live_config(args.goal, media_resolution="MEDIA_RESOLUTION_HIGH" if (args.high_res or _high_frames())
                                 else "MEDIA_RESOLUTION_MEDIUM", voice=voice)
    with OsEvents(monitor=(cx, cy), scope_overrides=True) as ev:
        if args.goal_stdin:
            # Pre-warmed by the launcher while the user types: imports, capture and the input
            # hooks are ready; the goal arrives as one line (empty = cancelled).
            import sys as _sys
            print("@@ready", flush=True)
            line = await asyncio.to_thread(_sys.stdin.readline)
            args.goal = line.strip()
            if not args.goal and not voice:
                return 0
            cfg = stream_live_config(args.goal, media_resolution="MEDIA_RESOLUTION_HIGH" if (args.high_res or _high_frames())
                                     else "MEDIA_RESOLUTION_MEDIUM", voice=voice)
        import brains as _brains
        brain = _brains.LIVE
        goal_only = args.goal
        if args.goal and not voice:
            brain, goal_only = _brains.pick(args.goal, use_settings=bool(args.status_stdout))
            if (goal_only == args.goal and args.status_stdout and root and is_follow_up(args.goal)):
                # A short follow-up stays with the brain of the request it continues ("haiku: open
                # 2048 ..." -> "here you go" after switching to the browser went to Live, 12-16).
                last = load_window_memory(root)
                prev = str((last or {}).get("brain") or "")
                prev = "Haiku" if prev == "haiku" else prev
                if (prev in _brains.config()["drivers"] or prev == _brains.NYX1) and (
                    prev != _brains.BROWSER or _brains.no_api_enabled()
                ):
                    brain = prev
            if brain == _brains.LIVE1 and not args.model:
                # Bar setting "Gemini Live 1 (preview)": the new model, opt-in (5 RPM, small quota).
                os.environ["NYX_ALLOW_LIVE1"] = "1"
                model = model_policy.LIVE1
                model_policy.authorize(model, "chat")
            pcfg = _brains.planner_cfg(brain)
        elif voice and args.status_stdout:
            # Voice is always Live; a "Live + X planner" setting adds the planner.
            pcfg = _brains.planner_cfg(_brains.saved_choice())
            if pcfg is not None and not os.environ.get("SLIP_PLANNER"):
                os.environ["SLIP_PLANNER"] = "cfg:" + re.fullmatch(r"Live \+ (.+) planner", _brains.saved_choice()).group(1)
            pcfg = None                                  # voice: brain stays Live
        else:
            pcfg = None
        if True:
            if pcfg is not None and not os.environ.get("SLIP_PLANNER"):
                os.environ["SLIP_PLANNER"] = "cfg:" + re.fullmatch(r"Live \+ (.+) planner", brain).group(1)
            if goal_only and goal_only != args.goal:
                args.goal = goal_only
                cfg = stream_live_config(args.goal, media_resolution="MEDIA_RESOLUTION_HIGH" if (args.high_res or _high_frames())
                                         else "MEDIA_RESOLUTION_MEDIUM", voice=voice)
        _rl = runlog.start(args.goal, rect=tuple(rect), meta=_run_meta(args, root, model, brain, voice))
        if (args.execute and args.goal and not voice and not args.sandbox
                and os.environ.get("SLIP_INSTANT", "1") != "0"):
            done = await asyncio.to_thread(run_instant, args.goal, desk, root, rect)
            if done is not None:
                if _rl is not None:
                    _rl.close({**done, "path": "instant"})
                if args.status_stdout:            # the bar's card reads these lines
                    print("@@status " + json.dumps({"state": "done" if done["status"] == "done" else "stopped",
                                                   "caption": done["answer"]}), flush=True)
                print(json.dumps(done), flush=True)
                return 0
        if brain in _brains.config()["drivers"] and args.execute and args.goal:
            # A coding-agent CLI (Haiku via Claude Code, Hydrogen via agy, anything in brains.json)
            # drives this window through Nyx's MCP tools; no Live.

            def say(state: str, caption: str) -> None:
                if args.status_stdout:
                    print("@@status " + json.dumps({"state": state, "caption": caption}), flush=True)
                else:
                    print(f"[{brain.lower()}] {caption}", flush=True)
            # Same memory as a Live run, so a follow-up ("here you go", "now the others") knows
            # what was asked, whichever brain answers it (live 12-16: it did not).
            prior_mem = load_window_memory(root) if root else None
            if prior_mem and prior_mem.get("other_window") and not is_follow_up(args.goal):
                prior_mem = None
            cycle = 0
            while True:
                cycle += 1
                if args.repeat:
                    say("working", f"Repeat cycle {cycle}")
                out = await asyncio.to_thread(_brains.run_driver, brain, args.goal, root, confirm=args.confirm, status=say,
                                              timeout_s=(86400.0 if args.repeat else float(args.timeout)), sandbox=args.sandbox or "",
                                              context=memory_line(prior_mem, args.goal) if prior_mem else "")
                entry = {"goal": args.goal, "status": out.get("status"), "answer": out.get("answer", ""),
                         "checklist": [], "base_goal": args.goal, "brain": brain}
                prior_mem = {**entry, "steps": list(out.get("steps") or [])[-12:],
                             "thread": (list((prior_mem or {}).get("thread") or []) + [entry])[-4:]}
                save_window_memory(root, prior_mem)
                if not args.repeat or out.get("status") != "done":
                    break
                say("working", f"Cycle {cycle} complete · repeating the same task")
                await asyncio.sleep(0.45)
            say("done" if out.get("status") in ("done", "unverified") else "stopped",
                out.get("answer") or {"done": "Done"}.get(out.get("status"), f"Stopped: {out.get('status')}"))
            print(json.dumps(out), flush=True)
            if _rl is not None:
                _rl.close({**out, "path": "driver", "repeat_cycles": cycle})
            return 0
        stop = lambda: ev.bus.feed_override("stop")      # noqa: E731
        overlay = (StdoutStatus(stop) if args.status_stdout else
                   WorkingOverlay(rect, on_stop=stop) if args.execute and not args.no_overlay else None)
        try:
            resume: dict[str, Any] | None = None
            spent = {"tokens": 0, "calls": 0}
            local = brain == _brains.NYX1 and not voice
            import nyx1_eye
            nyx1_eye.switches(local)
            if local:
                import contextlib
                import nyx1_brain
                tell = lambda s, c: overlay.show(s, c) if overlay else None      # noqa: E731
            for attempt in range(4):
              try:
               if resume and resume.get("resumption_handle"):
                   # Seamless handoff: the server restores the conversation from the
                   # last resumption_update handle instead of a cold model restart.
                   cfg = {**cfg, "session_resumption": {"handle": resume["resumption_handle"]}}
               session_context = (nyx1_brain.connect(args.goal, lambda s: print(s, flush=True), tell)
                                  if local else model_policy.connect_selected(
                                      cfg, model=model, purpose="voice" if voice else "chat"))
               async with session_context as session:
                    agent = StreamAgent(session, desk, bus=ev.bus, root=root,
                                        log=lambda s: print(s, flush=True))
                    agent._resume = resume
                    agent.overlay = overlay
                    agent.allow_launch = not args.sandbox
                    agent.sandbox_root = args.sandbox or None
                    agent.agent.sandbox_root = args.sandbox or None   # drag drop-target check
                    agent.confirm = args.confirm
                    agent.verify_done = not args.no_verify
                    if args.allow_apps is not None:
                        agent.allowed_apps = [a.strip() for a in args.allow_apps.split(",") if a.strip()]
                    if overlay:
                        overlay.show("working", "Looking at the screen")
                    mic = speaker = None
                    if voice:
                        from voice import MicSource, Speaker
                        script = [(float(a), b_) for a, b_ in (item.split("=", 1) for item in
                                  args.voice_script.split(";") if item)] if args.voice_script else None
                        # Voice: moving the mouse or typing elsewhere is normal while you talk to
                        # it; it only counts as taking over while an act is running (live: dozens
                        # of "halted (mouse)" each dropped the task and it started over, confused).
                        if ev.hooks is not None:
                            ev.hooks.only_while = lambda agent_ref=agent: bool(getattr(agent_ref, "_acting", False))
                        def onset(agent_ref=agent) -> None:
                            if (os.environ.get("SLIP_HEARING_MARK", "1") != "0"
                                    and time.perf_counter() - getattr(agent_ref, "_last_onset_at", -1e9) > 2.0):
                                # The bar clears the last answer the moment you start talking,
                                # not ~2 s later when the transcript lands (12-19).
                                print("[hearing]", flush=True)
                            agent_ref._last_onset_at = time.perf_counter()
                            _ts = agent_ref._last_onset_at
                            def _check_transcript(ts=_ts):
                                # Gemini's model can hear an utterance without sending any
                                # input_transcription event (live 12-19: "Back in Black AC/DC").
                                if getattr(agent_ref, "_heard_at", 0.0) < ts - 0.2:
                                    agent_ref.log("[you?] speech heard by the mic; Gemini sent no input transcription")
                            try:
                                asyncio.get_running_loop().call_later(2.5, _check_transcript)
                            except RuntimeError:
                                pass
                            # Speech only interrupts work in progress. While the agent is just
                            # listening (or a finished task's call is being rejected as idle), an
                            # onset (every pause between words makes one) must not cancel the
                            # model's reply or arm a stale hold for the next utterance.
                            if ((agent_ref._busy or agent_ref._open_call is not None)
                                    and not getattr(agent_ref, "_awaiting_speech", False)):
                                if os.environ.get("SLIP_VOICE_HOLD", "1") != "0":
                                    # Skydive-style: hold before the next step and decide on the
                                    # words (live 12-17: "Sure." and "It's doing it, look." each
                                    # killed a running task).
                                    if getattr(agent_ref, "_hold_since", None) is None:
                                        agent_ref._hold_since = time.perf_counter()
                                        h = agent_ref.heard
                                        agent_ref._hold_mark = (len(h), len(h[-1]) if h else 0)
                                else:
                                    ev.bus.halt("voice")
                        if early_mic is not None and not script:
                            mic, early_mic = early_mic, None
                            mic.set_onset(onset)
                        else:
                            mic = MicSource(onset, script=script)
                            mic.start()
                        agent._mic = mic
                        if isinstance(overlay, StdoutStatus):
                            loop = asyncio.get_running_loop()

                            def _send_typed_text(text: str, source=mic) -> None:
                                def _schedule() -> None:
                                    async def _inject() -> None:
                                        try:
                                            await source.inject_text(text)
                                        except Exception as exc:
                                            if isinstance(overlay, StdoutStatus):
                                                overlay.show("working", f"Typed speech failed: {str(exc)[:180]}")
                                    asyncio.create_task(_inject())
                                try:
                                    loop.call_soon_threadsafe(_schedule)
                                except RuntimeError:
                                    pass

                            overlay.set_text_handler(_send_typed_text)
                        speaker = Speaker(mic) if args.speak else None
                        if speaker is not None:
                            speaker.muted = _silent_setting()
                            if isinstance(overlay, StdoutStatus):
                                overlay.on_mute = lambda m, sp=speaker: (setattr(sp, "muted", m), m and sp.flush())
                    elif isinstance(overlay, StdoutStatus):
                        loop = asyncio.get_running_loop()

                        def _queue_typed_steer(text: str, agent_ref=agent) -> None:
                            def _schedule() -> None:
                                if not agent_ref.queue_steer(text):
                                    overlay.show("working", "Could not queue steering update")
                            try:
                                loop.call_soon_threadsafe(_schedule)
                            except RuntimeError:
                                pass

                        overlay.set_text_handler(_queue_typed_steer)
                    try:
                        # 12-18 Krillion: a 7-round game hit the bar's 30-call cap at round 4. Loops are
                        # still stopped by the stall check and the timeout.
                        min_calls = int(os.environ.get("SLIP_MIN_CALLS", "60") or 0)
                        outcome = await agent.run(args.goal, max_calls=max(args.max_steps, min_calls),
                                                  timeout_s=_effective_session_timeout(args, voice),
                                                  expect_text=args.expect_text, persistent=voice,
                                                  mic=mic, speaker=speaker)
                    finally:
                        if isinstance(overlay, StdoutStatus):
                            overlay.set_text_handler(None)
                        if mic is not None:
                            mic.close()
                        if speaker is not None:
                            speaker.close()
                    if getattr(agent, "_blocked_by_site", False) and outcome.get("status") != "done":
                        outcome["status"] = "blocked_by_site"
                    if spent["tokens"] or spent["calls"]:
                        outcome["total_tokens"] = (outcome.get("total_tokens") or 0) + spent["tokens"]
                        outcome["calls"] = (outcome.get("calls") or 0) + spent["calls"]
                        outcome["reconnects"] = attempt
                    print(json.dumps(outcome), flush=True)
                    if _rl is not None:
                        _rl.close({**outcome, "path": "live"})
                    if overlay:
                        st = outcome.get("status")
                        final = outcome.get("answer") or {"done": "Done", "unverified": "Finished"}.get(st, "")
                        overlay.show("done" if st in ("done", "unverified") else "stopped",
                                     final or f"Stopped: {st}")
                        await asyncio.to_thread(overlay.close, 0.0 if args.status_stdout else 4.0)
                        overlay = None
                    break
              except Exception as e:                       # noqa: BLE001
                if "API key is missing" in str(e):
                    message = str(e)
                    if args.status_stdout:
                        print("@@status " + json.dumps({"state": "stopped", "caption": message}), flush=True)
                        print(json.dumps({"status": "error", "answer": message}), flush=True)
                    else:
                        print(message, file=sys.stderr, flush=True)
                    return 2
                if attempt >= 3 or not transient_server_error(e):
                    if args.status_stdout:
                        detail = str(e).strip().replace("\\r", " ").replace("\\n", " ")[:220]
                        message = f"Live connection failed ({type(e).__name__}): {detail or 'unknown error'}"
                        print("@@status " + json.dumps({"state": "stopped", "caption": message}), flush=True)
                        print(json.dumps({"status": "error", "answer": message}), flush=True)
                        if _rl is not None:
                            _rl.close({"status": "error", "path": "live", "error_type": type(e).__name__})
                        return 2
                    raise
                a = locals().get("agent")
                if a is not None:
                    resume = {"goal": str(getattr(a, "goal", "") or getattr(a, "_task_words", "") or args.goal or "").strip(),
                              "checklist": list(getattr(a, "checklist", []) or []),
                              "steps": list(getattr(a, "done_steps", []) or []),
                              "resumption_handle": str(getattr(a, "_resumption_handle", "") or ""),
                              "interrupted_step": str(getattr(a, "_interrupted_step", "") or
                                                      (getattr(a, "_current_step", "")
                                                       if getattr(a, "_open_call", None) is not None else ""))}
                    spent["tokens"] += getattr(a, "tokens", 0) or 0
                    spent["calls"] += len(getattr(a, "done_steps", []) or [])
                wait_s = (2, 6, 12)[attempt]
                print(f"[reconnect] model connection dropped ({str(e)[:90]}); retrying in {wait_s}s", flush=True)
                if overlay:
                    overlay.show("working", "Connection dropped, reconnecting...")
                await asyncio.sleep(wait_s)
        finally:
            if overlay:
                overlay.close()
    return 0


def _effective_session_timeout(args: argparse.Namespace, voice: bool) -> float:
    """Keep live voice open until explicit stop; typed tasks retain the short safety timeout."""
    return float(args.voice_timeout if voice else args.timeout)


def main() -> int:
    import ctypes
    if os.environ.get("SLIP_PROF"):
        import prof_hooks
        prof_hooks.install()
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="Nyx V2 streaming agent (Gemini Live video)")
    ap.add_argument("goal", nargs="?", default="")
    ap.add_argument("--display")
    ap.add_argument("--window")
    ap.add_argument("--hwnd", help="exact target window handle (overrides --window)")
    ap.add_argument("--expect-text", help="Exact visible output label required for verified completion")
    ap.add_argument("--sandbox")
    ap.add_argument("--execute", action="store_true")
    ap.add_argument("--high-res", action="store_true")
    ap.add_argument("--max-steps", type=int, default=12)
    ap.add_argument("--timeout", type=float, default=60.0)
    ap.add_argument("--voice-timeout", type=float, default=24 * 60 * 60,
                    help="Maximum live voice-session lifetime in seconds (default: 24 hours)")
    ap.add_argument("--model")
    ap.add_argument("--confirm", choices=["block", "countdown", "auto"], default="block",
                    help="send/delete/submit: block (default), a cancellable countdown, or auto (mock pages)")
    ap.add_argument("--goal-stdin", action="store_true", help="start up, then read the goal as one stdin line")
    ap.add_argument("--no-verify", action="store_true", help="accept the first done without a second look")
    ap.add_argument("--allow-apps", help="comma-separated apps open_app may use ('' = none); default any")
    ap.add_argument("--voice", action="store_true", help="listen: speak tasks, talk over it to interrupt")
    ap.add_argument("--voice-script", help="test voice from WAVs instead of the mic: 'sec=path;sec=path'")
    ap.add_argument("--speak", action="store_true", help="play the model's voice replies")
    ap.add_argument("--no-overlay", action="store_true", help="hide the working card at the top of the screen")
    ap.add_argument("--status-stdout", action="store_true", help="report status to a parent launcher instead")
    ap.add_argument("--repeat", action="store_true", help="repeat a completed typed task in a fresh sequential run")
    ap.add_argument("--repeat-child", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args()
    if args.voice or args.voice_script:
        # Browser playgrounds are text chat pages, not real-time speech-to-speech transports.
        # Fail clearly instead of raising a misleading missing-key exception during connect.
        try:
            import brains as _brains
            if _brains.no_api_enabled():
                message = ("No API · Browser mode currently supports typed tasks. "
                           "Real-time voice needs an API key; set No API mode to Off or add a key.")
                if args.status_stdout:
                    print("@@status " + json.dumps({"state": "stopped", "caption": message}), flush=True)
                print(json.dumps({"status": "error", "answer": message, "brain": "Browser playground"}), flush=True)
                return 0
        except Exception:
            pass
    try:
        return asyncio.run(_run_cli(args))
    except BaseException as exc:
        rl = runlog.current()
        if rl is not None:
            rl.close({"status": "crashed", "error": repr(exc)[:500]})
        raise
    finally:
        rl = runlog.current()
        if rl is not None:                           # stopped before a result was printed
            rl.close({"status": "ended_without_result"})


def _run_meta(args: argparse.Namespace, root: Any, model: str, brain: str, voice: bool) -> dict[str, Any]:
    """What the run viewer and a later replay need to know about this run."""
    meta: dict[str, Any] = {"model": model, "brain": brain, "voice": voice, "hwnd": root,
                            "execute": bool(args.execute), "sandbox": args.sandbox or None,
                            "confirm": args.confirm, "max_steps": args.max_steps, "timeout": args.timeout,
                            "source": "bar" if args.status_stdout else "cli", "argv": __import__("sys").argv[1:]}
    try:
        import win32gui
        import win32process
        meta["window_title"] = win32gui.GetWindowText(root) if root else ""
        meta["window_class"] = win32gui.GetClassName(root) if root else ""
        if root:
            import win32api
            import win32con
            _, pid = win32process.GetWindowThreadProcessId(root)
            handle = win32api.OpenProcess(win32con.PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            try:
                meta["exe"] = Path(win32process.GetModuleFileNameEx(handle, 0)).name
            finally:
                win32api.CloseHandle(handle)
    except Exception:
        pass
    return meta


if __name__ == "__main__":
    raise SystemExit(main())
