"""OS event and halt layer. Windows tells us when the screen changed; we never poll pixels.

Core (pure, testable): `SceneBus` keeps scene and intent generations, the predicted
change region and a short event log. Native sources feed it from their own threads:

- `HookThread`: SetWinEventHook (foreground, top-level show/create, dialogs, menus,
  focus) and optional low-level mouse/keyboard hooks that report only PHYSICAL input
  (events Windows flags as injected, such as Nyx's own SendInput, are ignored).
- `DirtyRectSource`: DXGI Desktop Duplication dirty rectangles. Pointer-only updates
  carry no dirty rects, so the cursor is masked for free; the caret is masked here.

Rules (from the Huddle reports):
- Quiet means ready to observe, never permission to act. A settle ceiling only
  triggers observation.
- The scene generation bumps on surprise: a new window, a foreground or app focus
  change, dirty rects outside the predicted region, or lost capture.
- The intent generation bumps on physical override or `halt()` (VAD onset, typed
  correction, F12). Either bump invalidates every queued step, late replies included.
- Advance only on positive evidence: dirty rects inside the predicted region.

Clock: perf_counter_ns. Rects: primary-screen physical pixels, half-open LTRB. The
process must be per-monitor DPI aware (desktop.py sets this) for rects to line up.
"""
from __future__ import annotations

import ctypes as c
import sys
import threading
import os
import time
from collections import deque
from collections.abc import Callable, Iterable
from ctypes import wintypes as wt
from dataclasses import dataclass
from time import perf_counter_ns

from v2_contract import Rect, SceneEvent


# ---------------------------------------------------------------- geometry

def intersects(a: Rect, b: Rect) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def contains(outer: Rect, inner: Rect) -> bool:
    return outer[0] <= inner[0] and outer[1] <= inner[1] and inner[2] <= outer[2] and inner[3] <= outer[3]


def inflate(r: Rect, px: int) -> Rect:
    return r[0]-px, r[1]-px, r[2]+px, r[3]+px


def area(r: Rect) -> int:
    return max(0, r[2]-r[0]) * max(0, r[3]-r[1])


# Top-level windows that hovering or menus spawn as decoration. Showing one is not a
# surprise; their pixels still reach the bus as dirty rects, so one that spills outside
# the predicted region still bumps the scene.
DECORATION_CLASSES = frozenset({"tooltips_class32", "SysShadow", "Xaml_WindowedPopupClass_Tooltip"})
WS_EX_TRANSPARENT = 0x00000020
WS_EX_NOACTIVATE = 0x08000000


EVIDENCE_SPREAD = 16   # a dirty rect larger than this many regions is not evidence for it


TAKEOVER_MESSAGES = {
    # Presses, not releases: the release of the key or click that submitted a command
    # arrives after the agent has planned, and must not count against that plan.
    "mouse": frozenset({0x0201, 0x0204, 0x0207, 0x020B, 0x020A, 0x020E}),  # L/R/M/X down, wheel, hwheel
    "key": frozenset({0x0100, 0x0104}),                                    # WM_KEYDOWN, WM_SYSKEYDOWN
}


OWN_PEN_STROKE = threading.Event()   # set by the agent while its synthetic pen is down


def own_pen_event(extra_info: int | None) -> bool:
    """A mouse event Windows promoted from pen input while OUR stroke is running.

    Synthetic pen strokes reach the low-level mouse hook WITHOUT the injected flag (live:
    the agent's own Explorer drag halted itself as a user override). Their dwExtraInfo
    carries the pen signature; outside our own stroke, pen input still counts as the user.
    """
    return (OWN_PEN_STROKE.is_set() and extra_info is not None
            and (int(extra_info) & 0xFFFFFF00) == 0xFF515700)


def is_takeover(device: str, message: int) -> bool:
    return message in TAKEOVER_MESSAGES[device]


def _inside(pt, region) -> bool:
    return region[0] <= pt[0] < region[2] and region[1] <= pt[1] < region[3]


def mouse_counts(pt, region) -> bool:
    """Physical mouse input is a takeover only on the agent's display (region None: anywhere)."""
    return region is None or _inside(pt, region)


def keyboard_counts(focus_rect, region) -> bool:
    """Physical keys are a takeover only when the focused window sits on the agent's display.

    Unknown focus counts (fail-closed).
    """
    if region is None or focus_rect is None:
        return True
    return _inside(((focus_rect[0] + focus_rect[2]) // 2, (focus_rect[1] + focus_rect[3]) // 2), region)


class DriftGate:
    """Physical pointer movement measured from a fixed anchor, not from the last event.

    A slow hand drifts 1 px per event; comparing consecutive events would never reach the
    threshold, so the user could move the mouse without taking over. The anchor resets only
    when an override fires.
    """

    def __init__(self, threshold_px: int = 3):
        self.threshold = threshold_px
        self.anchor: tuple[int, int] | None = None

    def moved(self, pt: tuple[int, int]) -> bool:
        if self.anchor is None:
            self.anchor = pt
            return False
        if max(abs(pt[0]-self.anchor[0]), abs(pt[1]-self.anchor[1])) >= self.threshold:
            self.anchor = pt
            return True
        return False


def is_surprise_window(class_name: str, exstyle: int) -> bool:
    """Whether a newly shown top-level window should invalidate queued steps.

    Tooltips, menu shadows and click-through overlays (transparent and never
    activated) are decoration. Menus (#32768), dialogs and everything else count.
    """
    if class_name in DECORATION_CLASSES:
        return False
    return not (exstyle & WS_EX_TRANSPARENT and exstyle & WS_EX_NOACTIVATE)


# ---------------------------------------------------------------- pure core

@dataclass(frozen=True, slots=True)
class Stamp:
    """What a queued step was planned against."""
    scene_id: int
    intent_id: int
    timestamp_ns: int


@dataclass(frozen=True, slots=True)
class Verdict:
    ok: bool
    reason: str  # "ok", "intent", "scene", "target", "no_capture"


SURPRISE = frozenset({"window", "capture_lost"})
LOST_GRACE_S = 0.4      # capture back within this is a blip (remote / sandbox displays)


class SceneBus:
    """Thread-safe generation counters, predicted region and event log."""

    def __init__(self, clock: Callable[[], int] = perf_counter_ns, history: int = 4096):
        self.clock = clock
        self._lock = threading.Condition()
        self._scene = 0
        self._intent = 0
        self._override_details: dict[int, tuple[str, str]] = {}
        self._region: Rect | None = None
        self._root: int | None = None
        self._masks: tuple[Rect, ...] = ()
        self._scope: Rect | None = None
        self._log: deque[SceneEvent] = deque(maxlen=history)
        self._last_ns = clock()
        self._capturing = False
        self._subscribers: list[Callable[[SceneEvent], None]] = []

    # -- state ------------------------------------------------------------
    @property
    def ids(self) -> tuple[int, int]:
        with self._lock:
            return self._scene, self._intent

    def stamp(self) -> Stamp:
        with self._lock:
            return Stamp(self._scene, self._intent, self.clock())

    def subscribe(self, fn: Callable[[SceneEvent], None]) -> None:
        with self._lock:
            self._subscribers.append(fn)

    def events(self, since_ns: int = 0) -> list[SceneEvent]:
        with self._lock:
            return [e for e in self._log if e.timestamp_ns >= since_ns]

    def expect(self, region: Rect | None, root: int | None = None) -> None:
        """Declare where the next step should change the screen, and in which top-level window.

        Call before dispatch. Dirty rects inside the region count as evidence, not surprise.
        None means no change is expected anywhere, so any change is a surprise.
        """
        with self._lock:
            self._region, self._root = region, root

    @property
    def current_scope(self) -> Rect | None:
        with self._lock:
            return self._scope

    def scope(self, rect: Rect | None) -> None:
        """Only dirty rects intersecting rect count (typically the target top-level window).

        Animation in unrelated windows then neither bumps the scene nor breaks settle.
        Anything that pops over the target still intersects it, and new top-level
        windows arrive as WinEvents regardless of scope. None watches the whole desktop.
        """
        with self._lock:
            self._scope = rect

    def mask(self, rects: Iterable[Rect]) -> None:
        """Regions whose changes are ignored entirely (for example a clock the user chose to mask)."""
        with self._lock:
            self._masks = tuple(rects)

    def learn_ambient(self, since_ns: int, min_hits: int = 5) -> tuple[Rect, ...]:
        """Mask rects that kept changing since since_ns while no step was in flight.

        Call after a short idle baseline (for example 300 ms) with no input dispatched.
        Spinners, clocks and video keep the screen from settling; masking them trades
        coverage for settle. A masked region can never count as evidence, so a step whose
        expected change lies inside it falls back to observation, never to a blind advance.
        Report the returned masks to the planner rather than hiding them.
        """
        with self._lock:
            hits: dict[Rect, int] = {}
            for e in self._log:
                if e.kind == "dirty" and e.timestamp_ns >= since_ns:
                    for r in e.rects:
                        hits[r] = hits.get(r, 0) + 1
            found = tuple(inflate(r, 2) for r, n in hits.items() if n >= min_hits)
            self._masks = tuple(dict.fromkeys(self._masks + found))
            return found

    def set_capturing(self, on: bool) -> None:
        with self._lock:
            self._capturing = on

    # -- inputs from sources ---------------------------------------------
    def feed_dirty(self, rects: Iterable[Rect], ts: int | None = None, caret: Rect | None = None) -> None:
        ts = self.clock() if ts is None else ts
        with self._lock:
            masks = self._masks + ((inflate(caret, 2),) if caret else ())
            scope = self._scope
            kept = tuple(r for r in rects if area(r) and not any(contains(m, r) for m in masks)
                         and (scope is None or intersects(scope, r)))
            if not kept:
                return
            region = self._region
            outside = region is None or any(not contains(region, r) for r in kept)
            if outside:
                self._scene += 1
            self._emit("dirty", ts, kept)

    def feed_window(self, hwnd: int, ts: int | None = None, *, foreground: bool = False,
                    root: int | None = None) -> None:
        """A top-level window appeared, or the foreground window changed."""
        ts = self.clock() if ts is None else ts
        with self._lock:
            # A foreground switch back to the window we expect is not a surprise.
            if foreground and root is not None and root == self._root:
                self._emit("focus", ts, (), hwnd)
                return
            self._scene += 1
            self._emit("window", ts, (), hwnd)

    def feed_focus(self, hwnd: int, root: int | None, ts: int | None = None) -> None:
        """Keyboard focus moved. Inside the expected top-level window it is ordinary; elsewhere it is a surprise."""
        ts = self.clock() if ts is None else ts
        with self._lock:
            if self._root is not None and root is not None and root != self._root:
                import bg_input
                if not bg_input.enabled():     # background mode: the user's own focus moves are not ours
                    self._scene += 1
            self._emit("focus", ts, (), hwnd)

    def feed_override(self, source: str = "input", ts: int | None = None, *, detail: str = "") -> None:
        """Physical mouse/keyboard input: the user takes over."""
        ts = self.clock() if ts is None else ts
        with self._lock:
            self._intent += 1
            self._override_details[self._intent] = (source, detail)
            self._override_details.pop(self._intent - 128, None)
            self.last_source = source          # "stop" (F12, double Esc, stop button) ends a voice session
            self._emit("override", ts)

    def interruption(self, intent: int) -> tuple[str, str]:
        """Report the first event that invalidated the run, not input during shutdown."""
        with self._lock:
            return self._override_details.get(intent + 1, ("unknown", ""))

    def halt(self, reason: str = "halt", ts: int | None = None) -> None:
        """VAD onset, typed correction or F12: the user's intent may have changed."""
        self.feed_override(reason, ts)

    def feed_capture_lost(self, ts: int | None = None) -> None:
        ts = self.clock() if ts is None else ts
        with self._lock:
            self._scene += 1
            self._capturing = False
            self._emit("capture_lost", ts)

    def _emit(self, kind, ts, rects=(), hwnd=None) -> None:
        # Event ids are the generations AFTER the event. An override that bumps intent
        # N -> N+1 carries N+1: observations stamped N are stale, ones stamped N+1 are fresh.
        # Consumers must compare with "<", never "<=".
        event = SceneEvent(ts, kind, self._scene, self._intent, tuple(rects), hwnd)
        self._log.append(event)
        self._last_ns = max(self._last_ns, ts)
        subscribers = list(self._subscribers)
        self._lock.notify_all()
        for fn in subscribers:
            try:
                fn(event)
            except Exception:  # a bad subscriber must not break the hook threads
                pass

    # -- decisions --------------------------------------------------------
    def check(self, stamp: Stamp, target_ok: Callable[[], bool] | None = None,
              require_capture: bool = False) -> Verdict:
        """Call immediately before every input. Any False means drop the step and observe."""
        with self._lock:
            if stamp.intent_id != self._intent:
                return Verdict(False, "intent")
            if stamp.scene_id != self._scene:
                return Verdict(False, "scene")
            if require_capture and not self._capturing:
                return Verdict(False, "no_capture")
        if target_ok is not None and not target_ok():
            return Verdict(False, "target")
        return Verdict(True, "ok")

    def evidence(self, since_ns: int, region: Rect | None = None) -> bool:
        """True if the expected region changed since since_ns: positive evidence to advance.

        Only specific rects count. A rect over EVIDENCE_SPREAD times the region's area (DXGI
        reports the whole display when it loses track of individual changes) says something
        changed, not that the region did: it still bumps the scene, so the caller observes.
        """
        with self._lock:
            region = self._region if region is None else region
            if region is None:
                return False
            limit = EVIDENCE_SPREAD * max(area(region), 1)
            return any(e.kind == "dirty" and e.timestamp_ns >= since_ns and
                       any(intersects(region, r) and area(r) <= limit for r in e.rects)
                       for e in self._log)

    def quiet_ns(self) -> int:
        with self._lock:
            return self.clock() - self._last_ns

    def _last_change(self, region: Rect | None) -> int:
        if region is None:
            return self._last_ns
        return max((e.timestamp_ns for e in reversed(self._log)
                    if e.kind == "dirty" and any(intersects(region, r) for r in e.rects)), default=0)

    def wait_settled(self, quiet_ms: float, ceiling_ms: float, region: Rect | None = None) -> str:
        """Block until quiet for quiet_ms or ceiling_ms passes.

        region: measure quiet only inside this rect (for example the hovered target after a
        pointer move). Real desktops are almost never quiet as a whole, so without a region
        this usually runs to the ceiling. Surprises elsewhere still bump the scene; recheck
        generations afterwards.

        Returns "settled" or "ceiling". BOTH mean: take a fresh observation.
        Neither is permission to act.
        """
        quiet, start = int(quiet_ms*1e6), self.clock()
        deadline = start + int(ceiling_ms*1e6)
        with self._lock:
            while True:
                now = self.clock()
                last = max(self._last_change(region), start)
                if now - last >= quiet:
                    return "settled"
                if now >= deadline:
                    return "ceiling"
                self._lock.wait(max(min(last + quiet, deadline) - now, 0) / 1e9)

    def wait_evidence(self, since_ns: int, timeout_ms: float, region: Rect | None = None) -> bool:
        """Block until the expected region changes or timeout. Timeout means observe, not success."""
        deadline = self.clock() + int(timeout_ms*1e6)
        with self._lock:
            while not self.evidence(since_ns, region):
                left = deadline - self.clock()
                if left <= 0:
                    return False
                self._lock.wait(left / 1e9)
            return True


# ---------------------------------------------------------------- native sources

if sys.platform == "win32":
    user32 = c.WinDLL("user32", use_last_error=True)
    kernel32 = c.WinDLL("kernel32", use_last_error=True)

    WINEVENTPROC = c.WINFUNCTYPE(None, wt.HANDLE, wt.DWORD, wt.HWND, wt.LONG, wt.LONG, wt.DWORD, wt.DWORD)
    HOOKPROC = c.WINFUNCTYPE(c.c_ssize_t, c.c_int, wt.WPARAM, wt.LPARAM)

    user32.SetWinEventHook.restype = wt.HANDLE
    user32.SetWinEventHook.argtypes = [wt.DWORD, wt.DWORD, wt.HMODULE, WINEVENTPROC, wt.DWORD, wt.DWORD, wt.DWORD]
    user32.UnhookWinEvent.argtypes = [wt.HANDLE]
    user32.SetWindowsHookExW.restype = wt.HHOOK
    user32.SetWindowsHookExW.argtypes = [c.c_int, HOOKPROC, wt.HINSTANCE, wt.DWORD]
    user32.CallNextHookEx.restype = c.c_ssize_t
    user32.CallNextHookEx.argtypes = [wt.HHOOK, c.c_int, wt.WPARAM, wt.LPARAM]
    user32.UnhookWindowsHookEx.argtypes = [wt.HHOOK]
    user32.GetAncestor.restype = wt.HWND
    user32.GetAncestor.argtypes = [wt.HWND, wt.UINT]
    user32.GetWindowThreadProcessId.argtypes = [wt.HWND, c.POINTER(wt.DWORD)]
    user32.PostThreadMessageW.argtypes = [wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM]
    user32.GetMessageW.argtypes = [c.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
    user32.ClientToScreen.argtypes = [wt.HWND, c.POINTER(wt.POINT)]
    kernel32.GetModuleHandleW.restype = wt.HMODULE

    EVENT_SYSTEM_FOREGROUND = 0x0003
    EVENT_SYSTEM_MENUPOPUPSTART = 0x0006
    EVENT_SYSTEM_DIALOGSTART = 0x0010
    EVENT_OBJECT_CREATE = 0x8000
    EVENT_OBJECT_SHOW = 0x8002
    EVENT_OBJECT_FOCUS = 0x8005
    WINEVENT_OUTOFCONTEXT = 0x0000
    WINEVENT_SKIPOWNPROCESS = 0x0002
    OBJID_WINDOW = 0
    GA_ROOT = 2
    WM_QUIT = 0x0012
    WH_KEYBOARD_LL, WH_MOUSE_LL = 13, 14
    LLMHF_INJECTED, LLMHF_LOWER_IL_INJECTED = 0x01, 0x02
    PEN_SIGNATURE, PEN_SIGNATURE_MASK = 0xFF515700, 0xFFFFFF00
    LLKHF_INJECTED, LLKHF_LOWER_IL_INJECTED = 0x10, 0x02
    WM_MOUSEMOVE = 0x0200

    class MSLLHOOKSTRUCT(c.Structure):
        _fields_ = [("pt", wt.POINT), ("mouseData", wt.DWORD), ("flags", wt.DWORD),
                    ("time", wt.DWORD), ("dwExtraInfo", c.c_size_t)]

    class KBDLLHOOKSTRUCT(c.Structure):
        _fields_ = [("vkCode", wt.DWORD), ("scanCode", wt.DWORD), ("flags", wt.DWORD),
                    ("time", wt.DWORD), ("dwExtraInfo", c.c_size_t)]

    class GUITHREADINFO(c.Structure):
        _fields_ = [("cbSize", wt.DWORD), ("flags", wt.DWORD), ("hwndActive", wt.HWND),
                    ("hwndFocus", wt.HWND), ("hwndCapture", wt.HWND), ("hwndMenuOwner", wt.HWND),
                    ("hwndMoveSize", wt.HWND), ("hwndCaret", wt.HWND), ("rcCaret", wt.RECT)]

    def root_of(hwnd) -> int | None:
        root = user32.GetAncestor(hwnd, GA_ROOT) if hwnd else None
        return int(root) if root else None

    GWL_EXSTYLE = -20
    user32.GetWindowLongW.restype = wt.LONG
    user32.GetWindowLongW.argtypes = [wt.HWND, c.c_int]
    user32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, c.c_int]

    def class_name(hwnd) -> str:
        buf = c.create_unicode_buffer(128)
        return buf.value if user32.GetClassNameW(hwnd, buf, 128) else ""

    def window_rect(hwnd) -> Rect | None:
        """Screen rect of a top-level window, for SceneBus.scope()."""
        r = wt.RECT()
        return (r.left, r.top, r.right, r.bottom) if hwnd and user32.GetWindowRect(hwnd, c.byref(r)) else None

    def caret_rect() -> Rect | None:
        """Screen rect of the foreground thread's caret, if any."""
        info = GUITHREADINFO(cbSize=c.sizeof(GUITHREADINFO))
        if not user32.GetGUIThreadInfo(0, c.byref(info)) or not info.hwndCaret:
            return None
        r = info.rcCaret
        tl, br = wt.POINT(r.left, r.top), wt.POINT(r.right, r.bottom)
        if not (user32.ClientToScreen(info.hwndCaret, c.byref(tl)) and user32.ClientToScreen(info.hwndCaret, c.byref(br))):
            return None
        return tl.x, tl.y, br.x, br.y


def _foreground_rect():
    try:
        hwnd = user32.GetForegroundWindow()
        r = wt.RECT()
        if hwnd and user32.GetWindowRect(hwnd, c.byref(r)):
            return (r.left, r.top, r.right, r.bottom)
    except OSError:
        pass
    return None


class HookThread:
    """WinEvent hooks plus optional low-level input hooks on one message-loop thread.

    Hook callbacks only record and return: Windows silently removes a low-level hook
    whose callback exceeds LowLevelHooksTimeout, so no work happens here beyond a
    counter bump.
    """

    def __init__(self, bus: SceneBus, *, winevents: bool = True, overrides: bool = True,
                 move_threshold_px: int = 3):
        if sys.platform != "win32":
            raise OSError("Windows only")
        self.bus, self.winevents, self.overrides = bus, winevents, overrides
        self.move_threshold = move_threshold_px
        try:
            self.steering_hwnd = int(os.environ.get("NYX_STEERING_HWND", "0") or 0)
        except (TypeError, ValueError):
            self.steering_hwnd = 0
        # Only physical input on this rect (the agent's display) halts the agent, so the
        # user keeps working on other displays during a run. None: input anywhere halts.
        self.region: Rect | None = None
        self._thread: threading.Thread | None = None
        self._tid = 0
        self._ready = threading.Event()
        self._error: BaseException | None = None
        self._drift = DriftGate(move_threshold_px)
        self._procs = []  # keep ctypes callbacks alive

    def start(self) -> "HookThread":
        self._thread = threading.Thread(target=self._run, name="os_events-hooks", daemon=True)
        self._thread.start()
        self._ready.wait(5)
        if self._error:
            raise self._error
        return self

    def stop(self) -> None:
        if self._thread and self._tid:
            user32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)
            self._thread.join(2)
        self._thread = None

    # WinEvent: hwnd-level events only (idObject == OBJID_WINDOW), top-level for "window".
    def _steering_overlay_rect(self) -> Rect | None:
        """Rectangle of Nyx's own floating HUD, so editing it is not mistaken for takeover."""
        if not self.steering_hwnd:
            return None
        try:
            return window_rect(wt.HWND(self.steering_hwnd))
        except Exception:
            return None

    def _steering_overlay_focused(self) -> bool:
        """Whether keyboard focus is on Nyx itself rather than the controlled app."""
        if not self.steering_hwnd:
            return False
        try:
            fg = user32.GetForegroundWindow()
            root = user32.GetAncestor(fg, GA_ROOT) if fg else None
            fg_value = int(getattr(fg, "value", fg) or 0)
            root_value = int(getattr(root, "value", root) or 0)
            return self.steering_hwnd in (fg_value, root_value)
        except Exception:
            return False

    def _on_winevent(self, _hook, event, hwnd, id_object, _id_child, _thread, _time):
        if not hwnd:
            return
        ts = perf_counter_ns()
        root = root_of(hwnd)
        if event == EVENT_SYSTEM_FOREGROUND:
            self.bus.feed_window(hwnd, ts, foreground=True, root=root)
        elif event == EVENT_OBJECT_FOCUS:
            self.bus.feed_focus(hwnd, root, ts)
        elif id_object == OBJID_WINDOW and root == hwnd and user32.IsWindowVisible(hwnd):
            # Top-level window shown or created. Tooltips and shadows are decoration.
            if is_surprise_window(class_name(hwnd), user32.GetWindowLongW(hwnd, GWL_EXSTYLE)):
                self.bus.feed_window(hwnd, ts, root=root)
        elif event in (EVENT_SYSTEM_DIALOGSTART, EVENT_SYSTEM_MENUPOPUPSTART):
            self.bus.feed_window(hwnd, ts, root=root)

    def _on_mouse(self, code, wparam, lparam):
        if code >= 0:
            info = c.cast(lparam, c.POINTER(MSLLHOOKSTRUCT)).contents
            if not info.flags & (LLMHF_INJECTED | LLMHF_LOWER_IL_INJECTED) and not own_pen_event(info.dwExtraInfo):
                pt = (info.pt.x, info.pt.y)
                import bg_input
                hud_rect = self._steering_overlay_rect()
                if hud_rect is not None and _inside(pt, hud_rect):
                    self._drift.anchor = pt
                elif bg_input.enabled() and os.environ.get("SLIP_BG_IGNORE_INPUT", "1") != "0":
                    # Background mode: the user's own mouse is never a takeover (12-18: runs on the
                    # main monitor halted mid-step whenever Kryzern moved his mouse).
                    pass
                elif not mouse_counts(pt, self.region):
                    self._drift.anchor = pt          # drift is measured from where it enters
                elif not self._counts_now():
                    self._drift.anchor = pt
                elif os.environ.get("SLIP_ALLOW_USER_CLICKS", "0") == "1":
                    # Let physical pointer movement/clicks coexist with Nyx; the next observation
                    # still re-reads the screen. Keyboard takeover and emergency stop remain active.
                    self._drift.anchor = pt
                elif wparam == WM_MOUSEMOVE:
                    if self._drift.moved(pt):
                        self.bus.feed_override("mouse", detail="move")
                else:
                    self._drift.anchor = pt
                    if is_takeover("mouse", wparam):
                        self.bus.feed_override("mouse", detail="wheel" if wparam in (0x020A, 0x020E) else "button")
        return user32.CallNextHookEx(None, code, wparam, lparam)

    _last_esc = 0.0
    only_while = None        # voice mode: a callable; input interrupts only while it is True

    def _counts_now(self) -> bool:
        gate = self.only_while
        try:
            return gate is None or bool(gate())
        except Exception:
            return True

    def _on_key(self, code, wparam, lparam):
        if code >= 0:
            info = c.cast(lparam, c.POINTER(KBDLLHOOKSTRUCT)).contents
            physical = not info.flags & (LLKHF_INJECTED | LLKHF_LOWER_IL_INJECTED)
            if physical and is_takeover("key", wparam) and info.vkCode == 0x1B:
                # Skydive: Escape twice within a second stops the agent from anywhere.
                now = time.monotonic()
                if now - self._last_esc <= 1.0:
                    self.bus.feed_override("stop")
                    self._last_esc = 0.0
                else:
                    self._last_esc = now
            if physical and is_takeover("key", wparam) and info.vkCode == 0x7B:
                self.bus.feed_override("stop")
            elif (physical and is_takeover("key", wparam) and self._counts_now()
                    and not self._steering_overlay_focused()
                    and not (__import__("bg_input").enabled() and os.environ.get("SLIP_BG_IGNORE_INPUT", "1") != "0")
                    and (self.region is None or keyboard_counts(_foreground_rect(), self.region))):
                self.bus.feed_override("key")
        return user32.CallNextHookEx(None, code, wparam, lparam)

    def _run(self):
        hooks, ll = [], []
        try:
            self._tid = kernel32.GetCurrentThreadId()
            if self.winevents:
                proc = WINEVENTPROC(self._on_winevent)
                self._procs.append(proc)
                flags = WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS
                for lo, hi in ((EVENT_SYSTEM_FOREGROUND, EVENT_SYSTEM_FOREGROUND),
                               (EVENT_SYSTEM_MENUPOPUPSTART, EVENT_SYSTEM_MENUPOPUPSTART),
                               (EVENT_SYSTEM_DIALOGSTART, EVENT_SYSTEM_DIALOGSTART),
                               (EVENT_OBJECT_CREATE, EVENT_OBJECT_CREATE),
                               (EVENT_OBJECT_SHOW, EVENT_OBJECT_SHOW),
                               (EVENT_OBJECT_FOCUS, EVENT_OBJECT_FOCUS)):
                    h = user32.SetWinEventHook(lo, hi, None, proc, 0, 0, flags)
                    if not h:
                        raise c.WinError(c.get_last_error())
                    hooks.append(h)
            if self.overrides:
                module = kernel32.GetModuleHandleW(None)
                for kind, fn in ((WH_MOUSE_LL, self._on_mouse), (WH_KEYBOARD_LL, self._on_key)):
                    proc = HOOKPROC(fn)
                    self._procs.append(proc)
                    h = user32.SetWindowsHookExW(kind, proc, module, 0)
                    if not h:
                        raise c.WinError(c.get_last_error())
                    ll.append(h)
        except BaseException as exc:
            self._error = exc
            self._ready.set()
            for h in hooks:
                user32.UnhookWinEvent(h)
            for h in ll:
                user32.UnhookWindowsHookEx(h)
            return
        self._ready.set()
        msg = wt.MSG()
        try:
            while user32.GetMessageW(c.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(c.byref(msg))
                user32.DispatchMessageW(c.byref(msg))
        finally:
            for h in hooks:
                user32.UnhookWinEvent(h)
            for h in ll:
                user32.UnhookWindowsHookEx(h)


# ---------------------------------------------------------------- DXGI dirty rects

if sys.platform == "win32":
    HRESULT = c.c_long
    DXGI_ERROR_WAIT_TIMEOUT = c.c_long(0x887A0027).value
    DXGI_ERROR_ACCESS_LOST = c.c_long(0x887A0026).value
    DXGI_ERROR_NOT_FOUND = c.c_long(0x887A0002).value
    DXGI_ERROR_MORE_DATA = c.c_long(0x887A0003).value

    class GUID(c.Structure):
        _fields_ = [("d1", c.c_uint32), ("d2", c.c_uint16), ("d3", c.c_uint16), ("d4", c.c_ubyte*8)]

        @classmethod
        def parse(cls, s: str) -> "GUID":
            h = s.replace("-", "")
            return cls(int(h[:8], 16), int(h[8:12], 16), int(h[12:16], 16),
                       (c.c_ubyte*8)(*bytes.fromhex(h[16:])))

    IID_IDXGIFactory1 = GUID.parse("770aae78-f26f-4dba-a829-253c83d1b387")
    IID_IDXGIOutput1 = GUID.parse("00cddea8-939b-4b83-a340-a685226666cc")

    class DXGI_OUTPUT_DESC(c.Structure):
        _fields_ = [("DeviceName", c.c_wchar*32), ("DesktopCoordinates", wt.RECT),
                    ("AttachedToDesktop", wt.BOOL), ("Rotation", c.c_uint), ("Monitor", wt.HMONITOR)]

    class DXGI_OUTDUPL_FRAME_INFO(c.Structure):
        _fields_ = [("LastPresentTime", c.c_int64), ("LastMouseUpdateTime", c.c_int64),
                    ("AccumulatedFrames", c.c_uint), ("RectsCoalesced", wt.BOOL),
                    ("ProtectedContentMaskedOut", wt.BOOL), ("PointerPosition", wt.POINT),
                    ("PointerVisible", wt.BOOL), ("TotalMetadataBufferSize", c.c_uint),
                    ("PointerShapeBufferSize", c.c_uint)]

    def _call(obj: c.c_void_p, index: int, restype, *args_types):
        """Bind vtable slot `index` of COM object `obj`."""
        vtbl = c.cast(obj, c.POINTER(c.POINTER(c.c_void_p))).contents
        return c.WINFUNCTYPE(restype, c.c_void_p, *args_types)(vtbl[index])

    def _release(obj):
        if obj:
            _call(obj, 2, c.c_ulong)(obj)

    def _check(hr, what):
        if hr < 0:
            raise OSError(f"{what} failed: 0x{hr & 0xFFFFFFFF:08X}")


def to_desktop(rect: Rect, rotation: int, size: tuple[int, int]) -> Rect:
    """Map a duplication dirty rect to output-relative desktop coordinates.

    DXGI reports dirty rects in the panel's native (unrotated) surface. rotation is
    DXGI_MODE_ROTATION (1 identity, 2 = 90, 3 = 180, 4 = 270); size is the output's
    desktop width and height, already rotated.
    """
    left, top, right, bottom = rect
    w, h = size
    if rotation == 2:
        return (w - bottom, left, w - top, right)
    if rotation == 3:
        return (w - right, h - bottom, w - left, h - top)
    if rotation == 4:
        return (top, h - right, bottom, h - left)
    return rect


def pick_output(monitor, index: int, rect: Rect) -> bool:
    """monitor=None: the primary display (contains 0,0). int: attached-display index as
    list_monitors() numbers them. (x, y): the display containing that virtual-screen point."""
    if monitor is None:
        monitor = (0, 0)
    if isinstance(monitor, int):
        return index == monitor
    x, y = monitor
    return rect[0] <= x < rect[2] and rect[1] <= y < rect[3]


if sys.platform == "win32":
    def _outputs(factory):
        """Yield (adapter, output, rect, device name) for every attached display.

        The caller owns (must release) the adapter and output it keeps; this releases the rest.
        Each yielded pair holds its own adapter reference.
        """
        i = 0
        while True:
            adapter = c.c_void_p()
            hr = _call(factory, 7, HRESULT, c.c_uint, c.POINTER(c.c_void_p))(factory, i, c.byref(adapter))
            if hr == DXGI_ERROR_NOT_FOUND:
                return
            _check(hr, "EnumAdapters")
            j = 0
            try:
                while True:
                    output = c.c_void_p()
                    hr = _call(adapter, 7, HRESULT, c.c_uint, c.POINTER(c.c_void_p))(adapter, j, c.byref(output))
                    if hr == DXGI_ERROR_NOT_FOUND:
                        break
                    _check(hr, "EnumOutputs")
                    j += 1
                    desc = DXGI_OUTPUT_DESC()
                    _call(output, 7, HRESULT, c.POINTER(DXGI_OUTPUT_DESC))(output, c.byref(desc))
                    if not desc.AttachedToDesktop:
                        _release(output)
                        continue
                    r = desc.DesktopCoordinates
                    _call(adapter, 1, c.c_ulong)(adapter)  # AddRef: the consumer gets its own reference
                    yield adapter, output, (r.left, r.top, r.right, r.bottom), desc.DeviceName
            finally:
                _release(adapter)
            i += 1

    def list_monitors() -> list[dict]:
        """Attached displays as DirtyRectSource(monitor=index) numbers them."""
        factory = c.c_void_p()
        _check(c.WinDLL("dxgi").CreateDXGIFactory1(c.byref(IID_IDXGIFactory1), c.byref(factory)), "CreateDXGIFactory1")
        try:
            found = []
            for index, (adapter, output, rect, name) in enumerate(_outputs(factory)):
                found.append(dict(index=index, name=name, rect=rect, primary=pick_output(None, index, rect)))
                _release(output)
                _release(adapter)
            return found
        finally:
            _release(factory)


class DirtyRectSource:
    """Feeds DXGI Desktop Duplication dirty rects for one display into a SceneBus.

    monitor: None (primary), an index from list_monitors(), or an (x, y) point on the
    display to watch, e.g. a test display. Rects are virtual-screen pixels.
    Uses the adapter that owns that display, so hybrid-GPU laptops work.
    No pixels are copied or mapped; only metadata is read.
    """

    def __init__(self, bus: SceneBus, *, monitor=None, timeout_ms: int = 50, mask_caret: bool = True):
        if sys.platform != "win32":
            raise OSError("Windows only")
        self.bus, self.timeout_ms, self.mask_caret = bus, timeout_ms, mask_caret
        self.monitor = monitor
        self.bounds: Rect | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._error: BaseException | None = None
        self.origin = (0, 0)
        self.rotation, self.size = 1, (0, 0)
        self.frames = 0
        # DXGI sometimes reports the WHOLE display dirty (every few seconds on a quiet
        # display, measured). resolve_full(scope) may replace that report with the rects
        # that really differ inside the bus scope, e.g. from a pixel diff against the
        # frame the model saw. Returning None keeps the whole-display rect (fail-closed).
        self.resolve_full: Callable[[Rect], list[Rect] | None] | None = None
        self.resolved = 0

    def start(self) -> "DirtyRectSource":
        self._thread = threading.Thread(target=self._run, name="os_events-dxgi", daemon=True)
        self._thread.start()
        self._ready.wait(5)
        if self._error:
            raise self._error
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(2)
        self._thread = None

    def _resolve(self, rects: list[Rect]) -> list[Rect]:
        whole = self.bounds
        resolve, scope = self.resolve_full, self.bus.current_scope
        if resolve is None or scope is None or whole is None or not any(r == whole for r in rects):
            return rects
        try:
            found = resolve(scope)
        except Exception:
            found = None
        if found is None:
            return rects
        self.resolved += 1
        return [r for r in rects if r != whole] + list(found)

    def _open(self):
        dxgi, d3d11 = c.WinDLL("dxgi"), c.WinDLL("d3d11")
        factory = c.c_void_p()
        _check(dxgi.CreateDXGIFactory1(c.byref(IID_IDXGIFactory1), c.byref(factory)), "CreateDXGIFactory1")
        try:
            for index, (adapter, output, rect, _name) in enumerate(_outputs(factory)):
                if pick_output(self.monitor, index, rect):
                    self.bounds = rect
                    return self._duplicate(d3d11, adapter, output, (rect[0], rect[1]))
                _release(output)
                _release(adapter)
            raise OSError(f"No attached display matches monitor={self.monitor!r}; see list_monitors()")
        finally:
            _release(factory)

    def _duplicate(self, d3d11, adapter, output, origin):
        device, context = c.c_void_p(), c.c_void_p()
        output1, dup = c.c_void_p(), c.c_void_p()
        try:
            level = c.c_uint()
            # D3D_DRIVER_TYPE_UNKNOWN (0) is required when an adapter is given.
            _check(d3d11.D3D11CreateDevice(adapter, 0, None, 0, None, 0, 7, c.byref(device),
                                           c.byref(level), c.byref(context)), "D3D11CreateDevice")
            _check(_call(output, 0, HRESULT, c.POINTER(GUID), c.POINTER(c.c_void_p))(
                output, c.byref(IID_IDXGIOutput1), c.byref(output1)), "QueryInterface(IDXGIOutput1)")
            _check(_call(output1, 22, HRESULT, c.c_void_p, c.POINTER(c.c_void_p))(
                output1, device, c.byref(dup)), "DuplicateOutput")
        except BaseException:
            for o in (dup, output1, context, device):
                _release(o)
            raise
        desc = DXGI_OUTPUT_DESC()
        try:
            _call(output, 7, HRESULT, c.POINTER(DXGI_OUTPUT_DESC))(output, c.byref(desc))
        finally:
            _release(output)
            _release(adapter)
        r = desc.DesktopCoordinates
        self.origin = origin
        self.rotation = desc.Rotation
        self.size = (r.right - r.left, r.bottom - r.top)
        return device, context, output1, dup

    def _run(self):
        handles = None
        try:
            handles = self._open()
        except BaseException as exc:
            self._error = exc
            self._ready.set()
            return
        self.bus.set_capturing(True)
        self._ready.set()
        buf = (wt.RECT * 64)()
        lost_at, lost_sent = None, False
        try:
            while not self._stop.is_set():
                if handles is None:
                    try:
                        handles = self._open()
                        self.bus.set_capturing(True)
                        lost_at = None                   # back quickly: a blip, not a lost scene
                    except OSError:
                        if lost_at is not None and not lost_sent and time.perf_counter() - lost_at >= LOST_GRACE_S:
                            self.bus.feed_capture_lost()
                            lost_sent = True
                        time.sleep(0.1 if lost_at is not None else 0.25)
                        continue
                dup = handles[3]
                info, resource = DXGI_OUTDUPL_FRAME_INFO(), c.c_void_p()
                hr = _call(dup, 8, HRESULT, c.c_uint, c.POINTER(DXGI_OUTDUPL_FRAME_INFO), c.POINTER(c.c_void_p))(
                    dup, self.timeout_ms, c.byref(info), c.byref(resource))
                if hr == DXGI_ERROR_WAIT_TIMEOUT:
                    continue
                if hr == DXGI_ERROR_ACCESS_LOST or hr < 0:
                    # Mode change, secure desktop (UAC), fullscreen exclusive app... Reported
                    # only if capture stays lost past LOST_GRACE_S. Live (Windows Sandbox): the
                    # remote display drops access for a moment many times a minute and each
                    # drop refused the model's next act as "scene: capture_lost".
                    lost_at, lost_sent = time.perf_counter(), False
                    for o in reversed(handles):
                        _release(o)
                    handles = None
                    continue
                ts = perf_counter_ns()
                try:
                    rects = []
                    # LastPresentTime == 0 means only the pointer moved: no screen change.
                    if info.LastPresentTime and info.TotalMetadataBufferSize:
                        need = c.c_uint()
                        get = _call(dup, 9, HRESULT, c.c_uint, c.POINTER(wt.RECT), c.POINTER(c.c_uint))
                        hr = get(dup, c.sizeof(buf), buf, c.byref(need))
                        if hr == DXGI_ERROR_MORE_DATA:
                            buf = (wt.RECT * (need.value // c.sizeof(wt.RECT) + 8))()
                            hr = get(dup, c.sizeof(buf), buf, c.byref(need))
                        if hr >= 0:
                            ox, oy = self.origin
                            rects = []
                            for r in buf[:need.value // c.sizeof(wt.RECT)]:
                                left, top, right, bottom = to_desktop(
                                    (r.left, r.top, r.right, r.bottom), self.rotation, self.size)
                                rects.append((left+ox, top+oy, right+ox, bottom+oy))
                finally:
                    _release(resource)
                    _call(dup, 14, HRESULT)(dup)
                self.frames += 1
                if rects:
                    rects = self._resolve(rects)
                if rects:
                    self.bus.feed_dirty(rects, ts, caret_rect() if self.mask_caret else None)
        finally:
            self.bus.set_capturing(False)
            if handles:
                for o in reversed(handles):
                    _release(o)


# ---------------------------------------------------------------- facade

class OsEvents:
    """Start every source on one bus. Use as a context manager."""

    def __init__(self, bus: SceneBus | None = None, *, winevents=True, overrides=True, dirty=True, monitor=None,
                 scope_overrides: bool | None = None):
        """scope_overrides: physical input only halts on the watched display. Defaults to on
        when a monitor is chosen explicitly, off for the primary-display default."""
        self.scope_overrides = monitor is not None if scope_overrides is None else scope_overrides
        self.bus = bus or SceneBus()
        self.hooks = HookThread(self.bus, winevents=winevents, overrides=overrides) if (winevents or overrides) else None
        self.dirty = DirtyRectSource(self.bus, monitor=monitor) if dirty else None

    def start(self) -> "OsEvents":
        try:
            if self.hooks:
                self.hooks.start()
            if self.dirty:
                self.dirty.start()
                if self.hooks and self.scope_overrides:
                    self.hooks.region = self.dirty.bounds
        except BaseException:
            self.stop()
            raise
        return self

    def stop(self) -> None:
        for source in (self.dirty, self.hooks):
            if source:
                source.stop()

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()


def _smoke(seconds: float) -> None:
    """Passive probe: watch the real desktop, inject nothing, open no windows."""
    with OsEvents(overrides=False) as events:
        t0 = perf_counter_ns()
        time.sleep(seconds)
        log = events.bus.events(t0)
        kinds = {k: sum(e.kind == k for e in log) for k in ("dirty", "window", "focus", "capture_lost")}
        print(dict(seconds=seconds, frames=events.dirty.frames, origin=events.dirty.origin,
                   ids=events.bus.ids, events=kinds, settle_200ms=events.bus.wait_settled(200, 1000)))


if __name__ == "__main__":
    _smoke(float(sys.argv[1]) if len(sys.argv) > 1 else 3.0)
