"""Pick an option in a dropdown through UI Automation, no clicks in a popup.

12-17: clicking options in Chrome's <select> popup landed a row off ("4-6" became "2-3") or
missed when the popup had not opened yet (Country left empty, form submitted)."""
from __future__ import annotations

import os
import time
from typing import Any


def _press(root: int, vk: int) -> None:
    """One key for the open dropdown. Background mode posts it to the target window: a real
    key would go to whatever the user has in front (12-18: never type into their window)."""
    import bg_input
    if bg_input.enabled():
        bg_input.press(root, [vk])
        return
    import win32api
    win32api.keybd_event(vk, 0, 0, 0)
    win32api.keybd_event(vk, 0, 2, 0)


def _auto():
    import comtypes.client
    lib = comtypes.client.GetModule("UIAutomationCore.dll")
    try:
        return lib, comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
    except OSError as exc:
        if exc.winerror != -2147221008:                      # a worker thread where COM was never started
            raise
        comtypes.CoInitialize()
        return lib, comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)


def _norm(s: str) -> str:
    return " ".join(str(s or "").lower().split())


def combo_value(el: Any) -> str:
    try:
        v = el.GetCurrentPropertyValue(30045)
        if isinstance(v, str) and v.strip():
            return v.strip()
    except Exception:
        pass
    return ""


def select_option(root: int, combo: str, option: str, timeout: float = 2.0) -> tuple[bool, str]:
    """(ok, value now). combo/option are names without role prefixes."""
    try:
        ok, now = _select_option(root, combo, option, timeout)
    except Exception:
        ok, now = False, ""
    if ok or os.environ.get("SLIP_PICK_REDRAW", "1") == "0":
        return ok, now
    # 12-23 shop: choosing a sort order redrew the page, so the box we held was gone and a pick that
    # had worked was reported as failed (and clicked again, on something else). Look at the new box.
    for _ in range(4):
        time.sleep(0.12)
        try:
            lib, auto = _auto()
            found = auto.ElementFromHandle(root).FindAll(4, auto.CreatePropertyCondition(30003, 50003))
            for i in range(found.Length):
                el = found.GetElement(i)
                if _norm(el.CurrentName) == _norm(combo) and _norm(combo_value(el)) == _norm(option):
                    return True, combo_value(el)
        except Exception:
            pass
    return ok, now


def _select_option(root: int, combo: str, option: str, timeout: float) -> tuple[bool, str]:
    lib, auto = _auto()
    want_c, want_o = _norm(combo), _norm(option)
    cond = auto.CreatePropertyCondition(30003, 50003)            # ComboBox
    box = None
    for _ in range(6):
        # A page just opened reports its controls a moment late (12-23 web-form: no dropdown found,
        # the choice was typed blind and lost).
        found = auto.ElementFromHandle(root).FindAll(4, cond)
        for i in range(found.Length):
            el = found.GetElement(i)
            if _norm(el.CurrentName) == want_c:
                box = el
                break
        if box is not None or found.Length:
            break
        time.sleep(0.15)
    if box is None:
        for i in range(found.Length):
            el = found.GetElement(i)
            n = _norm(el.CurrentName)
            if n and (n.startswith(want_c) or want_c.startswith(n)):
                box = el
                break
    if box is None:
        return False, ""
    if _norm(combo_value(box)) == want_o:
        # 12-19 web-form: a letter typed into the open list highlights an option and the box
        # already reports it, but nothing is chosen until the list closes on it; the next click
        # elsewhere closed it and the choice was lost. Only an open list needs the commit below.
        try:
            open_now = box.GetCurrentPropertyValue(30070) == 1
        except Exception:
            open_now = False
        if not open_now or os.environ.get("SLIP_PICK_OPEN_COMMIT", "1") == "0":
            return True, combo_value(box)
    end = time.perf_counter() + timeout
    item = None
    expanded = False
    while time.perf_counter() < end:
        items = box.FindAll(4, auto.CreatePropertyCondition(30003, 50007))   # ListItem
        for i in range(items.Length):
            it = items.GetElement(i)
            if _norm(it.CurrentName) == want_o:
                item = it
                break
        if item is not None:
            break
        if not expanded:
            try:
                box.GetCurrentPattern(10005).QueryInterface(lib.IUIAutomationExpandCollapsePattern).Expand()
            except Exception:
                pass
            expanded = True
        time.sleep(0.15)
    if item is None:
        n = box.FindAll(4, auto.CreateTrueCondition()).Length
        return False, f"{combo_value(box)} [no option named {option!r}; {n} descendants]"
    try:
        sel = item.GetCurrentPattern(10010).QueryInterface(lib.IUIAutomationSelectionItemPattern)
        sel.Select()
    except Exception as exc:
        return False, f"{combo_value(box)} [select failed: {exc}]"
    try:
        if expanded:
            box.GetCurrentPattern(10005).QueryInterface(lib.IUIAutomationExpandCollapsePattern).Collapse()
    except Exception:
        pass
    # A popup the model opened with a real click stays open, and the next Tab/click commits the
    # option under the mouse (12-17: "4-6" picked, Tab made it "2-3"). Close it on our option.
    for attempt in range(3):
        time.sleep(0.15)
        try:
            open_now = box.GetCurrentPropertyValue(30070) == 1
        except Exception:
            open_now = False
        if open_now:
            try:
                sel.Select()
            except Exception:
                pass
            _press(root, 0x0D)
            time.sleep(0.25)
        if _norm(combo_value(box)) == want_o:
            try:
                still = box.GetCurrentPropertyValue(30070) == 1
            except Exception:
                still = False
            if not still:
                return True, combo_value(box)
        else:
            try:
                sel.Select()
            except Exception:
                pass
    return _norm(combo_value(box)) == want_o, combo_value(box)


def combo_with_option(root: int, option: str) -> str | None:
    """The name of the one dropdown in the window that has an option named `option` (its
    options are in the tree even while it is closed), or None.
    fix9 resume-apply: the model clicked Item:4-6 after the list had closed; refused."""
    lib, auto = _auto()
    want = _norm(option)
    found = auto.ElementFromHandle(root).FindAll(4, auto.CreatePropertyCondition(30003, 50003))
    hits = []
    for i in range(found.Length):
        box = found.GetElement(i)
        items = box.FindAll(4, auto.CreatePropertyCondition(30003, 50007))
        if any(_norm(items.GetElement(j).CurrentName) == want for j in range(items.Length)):
            hits.append(box.CurrentName or "")
    return hits[0] if len(hits) == 1 and hits[0] else None


def close_open(root: int) -> list[str]:
    """Close any dropdown list left open with Escape (keeps its value). fix10 resume-apply:
    the list of "Years of experience" stayed open over the next field, and the click meant
    for "Highest degree" picked "2-3" from it."""
    lib, auto = _auto()
    found = auto.ElementFromHandle(root).FindAll(4, auto.CreatePropertyCondition(30003, 50003))
    closed = []
    for i in range(found.Length):
        box = found.GetElement(i)
        try:
            if box.GetCurrentPropertyValue(30070) == 1:
                _press(root, 0x1B)
                time.sleep(0.2)
                closed.append(box.CurrentName or "")
        except Exception:
            continue
    return closed
