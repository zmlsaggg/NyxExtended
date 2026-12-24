import ctypes as c
import math
import struct
import threading
import time
from ctypes import wintypes as wt
from functools import lru_cache

import comtypes.client
import cv2
import numpy as np
import win32api
import win32con as vk
import win32gui as gui
import win32process
from PIL import Image, ImageDraw, ImageFilter


import os

# Filming switches (12-19 launch video): SLIP_CURSOR_SCALE draws the cursor bigger (2 on a 4K
# screen at 100%), SLIP_CURSOR_GLIDE slows its glides, and with a glide set the cursor arrives
# before it clicks, so the page never reacts ahead of it.
from live_preferences import mouse_speed_factor

K = max(1.0, float(os.environ.get("SLIP_CURSOR_SCALE") or 1))
GLIDE = mouse_speed_factor(os.environ.get("SLIP_CURSOR_GLIDE") or "Normal")
# SLIP_CURSOR_RAISE (default on): put the cursor back on top each time it appears, so another
# always-on-top window (a pinned app, a recorder's frame) can never cover it.
RAISE = os.environ.get("SLIP_CURSOR_RAISE", "1") != "0"
SIZE = round(320 * K)
TIP = SIZE // 2
STAMP = round(72 * K)


@lru_cache(maxsize=24)
def sprite(pulse=-1):
    """Premultiplied BGRA with the hot spot fixed as the arrow compresses."""
    s = 4
    base = 72                                    # design size; scaled to STAMP at the end
    image = Image.new("RGBA", (base * s, base * s))
    center = base // 2
    if pulse >= 0:
        radius = (4 + pulse * 1.3) * s
        pos = center * s
        ImageDraw.Draw(image).ellipse((pos-radius, pos-radius, pos+radius, pos+radius),
                                      outline=(61, 219, 255, int(220 * (1 - pulse/18))), width=2*s)
    scale = .68 * s * (1 - .18 * max(0, 1 - pulse / 6) if pulse >= 0 else 1)
    points = [(2, 1), (25, 8), (26, 10), (25, 12), (16, 16), (12, 25),
              (10, 26), (8, 25), (1, 3), (2, 1)]
    path = [(round(center*s + x*scale), round(center*s + y*scale)) for x, y in points]
    shadow = Image.new("RGBA", image.size)
    ImageDraw.Draw(shadow).polygon([(x, y+3*s) for x, y in path], fill=(0, 6, 20, 176))
    image.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(3*s)))
    draw = ImageDraw.Draw(image)
    draw.line(path, fill="white", width=3*s, joint="curve")
    draw.polygon(path, fill=(12, 16, 25))
    draw.line(path[3:6], fill=(87, 227, 248), width=s, joint="curve")
    pixels = image.resize((STAMP, STAMP), Image.Resampling.LANCZOS).convert("RGBa")
    return np.frombuffer(pixels.tobytes("raw", "BGRa"), np.uint8).reshape(STAMP, STAMP, 4)


def render(phase, trail):
    canvas = np.zeros((SIZE, SIZE, 4), np.uint8)
    if trail != (0, 0):
        # Taper both opacity and width along the path; UpdateLayeredWindow needs premultiplied BGRA.
        head = (TIP + round(5 * K), TIP + round(5 * K))
        for i in range(32, 0, -1):
            f = i / 32
            end = tuple(round(head[0] + v * f) for v in trail)
            a = round(175 * (1-f)**1.4)
            cv2.line(canvas, head, end, (a, round(.88*a), round(.4*a), a),
                     round((1 + 9*(1-f)) * K), cv2.LINE_AA)
    stamp = sprite(phase)
    offset = TIP - STAMP // 2
    patch = canvas[offset:offset+STAMP, offset:offset+STAMP]
    patch[:] = stamp + patch.astype(np.uint16) * (255 - stamp[:, :, 3:]) // 255
    return canvas.tobytes()


class Overlay:
    # How long one pointer move stays on screen before it hides itself. Long
    # enough to be seen after a click, short enough not to sit over the app.
    # Callers that want the cursor visible for a whole V2 run pass linger.
    HOLD_S = 1.6

    def __init__(self):
        self.wake = threading.Event()
        self.ready = threading.Event()
        self.arrived = threading.Event()
        self.command = None
        self.failure = None
        self.hwnd = None
        threading.Thread(target=self._run, daemon=True, name="Nyx cursor").start()
        if not self.ready.wait(2) or self.failure:
            raise RuntimeError(f"Cursor initialization failed: {self.failure}")

    def show(self, point, click, linger=None):
        if self.failure:
            raise RuntimeError(f"Cursor stopped: {self.failure}")
        self.arrived.clear()
        self.command = (point, click, time.perf_counter(),
                        float(linger) if linger else self.HOLD_S)
        self.wake.set()
        if (not click or GLIDE > 1) and not self.arrived.wait(.8 * GLIDE):
            raise RuntimeError("Cursor did not arrive")

    def _run(self):
        try:
            self._animate()
        except Exception as exc:
            self.failure = exc
            self.ready.set()

    def _animate(self):
        styles = (vk.WS_EX_LAYERED | vk.WS_EX_TRANSPARENT | vk.WS_EX_TOOLWINDOW |
                  vk.WS_EX_NOACTIVATE | vk.WS_EX_TOPMOST)
        self.hwnd = gui.CreateWindowEx(styles, "STATIC", "Nyx pointer", vk.WS_POPUP,
                                       0, 0, SIZE, SIZE, 0, 0, 0, None)
        dc = gui.CreateCompatibleDC(0)
        bits = c.c_void_p()
        header = struct.pack("<IiiHHIIiiII", 40, SIZE, -SIZE, 1, 32, 0, 0, 0, 0, 0, 0)
        gdi = c.windll.gdi32
        gdi.CreateDIBSection.restype = wt.HBITMAP
        bitmap = gdi.CreateDIBSection(wt.HDC(dc), header, 0, c.byref(bits), None, 0)
        if not bitmap:
            raise c.WinError()
        gui.SelectObject(dc, bitmap)
        sprite()
        self.ready.set()
        previous = position = last_frame = None
        visible = False
        while True:
            self.wake.wait(.012 if visible else .2)
            self.wake.clear()
            gui.PumpWaitingMessages()
            if self.command is None:
                continue
            dest, click, started, hold = cmd = self.command
            elapsed = time.perf_counter() - started
            if elapsed >= hold:
                if visible:
                    gui.ShowWindow(self.hwnd, vk.SW_HIDE)
                    visible = False
                continue
            if previous is not cmd:
                origin = position or dest
                distance = math.dist(origin, dest)
                duration = min(.44, .13 + distance / 3700) * GLIDE if distance > 3 else 0
                previous = cmd
            progress = min(1., elapsed / duration) if duration else 1.
            ease = progress * progress * (3 - 2*progress)
            position = tuple(round(a + (b-a)*ease) for a, b in zip(origin, dest))
            pulse = math.floor((elapsed - duration) * 60)
            phase = pulse if click and 0 <= pulse < 18 else -1
            length = min(148. * K, distance * .65) * math.sin(math.pi * progress)
            trail = tuple(round((a-b)*length / max(distance, 1)) for a, b in zip(origin, dest))
            alpha = int(255 * min(1., max(0., (hold - elapsed)) / .32))
            # Updating a layered window can cause Windows to refresh real mouse hover.
            # Keep it entirely still while the underlying app displays a tooltip.
            if visible and last_frame == (position, phase, alpha, trail):
                if progress == 1 and self.command is cmd:
                    self.arrived.set()
                continue
            last_frame = (position, phase, alpha, trail)
            pixels = render(phase, trail)
            c.memmove(bits, pixels, len(pixels))
            gui.UpdateLayeredWindow(self.hwnd, 0, (position[0]-TIP, position[1]-TIP),
                                    (SIZE, SIZE), dc, (0, 0), 0, (0, 0, alpha, 1), 2)
            if not visible:
                gui.ShowWindow(self.hwnd, vk.SW_SHOWNOACTIVATE)
                visible = True
                if RAISE:
                    gui.SetWindowPos(self.hwnd, vk.HWND_TOPMOST, 0, 0, 0, 0,
                                     vk.SWP_NOMOVE | vk.SWP_NOSIZE | vk.SWP_NOACTIVATE)
            if progress == 1 and self.command is cmd:
                self.arrived.set()


def button_names(label):
    names = {label.casefold()}
    if len(label) == 1 and label in "0123456789":
        names.add("zero one two three four five six seven eight nine".split()[int(label)])
    return names


class MissingButton(ValueError):
    pass


def button_center(hwnd, label):
    comtypes.CoInitialize()
    try:
        return _button_center(hwnd, label)
    finally:
        comtypes.CoUninitialize()


def _button_center(hwnd, label):
    lib = comtypes.client.GetModule("UIAutomationCore.dll")
    api = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
    root = api.ElementFromHandle(hwnd)
    names = button_names(label)
    conditions = [api.CreatePropertyConditionEx(lib.UIA_NamePropertyId, name, lib.PropertyConditionFlags_IgnoreCase)
                  for name in names]
    name_filter = conditions[0] if len(conditions) == 1 else api.CreateOrCondition(*conditions)
    buttons = api.CreatePropertyCondition(lib.UIA_ControlTypePropertyId, lib.UIA_ButtonControlTypeId)
    found = root.FindAll(lib.TreeScope_Descendants, api.CreateAndCondition(buttons, name_filter))
    centers = []
    disabled = 0
    for i in range(found.Length):
        element = found.GetElement(i)
        if element.CurrentIsOffscreen:
            continue
        if not element.CurrentIsEnabled:
            disabled += 1
            continue
        r = element.CurrentBoundingRectangle
        if r.right > r.left and r.bottom > r.top:
            centers.append(((r.left+r.right)//2, (r.top+r.bottom)//2))
    if not centers and not disabled:
        raise MissingButton("No matching visible button")
    if len(centers) != 1 or disabled:
        raise ValueError(f"{len(centers)} matching visible buttons; expected one")
    return centers[0]


def invoke_button(point, child, label=None, require_foreground=True):
    """XAML buttons may ignore posted mouse messages. Never send both inputs."""
    comtypes.CoInitialize()
    try:
        return _invoke_button(point, child, label, require_foreground)
    finally:
        comtypes.CoUninitialize()


def _owns_focus(child, require_foreground):
    """v1 acts only in the foreground window. V2 on its own display passes False so the
    user can keep working elsewhere; its display fence and the window-under-point checks
    still apply."""
    return not require_foreground or gui.GetAncestor(child, 2) == gui.GetForegroundWindow()


def _invoke_button(point, child, label, require_foreground=True):
    lib = comtypes.client.GetModule("UIAutomationCore.dll")
    api = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
    pos = lib.tagPOINT(*point)
    element = api.ElementFromPoint(pos)
    if label and (element.CurrentControlType != lib.UIA_ButtonControlTypeId
                  or element.CurrentName.casefold() not in button_names(label)):
        raise InterruptedError("Named button changed")
    kind = element.CurrentControlType
    if not require_foreground and kind in (50020, 50006):      # Text, Image: a label inside a control
        try:
            parent = api.ControlViewWalker.GetParentElement(element)
        except Exception:
            parent = None
        if parent and parent.CurrentControlType in ({lib.UIA_ButtonControlTypeId} | INVOKE_TYPES | SELECT_TYPES):
            element, kind = parent, parent.CurrentControlType
    # v1 (require_foreground) keeps buttons only. V2 also activates the controls WinUI
    # ignores posted clicks on (live: Explorer's New > Folder menu item): Invoke for
    # menu items, links and split buttons; Select (a single click, never "open") for
    # list, tree and tab items.
    if kind == lib.UIA_ButtonControlTypeId or (not require_foreground and kind in INVOKE_TYPES):
        pattern_id, interface, act = lib.UIA_InvokePatternId, lib.IUIAutomationInvokePattern, "Invoke"
    elif not require_foreground and kind in SELECT_TYPES:
        pattern_id, interface, act = (lib.UIA_SelectionItemPatternId,
                                      lib.IUIAutomationSelectionItemPattern, "Select")
    else:
        return False
    # ProcessId 0 means UIA could not tell (live, Windows Sandbox: every Chrome element read 0,
    # so every button click failed as "another process"). Only a known, different pid refuses.
    pid = element.CurrentProcessId
    if ((pid and pid != win32process.GetWindowThreadProcessId(child)[1])
            or not element.CurrentIsEnabled or element.CurrentIsOffscreen):
        raise InterruptedError("Button is unavailable or belongs to another process (if it is "
                               "off screen, scroll until it is visible, then click it)")
    pattern = element.GetCurrentPattern(pattern_id)
    if not pattern:
        return False
    control = pattern.QueryInterface(interface)
    under = api.ElementFromPoint(pos)
    if (not (api.CompareElements(element, under) or _is_child(api, under, element))
            or gui.WindowFromPoint(point) != child or not _owns_focus(child, require_foreground)):
        raise InterruptedError("Button changed before activation")
    try:
        getattr(control, act)()
    except Exception as exc:
        # 12-24: 'Search' was pressed and then a link of the page before it; the page had just redrawn itself, Chrome answered
        # "unable to invoke any of the subscribers" and the whole request ended. The thing to press is gone: say that.
        if getattr(exc, "hresult", None) not in GONE:
            raise
        raise InterruptedError("Named button changed: the page redrew itself and that control is gone") from exc
    return True


GONE = {-2147220991, -2147220984, -2147220987}                # event had no subscribers, element not available, not enabled


def _is_child(api, child, parent):
    try:
        up = api.ControlViewWalker.GetParentElement(child)
        return bool(up) and bool(api.CompareElements(up, parent))
    except Exception:
        return False


INVOKE_TYPES = {50011, 50005, 50031}     # MenuItem, Hyperlink, SplitButton
SELECT_TYPES = {50007, 50024, 50019}     # ListItem, TreeItem, TabItem


class Pointer:
    def __init__(self, require_foreground=True):
        self.position = None
        self.overlay = None
        self.child = None
        self.require_foreground = require_foreground

    def route(self, op, point, child, *, native=False, label=None, linger=None):
        if self.overlay is None:
            self.overlay = Overlay()
        if gui.WindowFromPoint(point) != child:
            raise InterruptedError("Target moved before pointer dispatch")
        if self.child and self.child != child and gui.IsWindow(self.child):
            gui.PostMessage(self.child, vk.WM_MOUSELEAVE, 0, 0)
        click = op not in ("move", "movepx")
        self.overlay.show(point, click, linger)
        if not click:
            time.sleep(.018)
        if gui.WindowFromPoint(point) != child or not _owns_focus(child, self.require_foreground):
            raise InterruptedError("Target changed during virtual pointer movement")
        self.position, self.child = point, child
        if label:
            if not invoke_button(point, child, label, self.require_foreground):
                raise ValueError("Named button does not support Invoke")
            return
        native_args = () if self.require_foreground else (None, False)   # v1 call unchanged
        if native and invoke_button(point, child, *native_args):
            return
        xy = win32api.MAKELONG(*gui.ScreenToClient(child, point))
        gui.PostMessage(child, vk.WM_MOUSEMOVE, 0, xy)
        if click:
            down, up, mask = (vk.WM_RBUTTONDOWN, vk.WM_RBUTTONUP, vk.MK_RBUTTON) if op == "right" else (
                vk.WM_LBUTTONDOWN, vk.WM_LBUTTONUP, vk.MK_LBUTTON)
            gui.PostMessage(child, down, mask, xy)
            gui.PostMessage(child, up, 0, xy)
            if op == "double":
                gui.PostMessage(child, vk.WM_LBUTTONDBLCLK, mask, xy)
                gui.PostMessage(child, up, 0, xy)

    def scroll(self, amount):
        if (self.position is None or gui.WindowFromPoint(self.position) != self.child
                or not _owns_focus(self.child, self.require_foreground)):
            raise ValueError("Move the virtual pointer over the intended scroll area first")
        self.overlay.show(self.position, False)
        gui.PostMessage(self.child, vk.WM_MOUSEWHEEL, win32api.MAKELONG(0, amount * 120 & 0xffff),
                        win32api.MAKELONG(*self.position))
