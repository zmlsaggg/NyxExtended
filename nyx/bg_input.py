"""Background input: drive a window WITHOUT ever making it the foreground window, so the user
keeps their keyboard focus (and their mouse) while Nyx works, e.g. on the virtual monitor.
Behind SLIP_BACKGROUND=1.

Measured 12-18 on an inactive Chrome window (scratchpad bg/probe.py), foreground never changed:
  posted WM_LBUTTONDOWN/UP to the render widget      -> mousedown + focus on the field  OK
  posted WM_CHAR to the top-level window             -> typed into the focused field    OK
  Ctrl+A via AttachThreadInput + SetKeyboardState    -> keydown a +ctrl, select-all     OK
  posted Enter (keydown/char/keyup)                  -> keydown Enter                   OK
  UIA Invoke / ExpandCollapse + SelectionItem.Select -> button click, <select> change   OK
  posted WM_MOUSEWHEEL to the render widget          -> page scrolled                   OK
  UIA HasKeyboardFocus inside the window             -> the focused field               OK
  UIA IUIAutomationElement.SetFocus                  -> STOLE THE FOREGROUND: never use it here
Classic Win32 apps take posted keys at the control that has focus in their thread
(GetGUIThreadInfo), the same rule nyx-hands uses on its hidden desktop.
"""
from __future__ import annotations

import ctypes as c
import os
import threading
import time
from ctypes import wintypes as w
from typing import Sequence

WM_KEYDOWN, WM_KEYUP, WM_CHAR, WM_SYSKEYDOWN, WM_SYSKEYUP = 0x0100, 0x0101, 0x0102, 0x0104, 0x0105
WM_MOUSEMOVE, WM_LBUTTONDOWN, WM_LBUTTONUP, WM_LBUTTONDBLCLK = 0x0200, 0x0201, 0x0202, 0x0203
WM_RBUTTONDOWN, WM_RBUTTONUP, WM_MOUSEWHEEL = 0x0204, 0x0205, 0x020A
MK_LBUTTON, MK_RBUTTON = 0x0001, 0x0002
MODS = {0x10: 0xA0, 0x11: 0xA2, 0x12: 0xA4}
EXTENDED = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B, 0x5C, 0x6F, 0x90}
_lock = threading.Lock()                       # one chord at a time: it borrows keyboard state

user32 = c.windll.user32 if hasattr(c, "windll") else None


def enabled() -> bool:
    return os.environ.get("SLIP_BACKGROUND", "") not in ("", "0", "false")


class GUITHREADINFO(c.Structure):
    _fields_ = [("cbSize", w.DWORD), ("flags", w.DWORD), ("hwndActive", w.HWND), ("hwndFocus", w.HWND),
                ("hwndCapture", w.HWND), ("hwndMenuOwner", w.HWND), ("hwndMoveSize", w.HWND),
                ("hwndCaret", w.HWND), ("rcCaret", w.RECT)]


def _class(hwnd: int) -> str:
    import win32gui
    try:
        return win32gui.GetClassName(hwnd)
    except Exception:
        return ""


def is_chromium(root: int) -> bool:
    return _class(root).startswith("Chrome_WidgetWin")


def render_widget(root: int) -> int | None:
    """Chromium's page surface (where posted mouse input must go)."""
    import win32gui
    found: list[int] = []

    def visit(h, _):
        if win32gui.GetClassName(h) == "Chrome_RenderWidgetHostHWND" and win32gui.IsWindowVisible(h):
            found.append(h)
    try:
        win32gui.EnumChildWindows(root, visit, None)
    except Exception:
        pass
    return found[0] if found else None


def thread_focus(root: int) -> int | None:
    """The child window that has keyboard focus inside root's GUI thread (no foreground needed)."""
    import win32gui
    import win32process
    try:
        tid = win32process.GetWindowThreadProcessId(root)[0]
    except Exception:
        return None
    info = GUITHREADINFO()
    info.cbSize = c.sizeof(GUITHREADINFO)
    if not tid or not user32.GetGUIThreadInfo(tid, c.byref(info)) or not info.hwndFocus:
        return None
    focus = int(info.hwndFocus)
    try:
        if win32gui.GetAncestor(focus, 2) == root or focus == root:
            return focus
    except Exception:
        pass
    return None


def key_target(root: int) -> int:
    """Chromium takes keys at its top-level window; classic apps at their focused control."""
    if is_chromium(root):
        return root
    return thread_focus(root) or root


def _key_lparam(vk: int, up: bool = False) -> int:
    scan = user32.MapVirtualKeyW(vk, 0) & 0xFF
    lp = 1 | (scan << 16) | ((1 << 24) if vk in EXTENDED else 0)
    if up:
        lp |= (1 << 30) | (1 << 31)
    return lp


FENCE: tuple[int, int, int, int] | None = None     # the display Nyx works on (set by DisplayDesk)


def set_fence(rect) -> None:
    global FENCE
    FENCE = tuple(rect) if rect else None


def on_fence(hwnd: int) -> bool:
    """Is hwnd's top-level window on Nyx's display? (No fence set: allowed.)"""
    if FENCE is None:
        return True
    import win32gui
    try:
        top = win32gui.GetAncestor(hwnd, 2) or hwnd
        l, t, r, b = win32gui.GetWindowRect(top)
    except Exception:
        return False
    cx, cy = (l + r) // 2, (t + b) // 2
    return FENCE[0] <= cx < FENCE[2] and FENCE[1] <= cy < FENCE[3]


def _post(hwnd: int, msg: int, wp: int, lp: int) -> None:
    import win32gui
    if not hwnd or not on_fence(hwnd):
        # 12-18: input must never reach the user's own windows (their terminal was closed).
        raise PermissionError("background input refused: that window is not on Nyx's display")
    win32gui.PostMessage(hwnd, msg, wp, lp & 0xFFFFFFFF if lp >= 0 else lp)


def _drain(hwnd: int, timeout_ms: int = 1500) -> None:
    """Return once the window has handled everything posted before (WM_NULL is answered last)."""
    res = w.DWORD()
    user32.SendMessageTimeoutW(hwnd, 0, 0, 0, 0x0002, timeout_ms, c.byref(res))


def type_text(root: int, text: str) -> int:
    _trace("type", text=text[:200])
    """Characters as WM_CHAR to the key target; line breaks as real Enter presses."""
    target = key_target(root)
    n = 0
    prev_cr = False
    for ch in text:
        if ch == "\n" and prev_cr:
            prev_cr = False
            continue
        prev_cr = ch == "\r"
        if ch in "\r\n":
            press(root, [0x0D])
        else:
            data = ch.encode("utf-16-le")             # astral characters: two UTF-16 units
            for i in range(0, len(data), 2):
                _post(target, WM_CHAR, int.from_bytes(data[i:i + 2], "little"), 1)
        n += 1
    _drain(target)
    return n


def press(root: int, vks: Sequence[int]) -> None:
    """One key or chord (e.g. [0x11, 0x41] = Ctrl+A). Modifiers are made real for the target's
    thread only (AttachThreadInput + SetKeyboardState), never for the user's own window, and
    restored right after the target has handled the keys."""
    if not vks:
        return
    target = key_target(root)
    mods = [v for v in vks if v in MODS or v in (0x5B,)]
    keys = [v for v in vks if v not in mods]
    alt = 0x12 in mods
    if not mods:
        for v in keys:
            _post(target, WM_KEYDOWN, v, _key_lparam(v))
            if v in (0x0D, 0x09, 0x1B, 0x08) and len(keys) == 1:
                _post(target, WM_CHAR, v, _key_lparam(v))      # web editors act on keydown, dialogs on char
            _post(target, WM_KEYUP, v, _key_lparam(v, up=True))
        _drain(target)
        return
    import win32api
    import win32process
    with _lock:
        me = win32api.GetCurrentThreadId()
        tid = win32process.GetWindowThreadProcessId(root)[0]
        attached = bool(tid and tid != me and user32.AttachThreadInput(me, tid, True))
        saved = (c.c_ubyte * 256)()
        user32.GetKeyboardState(saved)
        state = (c.c_ubyte * 256)(*saved)
        for m in mods:
            state[m] = 0x80
            if m in MODS:
                state[MODS[m]] = 0x80
        user32.SetKeyboardState(state)
        try:
            for m in mods:
                _post(target, WM_SYSKEYDOWN if alt else WM_KEYDOWN, m, _key_lparam(m))
            for v in keys:
                _post(target, WM_SYSKEYDOWN if alt else WM_KEYDOWN, v, _key_lparam(v))
            for v in reversed(keys):
                _post(target, WM_SYSKEYUP if alt else WM_KEYUP, v, _key_lparam(v, up=True))
            for m in reversed(mods):
                _post(target, WM_SYSKEYUP if alt else WM_KEYUP, m, _key_lparam(m, up=True))
            _drain(target)
            time.sleep(0.06)
        finally:
            user32.SetKeyboardState(saved)
            if attached:
                user32.AttachThreadInput(me, tid, False)


def popup_at(root: int, point: tuple[int, int]) -> int | None:
    """An open popup of root's own (a <select> list, a menu) under the point. 12-18 outlet-pc: in
    background mode the click on 'More expensive' went to the page under the open sort list
    and opened the product beneath it."""
    import os
    if os.environ.get("SLIP_BG_POPUP", "1") == "0":
        return None
    import win32con
    import win32gui
    found: list[int] = []

    def visit(h: int, _: object) -> bool:
        try:
            if h == root or not win32gui.IsWindowVisible(h):
                return True
            if win32gui.GetAncestor(h, 3) != root and win32gui.GetWindow(h, win32con.GW_OWNER) != root:
                return True                                   # not owned by this window
            l, t, r, b = win32gui.GetWindowRect(h)
            if l <= point[0] < r and t <= point[1] < b and (r - l) < 2000:
                found.append(h)
                return False                                  # topmost first
        except Exception:
            pass
        return True

    try:
        win32gui.EnumWindows(visit, None)
    except Exception:
        pass
    if not found:
        return None
    h = found[0]
    try:
        kids: list[int] = []
        win32gui.EnumChildWindows(h, lambda c, _: kids.append(c) or True, None)
        for c in kids:
            l, t, r, b = win32gui.GetWindowRect(c)
            if win32gui.IsWindowVisible(c) and l <= point[0] < r and t <= point[1] < b:
                return c
    except Exception:
        pass
    return h


def popup_rects(root: int) -> list[tuple[int, int, int, int]]:
    """The windows root has open on top of itself, as Windows counts them: with their invisible shadow."""
    import win32con
    import win32gui
    found: list[tuple[int, int, int, int]] = []

    def visit(h: int, _: object) -> bool:
        try:
            if (h != root and win32gui.IsWindowVisible(h)
                    and (win32gui.GetAncestor(h, 3) == root or win32gui.GetWindow(h, win32con.GW_OWNER) == root)):
                l, t, r, b = win32gui.GetWindowRect(h)
                if r > l and b > t and r - l < 2000:
                    found.append((l, t, r, b))
        except Exception:
            pass
        return True

    try:
        win32gui.EnumWindows(visit, None)
    except Exception:
        pass
    return found


def beside_popup(point: tuple[int, int], rect: tuple[int, int, int, int], popups: Sequence[tuple[int, int, int, int]],
                 inside: Sequence[tuple[int, int, int, int]] = ()) -> tuple[int, int]:
    """Where to click a control that a popup partly covers: the free spot nearest to `point`, in its row if there is one, clear of the smaller
    controls `inside` it. 12-24 Reddit sign-in: the passkey bubble's shadow lay over the middle of the Password box, the
    click went to the bubble, and the cursor stayed in the user name. The popup's own entries lie within it: untouched."""
    has = lambda box, x, y: box[0] <= x < box[2] and box[1] <= y < box[3]
    l, t, r, b = rect
    over = [q for q in popups if not (q[0] <= l and q[1] <= t and r <= q[2] and b <= q[3])]
    if not has(rect, *point) or not any(has(q, *point) for q in over):
        return point
    dx, dy = min(12, (r - l) // 4), min(6, (b - t) // 4)
    spots = [(x, y) for y in {point[1], (t + b) // 2, t + dy, b - 1 - dy} for x in range(l + dx, r - dx, 4)
             if not any(has((q[0] - 6, q[1] - 2, q[2] + 6, q[3] + 2), x, y) for q in over) and not any(has(q, x, y) for q in inside)]
    return min(spots, key=lambda s: (s[1] != point[1], (s[0] - point[0]) ** 2 + (s[1] - point[1]) ** 2)) if spots else point


def mouse_target(root: int, point: tuple[int, int]) -> int:
    """The window that should get posted mouse input at a screen point inside root."""
    import win32gui
    pop = popup_at(root, point)
    if pop:
        return pop
    if is_chromium(root):
        rw = render_widget(root)
        if rw:
            l, t, r, b = win32gui.GetWindowRect(rw)
            if l <= point[0] < r and t <= point[1] < b:
                return rw
    try:
        h = win32gui.WindowFromPoint(point)
        if h and (win32gui.GetAncestor(h, 2) == root or h == root):
            return h
    except Exception:
        pass
    return root


def _xy(hwnd: int, point: tuple[int, int]) -> int:
    import win32gui
    x, y = win32gui.ScreenToClient(hwnd, point)
    return ((y & 0xFFFF) << 16) | (x & 0xFFFF)


def click(root: int, point: tuple[int, int], *, button: str = "left", double: bool = False) -> None:
    _trace("double" if double else ("right" if button == "right" else "click"), *point)
    h = mouse_target(root, point)
    lp = _xy(h, point)
    down, up, mask = (WM_RBUTTONDOWN, WM_RBUTTONUP, MK_RBUTTON) if button == "right" else (
        WM_LBUTTONDOWN, WM_LBUTTONUP, MK_LBUTTON)
    _post(h, WM_MOUSEMOVE, 0, lp)
    _post(h, down, mask, lp)
    _post(h, up, 0, lp)
    if double:
        _post(h, WM_LBUTTONDBLCLK, mask, lp)
        _post(h, up, 0, lp)
    _drain(h)


def move(root: int, point: tuple[int, int]) -> None:
    """Hover: a posted mouse move (menus and tooltips that open on hover)."""
    _trace("move", *point)
    h = mouse_target(root, point)
    _post(h, WM_MOUSEMOVE, 0, _xy(h, point))


def drag(root: int, path: Sequence[tuple[int, int]], *, step_s: float = 0.008) -> None:
    """Button down at the first point, moves with the button held, up at the last point."""
    if not path:
        return
    _trace("drag", *path[0], x2=path[-1][0], y2=path[-1][1])
    h = mouse_target(root, path[0])
    _post(h, WM_MOUSEMOVE, 0, _xy(h, path[0]))
    _post(h, WM_LBUTTONDOWN, MK_LBUTTON, _xy(h, path[0]))
    for pt in path[1:]:
        _post(h, WM_MOUSEMOVE, MK_LBUTTON, _xy(h, pt))
        time.sleep(step_s)
    _post(h, WM_LBUTTONUP, 0, _xy(h, path[-1]))
    _drain(h)


def wheel(root: int, point: tuple[int, int], notches: int) -> None:
    """notches > 0 scrolls up, < 0 down (Windows convention). Screen coords in lParam."""
    _trace("scroll", *point, notches=notches)
    h = mouse_target(root, point)
    delta = (notches * 120) & 0xFFFF
    _post(h, WM_MOUSEWHEEL, delta << 16, ((point[1] & 0xFFFF) << 16) | (point[0] & 0xFFFF))
    _drain(h)


_tls = threading.local()


def _trace(kind, x=None, y=None, **kw):
    try:
        from input_trace import mark
        mark(kind, x, y, **kw)
    except Exception:
        pass


def _auto():
    """One UI Automation client per thread (creating one per call cost time on every step)."""
    auto = getattr(_tls, "auto", None)
    if auto is None:
        import comtypes
        import comtypes.client
        try:
            comtypes.CoInitialize()
        except Exception:
            pass
        lib = comtypes.client.GetModule("UIAutomationCore.dll")
        auto = _tls.auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
    return auto


def focused_in(root: int):
    """The UIA element that has keyboard focus INSIDE root (works while root is in the
    background; UIA's GetFocusedElement would return the user's own window). Chrome: ask its
    page directly (MSAA accFocus, ~15 ms) before searching the whole tree."""
    auto = _auto()
    if is_chromium(root):
        rw = render_widget(root)
        if rw:
            try:
                import comtypes.client
                oleacc = comtypes.client.GetModule("oleacc.dll")
                acc = c.POINTER(oleacc.IAccessible)()
                c.oledll.oleacc.AccessibleObjectFromWindow(rw, -4, c.byref(oleacc.IAccessible._iid_), c.byref(acc))
                f = acc.accFocus
                if f is not None and not isinstance(f, int):
                    return auto.ElementFromIAccessible(f.QueryInterface(oleacc.IAccessible), 0)
            except Exception:
                pass
    try:
        return auto.ElementFromHandle(root).FindFirst(4, auto.CreatePropertyCondition(30008, True))
    except Exception:
        return None


# ---------------------------------------------------------------- browser shortcuts
# Chrome handles its own shortcuts (new tab, address bar, back...) only in an ACTIVE window:
# posted Ctrl+T / Ctrl+L did nothing (12-18 probe), while page keys (Ctrl+A, Enter) work.
# In the background they become a posted click on the browser's own button.
_BROWSER_BUTTONS = {
    "ctrl+t": ("New Tab", 50000), "alt+left": ("Back", 50000), "browser_back": ("Back", 50000),
    "alt+right": ("Forward", 50000), "f5": ("Reload", 50000), "ctrl+r": ("Reload", 50000),
    "ctrl+l": ("Address and search bar", 50004), "alt+d": ("Address and search bar", 50004),
    "f6": ("Address and search bar", 50004),
}


def _uia():
    import comtypes.client
    lib = comtypes.client.GetModule("UIAutomationCore.dll")
    return lib, comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)


def _center(el) -> tuple[int, int] | None:
    try:
        r = el.CurrentBoundingRectangle
        if r.right - r.left < 2 or el.CurrentIsOffscreen:
            return None
        return (r.left + r.right) // 2, (r.top + r.bottom) // 2
    except Exception:
        return None


def _tabs(auto, root):
    found = auto.ElementFromHandle(root).FindAll(4, auto.CreatePropertyCondition(30003, 50019))   # TabItem
    tabs = []
    for i in range(found.Length):
        el = found.GetElement(i)
        try:
            sel = bool(el.GetCurrentPropertyValue(30079))             # SelectionItem.IsSelected
        except Exception:
            sel = False
        c = _center(el)
        if c:
            tabs.append((c[0], c, sel, el))
    tabs.sort(key=lambda t: t[0])
    return tabs


def browser_key(root: int, combo: str) -> str | None:
    """Do a Chrome shortcut by clicking its button. Returns what was clicked, or None when the
    combo is not a browser shortcut (or its button was not found)."""
    c = combo.lower().replace(" ", "")
    if not is_chromium(root):
        return None
    try:
        lib, auto = _uia()
        top = auto.ElementFromHandle(root)
        if c in _BROWSER_BUTTONS:
            name, kind = _BROWSER_BUTTONS[c]
            el = top.FindFirst(4, auto.CreateAndCondition(auto.CreatePropertyCondition(30005, name),
                                                         auto.CreatePropertyCondition(30003, kind)))
            pt = _center(el) if el else None
            if not pt:
                return None
            click(root, pt)
            return name
        if c in ("ctrl+w", "ctrl+f4"):
            tabs = _tabs(auto, root)
            cur = next((t for t in tabs if t[2]), None)
            if not cur:
                return None
            btn = cur[3].FindFirst(4, auto.CreatePropertyCondition(30003, 50000))   # its Close button
            pt = _center(btn) if btn else None
            if not pt:
                return None
            click(root, pt)
            return "Close tab"
        if c in ("ctrl+tab", "ctrl+shift+tab", "ctrl+pagedown", "ctrl+pageup"):
            tabs = _tabs(auto, root)
            idx = next((i for i, t in enumerate(tabs) if t[2]), None)
            if idx is None or len(tabs) < 2:
                return None
            step = -1 if c in ("ctrl+shift+tab", "ctrl+pageup") else 1
            nxt = tabs[(idx + step) % len(tabs)]
            click(root, nxt[1])
            return "Tab"
    except PermissionError:
        raise
    except Exception:
        return None
    return None
