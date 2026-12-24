"""nyx-1 as the whole brain: he looks, decides, clicks and answers on this PC, with no Gemini in the run.

He stands where the Gemini Live session stands (same calls, same tools), so every guard and helper in v2_stream works for
him too. Unlike Gemini he keeps no long conversation: each step he gets one fresh picture and one short page of text
(the request, what was done, what earlier pages said, what is on screen now), which keeps a step fast.

The model is the same process that finds icons (nyx1_eye.py --start). Bar: /settings, Brain, "nyx-1"; or "nyx-1: ...".
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import re
from pathlib import Path
import time
import urllib.request
from types import SimpleNamespace as NS
from typing import Any

import nyx1_eye
import runlog

NAME = "nyx-1"
MOST_CONTROLS, MOST_TEXT, MOST_EARLIER = 6000, 9000, 12000    # letters, about 3.5 a token; he holds 32,000 tokens
PIXELS = int(os.environ.get("SLIP_NYX1_PIXELS", "900000"))     # of the picture he decides from

SYSTEM = """You operate one Windows app for the user, one tool call at a time. After each call you see the new screen.
Rules:
- First write one short sentence: what is done and what comes next. Then make exactly one tool call.
- Controls are named like Btn:Save, Link:Inbox, Edit:Search, Cmb:Country, Item:Portugal. Copy the name exactly from CONTROLS.
- Put steps you already know in one act: click a field, type, click the next field, type, click the button.
- steps is a list of objects: [{"op":"click","target_label":"Edit:Name"},{"op":"type","text":"Ada"},{"op":"click","target_label":"Btn:Save"}]
- To choose in a dropdown: click the Cmb, then click Item:<choice>.
- Only for something with no name: describe it in target_label and give x and y, 0 to 1000 across the picture.
- If what you need is not in CONTROLS, use find or scroll.
- A website: click Edit:Address and search bar, type its name, key enter. open_app is only for programs installed on this PC.
- Games and players are operated with key steps: up, down, left, right, space, enter or letters. When moves repeat, send 8 key
  steps in one act, look at the picture, and go on until the picture shows what was asked. Many acts are normal.
- Say in done only what the screen shows now. If it is not reached yet, keep going. If it cannot be done, say that plainly.
- Never do again what DONE SO FAR says worked. If the last step changed nothing, do something else.
- Do every part of the request, and nothing it did not ask for. Use exact values you read, never guesses.
- Before each call compare the REQUEST with DONE SO FAR, part by part. If every part worked, or you can answer the question,
  call done with the answer. Repeating a finished step does it twice, which is wrong."""


PICTURE = os.environ.get("SLIP_NYX1_PICTURE", "1")             # 1 always, 0 never, "" when it helps
LOOKS = re.compile(r"\b(picture|photo|image|icon|colou?r|red|green|blue|yellow|draw|look(?:s|ing)? like|wearing|game|play|tile|score|board|map|chart)\b", re.I)
SHORT = os.environ.get("SLIP_NYX1_SHORT", "1") != "0"           # c4 instead of a block of JSON
PLAN = os.environ.get("SLIP_NYX1_PLAN", "0") != "0"            # he was taught these commands: no rules or examples to read
SYSTEM_PLAN = "Operate this Windows app for the user. Answer with commands only."
SYSTEM_SHORT = """You operate one Windows app for the user. You get the request, what was done, and the screen as text, sometimes with a picture.
Answer only with commands, one per line, and nothing else:
c<number> to click that control. c<number> "<text>" to fill a field or choose in a dropdown (Cmb).
k <keys> to press keys, for example k enter, k ctrl+t, or several moves: k up left up. t "<text>" to type at the cursor.
d<number> double click. r<number> right click. s down or s up to scroll. g<number> <number> to drag.
p <x> <y> "<what it is>" to click something in the picture that has no number, 0 to 1000 across and down.
find "<words>" to search the whole page. app "<name>" to open a program on this PC. wait <seconds>.
done "<answer>" when every part is finished, or when you can answer the question.
Rules:
- Send every step you already know in one answer. A step that opens a new page comes last, because the numbers change.
- Compare the REQUEST with DONE SO FAR, part by part. Never repeat what worked. If a step changed nothing, do something else.
- Facts about the user's own things (orders, mails, prices) come from the pages, exactly as written. Open the page that has them.
- When the screen asks YOU something (a quiz, a word game, "name a ..."), answer from your own knowledge: one real answer to that
  question, typed and submitted. Never type other words that stand on the screen. If it is not accepted, give a different one.
- Fill each field once per answer. Look the number up in CONTROLS every time: it is different on every screen.
- Never touch ads or anything about privacy, offers or other products. If you land on another site, click the Tab you came from.
- When a round is over, click the button that goes on (Next, Continue, ...).
- For a website, fill the address bar and press enter. In a game send 8 moves at a time until the picture shows what was asked."""
SHOWN = [
    ("REQUEST: Book table 4 for Lena Voss at 19:30 and tell me the booking code.\n\nDONE SO FAR:\n1. click Link:Table 4 -> worked, now: Book this table"
     "\n\nSCREEN NOW (tables.test/4):\nBook this table\nGuest = \"\"\nTime = \"18:00\" (dropdown: click it to see its choices)\n\n"
     "CONTROLS:\n1 Link:All tables\n2 Btn:Help\n3 Edit:Guest\n4 Link:Menu\n5 Cmb:Time\n6 Btn:Clear\n7 Btn:Book", 'c3 "Lena Voss"\nc5 "19:30"\nc7'),
    ("REQUEST: Book table 4 for Lena Voss at 19:30 and tell me the booking code.\n\nDONE SO FAR:\n1. click Link:Table 4 -> worked, now: Book this table\n"
     "2. click Edit:Guest; type Lena Voss; click Cmb:Time; click Item:19:30; click Btn:Book -> worked, now: Booked. Your code is KR-82\n\n"
     "SCREEN NOW (tables.test/ok):\nBooked. Your code is KR-82\n\nCONTROLS:\n1 Link:All tables\n2 Btn:Print", 'done "Table 4 is booked for 19:30. The code is KR-82."'),
    ("REQUEST: Which of my two parcels arrives first?\n\nSCREEN NOW (post.test/list):\nYour parcels\nLamp\nBooks\n\nCONTROLS:\n1 Link:Help\n2 Link:Lamp\n3 Link:Books",
     "c2"),
    ("REQUEST: Start over and reach level 5 in this maze.\n\nDONE SO FAR:\n1. click Btn:Start over -> worked, now: Really start over?\n"
     "2. click Btn:Yes -> worked, now: closed: Really start over?\n\nSCREEN NOW (maze.test):\nLevel 1\n\nCONTROLS:\n1 Btn:Start over\n2 Link:Help",
     "k right right down down right down right right"),
    ("REQUEST: Play this word game and give rare answers.\n\nDONE SO FAR:\n1. click Btn:Play -> worked, now: Name a river; Go deep!\n"
     "2. click Edit:Answer; type Nile; click Btn:Send -> worked, now: Nile: too common\n\nSCREEN NOW (words.test):\nName a river\nGo deep!\n"
     "Nile: too common\nTime 14\nAnswer = \"Nile\"\n\nCONTROLS:\n1 Btn:Menu\n2 Btn:Sound\n3 Link:Shop now\n4 Edit:Answer\n5 Btn:Close ad", 'c4 "Okavango"\nk enter'),
    ("REQUEST: Play this word game and give rare answers.\n\nDONE SO FAR:\n1. click Edit:Answer; type Okavango; k enter -> worked, now: Okavango: +40"
     "\n\nSCREEN NOW (words.test):\nROUND 1 OF 5\nOkavango: +40\n\nCONTROLS:\n1 Btn:Menu\n2 Btn:Sound\n3 Link:Shop now\n4 Btn:Continue", "c4"),
]


def _tool(name: str, words: str, need: list[str], /, **props: Any) -> dict[str, Any]:
    return {"type": "function", "function": {"name": name, "description": words, "parameters": {
        "type": "object", "properties": props, "required": need}}}


_S, _I = {"type": "string"}, {"type": "integer"}
TOOLS = [
    _tool("act", "Do 1 to 8 steps in order.", ["steps"], steps={"type": "array", "items": {"type": "object", "required": ["op"], "properties": {
        "op": {"type": "string", "enum": ["click", "double", "right", "type", "key", "scroll", "drag"]},
        "target_label": {"type": "string", "description": "exact name from CONTROLS"},
        "text": {"type": "string", "description": "for type"}, "keys": {"type": "string", "description": "for key: enter, ctrl+a, esc"},
        "scroll_delta": {"type": "integer", "description": "for scroll: -5 is down, 5 is up"},
        "end_label": {"type": "string", "description": "for drag: where to drop"}, "x": _I, "y": _I, "x2": _I, "y2": _I,
        "commit_barrier": {"type": "boolean", "description": "true on a step that sends, buys or deletes"}}}}),
    _tool("find", "Search the whole page, also what is scrolled away. Returns names you can click.", ["text"], text=_S),
    _tool("open_app", "Open a Windows app or switch to it.", ["name"], name=_S),
    _tool("wait", "Wait for something slow.", ["seconds"], seconds={"type": "number"}),
    _tool("done", "Finish. Give the answer, or say what was done.", ["summary"], summary=_S),
]


def available() -> bool:
    return nyx1_eye.HOW.exists()


def _value(raw: str) -> Any:
    raw = raw.strip("\n")
    try:
        return json.loads(raw)
    except ValueError:
        return raw


KEYS = {"arrowup": "up", "uparrow": "up", "arrowdown": "down", "downarrow": "down", "arrowleft": "left", "leftarrow": "left",
        "arrowright": "right", "rightarrow": "right", "spacebar": "space", "return": "enter", "escape": "esc"}
ARROWS = {"up", "down", "left", "right"}


def _keys(raw: Any) -> list[str]:
    """'arrow_up' -> up; 'up, left, up' or a list -> one press each. Anything else stays as written."""
    parts = [str(x) for x in raw] if isinstance(raw, list) else [str(raw or "")]
    out = []
    for p in parts:
        one = KEYS.get(re.sub(r"[\s_-]", "", p.lower()))
        bits = [KEYS.get(re.sub(r"[_-]", "", b), b) for b in re.split(r"[\s,]+", p.lower().strip()) if b]
        out += [one] if one else bits if len(bits) > 1 and set(bits) <= ARROWS else [p]
    return out


OPS = ("click", "double", "right", "type", "key", "scroll", "drag")


def _steps(raw: Any) -> list[dict[str, Any]] | None:
    """Steps as objects, or as the flat list he sometimes writes: ["click", "Btn:Save", "type", "Ada"]."""
    raw = [raw] if isinstance(raw, dict) else raw
    if not isinstance(raw, list) or not raw:
        return None
    out, i = [], 0
    while i < len(raw):
        s = raw[i]
        if isinstance(s, dict):
            if s.get("op") not in OPS + ("look", "zoom"):
                return None
            out += [{**s, "keys": k} for k in _keys(s.get("keys"))] if s["op"] == "key" else [s]
        elif isinstance(s, list):
            out += _steps(s) or []
        elif s in OPS and i + 1 < len(raw):
            i += 1
            slot = {"type": "text", "key": "keys", "scroll": "scroll_delta"}.get(s, "target_label")
            out += [{"op": s, slot: k} for k in _keys(raw[i])] if s == "key" else [{"op": s, slot: raw[i]}]
        else:
            return None
        i += 1
    return out or None


_LINE = re.compile(r"""^\s*(?:[-*]\s*)?(?:(?P<op>[cdr])\s?(?P<n>\d+)|g\s?(?P<a>\d+)\s+(?P<b>\d+)|p\s+(?P<x>\d+)[ ,]+(?P<y>\d+)|k\s+(?P<k>[^"]+)"""
                   r"""|s\s+(?P<s>up|down)|(?P<w>t|find|app|wait|done))(?!\w)\s*(?P<q>.*)$""", re.I)


def parse_short(text: str, controls: list[str]) -> tuple[str, dict[str, Any]] | None:
    """His one-line commands as Nyx's own calls. A number that is not on the list stops there: never guess a control."""
    steps: list[dict[str, Any]] = []
    filled: set[str] = set()
    name = lambda n: controls[int(n) - 1] if 0 < int(n) <= len(controls) else None
    text = re.sub(r"^\s*Commands:\s*", "", text)
    if re.match(r"\s*(k|key)\s", text):                    # "k down k down" or "key down; key up": the k is not a key
        text = "k " + " ".join(w for w in re.split(r"[\s;,]+", text.split('"')[0]) if w and w.lower() not in ("k", "key"))
    for line in re.sub(r'(done|t|find|app)\s+"([^"]*)\n([^"]*)"', r'\1 "\2 \3"', text).splitlines():
        if not line.strip() or line.strip().startswith("```"):
            continue
        long = re.match(r"\s*(?:c\s*)?(?:click|press)\b\W*(.+?)\W*$", line, re.I) or re.match(r"\s*c\s*((?:Btn|Link|Item|Tab|Chk|Rad|Edit|Cmb):.+)$", line)
        if long:                                            # "click Item:2" or "click[7]"
            line = f"c{long[1]}" if long[1].isdigit() else next((f"c{i}" for i, c in enumerate(controls, 1) if c.lower() == long[1].lower()), line)
        m = _LINE.match(line)
        if not m:
            if steps:
                break
            continue
        said = m["q"].strip()
        quoted = re.match(r'"(.*?)"(?:\s|$)', said) or re.match(r'"(.*)"', said)
        said = quoted[1] if quoted else said.strip('"') if m["w"] or m["x"] else ""      # words after "c4" are only talk
        if not said and m["op"] and m["op"].lower() == "c" and re.fullmatch(r'(?!"+$)\S{2,}', m["q"].strip()) and (name(m["n"]) or "").startswith("Edit:"):
            said = m["q"].strip()                           # one word for a field, without the quotes
        if m["w"]:
            w = m["w"].lower()
            if w == "t":
                steps.append({"op": "type", "text": said})
                continue
            if steps:                                       # those answer with a new screen: first the steps before them
                break
            return {"find": ("find", {"text": said}), "app": ("open_app", {"name": said}), "done": ("done", {"summary": said}),
                    "wait": ("wait", {"seconds": min(60.0, float(re.search(r"\d+", said + " 2")[0]))})}[w]
        if m["op"]:
            label = name(m["n"])
            if label is None:
                break
            if not label.startswith(("Edit:", "Cmb:")):
                said = ""                                   # words cannot be typed into a button or a tab
            if said and m["op"].lower() == "c" and label in filled:
                continue                                    # a second text for the same field would only wipe the first
            filled.add(label if said else "")
            steps.append({"op": {"c": "click", "d": "double", "r": "right"}[m["op"].lower()], "target_label": label})
            if label.startswith("Edit:") and re.fullmatch(r'"\s*"', m["q"].strip()):      # c4 "" empties the field
                steps += [{"op": "key", "keys": "ctrl+a"}, {"op": "key", "keys": "backspace"}]
            if said and m["op"].lower() == "c":
                steps.append({"op": "click", "target_label": f"Item:{said}"} if label.startswith("Cmb:") else {"op": "type", "text": said})
            if label.startswith(("Link:", "Tab:")):         # a new page: the numbers after it belong to the old one
                break
        elif m["a"]:
            a, b = name(m["a"]), name(m["b"])
            if a is None or b is None:
                break
            steps.append({"op": "drag", "target_label": a, "end_label": b})
        elif m["x"]:
            steps.append({"op": "click", "target_label": said, "x": int(m["x"]), "y": int(m["y"])})
        elif m["k"]:
            keys = _keys(m["k"].strip())
            words = m["k"].split()
            steps += [{"op": "key", "keys": k} for k in (keys if len(keys) > 1 else _keys(words) if len(words) > 1 and "+" not in m["k"] else keys)]
        elif m["s"]:
            steps.append({"op": "scroll", "scroll_delta": -5 if m["s"].lower() == "down" else 5})
    return ("act", {"steps": steps[:8]}) if steps else None


def noted(text: str) -> str:
    """A line he starts with # is a note to himself."""
    m = re.match(r"\s*#\s*(.+)", text)
    return m[1].strip()[:420] if m else ""


def as_written(text: str, asked: str) -> str:
    """A password with the . ! or ? the user wrote right behind it: he takes that for the end of the sentence (12-24)."""
    found = re.findall(r"(?<!\S)[\"'(]?" + re.escape(text) + r"([.!?]+)(?=[\"')]?(?:\s|$))", asked) if text else []
    plain = re.search(r"(?<!\S)" + re.escape(text) + r"(?=\s|$)", asked) if text else None
    return text + found[-1] if found and not plain else text


HINT = os.environ.get("SLIP_NYX1_HINT", "1") != "0"
WANTS_TO_KNOW = re.compile(r"\b(tell me|what|who|whose|when|where|why|which|how (?:many|much|long|old|is|are|do|does)|read|summari[sz]e|explain|describe)\b|\?\s*$", re.I)
NOT_THERE = re.compile(r"\b(not (?:visible|shown|available|provided|loaded|clear)|no (?:specific )?(?:details|notifications?|information)|cannot|can't|unable|isn't)\b", re.I)


def a_sentence(text: str) -> bool:
    """He answers the user in plain words instead of sending a command."""
    t = text.strip()
    return (len(t.split()) >= 5 and t[0].isupper() and t[-1] in ".!?\"" and not re.match(r"(click|type|key|wait|commands?)\b", t, re.I)
            and not re.search(r"\b(Btn|Link|Edit|Tab|Cmb|Item):", t))


def without_browser(controls: list[str], goal: str) -> list[str]:
    """Chrome lists its own things last: tabs, then extensions, profile and bookmarks, then New Tab. Those between the tabs
    and New Tab only distract (12-24: asked about a notification on X he opened an extension); one the request names stays."""
    if "Btn:New Tab" not in controls or "Edit:Address and search bar" not in controls:
        return controls
    end = len(controls) - 1 - controls[::-1].index("Btn:New Tab")
    tabs = [i for i, c in enumerate(controls[:end]) if c.startswith("Tab:")]
    words = {w for w in re.findall(r"[a-z0-9]{4,}", goal.lower())}
    named = lambda c: bool(words & set(re.findall(r"[a-z0-9]{4,}", c.lower())))
    start = tabs[-1] + 1 if tabs else end
    return [c for i, c in enumerate(controls) if named(c) or not (start <= i < end or re.search(r"\bto this site$", c))]


SENDS = re.compile(r"^Btn:(post|send|reply|comment|tweet|publish|submit|share|send message|post reply)$", re.I)
TO_SEND = re.compile(r"\b(post|send|reply|comment|tweet|publish|submit|share|message)\b", re.I)
NOT_YET = re.compile(r"\b(draft|don'?t|do not|without|before you|not yet)\b", re.I)


def into_the_right_field(steps: list[dict[str, Any]], controls: list[str], goal: str) -> list[dict[str, Any]]:
    """12-24, a post on X: he typed 'Everyone' into the post and the post into the address bar (it was searched on Google), then
    pressed Enter again and again, which only starts a new line there. Words the user gave belong in the page's own field,
    and what is to be sent goes out with the button that says so."""
    asked = " ".join(goal.lower().split())
    given = lambda t: len(t.split()) >= 4 and " ".join(t.lower().split()) in asked
    fields = [c for c in controls if c.startswith("Edit:") and not re.search(r"address and search|\bsearch\b", c, re.I)]
    typed = [i for i, s in enumerate(steps) if s.get("op") == "type" and i and str(steps[i - 1].get("target_label")).startswith("Edit:")]
    out = [dict(s) for s in steps]
    for i in typed:
        if given(str(steps[i].get("text"))) and re.search("address and search", str(steps[i - 1]["target_label"]), re.I) and len(fields) == 1:
            out[i - 1]["target_label"] = fields[0]
    drop: set[int] = set()
    for i in typed:                                         # an earlier text for that same field would only be wiped
        if any(j > i and out[j - 1]["target_label"] == out[i - 1]["target_label"] for j in typed):
            drop |= {i - 1, i}
    out = [s for i, s in enumerate(out) if i not in drop]
    send = [c for c in controls if SENDS.match(c)]
    last = out[-1] if out else {}
    if (len(send) == 1 and TO_SEND.search(goal) and not NOT_YET.search(goal) and last.get("op") == "key" and str(last.get("keys")).lower() == "enter"
            and (len(out) == 1 or out[-2].get("op") == "type" and given(str(out[-2].get("text"))))):
        out[-1] = {"op": "click", "target_label": send[0]}
    return out


def one_off(steps: list[dict[str, Any]], controls: list[str], goal: str, did: list[str]) -> list[dict[str, Any]]:
    """He misses a line of the list now and then ('make a new post': 22 More menu items for 23 Post). When what he took has
    nothing to do with the request and the line next to it is named in it word for word, that one was meant."""
    asked = set(re.findall(r"\w+", goal.lower()))
    words = lambda c: set(re.findall(r"\w+", c.split(":", 1)[-1].lower()))
    first = str(steps[0].get("target_label") or "") if steps and steps[0].get("op") == "click" else ""
    if first not in controls or not first.startswith(("Btn:", "Link:")) or words(first) & asked:
        return steps
    at = controls.index(first)
    near = [c for c in controls[max(0, at - 1):at + 2] if c != first and c.startswith(("Btn:", "Link:")) and len(c) > 7 and words(c)
            and words(c) <= asked and not any(f"click {c}" in d for d in did)]
    return [{**steps[0], "target_label": near[0]}, *steps[1:]] if len(near) == 1 else steps


def misplaced(text: str, controls: list[str]) -> str:
    """The words he wanted to type into something that takes no words ('c3 "Okavango"' where 3 is a menu button)."""
    for line in text.splitlines():
        m = re.match(r'\s*c\s*(\d+)\s+"?([^"]+)"?\s*$', line, re.I)
        if m:
            label = controls[int(m[1]) - 1] if 0 < int(m[1]) <= len(controls) else "?"
            if not label.startswith(("Edit:", "Cmb:")) and m[2].strip().lower() not in label.lower():
                return m[2].strip()
        if line.strip():
            break                                           # only the first line: the later ones follow from it
    return ""


def parse(text: str) -> tuple[str, dict[str, Any]] | None:
    """The first tool call in what he wrote, in the tag form he was taught or as plain JSON."""
    m = re.search(r"<function=([\w-]+)>(.*?)(?:</function>|</tool_call>|$)", text, re.S)
    if m:
        name = m[1]
        args = {k: _value(v) for k, v in re.findall(r"<parameter=([\w-]+)>(.*?)(?:</parameter>|(?=<parameter=)|$)", m[2], re.S)}
    else:
        at = text.find("{")
        if at < 0:
            return None
        try:
            got = json.JSONDecoder().raw_decode(text[at:])[0]
        except ValueError:
            return None
        name = str(got.get("name") or ("act" if "steps" in got else ""))
        args = got.get("arguments") or got.get("parameters") or got
    if name in OPS and isinstance(args, dict):              # <function=click>: one step on its own
        name, args = "act", {"steps": [{**args, "op": name}]}
    if name not in {t["function"]["name"] for t in TOOLS} or not isinstance(args, dict):
        return None
    first = args.get("steps")
    first = first[0] if isinstance(first, list) and len(first) == 1 else None
    if name == "act" and isinstance(first, dict) and first.get("op") in ("open_app", "find", "wait", "done"):
        name, args = str(first["op"]), {k: v for k, v in first.items() if k != "op"}
    if name in ("open_app", "find"):
        slot = "name" if name == "open_app" else "text"
        args = {slot: str(args.get(slot) or next(iter(args.values()), ""))}
    if name == "act":
        steps = _steps(args.get("steps"))
        if not steps:
            return None
        args = {"steps": steps[:8]}
    if name == "done":
        args = {"summary": str(args.get("summary") or args.get("answer") or "")}
    if name == "wait":
        try:
            args = {"seconds": min(60.0, max(1.0, float(args.get("seconds") or 2)))}
        except (TypeError, ValueError):
            args = {"seconds": 2.0}
    return name, args


def _names(listing: str) -> list[str]:
    listing = re.sub(r"OPEN ON TOP \([^)]*\):", "", listing.replace("Visible controls:", "")).replace("|| BEHIND IT:", ", ")
    return [x.strip() for x in listing.split(", ") if x.strip()]


def _step(s: dict[str, Any]) -> str:
    what = str(s.get("target_label") or s.get("text") or s.get("keys") or s.get("scroll_delta") or "")
    return f"{s.get('op')} {what}".strip()[:90]


ADS = re.compile(r"^(?:\w{3,4}:)?\s*(?:cbb|aw\d+|Click Here|Report|Advert.*|About this Ad|Why this Ad.*|Seen this ad.*|Not interested in this ad|Ad (?:covered|was).*|"
                 r"Already bought this|Privacy Notificat.*|Opt Out.*|Ad ?Choices.*|Close ad|Skip ad.*|Stop seeing.*|Thank you for reporting the ad.*|"
                 r"Third-party cookies.*|SafeFrame.*|Update Privacy.*)$", re.I)


BROWSER = re.compile(r"^(?:Tab:|Edit:Address and search bar|Btn:(?:Back|Forward|New Tab|Incognito)$)", re.I)
ASIDE = re.compile(r"^(?:Btn|Link):(?:(?:open|show|toggle|turn)\s+)?(?:menu|settings?|sounds?|music|mute|theme|dark mode|wardrobe|help|share|"
                   r"privacy|terms|cookies?|log ?in|sign ?(?:in|up)|feedback)\b", re.I)


def _host(page: str) -> str:
    return re.sub(r"^www\.", "", re.split(r"[/?#]", page.split("://")[-1])[0]).lower()


LAST_GAME = Path(__file__).resolve().parents[1] / "results" / "nyx1_game.json"
GOES_ON = re.compile(r"\b(continue|keep (?:going|playing)|go on|carry on|resume|finish|next|again|still)\b", re.I)


class Session:
    """The part of a Gemini Live session that v2_stream uses."""
    brain = NAME
    HIDE = re.compile(r"^(Tab search|You|Chrome|Doc:|view_\d+$|Btn:(Minimize|Maximize|Restore|Close|Reload|You|Chrome|Tab search|Tab groups|Extensions|Open Gemini in Chrome|"
                      r"Menu containing hidden bookmarks|Install .*|"
                      r"Bookmark this tab|View site information)$)")

    def __init__(self, goal: str, log: Any = print) -> None:
        self.goal, self.log = goal, log
        self.controls: list[str] = []
        self.screen: list[str] = []
        self.frame: bytes | None = None
        self.did: list[str] = []
        self.earlier: dict[str, str] = {}                   # page address -> what it said
        self.been: dict[tuple[str, str], tuple] = {}        # (screen, step) -> how often, and how far he was
        self.circles = 0
        self.last, self.notes, self.past = "", [], ""
        self.thoughts: list[str] = []                       # his own notes: "# Orrin 187 m, Vessa 341 m"
        self.open: tuple[str, str] | None = None            # the call that waits for its result
        self.asked, self.going_on = goal, False
        self.waited: set[str] = set()                       # pages he was given a second to load
        self.home, self.fields = "", False                  # the game's site, and whether it is one you type in
        self.away: set[str] = set()                         # buttons that turned out to be ads
        self.ideas: dict[str, list[str]] = {}
        self.tried: set[str] = set()                        # answers he gave in a quiz
        self.board, self.listed, self.turns, self.grid, self.moved = False, [], 0, "", False
        self.wake, self.n, self.misses = asyncio.Event(), 0, 0

    # What Nyx sends -------------------------------------------------------------------------------------------------
    async def send_realtime_input(self, *, text: str | None = None, video: Any = None, audio: Any = None, **_: Any) -> None:
        if video is not None:
            self.frame = video["data"] if isinstance(video, dict) else video.data
        if text:
            m = re.search(r"\nVisible controls: (.*?)(?=\n|$)", text, re.S)
            if m:
                self.controls = _names(m[1])
                past = re.search(r"\n(This (?:request follows|CONTINUES).*?)(?=\nText cursor now|$)", text, re.S)
                self.past = past[1][:1500] if past else ""
            elif not text.startswith("Goal:"):
                self.notes.append(text[:400])
            self.ready()

    async def send_client_content(self, *, turns: Any = None, turn_complete: bool = True, **_: Any) -> None:
        for t in turns if isinstance(turns, list) else [turns] if turns else []:
            for p in t.get("parts") or []:
                if p.get("text") and p["text"] != "[screen now]":
                    self.notes.append(str(p["text"])[:400])
        if turn_complete:
            self.ready()

    async def send_tool_response(self, *, function_responses: Any) -> None:
        for r in function_responses:
            self.result(r.get("name") or "", r.get("response") or {})
        self.open = None
        self.ready()

    @property
    def quiz(self) -> bool:
        return self.going_on or bool(QUIZ.search(self.goal))

    def first_screen(self, lines: Any) -> None:
        """What the page says before his first step. If it is the game he was in, he goes on with it."""
        self.screen = [str(t) for t in lines] if isinstance(lines, list) else []
        here = _host(self.page(self.screen))
        try:
            was = json.loads(LAST_GAME.read_text("utf8"))
        except (OSError, ValueError):
            return
        if not SHORT or not here or was.get("home") != here or time.time() - was.get("at", 0) > 7200:
            return
        name = here.split(".")[-2] if "." in here else here
        if not (self.quiz or GOES_ON.search(self.goal) or name in self.goal.lower()):
            return                                          # he is on that page but wants something else there
        self.home, self.fields, self.tried, self.going_on = here, bool(was.get("fields")), set(was.get("tried") or []), True
        if was.get("goal") and was["goal"].lower() != self.goal.lower():
            self.goal = f"{self.goal} (goes on with: {was['goal']})"
        self.log(f"[nyx-1 brain] going on with the game on {here}; {len(self.tried)} answers used so far")

    def remember(self) -> None:
        if self.home and self.quiz and _host(self.page(self.screen)) == self.home:
            try:
                LAST_GAME.write_text(json.dumps({"home": self.home, "fields": self.fields, "tried": sorted(self.tried)[-80:], "at": time.time(),
                                                 "goal": self.goal.split(" (goes on with: ")[-1].rstrip(")")}), "utf8")
            except OSError:
                pass

    def ready(self) -> None:
        if self.open is None:
            self.wake.set()

    def result(self, name: str, r: dict[str, Any]) -> None:
        r = dict(r)
        new, were = r.pop("visible_controls", None), self.controls
        if isinstance(new, str) and not new.startswith("unchanged"):
            self.controls = _names(new)
        elif isinstance(new, dict):
            d = new.get("same_as_before_except") or {}
            gone = set(d.get("gone") or ())
            self.controls = list(d.get("new") or ()) + [c for c in self.controls if c not in gone]
        now = r.pop("screen_text_now", None)
        if PLAN and self.open:                              # what he did on which screen, and how far he was
            k = self.place(self.open[1])
            self.been[k] = (self.been.get(k, (0,))[0] + 1, self.gained())
        if isinstance(now, list):
            before, after = self.page(self.screen), self.page(now)
            host = _host
            pressed = [x[6:] for x in (self.open[1] if self.open else "").split("; ") if x.startswith("click ")]
            if (self.screen and host(before) and host(after) and host(before) != host(after) and pressed
                    and pressed[-1].startswith("Btn:") and "address" not in (self.open or ("", ""))[1].lower()):
                self.away.add(pressed[-1])                  # a button that throws you onto another site is an ad
                self.notes.append(f"'{pressed[-1]}' was an ad and opened {host(after)}. Go back to the tab of {host(before)}.")
            if not self.home and host(before) and host(before) == host(after) and pressed and pressed[-1].startswith("Btn:") and self.quiz:
                self.home = host(after)                     # he pressed something and stayed: this is where the game is
            if self.screen and before != after:             # leaving a page: keep what it said
                self.earlier.pop(before, None)
                self.earlier[before] = " | ".join(self.said(self.screen))[:3000]
            self.screen = now
        self.board = "grid_on_screen" in r
        self.grid = str(r.get("grid_on_screen") or (self.grid if (self.open or ("", ""))[1].startswith("key ") else ""))
        what = self.open[1] if self.open else name
        if r.get("status") == "already_filled":             # typing it again is not a step forward
            r["ok"], r["message"] = False, "that text is already in the field; press the button that sends it, or type another text"
        ok = r.get("ok") is not False and not str(r.get("status", "")).startswith(("refused", "repeat", "not_"))
        change = r.pop("text_changed", None) or {}
        if isinstance(change, str) and change.startswith("no visible"):
            change = {}
        came = [str(x) for x in (change.get("appeared") or () if isinstance(change, dict) else [change]) if not self.HIDE.match(str(x))]
        # "Link:Cart (2)" is new where "Link:Cart (0)" was: often the only sign that it worked.
        came = [c for c in self.controls if c not in were and re.search(r"\(\d+\)$" if PLAN else r"\(\d+\)|^(Btn|Link|Tab):", c)][:4] + came if were else came
        came = [c for c in came if not c.startswith("Address and search bar")]
        left = [str(x) for x in (change.get("disappeared") or () if isinstance(change, dict) else ()) if not self.HIDE.match(str(x))]
        if not came and left:                               # a dialog that closed is the sign that its button worked
            came = ["closed: " + "; ".join(left)[:140]]
        if what.startswith("key ") and not came and str(r.get("status", "")) in ("", "no_evidence"):
            ok, came = True, ["keys pressed, the picture shows the result"]      # a board is drawn, it has no text to compare
        cursor = re.match(r"blinking in '(.+?)'", str(r.get("text_cursor") or ""))
        if cursor and "type" not in what:
            came.append(f"the cursor is in {cursor[1]}, type now")
        if what.startswith("key "):
            what = "k " + " ".join(w[4:] for w in what.split("; "))           # as he writes it himself
            self.moved = True
        # Nyx itself puts an address into a new tab (ctrl+t). Untold, he went on opening one after the other (12-24, 2048).
        fresh = "worked in a new tab" if ok and "key(ctrl+t)" in str(r.get("steps")) and "ctrl+t" not in what else "worked"
        self.did.append(f"{what} -> " + ((f"{fresh}, now: {'; '.join(came)[:220]}" if came else "nothing new appeared") if ok else
                                         "DID NOT WORK: " + str(r.get("message") or r.get("reason") or r.get("status") or "")[:320]))
        for k in ("goal", "done_so_far", "window_when_asked", "next", "screen", "steps", "ok", "text_cursor", "focused_now",
                  "other_tabs_last_read", "grid_on_screen"):
            r.pop(k, None)
        self.last = "; ".join(f"{k}: {v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)}" for k, v in r.items())[:1100]

    @staticmethod
    def page(lines: list[str]) -> str:
        return next((str(t).split("=", 1)[1].strip(' "') for t in lines if str(t).startswith("Address and search bar")), "")

    def said(self, lines: list[str]) -> list[str]:
        return [str(t) for t in lines if not re.search(r"\b(?:wants|has) access to this site\b", str(t), re.I) and not self.HIDE.match(str(t)) and not ADS.match(str(t)) and not str(t).startswith("Address and search bar")]

    # What he reads --------------------------------------------------------------------------------------------------
    def prompt(self) -> list[dict[str, str]]:
        controls = [c for c in without_browser(self.controls, self.goal) if not self.HIDE.match(c) and not ADS.match(c) and c not in self.away]
        controls.sort(key=lambda c: ":" not in c.split(" ")[0])         # things to press first, plain text last
        if SHORT:                                           # what can be pressed; the plain text is in SCREEN NOW already
            controls = [c for c in controls if ":" in c.split(" ")[0]]
            if self.quiz:                      # he favours what is at the top: there the game itself, not its menu
                controls.sort(key=lambda c: 2 if ASIDE.match(c) else 1 if BROWSER.match(c) else 0)
                if self.home and _host(self.page(self.screen)) == self.home:         # in the game: only the game's own controls
                    controls = [c for c in controls if not ASIDE.match(c) and not BROWSER.match(c)
                                and not (c.startswith("Link:") and "new tab" in c.lower())]
                    self.fields = self.fields or any(c.startswith("Edit:") for c in controls)
            controls = controls[:160]
            self.listed = controls
        here = self.page(self.screen)
        part = [f"REQUEST: {self.goal}"]
        if self.past:
            part.append("WHAT HE ASKED BEFORE (it explains words like it, that, again):\n" + self.past)
        if self.did:
            part.append("DONE SO FAR:\n" + "\n".join(f"{i}. {d}" for i, d in list(enumerate(self.did, 1))[-14:]))
        old = [f"[{k}] {v}" for k, v in self.earlier.items() if k and k != here and v]
        if old:
            part.append("READ EARLIER:\n" + ("\n".join(o[:2000] for o in old)[-6000:] if PLAN else "\n".join(old)[-MOST_EARLIER:]))
        if self.thoughts:
            part.append("YOUR NOTES:\n" + "\n".join(self.thoughts[-8:]))
        part.append(f"SCREEN NOW ({here}):\n" + "\n".join(self.said(self.screen))[:MOST_TEXT])
        part.append("CONTROLS:\n" + "\n".join(f"{i} {c}" for i, c in enumerate(controls, 1)) if SHORT else
                    "CONTROLS: " + ", ".join(controls)[:MOST_CONTROLS])
        if self.last:
            part.append("LAST RESULT: " + self.last)
        if self.notes:
            part.append("NOTE: " + " ".join(self.notes[-2:]))
        if SHORT and HINT and not PLAN and self.did and not self.quiz and WANTS_TO_KNOW.search(self.goal) and len(self.goal.split()) <= 14:
            part.append('If the answer to this can be read on this screen now, reply done "<the answer>". Only click if it is not here.')
        if SHORT and self.playing():
            tried = self.did[-1].split(" -> ")[0]
            part.append(f"You are playing with the keys; the last moves were '{tried}'. Look at the board in the picture and answer with one "
                        "k line of 8 moves that uses at least two different directions.")
        part.append(f"REQUEST again: {self.goal}" + (
            "\nCommands:" if SHORT else "\n" "Is every part of it done? Then call done. Otherwise make the next call."))
        if PLAN and SHORT:
            return [{"role": "system", "content": SYSTEM_PLAN + time.strftime(" Today is %A %d %B %Y.")}, {"role": "user", "content": "\n\n".join(part)}]
        return [{"role": "system", "content": (SYSTEM_SHORT if SHORT else SYSTEM) + time.strftime("\nToday is %A %d %B %Y.")},
                *([m for q, a in SHOWN for m in ({"role": "user", "content": q + "\n\n" + q.split("\n")[0].replace("REQUEST", "REQUEST again") + "\nCommands:"}, {"role": "assistant", "content": a})] if SHORT else []),
                {"role": "user", "content": "\n\n".join(part)}]

    def own_answer(self, got: tuple[str, dict[str, Any]] | None) -> dict[str, Any] | None:
        """The step that types an answer he has to come up with himself: in a quiz or word game, not in a form or a search."""
        if not got or got[0] != "act" or not self.quiz:
            return None
        steps = got[1]["steps"]
        if (self.home and len(steps) == 1 and steps[0].get("op") == "click" and str(steps[0].get("target_label")).startswith("Edit:")
                and not BROWSER.match(steps[0]["target_label"])):
            steps.append({"op": "type", "text": ""})        # he opened the answer box: the answer belongs in it
        for i, s in enumerate(steps):
            field = str(steps[i - 1].get("target_label") or "") if i else ""
            if s.get("op") == "type" and (not field or field.startswith("Edit:")) and not re.search(r"address|search|name\b|mail", field, re.I):
                return s
        return None

    def think_up(self) -> str:
        """Away from the clutter: what is asked, then answers from his own knowledge. The first one he has not tried."""
        lines = [t for t in self.said(self.screen) if len(t) > 3 and "collapsed:" not in t and not re.match(r"Your answer\b", t)]
        asks = [t for t in dict.fromkeys(lines) if ASKS.match(t)]
        talk = lambda words, most, heat: self.post({"messages": [{"role": "user", "content": words}], "most": most, "heat": heat})
        asked = asks[0] if asks else talk("Lines on a game screen:\n" + "\n".join(lines[:60]) + "\n\nWhich line is the question or task the player "
                                          "must answer now? Copy that line only.", 40, 0.).strip().splitlines()[0]
        fresh = lambda: next((t for t in self.ideas.get(asked, []) if t.lower() not in self.tried), "")
        if not fresh():
            rare = bool(re.search(r"\b(rare|rarer|obscure|niche|unusual|unique|uncommon)\b", self.goal + " " + " ".join(lines), re.I))
            said = talk(f"Quiz question: {asked}\nAlready used: {', '.join(sorted(self.tried)) or 'none'}\nEvery answer must be real and correct for this "
                        "question and short, the way a player types it.\n" + (
                        "First line: OBVIOUS: and the 5 answers most people give, separated by commas.\nSecond line: RARE: and 6 correct answers that "
                        "few people think of, none of them from the first line, separated by commas." if rare else
                        "One line: RARE: and 6 correct answers, separated by commas."), 150, 0. if not self.tried else .4)
            m = re.search(r"RARE:\s*(.+)", said)
            plain = {t.strip().lower() for t in (re.search(r"OBVIOUS:\s*(.+)", said) or ["", ""])[1].split(",")}
            self.ideas[asked] = [t for t in dict.fromkeys(re.sub(r"\s*\(.*?\)|[.*\"]", "", x).strip() for x in (m[1] if m else "").split(","))
                                 if 1 < len(t) < 60 and t.lower() not in plain]
            self.log(f"[nyx-1 brain] asked: {asked[:80]!r}; thought of {self.ideas[asked]}")
        return fresh()

    def place(self, what: str) -> tuple[str, str]:
        if what == "click Btn:New Tab":                     # the address says where he is: the rest of the window (extensions,
            return self.page(self.screen), what             # the list of tabs) keeps changing. Going back to a tab is often right
        return "\n".join([self.page(self.screen), *self.said(self.screen)]), what

    def gained(self) -> tuple[int, int]:
        """Notes made and texts filled in so far: with something new in hand, going back to a page is no circle."""
        return len(self.thoughts), sum("type " in d.split(" -> ")[0] or "Item:" in d.split(" -> ")[0] for d in self.did)

    def failed(self, steps: list[dict[str, Any]]) -> bool:
        """Would this do again what just changed nothing, or type a text the page already turned down?"""
        what = "; ".join(map(_step, steps))
        if any(d.startswith(what + " -> ") and ("nothing new" in d or "DID NOT WORK" in d) for d in self.did[-3:]):
            return True
        if PLAN and all(s.get("op") in ("click", "scroll") for s in steps):   # the same step on the same screen: he goes in a circle
            times, then = self.been.get(self.place(what), (0, None))
            if times >= 3 or times and then == self.gained():
                return True
        no = " ".join(self.said(self.screen)).lower()
        return any(s.get("op") == "type" and len(t := str(s.get("text") or "").lower()) > 2 and
                   re.search(re.escape(t) + r"\W{0,4}\s*(?:no echo|not accepted|not valid|invalid|already|too common|wrong|incorrect)", no) for s in steps)

    def playing(self) -> bool:
        return bool(self.did) and self.did[-1].startswith("k ") and set(self.did[-1].split(" -> ")[0].split()[1:]) <= ARROWS

    async def reached(self) -> bool:
        """In a game with a target: does the board show it? A fresh question every third turn, since a player looks at his next
        move and not at the score."""
        import end_check
        told = counted(self.goal, self.screen) if self.did else None
        if told is not None:                                # the page says the number itself: no need to look
            return told and bool(self.moved)
        self.turns = self.turns + 1 if self.playing() else 0
        want, near = tile(self.goal), board(self.frame, self.grid)
        if self.turns and want and near:
            said = await asyncio.to_thread(look, near, "What is the largest number on this board? Answer with that number only.", 8)
            top = re.search(r"\d+", said)
            return bool(top) and int(top[0]) >= want
        if not self.turns or self.turns % 3 or not end_check.has_target(self.goal):
            return False
        got = await check(self.goal, self.frame, " | ".join(self.said(self.screen)))
        return bool(got and got["done"])

    def needs_eyes(self) -> bool:
        """Names say it all on most pages. He looks when there are few of them, on a board or canvas, or when stuck."""
        named = sum(":" in c.split(" ")[0] and not self.HIDE.match(c) for c in self.controls)
        return (not SHORT or PICTURE == "1" or PICTURE != "0" and (
            named < 12 or self.board or self.misses > 0 or bool(self.did) and ("DID NOT WORK" in self.did[-1] or "nothing new" in self.did[-1])
            or bool(LOOKS.search(self.goal))))

    def tell(self) -> str:
        """The answer to a question, read off a sharp picture of the page (on a wide screen the usual one blurs names)."""
        did = "\n".join(d.replace("\n", " ")[:300] for d in self.did[-4:])
        return self.post({"messages": [{"role": "user", "content":
                          f"The user asks: '{self.goal}'\n" + (f"What was done and seen for it:\n{did}\n" if did else "") +
                          f"The page open now is {self.page(self.screen)}. Answer the user in one or two plain sentences, from the picture and from what was "
                          "seen. In a list the newest entry is at the top of the main column; side boxes and ads do not count. Say only what you can read."}],
                          "image": self.picture(2_200_000), "most": 110})

    def picture(self, pixels: int = PIXELS) -> str | None:
        if not self.frame or pixels <= 0:
            return None
        from PIL import Image
        near = board(self.frame, self.grid) if self.playing() else None
        im = Image.open(io.BytesIO(near or self.frame)).convert("RGB")
        k = (pixels / (im.width * im.height)) ** .5
        if k < 1:
            im = im.resize((round(im.width * k), round(im.height * k)), Image.LANCZOS)
        out = io.BytesIO()
        im.save(out, "JPEG", quality=88)
        return base64.b64encode(out.getvalue()).decode()

    @staticmethod
    def post(body: dict[str, Any]) -> str:
        with urllib.request.urlopen(urllib.request.Request(f"{nyx1_eye.URL}/say", json.dumps(body).encode()), timeout=30) as r:
            return re.sub(r"<think>.*?</think>\s*", "", r.read().decode("utf8", "replace"), flags=re.S).strip()

    def ask(self, heat: float) -> str:
        body = json.dumps({"messages": self.prompt(), "image": self.picture() if self.needs_eyes() else None,
                           "tools": None if SHORT else TOOLS, "most": 260 if SHORT else 420, "heat": heat}).encode()
        with urllib.request.urlopen(urllib.request.Request(f"{nyx1_eye.URL}/say", body), timeout=40) as r:
            raw = b""
            while chunk := r.read1(4096):
                raw += chunk
                if SHORT and re.match(rb"\s*k(ey)?\s", raw) and len(raw.split()) > 18:
                    break                                   # eight moves are in; closing the line stops him
                rows = raw.split(b"\n")[:-1]
                if SHORT and len(rows) != len(set(rows)):
                    raw = b"\n".join(dict.fromkeys(rows))
                    break                                   # he repeats himself
            return raw.decode("utf8", "replace")

    # What Nyx reads -------------------------------------------------------------------------------------------------
    def decide(self, heat: float) -> tuple[str, tuple[str, dict[str, Any]] | None]:
        """His next command. Words aimed at a button go to the page's one field, or he is asked again without them."""
        if SHORT and self.home and self.fields and _host(self.page(self.screen)) == self.home:
            self.prompt()
            if not self.listed:                             # between two rounds there is nothing to press: no need to ask him
                return "wait 1", ("wait", {"seconds": 1.0})
            if (any(re.search(r"\bagain to confirm\b", t, re.I) for t in self.said(self.screen))
                    and not (self.did and self.did[-1].startswith("key enter"))):
                return "k enter", ("act", {"steps": [{"op": "key", "keys": "enter"}]})
            boxes = [c for c in self.listed if c.startswith("Edit:")]
            if len(boxes) == 1 and self.think_up():         # a question and one answer box: only the answer is his to find
                return "answer", ("act", {"steps": [{"op": "click", "target_label": boxes[0]}, {"op": "type", "text": ""}]})
            one = [{"op": "click", "target_label": c} for c in self.listed]
            if len(one) == 1 and not boxes and not self.failed(one):
                return "c1", ("act", {"steps": one})        # one button: that is the way on
        text = self.ask(heat)
        words = misplaced(text, self.listed) if SHORT else ""
        if words:
            fields = [c for c in self.listed if c.startswith("Edit:") and not re.search(r"address and search", c, re.I)]
            if len(fields) == 1:
                return text, ("act", {"steps": [{"op": "click", "target_label": fields[0]}, {"op": "type", "text": words},
                                                *([{"op": "key", "keys": "enter"}] if self.quiz else [])]})
            if not fields:
                kept, self.notes = self.notes, self.notes + [
                    "This screen has NO text field now, so nothing can be typed. Click the button that goes on to the next part, "
                    "or answer: wait 1"]
                text = self.ask(heat)
                self.notes = kept
                if misplaced(text, self.listed):            # still: do nothing for a moment rather than press a wrong button
                    return text, ("wait", {"seconds": 1.0})
        got = (parse_short(text, self.listed) if SHORT else None) or parse(text)
        site = re.search(r"\b(?:https?://)?((?:[\w-]+\.)+[a-z]{2,}(?:/\S*)?)", self.goal, re.I)
        if (got and got[0] == "act" and [s.get("target_label") for s in got[1]["steps"]] == ["Edit:Address and search bar"]
                and site and _host(site[1]) != _host(self.page(self.screen))):       # he opened the bar for the site he was given
            got[1]["steps"] += [{"op": "type", "text": site[1].rstrip(".,")}, {"op": "key", "keys": "enter"}]
        if got is None and re.fullmatch(r"\s*\d{1,3}\s*", text):          # "12" for "c12"
            got = parse_short(f"c{text.strip()}", self.listed)
        if got and got[0] == "act":
            got[1]["steps"] = into_the_right_field(one_off(got[1]["steps"], self.listed, self.asked, self.did), self.listed, self.asked)
        if WANTS_TO_KNOW.search(self.goal) and (got is None and a_sentence(text) or got and got[0] == "done" and NOT_THERE.search(text)):
            here = self.page(self.screen)
            if NOT_THERE.search(text) and self.did and here not in self.waited:      # it may still be loading: look once more
                self.waited.add(here)
                return text, ("wait", {"seconds": 1.0})
            said = self.tell()
            return text, ("done", {"summary": said or text.strip()})
        if got and got[0] == "act":
            for before, step in zip(got[1]["steps"], got[1]["steps"][1:]):
                if step.get("op") == "type" and re.search(r"pass(?:word|code|phrase)?\b", str(before.get("target_label") or ""), re.I):
                    full = as_written(str(step.get("text") or ""), f"{self.past}\n{self.goal}")
                    if not any(f"type {full}" in d for d in self.did):      # turned down with it: then his way
                        step["text"] = full
        return text, got

    async def receive(self):
        while True:
            await self.wake.wait()
            self.wake.clear()
            start = time.perf_counter()
            if await self.reached():
                _won[self.goal] = _won[self.asked] = time.monotonic()
                have = next((str(t) for t in self.screen if counted(self.goal, [t])), "")
                text = f'done "Reached it{": " + have.replace(" | ", " ") if have else ""}."'
                got = parse_short(text, self.listed)
            else:
                text, got = await asyncio.to_thread(self.decide, .5 if self.misses else 0.)
            took = round((time.perf_counter() - start) * 1000)
            text = re.sub(r"<think>.*?</think>\s*", "", text, flags=re.S)
            thought = re.split(r"<tool_call>|<function=|\{", text, maxsplit=1)[0].strip()
            mine = self.own_answer(got) if SHORT else None
            if mine is not None:
                better = await asyncio.to_thread(self.think_up)
                if better:
                    mine["text"] = better
                    at = got[1]["steps"].index(mine)        # Enter sends it: the button may not be on the list yet
                    got[1]["steps"] = got[1]["steps"][:at + 1] + [{"op": "key", "keys": "enter"}]
                    self.tried.add(better.lower())
                elif not mine["text"]:
                    got = None
            self.stuck = getattr(self, "stuck", 0)
            if SHORT and got and got[0] == "act" and self.failed(got[1]["steps"]) and self.stuck < 3:
                self.stuck += 1
                self.misses = max(1, self.misses)           # .5 of freedom, and a picture
                self.notes = [f"'{'; '.join(map(_step, got[1]['steps']))[:160]}' was already tried and did not help. Do something different, or answer done if the request is met."]
                self.log(f"[nyx-1 brain] {took} ms | same as before, asking again")
                self.wake.set()
                continue
            if SHORT and got and got[0] == "act" and not self.home:
                what = "; ".join(map(_step, got[1]["steps"]))
                self.circles += PLAN and self.failed(got[1]["steps"])          # told three times, and he does it all the same
                if sum(d.startswith(what + " -> ") and ("nothing new" in d or "DID NOT WORK" in d) for d in self.did) >= 2 or self.circles >= 4:
                    got = ("done", {"summary": f"I got stuck: '{what[:120]}' changes nothing here, so I stopped."})
            self.stuck = 0
            self.log(f"[nyx-1 brain] {took} ms | {(thought if got else text)[:300]!r}")
            if (run := runlog.current()) is not None:
                run.event("nyx1", ms=took, wrote=text[:2000], read=self.prompt()[-1]["content"][:20000])
            self.remember()
            if got is None:
                self.misses += 1
                if self.misses < 3:
                    self.notes.append("Your last reply had no valid tool call. Reply with exactly one." if not SHORT else "That was no command. Answer only with commands like c4.")
                    self.wake.set()
                    continue
                got = ("done", {"summary": thought[:400] or "I could not work out the next step."})
            self.misses, self.notes = 0, []
            if PLAN and (mark := noted(text)) and mark not in self.thoughts:
                self.thoughts.append(mark)
            self.n += 1
            name, args = got
            self.open = (name, "; ".join(map(_step, args["steps"])) if name == "act" else
                         f"{name} {next(iter(args.values()), '')}"[:120])
            yield NS(server_content=None, tool_call_cancellation=None, usage_metadata=None,
                     tool_call=NS(function_calls=[NS(id=f"nyx1_{self.n}", name=name, args=args)]))


def look(frame: bytes | None, words: str, most: int = 60) -> str:
    """One question about one picture, with nothing of the task's own talk in it."""
    s = Session("")
    s.frame = frame
    body = json.dumps({"messages": [{"role": "user", "content": words}], "image": s.picture(), "most": most}).encode()
    with urllib.request.urlopen(urllib.request.Request(f"{nyx1_eye.URL}/say", body), timeout=30) as r:
        return re.sub(r"<think>.*?</think>\s*", "", r.read().decode("utf8", "replace"), flags=re.S).strip()


QUIZ = re.compile(r"\b(play|game|quiz|trivia|answers?|guess|riddle|puzzle)\b", re.I)
ASKS = re.compile(r"(?:name|give|list|type|enter|think of|find)\s+(?:a|an|any|one|something|the)\b|(?:what|which|who|where|when|how)\b.*\?\s*$", re.I)
_COUNTER = r"(score|points?|level|coins?|round|wave|stage|streak|kills|lines)"


def counted(goal: str, lines: list[str]) -> bool | None:
    """'a score of 128' against 'SCORE | 132' in the page's own text. None: the text does not say."""
    m = (re.search(rf"\b{_COUNTER}\b((?:\s+(?:of|to|at|least|above|over|is|reaches|hits))*)\s*(\d[\d,.]*)", goal, re.I)
         or re.search(rf"(?P<over>\b(?:over|above|more than)\s+)?(?P<n>\d[\d,.]*)\s+(?P<what>points|coins|lines|kills)\b", goal, re.I))
    if not m:
        return None
    named = "what" in m.re.groupindex
    label, words, want = (m["what"], m["over"] or "", m["n"]) if named else (m[1], m[2], m[3])
    number = lambda t: int(re.sub(r"\D", "", t) or 0)
    labels = {label.lower().rstrip("s"), "score"} if label.lower().startswith("point") else {label.lower().rstrip("s")}
    for line in lines:
        got = re.match(r"\s*([A-Za-z]+)\s*[|:=]?\s*\"?(\d[\d,. ]*)", str(line))
        if got and got[1].lower().rstrip("s") in labels:
            return number(got[2]) > number(want) if re.search(r"above|over|more", words) else number(got[2]) >= number(want)
    return None


def board(frame: bytes | None, grid: str, margin: float = .06) -> bytes | None:
    """The part of the picture with the board Nyx found, a little larger than the board itself."""
    e = re.search(r"x=\[([\d, ]+)\].*?y=\[([\d, ]+)\]", grid or "")
    if not frame or not e:
        return None
    from PIL import Image
    im = Image.open(io.BytesIO(frame)).convert("RGB")
    xs, ys = ([int(v) for v in g.split(",")] for g in e.groups())
    pad = margin * (ys[-1] - ys[0]) * im.height
    im = im.crop((max(0, int(xs[0] * im.width - pad) // 1000), max(0, int(ys[0] * im.height - pad) // 1000),
                  min(im.width, int(xs[-1] * im.width + pad) // 1000), min(im.height, int(ys[-1] * im.height + pad) // 1000)))
    if min(im.size) < 40:
        return None
    im.thumbnail((448, 448))
    out = io.BytesIO()
    im.save(out, "JPEG", quality=90)
    return out.getvalue()


def tile(goal: str) -> int | None:
    m = re.search(r"\btile\s+(?:of\s+)?(\d+)|\b(\d+)\s+tile", goal, re.I)
    return int(m[1] or m[2]) if m else None


_won: dict[str, float] = {}


async def check(goal: str, frame: bytes | None, text: str, steps: Any = (), answer: str = "", **_: Any) -> dict[str, Any] | None:
    """end_check.check for him: is what was asked on the screen? Asked fresh, without what he claimed."""
    if _won.get(goal, 0) > time.monotonic() - 10:           # measured a moment ago, on this very screen
        return {"done": True, "missing": ""}
    try:
        said = await asyncio.to_thread(look, frame, (
            f"Goal: {goal}\nText on the screen: {text[:1500]}\nLook at the picture and the text. First write what is on the board or in the counter that the goal is about, item by "
            "item. Do not judge how it got there, for example whether a new game was started. Then end with YES if the end state in "
            "the goal is there now, or NO if it is not."), 160)
    except OSError:
        return None
    ends = re.findall(r"\b(YES|NO)\b", said)
    if not ends:
        return None
    return {"done": ends[-1] == "YES", "missing": "" if ends[-1] == "YES" else re.sub(r"\s*\bNO\b\W*$", "", said)[:300]}


class connect:
    """async with connect(goal) as session: ... Loads him first if he is not in memory yet."""
    def __init__(self, goal: str, log: Any = print, status: Any = None) -> None:
        self.goal, self.log, self.status = goal, log, status

    async def __aenter__(self) -> Session:
        import end_check
        for k in ("SLIP_GOAL_WATCH", "SLIP_PLANNER"):
            os.environ[k] = "0"                             # those ask Gemini
        end_check.check, end_check.prewarm = check, lambda *_: None      # and he checks the screen himself
        if not nyx1_eye.running():
            if self.status:
                self.status("working", "Loading nyx-1 (about 30 seconds)")
            nyx1_eye.start()
            for _ in range(180):
                await asyncio.sleep(1)
                if await asyncio.to_thread(nyx1_eye.running):
                    break
            else:
                raise RuntimeError("nyx-1 did not start; see results/nyx1_server.log")
        return Session(self.goal, self.log)

    async def __aexit__(self, *_: Any) -> None:
        return None
