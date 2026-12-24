"""Date and time boxes on web pages. Chrome makes each one of small parts (month, day, year, hours ...) that only take key
presses, so typing '2027-01-03' into one did nothing (12-24). fill() puts the right digits into each part."""
from __future__ import annotations

import datetime
import os
import re
import time
from typing import Any

KINDS = ("month", "day", "year", "hours", "minutes", "seconds", "am/pm", "week")
MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()


def read(text: str, day_first: bool = False) -> dict[str, int]:
    """'2027-01-03', '3 January 2027', '01/03/2027', '14:30', '2:30 pm', '2027-01-03T14:30' -> its parts."""
    t, out = " ".join(text.replace("T", " ").split()) if re.search(r"\dT\d", text) else text.strip(), {}
    if m := re.search(r"\b(\d{1,2}):(\d\d)(?::(\d\d))?\s*([ap])?\.?m?\b", t, re.I) or re.search(r"\b(\d{1,2})()()\s*([ap])\.?m\b", t, re.I):
        h = int(m[1])
        if m[4]:
            h = h % 12 + (12 if m[4].lower() == "p" else 0)
        out.update(hours=h, minutes=int(m[2] or 0), seconds=int(m[3] or 0))
        t = t[:m.start()] + t[m.end():]
    if m := re.search(r"\b(\d{4})-w(\d\d?)\b", t, re.I):
        out.update(year=int(m[1]), week=int(m[2]))
    elif m := re.search(r"\b(\d{4})[-/.](\d{1,2})(?:[-/.](\d{1,2}))?\b", t):
        out.update(year=int(m[1]), month=int(m[2]), **({"day": int(m[3])} if m[3] else {}))
    elif m := re.search(r"\b(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})\b", t):
        a, b = int(m[1]), int(m[2])
        if a > 12 or day_first and b <= 12:
            a, b = b, a
        out.update(month=a, day=b, year=int(m[3]))
    elif m := re.search(r"\b(" + "|".join(MONTHS) + r")[a-z]*\b", t, re.I):
        out["month"] = MONTHS.index(m[1].lower()) + 1
        for n in re.findall(r"\d+", t):
            out["year" if len(n) == 4 else "day"] = int(n)
        out.setdefault("year", datetime.date.today().year)
    return out


def is_part(name: str) -> bool:
    """'Month Date', 'AM/PM Start': a piece of a date or time box, as Chrome names them."""
    first, _, rest = name.partition(" ")
    return first in ("Month", "Day", "Year", "Hours", "Minutes", "Seconds", "Milliseconds", "AM/PM", "Week") and bool(rest)


def on_web(root: int) -> bool:
    try:
        import win32gui
        return os.environ.get("SLIP_DATES", "1") != "0" and win32gui.GetClassName(int(root)).startswith("Chrome_WidgetWin")
    except Exception:
        return False


def listed(kind: int, name: str, said: str | None) -> int | None:
    """What a control on a web page is listed as. Number boxes, sliders and time boxes are fields that take a value; the
    month, day and year inside a date box are no controls of their own (None)."""
    if kind == 50016:
        return None if is_part(name) else 50004
    if kind == 50015 or kind == 50026 and (said or "").endswith("time picker"):
        return 50004
    return None if kind == 50000 and re.match(r"Show (?:date|time|month|week|local date and time) picker\b", name) else kind


def written(rows: list[tuple], seen: dict[str, dict[str, str]]) -> list[tuple]:
    """Chrome says a filled date box is empty. rows: (.., 'Date = ""', type); seen: {'Date': {'Month': '1', ...}} -> with the date."""
    out = []
    for r in rows:
        name = r[4].partition(" = ")[0]
        if r[4].endswith(' = ""') and name in seen:
            r = (*r[:4], f'{name} = "{together(seen[name])}"', *r[5:])
        if r[4] not in ("/", ":", "-", ".") and not (r[4].startswith("Show ") and " picker" in r[4]):
            out.append(r)
    return out


def together(p: dict[str, str]) -> str:
    """{'Month': '1', 'Day': '3', 'Year': '2027'} -> '2027-01-03'; '' while a part is missing (Chrome says 0)."""
    n = {k: int(v) if str(v).isdigit() else None for k, v in p.items()}
    if "Year" in n and not all(n.get(k) for k in n if k in ("Year", "Month", "Day", "Week")):
        return ""
    day = "-".join(f"{n[k]:0{4 if k == 'Year' else 2}d}" for k in ("Year", "Month", "Day") if k in n)
    if "Hours" not in p:
        return day
    half = str(p.get("AM/PM", ""))
    h = n["Hours"]
    if h is None or n.get("Minutes") is None or "AM/PM" in p and (h == 0 or half in ("", "0")):
        return ""
    if "AM/PM" in p:
        h = h % 12 + (12 if half.upper().startswith("P") or half == "2" else 0)
    return f"{day} {h:02d}:{n['Minutes']:02d}".strip()


def slide(root: int, name: str, text: str) -> bool:
    """A slider or number box with this name is set to the number."""
    import comtypes.client
    lib = comtypes.client.GetModule("UIAutomationCore.dll")
    auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
    found = auto.ElementFromHandle(root).FindAll(4, auto.CreateAndCondition(
        auto.CreateOrCondition(auto.CreatePropertyCondition(30003, 50015), auto.CreatePropertyCondition(30003, 50016)),
        auto.CreatePropertyCondition(30022, False)))
    for i in range(min(found.Length, 80)):
        el = found.GetElement(i)
        if not is_part(el.CurrentName or "") and " ".join((el.CurrentName or "").split()).casefold() == " ".join(name.split()).casefold():
            el.GetCurrentPattern(10003).QueryInterface(lib.IUIAutomationRangeValuePattern).SetValue(float(re.sub(r"[^\d.-]", "", text)))
            return True
    return False


def parts(root: int, name: str) -> list[tuple[str, Any]]:
    """The parts of the date or time box with this name, left to right; [] when it is an ordinary field."""
    import comtypes.client
    lib = comtypes.client.GetModule("UIAutomationCore.dll")
    auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
    found = auto.ElementFromHandle(root).FindAll(4, auto.CreateAndCondition(
        auto.CreatePropertyCondition(30003, 50016), auto.CreatePropertyCondition(30022, False)))
    want, out = " ".join(name.split()).casefold(), []
    for i in range(min(found.Length, 80)):
        el = found.GetElement(i)
        kind, _, rest = " ".join((el.CurrentName or "").split()).partition(" ")
        if kind.lower() in KINDS and rest.casefold() == want:
            if out and kind.lower() in [k for k, _ in out]:
                break                                       # a second box with the same name
            out.append((kind.lower(), el))
    return out


def fill(root: int, name: str, text: str, send) -> str | None:
    """None: not a date or time box, type as always. '': filled. Otherwise what is wrong. send(text) types letters."""
    if os.environ.get("SLIP_DATES", "1") == "0" or not name:
        return None
    try:
        box = parts(root, name)
    except Exception:
        return None
    if not box:
        try:
            return "" if re.fullmatch(r"\D{0,2}-?[\d,.]+\s*\D{0,3}", text.strip()) and slide(root, name, text) else None
        except Exception:
            return None
    kinds = [k for k, _ in box]
    got = read(text, "day" in kinds and "month" in kinds and kinds.index("day") < kinds.index("month"))
    missing = [k for k in kinds if k not in got and k not in ("am/pm", "seconds")]
    if missing:
        how = "2027-01-31 14:30" if "day" in kinds and "hours" in kinds else "14:30" if "hours" in kinds else "2027-01" if "day" not in kinds else "2027-01-31"
        return f"'{name}' is a date or time box: write it like {how}"
    for kind, el in box:
        n = got.get("hours" if kind == "am/pm" else kind, 0)
        keys = ("p" if n > 11 else "a") if kind == "am/pm" else str((n % 12 or 12) if kind == "hours" and "am/pm" in kinds else n).rjust(4 if kind == "year" else 2, "0")
        el.SetFocus()
        time.sleep(.02)
        send(keys)
    time.sleep(.05)
    return ""
