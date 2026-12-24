"""find: search the whole window (also what is scrolled out of view) for controls and text
(SLIP_FIND_TOOL, default on).

12-17 download-release: the model scrolled a long GitHub releases page up and down for 20
calls, opening and closing "Assets", and never saw the asset link it wanted. With find it asks
for "x86_64 windows zip" and gets the exact control names; clicking a name that is out of view
already scrolls it into view (v2_agent.scroll_into_view_point).
"""
from __future__ import annotations

import os
import re
from typing import Any

TOOL: dict[str, Any] = {
    "name": "find",
    "description": "Search the whole window, including parts scrolled out of view, like Ctrl+F but "
                   "returning clickable control names. Use it instead of scrolling to look for a "
                   "link, button, file or piece of text. Then click a result by its exact name (it is "
                   "scrolled into view for you). Collapsed sections that might hide it are listed too.",
    "parameters": {"type": "OBJECT", "required": ["text"], "properties": {
        "text": {"type": "STRING", "description": "words to look for, e.g. 'x86_64 windows zip' or 'Assets'"},
    }},
}

_PREFIX = {50000: "Btn", 50005: "Link", 50004: "Edit", 50002: "Chk", 50003: "Cmb", 50007: "Item",
           50024: "Item", 50013: "Rad", 50019: "Tab", 50011: "Menu", 50020: "Text", 50029: "Cell",
           50031: "Btn", 50006: "Img", 50025: "Text"}


def enabled() -> bool:
    return os.environ.get("SLIP_FIND_TOOL", "1") != "0"


def _words(s: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", s.casefold()) if w]


def _load_all(auto: Any, lib: Any, top: Any, seconds: float = 9.0) -> bool:
    """Scroll the page's last thing into view until no more is added (lists that load as you scroll).
    True: the end was reached."""
    import time
    end, last, still = time.monotonic() + seconds, -1, 0
    page = top.FindFirst(4, auto.CreatePropertyCondition(30003, 50030)) or top
    while time.monotonic() < end:
        found = page.FindAll(4, auto.CreatePropertyCondition(30003, 50020))
        still = still + 1 if found.Length == last else 0
        if still >= 3:
            return True
        last = found.Length
        if not last:
            return True
        try:
            found.GetElement(last - 1).GetCurrentPattern(10017).QueryInterface(lib.IUIAutomationScrollItemPattern).ScrollIntoView()
        except Exception:
            return False
        time.sleep(0.2)
    return False


def search(hwnd: int, text: str, limit: int = 12, count_all: bool = False) -> dict[str, Any]:
    want = _words(text)
    if not want:
        return {"ok": False, "status": "refused", "reason": "give some words to look for"}
    import comtypes.client
    lib = comtypes.client.GetModule("UIAutomationCore.dll")
    auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
    top = auto.ElementFromHandle(hwnd)
    whole = _load_all(auto, lib, top) if count_all and os.environ.get("SLIP_FIND_ALL", "1") != "0" else None
    req = auto.CreateCacheRequest()
    for pid in (30005, 30003, 30022, 30070, 30045):  # name, type, offscreen, expand state, value
        req.AddProperty(pid)
    found = top.FindAllBuildCache(4, auto.CreateTrueCondition(), req)
    hits: list[tuple[float, str, bool]] = []
    collapsed: list[str] = []
    more: list[str] = []
    seen: set[str] = set()
    times: dict[str, int] = {}
    for i in range(min(found.Length, 8000)):
        e = found.GetElement(i)
        try:
            name = (e.CachedName or "").strip()
            ct = int(e.CachedControlType)
        except Exception:
            continue
        if len(name) > 300:
            continue
        if not name and ct not in (50004, 50003, 50000, 50011):   # unnamed: only boxes that may show a value
            continue
        label = f"{_PREFIX.get(ct, 'Text')}:{name[:120]}"
        try:
            if ct in (50000, 50024, 50003, 50007) and int(e.GetCachedPropertyValue(30070)) == 0:
                if label not in collapsed:
                    collapsed.append(label)
        except Exception:
            pass
        if ct in (50000, 50005, 50007, 50024) and re.search(
                r"\b(show|see|view|load) (all|more)\b|\b\d+ more\b|\bshow \d+\b|\bexpand\b", name, re.I):
            if label not in more:
                more.append(label)
        nw = _words(name)
        if os.environ.get("SLIP_FIND_SCROLL", "1") != "0":
            try:
                val = e.GetCachedPropertyValue(30045)
                if isinstance(val, str) and val.strip() and len(val) < 120:
                    nw = nw + _words(val)            # 12-18 outlet-pc: the sort box showed only its value
                    if not name.strip() or name == val:
                        label = f"{_PREFIX.get(ct, 'Text')}:{val.strip()[:120]}"
            except Exception:
                pass
        if not nw:
            continue
        joined = " ".join(nw)
        k = sum(1 for w in want if w in nw or w in joined) / len(want)
        if k >= 0.6:
            times[label] = times.get(label, 0) + 1
        if k < 0.6 or label in seen:
            continue
        seen.add(label)
        try:
            off = bool(e.GetCachedPropertyValue(30022))
        except Exception:
            off = False
        clickable = ct in _PREFIX and _PREFIX[ct] not in ("Text", "Img")
        hits.append((k + (0.05 if clickable else 0) - len(nw) * 0.001, label, off, i))
    if os.environ.get("SLIP_FIND_SCROLL", "1") != "0":
        # Page order among equally good matches, the page's own content before the browser's tab,
        # title and boxes (12-18 outlet-pc: 'MacBook' listed the Neo before the M2 that comes first
        # on the sorted page, and the model took the first match).
        chrome = lambda lab: lab.startswith(("Tab:", "Edit:Address and search bar")) or lab.endswith("Google Chrome") \
            or " - Google Chrome" in lab
        hits.sort(key=lambda h: (chrome(h[1]), -round(h[0] * 4), h[3]))      # 0.25-wide score buckets
    else:
        hits.sort(key=lambda h: -h[0])
    if os.environ.get("SLIP_INNER_CONTROL", "1") != "0":
        # A table cell is named after the link or button in it: one entry, the one that can be clicked.
        inner = {h[1].split(":", 1)[1] for h in hits if h[1].startswith(("Btn:", "Link:", "Chk:", "Rad:", "Cmb:", "Edit:"))}
        hits = [h for h in hits if not (h[1].startswith("Cell:") and h[1][5:] in inner)]
    out = [h[1] for h in hits[:limit]]
    res: dict[str, Any] = {"ok": bool(out), "status": "found" if out else "not_found", "matches": out}
    many = {lab: times[lab] for lab in out if times.get(lab, 0) > 1}
    if many:
        # 12-23 "how many of my followers are verified?": the badge was listed once, so it scrolled and guessed.
        res["how_many"] = many
        res["how_many_note"] = ("counted over the whole list, scrolled to its end" if whole else
                                "counted in what the page has loaded so far; a list that loads more as you scroll can have more")
    if hits and os.environ.get("SLIP_FIND_SCROLL", "1") != "0":
        # 12-18 YouTube: the model scrolled 15 notches past the comments, never saw them and redid
        # the task three times. Bring the best match into view and say what sits under it.
        best = hits[0]
        try:
            el = found.GetElement(best[3])
            if best[2]:
                pat = el.GetCurrentPattern(10017)                       # ScrollItem
                if pat:
                    pat.QueryInterface(lib.IUIAutomationScrollItemPattern).ScrollIntoView()
                    res["scrolled_to"] = best[1]
            below = []
            for j in range(best[3] + 1, min(found.Length, best[3] + 200)):
                nm = (found.GetElement(j).CachedName or "").strip()
                if nm and nm not in below and len(nm) < 300 and nm != best[1].split(":", 1)[-1]:
                    below.append(nm[:200])
                if len(below) >= 10:
                    break
            if below:
                res["text_right_after_it"] = below
        except Exception:
            pass
    if out:
        res["note"] = "Click a match by its exact name; ones out of view are scrolled into view for you."
    if not out:
        res["hint"] = ("Nothing with those words in the window. It may be inside a collapsed section "
                       "(open it, then find again), on another page, or still loading.")
    if collapsed:
        res["collapsed_sections"] = collapsed[:8]
    if more:
        # 12-17 download-release: the x86_64 zip was behind GitHub's "Show all 36 assets".
        res["show_more_buttons"] = more[:8]
        if not out:
            res["hint"] += " A 'show more' button may hide it: click one of show_more_buttons, then find again."
    return res


if __name__ == "__main__":
    import sys
    import win32gui
    h = win32gui.GetForegroundWindow() if len(sys.argv) < 3 else int(sys.argv[2])
    print(search(h, sys.argv[1] if len(sys.argv) > 1 else "close"))
