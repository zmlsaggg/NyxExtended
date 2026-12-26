"""Runtime glue for ``slip.py --v2``: bus-fed observation -> pipeline -> executor.

The perception pipeline, Live transport and executor stay in their own modules.
This file only connects them to a real desktop:

- a thread-safe `SceneFeed` buffers SceneBus events and applies them to the
  pipeline in the deciding thread (pipeline state is not thread-safe);
- `observe()` waits for a short physical-input quiet gap, then captures a frame
  and stamps it with the bus generations;
- an optional `scope_provider` limits dirty rects to the target window for the
  whole act, so unrelated animation cannot bump the scene during a model call;
- `act_once()` asks the pipeline for a grounded point, builds one evidence-gated
  `Step`, and lets the executor recheck generations immediately before input;
- a click is split into `approach` (pointer move) and `action` (click) so the
  executor can wait out hover repaints before opening the evidence window.

Preview mode (`desk.execute == False`) never builds a Step and never dispatches
input. It still asks the model, so tokens spent in preview are real.

Offline-testable: the desk and Live session are duck-typed; no network here.
"""
from __future__ import annotations

import asyncio
import os
import re
import threading
import time
import ctypes
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Protocol, Sequence

from live_perception import ControlCandidate, LivePerceptionPipeline
from os_events import SceneBus, Stamp
from v2_contract import Decision, Observation, Point, Rect, SceneEvent, plain_name
from v2_executor import Executor, Step, StepResult
from v2_live_adapter import ActionSpec, GeminiLiveTransport, build_uia_candidate_provider



def _duck_hud_at(point) -> None:
    """If Nyx's own launcher bar covers this point, hide it for a moment (it comes
    back by itself) before the click. Proactive, not only after a refusal: its reply panel
    grows down over the page (live: YouTube results under it could not be clicked)."""
    try:
        import win32gui
        hud = win32gui.FindWindow("NyxRustHud", None)
        if not hud or not win32gui.IsWindowVisible(hud):
            return
        l, t, r, b = win32gui.GetWindowRect(hud)
        if not (l <= point[0] < r and t <= point[1] < b):
            return
        win32gui.PostMessage(hud, 0x8000 + 7, 0, 0)          # WM_APP + 7: duck
        for _ in range(20):
            time.sleep(0.02)
            if not win32gui.IsWindowVisible(hud):
                break
        time.sleep(0.03)                                     # let the desktop repaint under it
    except Exception:
        pass

class DeskLike(Protocol):
    """The parts of ``desktop.Desktop`` this module uses."""

    execute: bool
    monitor: dict[str, Any]

    def frame(self) -> bytes: ...

    def run(self, actions: Sequence[str]) -> dict[str, Any]: ...


def _moves_focus(combo: str) -> bool:
    """Keys that can move the text cursor to another field or window (not Ctrl+A, arrows...)."""
    c = combo.lower().replace(" ", "")
    return (c in ("tab", "shift+tab", "enter", "return", "escape", "esc", "f6", "shift+f6", "ctrl+l",
                  "ctrl+tab", "ctrl+shift+tab", "ctrl+enter", "ctrl+t", "ctrl+n", "ctrl+w", "f2", "f5")
            or c.startswith(("alt+", "win+")))


class DisplayDesk:
    """A DeskLike for one display chosen by exact rect, clicking with real SendInput.

    Apps commonly ignore posted WM_LBUTTON messages (pointer.py's route), so V2
    clicks here are injected input. They move the real cursor; OsEvents ignores
    injected input, so our own clicks never read as a user takeover. Every point is
    fenced: anything outside the display is refused before input is sent.
    Coordinates in ``run`` are local to the display, as V2Runtime sends them.
    """

    def __init__(self, rect: Rect, *, execute: bool = False, send: Callable[[list], int] | None = None,
                 grab: Callable[[dict[str, int]], Any] | None = None, quality: int = 85,
                 virtual_pointer: bool = False, pointer: Any | None = None,
                 ink_draw: Callable[..., Any] | None = None) -> None:
        left, top, right, bottom = (int(v) for v in rect)
        if right <= left or bottom <= top:
            raise ValueError(f"empty display rect {rect!r}")
        self.rect: Rect = (left, top, right, bottom)
        self.monitor = {"left": left, "top": top, "width": right - left, "height": bottom - top}
        self.execute = bool(execute)
        self.quality = int(quality)
        self._send = send
        self._grab = grab
        self.virtual_pointer = bool(virtual_pointer)
        # Autonomy keeps the rendered agent cursor visible between actions; physical mouse input
        # is already excluded from take-over by SLIP_ALLOW_USER_CLICKS in os_events.py.
        self.cursor_linger = 86_400.0 if os.environ.get("SLIP_CURSOR_PERSISTENT", "0") == "1" else 8.0
        self._pointer = pointer
        self._ink_draw = ink_draw
        self.interrupted: Callable[[], bool] | None = None
        from vision_loop import TimedList
        self.sent: list[tuple[Any, ...]] = TimedList()     # timestamped: drawn on the model's video
        # Keyboard input cannot be fenced by coordinates: it goes to the focused window.
        # type/key are refused unless that window is on this display and, when known,
        # is the target window. `focus` is injectable for tests: () -> (root hwnd, rect).
        self.target_root: int | None = None
        self.fence_root: int | None = None        # set once per run: pointer input stays in this window
        self.focus: Callable[[], tuple[int | None, Rect | None]] = _foreground_root
        # Background mode (SLIP_BACKGROUND=1, bg_input.py): input is posted to the target
        # window and it is never brought to the front, so the user keeps their keyboard.
        import bg_input as _bg
        self.background = _bg.enabled() and send is None
        if self.background:
            _bg.set_fence(self.rect)

    def frame(self, *, transient: bool = False) -> bytes:
        import cv2
        import numpy as np
        if self._grab is None:
            import mss
            # asyncio.to_thread can switch workers; MSS handles are thread-local.
            if not hasattr(self, "_frames"):
                self._frames = threading.local()
            if not hasattr(self._frames, "shot"):
                self._frames.shot = mss.MSS()
            grab = self._frames.shot.grab
        else:
            grab = self._grab
        pixels = np.asarray(grab(self.monitor))[:, :, :3]
        if not transient:
            self.last_pixels = pixels
        crop = getattr(self, "frame_crop", None)
        if crop is not None:                 # app-only frame (screen coords -> local slice)
            l, t = crop[0] - self.rect[0], crop[1] - self.rect[1]
            pixels = pixels[max(0, t):max(0, crop[3] - self.rect[1]), max(0, l):max(0, crop[2] - self.rect[0])]
        ok, data = cv2.imencode(".jpg", np.ascontiguousarray(pixels), [cv2.IMWRITE_JPEG_QUALITY, self.quality])
        if not ok:
            raise RuntimeError("JPEG encoding failed")
        return data.tobytes()

    def changed_since_frame(self, region: Rect, *, cell: int = 16, tolerance: int = 24,
                            grab: Callable[[dict[str, int]], Any] | None = None) -> list[Rect] | None:
        """Rects inside region whose pixels differ from the last frame() (the one the model saw).

        Used when DXGI reports the whole display dirty: instead of treating that as a
        surprise, look at what really changed in the target window. None if there is no
        reference frame or the region is off the display (the caller then stays fail-closed).
        Runs on the DXGI thread, so it uses its own capture object.
        """
        import numpy as np
        ref = getattr(self, "last_pixels", None)
        box = _clamp(region, self.rect)
        if ref is None or box is None:
            return None
        if grab is None:
            import mss
            local = threading.local() if not hasattr(self, "_tls") else self._tls
            self._tls = local
            if not hasattr(local, "shot"):
                local.shot = mss.MSS()
            grab = local.shot.grab
        l, t, r, b = box
        now = np.asarray(grab({"left": l, "top": t, "width": r - l, "height": b - t}))[:, :, :3]
        ox, oy = l - self.rect[0], t - self.rect[1]
        before = ref[oy:oy + now.shape[0], ox:ox + now.shape[1]]
        if before.shape != now.shape:
            return None
        diff = np.abs(now.astype(np.int16) - before.astype(np.int16)).max(axis=2) > tolerance
        rows, cols = (diff.shape[0] + cell - 1) // cell, (diff.shape[1] + cell - 1) // cell
        padded = np.zeros((rows * cell, cols * cell), dtype=bool)
        padded[:diff.shape[0], :diff.shape[1]] = diff
        cells = padded.reshape(rows, cell, cols, cell).any(axis=(1, 3))
        found: list[Rect] = []
        for y in range(rows):
            x = 0
            while x < cols:
                if not cells[y, x]:
                    x += 1
                    continue
                start = x
                while x < cols and cells[y, x]:
                    x += 1
                found.append((l + start * cell, t + y * cell, min(l + x * cell, r), min(t + (y + 1) * cell, b)))
        return found

    def cursor(self) -> Point | None:
        """Current pointer position in screen coordinates (None off Windows)."""
        try:
            import ctypes
            from ctypes import wintypes
            pt = wintypes.POINT()
            if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
                return (pt.x, pt.y)
        except (AttributeError, OSError):
            pass
        return None

    def names_at(self, point: Point) -> tuple[str, ...] | None:
        return uia_names_at(point)

    def gap_at(self, point: Point) -> bool | None:
        return uia_gap_at(point)

    def screen_point(self, local_x: int, local_y: int) -> Point:
        x, y = self.rect[0] + int(local_x), self.rect[1] + int(local_y)
        if not (self.rect[0] <= x < self.rect[2] and self.rect[1] <= y < self.rect[3]):
            raise ValueError(f"refusing input outside the display: {(x, y)} not in {self.rect}")
        refusal = self.window_refusal((x, y))
        if refusal:
            raise ValueError(refusal)
        return (x, y)

    def window_refusal(self, point: Point) -> str | None:
        """With fence_root set, pointer input may only land on that window or on a window of
        the same process (its menus, flyouts, dialogs). Live: an agent working in Explorer
        clicked a Close button on another app's window on the same display.

        When the point is inside the target window but another app's window covers it, the
        target is brought to the front first (live night suite: a Calculator left on top
        of Explorer and Chrome made 5 of 12 tasks fail with every click refused). The
        agent operates the foreground, as Skydive does; it never clicks the other window."""
        _duck_hud_at(point)                  # the launcher bar never stands between it and a click
        refusal = self._window_refusal(point)
        if refusal and "NyxRustHud" in refusal:
            # Our own launcher bar sits over the spot (live: YouTube's search box is right
            # under it): ask it to step aside for a moment, then check again.
            try:
                import win32gui
                hud = win32gui.GetAncestor(win32gui.WindowFromPoint(point), 2)
                win32gui.PostMessage(hud, 0x8000 + 7, 0, 0)      # WM_APP + 7: duck
                for _ in range(15):
                    time.sleep(0.02)
                    if not win32gui.IsWindowVisible(hud):
                        break
            except Exception:
                pass
            refusal = self._window_refusal(point)
        if (refusal and refusal.startswith("refusing input on another window") and self._inside_root(point)
                and not getattr(self, "background", False)):
            import win32gui
            if win32gui.IsIconic(self.fence_root):
                win32gui.ShowWindow(self.fence_root, 9)
            _force_foreground(self.fence_root)
            time.sleep(0.08)
            refusal = self._window_refusal(point)
        if refusal and refusal.startswith("refusing input on another window"):
            from perms import bypass
            if bypass():
                return None                 # the user chose bypass: any window may be clicked
        return refusal

    def _inside_root(self, point: Point) -> bool:
        try:
            import win32gui
            l, t, r, b = win32gui.GetWindowRect(self.fence_root)
            return l <= point[0] < r and t <= point[1] < b
        except Exception:
            return False

    def _window_refusal(self, point: Point) -> str | None:
        if not self.fence_root:
            return None
        if getattr(self, "background", False) and self._inside_root(point):
            import bg_input
            if bg_input.is_chromium(self.fence_root):
                # Background Chrome: input is posted to the target window itself, so it cannot
                # reach another app. The hit test here fell through Chrome's click-through page
                # surface to the desktop and refused 1 in 3 clicks on YouTube (12-18).
                return None
        try:
            import win32gui
            import win32process
            top = win32gui.GetAncestor(win32gui.WindowFromPoint(point), 2)      # GA_ROOT
            if top == self.fence_root:
                return None
            if win32gui.GetClassName(top) in ("Progman", "WorkerW") and _topmost_at(point) == self.fence_root:
                # 12-18: Chrome's page surface is click-through (WS_EX_TRANSPARENT); while Chrome
                # is busy (loading, video) the hit test falls through it to the desktop, and every
                # click on YouTube's Search box was refused. Z-order says who is really on top.
                return None
            if win32gui.GetClassName(top) in ("NyxWorkingOverlay", "NyxHighlight"):
                return None                     # our own status card, not another app
            owner = win32gui.GetWindow(top, 4)                                     # GW_OWNER
            while owner:                       # the app's own dialogs (live: Explorer's
                if owner == self.fence_root:   # "same name" conflict dialog is its own
                    return None                # window, owned by the folder window)
                owner = win32gui.GetWindow(owner, 4)
            if (win32process.GetWindowThreadProcessId(top)[1]
                    == win32process.GetWindowThreadProcessId(self.fence_root)[1]):
                return None
            if os.environ.get("SLIP_FENCE_LOG"):
                tm = _topmost_at(point)
                stack = []
                win32gui.EnumWindows(lambda h, _: stack.append(h) if len(stack) < 30 and win32gui.IsWindowVisible(h)
                                     and (lambda r: r[0] <= point[0] < r[2] and r[1] <= point[1] < r[3])(win32gui.GetWindowRect(h)) else None, None)
                print(f"[fence] point={point} top={win32gui.GetClassName(top)} fence={self.fence_root} "
                      f"target_rect={win32gui.GetWindowRect(self.fence_root)} topmost={tm} "
                      f"{win32gui.GetClassName(tm) if tm else None} stack={[(h, win32gui.GetClassName(h)) for h in stack[:5]]} "
                      f"dpi={ctypes.windll.user32.GetThreadDpiAwarenessContext()}", flush=True)
            _t = win32gui.GetWindowText(top)[:40]
            return (f"refusing input on another window ({win32gui.GetClassName(top)} "
                    f"{_t!r}); act only in the target window"
                    + (f". To work in {_t!r}, switch to it first: open_app with the name {_t!r}"
                       if _t and win32gui.GetClassName(top) not in ("Shell_TrayWnd", "Progman", "WorkerW") else ""))
        except Exception as exc:
            return f"refusing input: cannot tell which window is under {point} ({exc})"

    def _hold_op(self, op: str, parts: list[str]) -> str | None:
        """Game-style input with real timing: hold keys (walk, run-jump), hold the mouse
        button (break a block), relative mouse moves (turn a first-person camera)."""
        import ctypes
        import time as _t
        user32 = ctypes.windll.user32
        if self._send is not None:                       # tests / preview
            return None

        def wait(ms: int) -> bool:
            end = _t.monotonic() + ms / 1000.0
            while _t.monotonic() < end:
                if self.interrupted and self.interrupted():
                    return False
                _t.sleep(0.02)
            return True
        try:
            if op == "lookat":
                # Turn so the screen point (x, y) ends up under the crosshair (window centre).
                import visual_snap
                import win32gui
                l, t, r, b = win32gui.GetWindowRect(user32.GetForegroundWindow())
                cx, cy = (l + r) // 2, (t + b) // 2
                x, y = self.screen_point(int(parts[1]), int(parts[2]))
                ox, oy = x - cx, y - cy
                if not visual_snap.turn_gain() and abs(ox) >= 60:
                    # Calibrate on the way: a first part of the turn, measured.
                    err = self._hold_op("look", ["look", str(int(ox * 0.35)), "0"])
                    if err:
                        return err
                    g = visual_snap.turn_gain()
                    if g:
                        ox -= int(ox * 0.35 * g)
                gain = visual_snap.turn_gain() or 1.0
                return self._hold_op("look", ["look", str(int(round(ox))), str(int(round(oy)))]) if gain else None
            if op == "look":
                dx, dy = int(parts[1]), int(parts[2])
                import visual_snap
                gain = visual_snap.turn_gain()
                if gain:
                    # The model asks for how far the view should move on screen; convert with
                    # the measured mouse-to-view ratio (depends on the game's sensitivity).
                    dx, dy = int(round(dx / gain)), int(round(dy / gain))
                    probe = None
                else:
                    fg = user32.GetForegroundWindow()
                    import win32gui
                    l, t, r, b = win32gui.GetWindowRect(fg)
                    probe = ((l + r) // 2, (t + b) // 2)
                    before = visual_snap.grab(probe[0], probe[1], 160)
                steps = max(1, min(30, int(max(abs(dx), abs(dy)) / 40) + 1))
                for i in range(steps):            # smooth, so the game sees a turn, not a jump
                    sx = dx * (i + 1) // steps - dx * i // steps
                    sy = dy * (i + 1) // steps - dy * i // steps
                    user32.mouse_event(0x0001, sx, sy, 0, 0)
                    _t.sleep(0.01)
                if probe is not None and before is not None and abs(dx) >= 20 and abs(dx) >= abs(dy):
                    # First turn: measure how far the picture moved per unit of mouse movement.
                    _t.sleep(0.12)
                    after = visual_snap.grab(probe[0], probe[1], 160)
                    shift = visual_snap.measure_shift(before[0], after[0]) if after else None
                    if shift and abs(shift[0]) > 3:
                        g = abs(shift[0]) / abs(dx)
                        if 0.05 <= g <= 20:
                            visual_snap.set_turn_gain(g)
                return None
            ms = max(0, min(5000, int(parts[1])))
            if op == "clickhold":
                x, y = self.screen_point(int(parts[2]), int(parts[3]))
                events = _mouse_events("movepx", x, y)
                if _send_input(events) != len(events):
                    return "Windows rejected SendInput"
                user32.mouse_event(0x0002, 0, 0, 0, 0)      # left down
                try:
                    wait(ms)
                finally:
                    user32.mouse_event(0x0004, 0, 0, 0, 0)  # left up
                return None
            # keyhold
            refusal = self.keyboard_refusal()
            if refusal:
                return refusal
            vks = _combo_vks(" ".join(parts[2:]))
            if not vks:
                return f"unsupported key {' '.join(parts[2:])!r}"
            ext = {0x25, 0x26, 0x27, 0x28, 0x21, 0x22, 0x23, 0x24, 0x2D, 0x2E}
            for vk in vks:
                user32.keybd_event(vk, user32.MapVirtualKeyW(vk, 0), 1 if vk in ext else 0, 0)
            try:
                wait(ms)
            finally:
                for vk in reversed(vks):
                    user32.keybd_event(vk, user32.MapVirtualKeyW(vk, 0), (1 if vk in ext else 0) | 2, 0)
            return None
        except (ValueError, IndexError) as exc:
            return f"bad args for {op!r}: {exc}"

    def _bg_root(self) -> int | None:
        return self.target_root or self.fence_root

    def keyboard_refusal(self) -> str | None:
        """Why keystrokes must not be sent right now, or None if focus is ours."""
        if getattr(self, "background", False):
            # Keys are posted to the target window itself: it must exist, be visible and be
            # on this display; whatever the user has in front does not matter.
            root = self._bg_root()
            try:
                import win32gui
                if not root or not win32gui.IsWindow(root) or not win32gui.IsWindowVisible(root):
                    return "refusing keyboard input: the target window is gone"
                l, t, r, b = win32gui.GetWindowRect(root)
            except Exception as exc:
                return f"refusing keyboard input: cannot read the target window ({exc})"
            cx, cy = (l + r) // 2, (t + b) // 2
            if not (self.rect[0] <= cx < self.rect[2] and self.rect[1] <= cy < self.rect[3]):
                return "refusing keyboard input: the target window is not on this display"
            return None
        root, rect = self.focus()
        if root is None or rect is None:
            return "refusing keyboard input: no foreground window"
        cx, cy = (rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2
        if not (self.rect[0] <= cx < self.rect[2] and self.rect[1] <= cy < self.rect[3]):
            return f"refusing keyboard input: the focused window is not on this display ({rect})"
        if self.target_root is not None and root != self.target_root:
            # The app's own menus and dialogs count as the target (live: Explorer's context
            # menu held focus when Rename was typed). Anything else is refused.
            import win32gui
            import win32process
            try:
                same = (win32process.GetWindowThreadProcessId(root)[1]
                        == win32process.GetWindowThreadProcessId(self.target_root)[1])
                owner, owned = win32gui.GetWindow(root, 4), False
                while owner and not owned:
                    owned = owner == self.target_root
                    owner = win32gui.GetWindow(owner, 4)
            except Exception:
                same = owned = False
            if not (same or owned):
                try:
                    which = f" ({win32gui.GetClassName(root)} {win32gui.GetWindowText(root)[:40]!r})"
                except Exception:
                    which = ""
                from perms import bypass
                if bypass():
                    # The user chose bypass: put the target back in front rather than refuse.
                    _force_foreground(self.target_root)
                    time.sleep(0.05)
                    return None
                return "refusing keyboard input: the focused window is not the target window" + which
        return None

    def _virtual_mouse(self, op: str, x: int, y: int) -> str | None:
        """Route mouse action through Nyx's virtual black cursor (pointer.Pointer)."""
        ptr = self._pointer
        if ptr is None:
            from pointer import Pointer
            # Our own display: the user may keep focus elsewhere (fences: display rect,
            # window under the point before and after the move).
            ptr = Pointer(require_foreground=False)
            self._pointer = ptr
        child = 0
        if self._pointer is None or not hasattr(ptr, "fake_child"):
            try:
                import win32gui as gui
                child = gui.WindowFromPoint((x, y))
            except Exception as exc:
                return f"virtual pointer lookup failed: {exc}"
        else:
            child = ptr.fake_child
        route_op = {"clickpx": "click", "movepx": "movepx", "doublepx": "double", "rightpx": "right"}[op]
        if op == "clickpx" and _is_winui(child) and os.environ.get("SLIP_WINUI_TAP", "1") != "0":
            # WinUI/XAML windows (Settings, Store apps) ignore posted mouse messages: a list
            # item without Invoke "clicked" fine and nothing happened (live 12-17, dark-mode:
            # Item:Colors x5). Invoke when the control has it, otherwise a touch tap.
            try:
                from pointer import invoke_button
                if ptr.overlay is None:
                    from pointer import Overlay
                    ptr.overlay = Overlay()
                ptr.overlay.show((x, y), True, self.cursor_linger)
                try:
                    invoked = invoke_button((x, y), child, None, False)
                except Exception:
                    invoked = False        # UIA error on a closing popup item: tap instead
                if invoked:
                    return None
                if getattr(self, "background", False):
                    import bg_input                # a touch tap would activate the window
                    bg_input.click(self._bg_root() or child, (x, y))
                    return None
                import touch
                touch.tap((x, y), offset=touch.touch_offset(self.rect[1]))
                return None
            except Exception as exc:
                return f"tap failed: {exc}"
        if getattr(self, "background", False):
            import bg_input
            bgroot = self._bg_root()
            if bgroot and bg_input.is_chromium(bgroot):
                # Chrome in the background: post straight to its page surface, picked by its
                # rectangle. WindowFromPoint falls through Chrome's click-through surface to the
                # desktop while Chrome is busy (12-18), which sent clicks nowhere.
                if ptr.overlay is None:
                    from pointer import Overlay
                    ptr.overlay = Overlay()
                ptr.overlay.show((x, y), route_op != "movepx", self.cursor_linger)
                try:
                    if route_op == "movepx":
                        bg_input.move(bgroot, (x, y))
                    else:
                        bg_input.click(bgroot, (x, y), button="right" if route_op == "right" else "left",
                                       double=route_op == "double")
                except PermissionError as exc:
                    return str(exc)
                ptr.position, ptr.child = (x, y), bg_input.mouse_target(bgroot, (x, y))
                self._bg_last_point = (x, y)
                return None
        if route_op != "movepx" and os.environ.get("SLIP_BG_POPUP", "1") != "0":
            # An open popup of the target (Chrome's <select> list, its suggestion list) at the
            # point: click the popup itself. UIA's "element at this point" looks through such a
            # popup to the page under it (12-18 bar run: 'More expensive' in outlet-pc's sort
            # list invoked the product link beneath it and opened that product).
            try:
                import bg_input
                root = self._bg_root()
                pop = bg_input.popup_at(root, (x, y)) if root else None
            except Exception:
                pop = None
            if pop:
                if ptr.overlay is None:
                    from pointer import Overlay
                    ptr.overlay = Overlay()
                ptr.overlay.show((x, y), True, self.cursor_linger)
                kind = _popup_entry_kind(pop, (x, y)) if route_op == "click" else None
                if kind == "menu":
                    # A menu entry (Chrome's right-click menu, Explorer's): menus ignore posted
                    # clicks (12-18 bar: 'Save link as…' x8 and 'Set as desktop background' did
                    # nothing). Activate it by name through UIA, else a real click on it.
                    if _invoke_popup_entry(pop, (x, y)):
                        ptr.position, ptr.child = (x, y), pop
                        return None
                    try:
                        ptr.route(route_op, (x, y), pop, native=False, linger=self.cursor_linger)
                    except Exception as exc:
                        return str(exc)
                    return None
                try:
                    bg_input.click(root, (x, y), button="right" if route_op == "right" else "left",
                                   double=route_op == "double")
                except Exception as exc:
                    return f"popup click failed: {exc}"
                ptr.position, ptr.child = (x, y), pop
                return None
        native = op == "clickpx"
        if getattr(self, "background", False):
            import bg_input
            # Chrome's UIA Invoke brings its window to the front (12-18 probe); a posted click
            # does not and does the same thing.
            if bg_input.is_chromium(self._bg_root() or 0):
                native = False
        try:
            ptr.route(route_op, (x, y), child, native=native, linger=self.cursor_linger)
        except Exception as exc:
            return str(exc)
        return None

    def _virtual_drag(self, x1: int, y1: int, x2: int, y2: int) -> str | None:
        """Drag/stroke via synthetic TOUCH, shown with the black cursor: the user's real cursor
        never moves (a synthetic pen moved it, live). Touch activates the target window, so
        focus is handed back afterwards. Every point stays inside the target window and the
        stroke stops on F12 or a user takeover; the contact is always lifted."""
        user = ctypes.windll.user32
        root = self.target_root or self.fence_root
        previous = user.GetForegroundWindow()
        steps = max(2, int(max(abs(x2 - x1), abs(y2 - y1)) // 6))
        path = [(round(x1 + (x2 - x1) * i / steps), round(y1 + (y2 - y1) * i / steps)) for i in range(steps + 1)]
        try:
            for pt in (path[0], path[-1]):
                refusal = self.window_refusal(pt)
                if refusal:
                    return refusal
            if self._ink_draw is not None:                      # tests inject a fake drawer
                self._ink_draw(path, lambda _pt: None, threading.Event())
                return None
            if getattr(self, "background", False):
                import bg_input                    # touch activates the window: post the drag
                pointer = self._pointer
                if pointer is None:
                    from pointer import Pointer
                    pointer = self._pointer = Pointer(require_foreground=False)
                if pointer.overlay is None:
                    from pointer import Overlay
                    pointer.overlay = Overlay()
                pointer.overlay.show(path[0], False, getattr(self, "cursor_linger", None))
                bg_input.drag(root or self._bg_root(), path)
                pointer.overlay.show(path[-1], True, getattr(self, "cursor_linger", None))
                return None
            import touch
            pointer = self._pointer
            if pointer is None:
                from pointer import Pointer
                pointer = self._pointer = Pointer(require_foreground=False)
            if pointer.overlay is None:
                from pointer import Overlay
                pointer.overlay = Overlay()
            pointer.overlay.show(path[0], False, getattr(self, "cursor_linger", None))

            def check(pt):
                if user.GetAsyncKeyState(0x7B) & 0x8000 or (self.interrupted and self.interrupted()):
                    raise InterruptedError("Stroke interrupted")
                if self.window_refusal(pt):
                    raise InterruptedError("Stroke left its target window")

            from os_events import OWN_PEN_STROKE
            OWN_PEN_STROKE.set()                 # touch-promoted mouse events are ours
            try:
                touch.stroke(path, check, offset=touch.touch_offset(self.rect[1]))
            finally:
                OWN_PEN_STROKE.clear()
            pointer.overlay.show(path[-1], True, getattr(self, "cursor_linger", None))
        except Exception as exc:
            return str(exc)
        finally:
            if previous and root and previous != root and user.GetForegroundWindow() == root:
                if getattr(self, "_hold", False):
                    if self._held_prev is None:
                        self._held_prev = previous
                else:
                    _force_foreground(previous)
        return None

    def run(self, actions: Sequence[str]) -> dict[str, Any]:
        if getattr(self, "background", False) and self.execute:
            # Backstop: if anything brought the target forward anyway (an app activating itself
            # on a click), hand the foreground straight back to what the user had.
            user = ctypes.windll.user32
            before = user.GetForegroundWindow()
            try:
                return self._run_actions(actions)
            finally:
                now = user.GetForegroundWindow()
                if before and now != before and now and _same_app(now, self._bg_root()):
                    return_foreground(before)
                    self.sent.append(("foreground_returned", now))
        return self._run_actions_borrowing(actions)

    def _run_actions_borrowing(self, actions: Sequence[str]) -> dict[str, Any]:
        """Virtual mode: keys and typing only reach the foreground window, so borrow focus
        for the target window just while they are sent, then give it back."""
        borrow = (self.execute and self.virtual_pointer and self.target_root is not None
                  and not getattr(self, "background", False)
                  and any(a.split()[:1] and a.split()[0] in ("type", "key") for a in actions))
        if not borrow:
            return self._run_actions(actions)
        previous = self._borrow_focus(self.target_root)
        if getattr(self, "_hold", False):
            # Inside one act: keep the focus until the act ends. Handing it back between
            # steps took focus out of Explorer's rename box, which commits the name, so the
            # Enter that followed opened the folder instead (night suite, messy folder).
            if previous and self._held_prev is None:
                self._held_prev = previous
            return self._run_actions(actions)
        try:
            return self._run_actions(actions)
        finally:
            if previous:
                self._give_back_focus(previous)

    def hold_focus(self) -> None:
        if getattr(self, "background", False):
            return
        self._hold, self._held_prev = True, None

    def release_focus(self) -> None:
        prev, self._hold, self._held_prev = getattr(self, "_held_prev", None), False, None
        if prev:
            self._give_back_focus(prev)

    def _borrow_focus(self, root: int) -> int | None:
        """Bring root (on this display) forward; return the window to give focus back to."""
        user = ctypes.windll.user32
        previous = user.GetForegroundWindow()
        if previous == root:
            return None
        if _force_foreground(root):
            time.sleep(0.03)
            return previous
        return None

    def _give_back_focus(self, previous: int) -> None:
        # Never hand focus back to an invisible window (a service window had stolen it;
        # giving it back re-broke every following keystroke).
        if ctypes.windll.user32.IsWindowVisible(previous):
            _force_foreground(previous)

    def _run_actions(self, actions: Sequence[str]) -> dict[str, Any]:
        if not self.execute:
            return {"preview": True}
        sender = self._send or _send_input
        for action in actions:
            if self.interrupted and self.interrupted():
                return {"error": "User override"}
            parts = action.split()
            win_chord = (len(parts) > 1 and parts[0] == "key" and os.environ.get("SLIP_WIN_KEYS", "1") != "0"
                         and parts[1].lower().split("+")[0] in ("win", "lwin", "windows", "super", "meta"))
            if parts and parts[0] in ("type", "key") and not win_chord:
                # Windows-key shortcuts (win+i Settings, win+r Run, win+d desktop) go to the shell,
                # not the focused window (12-18 HDR: win+i refused because focus sat on a
                # minimized window).
                refusal = self.keyboard_refusal()
                if refusal and self.target_root is not None and not getattr(self, "background", False):
                    # Another window took focus mid-run (a meeting app, a notification): take
                    # the target back once instead of failing the step.
                    ensure_foreground(self.target_root)
                    time.sleep(0.15)
                    refusal = self.keyboard_refusal()
                if refusal:
                    return {"error": refusal}
            if parts and parts[0] == "scroll" and not self.virtual_pointer:
                cursor = self.cursor()
                if cursor is not None and not (self.rect[0] <= cursor[0] < self.rect[2]
                                               and self.rect[1] <= cursor[1] < self.rect[3]):
                    return {"error": "refusing scroll: the pointer is not on this display"}
            if not parts:
                return {"error": "empty action"}
            op = parts[0]
            if op in ("dragpx", "scroll", "modclickpx") or (op == "key" and len(parts) == 2 and _moves_focus(parts[1])):
                self.expect_field = None          # Tab etc. move the cursor on purpose (Ctrl+A does not)
            if op in ("clickpx", "doublepx", "rightpx", "dragpx", "scroll", "modclickpx"):
                self.tab_from = None
            if op in ("modclickpx", "keyhold", "clickhold", "look", "lookat") and getattr(self, "background", False):
                return {"error": f"{op} needs the real keyboard/mouse and is not available while Nyx works "
                                 "in the background; use a click, a key or a keyboard shortcut instead"}
            if op == "modclickpx":
                # Click with Ctrl/Shift held: real key down, the normal click, key up.
                if len(parts) != 4:
                    return {"error": "bad args for 'modclickpx'"}
                vk = 0x10 if parts[1] == "shift" else 0x11
                if self._send is None:
                    _send_vk_state(vk, down=True)
                try:
                    res = self._run_actions([f"clickpx {parts[2]} {parts[3]}"])
                finally:
                    if self._send is None:
                        _send_vk_state(vk, down=False)
                if res.get("error"):
                    return res
                self.sent.append(("modclick", parts[1]))
                continue
            if op == "pausems":
                import time as _t
                _t.sleep(max(0, min(500, int(parts[1]))) / 1000.0)
                continue
            if op in ("keyhold", "clickhold", "look", "lookat"):
                err = self._hold_op(op, parts)
                if err:
                    return {"error": err}
                self.sent.append(tuple(parts))
                continue
            if op in ("clickpx", "movepx", "doublepx", "rightpx"):
                if len(parts) != 3:
                    return {"error": f"bad args for {op!r}"}
                try:
                    x, y = self.screen_point(int(parts[1]), int(parts[2]))
                except ValueError as exc:
                    return {"error": str(exc)}
                if self.virtual_pointer:
                    err = self._virtual_mouse(op, x, y)
                    if err:
                        return {"error": err}
                    try:
                        from input_trace import mark
                        mark(op, x, y)
                    except Exception:
                        pass
                else:
                    events = _mouse_events(op, x, y)
                    if sender(events) != len(events):
                        return {"error": "Windows rejected SendInput"}
                self.sent.append((op, x, y))
            elif op == "dragpx":
                if len(parts) != 5:
                    return {"error": "bad args for 'dragpx'"}
                try:
                    x1, y1 = self.screen_point(int(parts[1]), int(parts[2]))
                    x2, y2 = self.screen_point(int(parts[3]), int(parts[4]))
                except ValueError as exc:
                    return {"error": str(exc)}
                if self.virtual_pointer:
                    err = self._virtual_drag(x1, y1, x2, y2)
                    if err:
                        return {"error": err}
                else:
                    events = _drag_events(x1, y1, x2, y2)
                    if sender(events) != len(events):
                        return {"error": "Windows rejected SendInput"}
                try:
                    from input_trace import mark
                    mark("drag", x1, y1, x2=x2, y2=y2)
                except Exception:
                    pass
                self.sent.append(("dragpx", x1, y1, x2, y2))
            elif op == "scroll":
                if len(parts) != 2:
                    return {"error": "bad args for 'scroll'"}
                try:
                    notches = int(parts[1])
                except ValueError:
                    return {"error": "bad scroll delta"}
                bgroot = self._bg_root() if getattr(self, "background", False) else None
                import bg_input
                if bgroot and bg_input.is_chromium(bgroot):
                    pt = getattr(self, "_bg_last_point", None)
                    if pt is None:
                        import win32gui
                        l, t, r, b = win32gui.GetWindowRect(bgroot)
                        pt = ((l + r) // 2, (t + b) // 2)
                    try:
                        bg_input.wheel(bgroot, pt, notches)
                    except PermissionError as exc:
                        return {"error": str(exc)}
                elif self.virtual_pointer:
                    ptr = self._pointer
                    if ptr is None:
                        return {"error": "Move the virtual pointer over the intended scroll area first"}
                    try:
                        ptr.scroll(notches)
                    except Exception as exc:
                        return {"error": str(exc)}
                else:
                    events = [(0, 0, 0x0800, (notches * 120) & 0xFFFFFFFF)]
                    if sender(events) != len(events):
                        return {"error": "Windows rejected SendInput"}
                self.sent.append(("scroll", notches))
            elif op == "type":
                text = action.split(" ", 1)[1] if " " in action else ""
                if not text:
                    return {"error": "empty type text"}
                field = getattr(self, "expect_field", None)
                if field and self._send is None and getattr(self, "execute", False):
                    import date_field
                    at = self._bg_root()
                    if at:
                        import bg_input
                        wrong = date_field.fill(at, field, text, (lambda t: bg_input.type_text(at, t)) if getattr(self, "background", False) else _send_unicode_text)
                        if wrong is not None:
                            self.expect_field = None
                            if wrong:
                                return {"error": "refusing to type: " + wrong}
                            self.sent.append(("type", text))
                            continue
                guard = getattr(self, "type_guard", None)
                refusal = guard(text) if guard is not None else None
                if refusal:
                    return {"error": refusal}
                # The editor may have taken a second to appear. Recheck after that wait.
                if self.interrupted and self.interrupted():
                    return {"error": "User override"}
                refusal = self.keyboard_refusal()
                if refusal:
                    return {"error": refusal}
                bgroot = self._bg_root() if getattr(self, "background", False) else None
                if os.environ.get("SLIP_FOCUS_MOVED", "1") != "0" and self._send is None:
                    here = _focused_id(bgroot)
                    prev = getattr(self, "_typed_in", None)
                    import time as _t
                    resubmit = None
                    if (here and prev and here[0] == prev[0] and getattr(self, "_entered_since_type", False)
                            and os.environ.get("SLIP_RETYPE", "1") != "0" and os.environ.get("SLIP_RESOLVE", "1") != "0"):
                        # 12-18 Krillion: answer, Enter, next answer typed into the same one-line
                        # box got APPENDED ('Operatic claqueurRaconteur') or refused. After Enter
                        # in a one-line box that still holds text, new text replaces it.
                        resubmit = _single_line_value(bgroot)
                    if resubmit:
                        sub = self._run_actions(["key ctrl+a"])
                        if sub.get("error"):
                            return sub
                        self._moved_key = None
                    elif (here and prev and here[0] == prev[0] and getattr(self, "_moved_key", None)
                            and _t.perf_counter() - prev[2] < 8):
                        key = self._moved_key
                        self._moved_key = None
                        if (os.environ.get("SLIP_RESOLVE", "1") != "0" and "search" in here[1].casefold()
                                and str(key).casefold() in ("enter", "return")):
                            # Resolve, don't refuse (12-18: a second YouTube search was refused):
                            # after Enter in a SEARCH box, new text is a new search. Replace the
                            # old query instead of appending to it.
                            sub = self._run_actions(["key ctrl+a"])
                            if sub.get("error"):
                                return sub
                        else:
                            # 12-17 mail-two-step: name, Enter, subject: Enter only confirmed the
                            # recipient, so the subject became a second address.
                            return {"error": f"focus did not move after {key}: the cursor is still in "
                                             f"{here[1]!r}, so this text would go there too. Click the next "
                                             "field by name, then type."}
                    self._moved_key = None
                if os.environ.get("SLIP_TYPE_FOCUS", "1") != "0" and self._send is None:
                    listy = _focus_on_list(1.5, bgroot)
                    if listy:
                        # 12-17 shots-by-month: the name was typed before Explorer's rename box
                        # appeared; letters jumped through the files and Enter opened one.
                        return {"error": f"nothing to type into: keyboard focus is on a list item ({listy!r}); "
                                         "typing there jumps between items and Enter opens one. Open the text "
                                         "box first (F2 renames, click the field), then type."}
                probe = getattr(self, "edit_probe", None) or (lambda: _edit_probe(bgroot))
                found = probe()
                if found and suffix_would_double(found[1], found[2], found[3], text):
                    select_all = getattr(self, "edit_select_all", None) or _edit_select_all
                    if select_all(found[0]):
                        self.sent.append(("select_all", found[1]))
                if self._send is not None:
                    self.sent.append(("type", text))
                elif bgroot:
                    import bg_input
                    bg_input.type_text(bgroot, text)
                    self.sent.append(("type", text))
                    self._entered_since_type = False
                    fid = _focused_id(bgroot)
                    self._typed_in = (fid[0], fid[1], time.perf_counter()) if fid else None
                elif getattr(self, "vk_typing", False) and _send_vk_text(text):
                    # Apps that read real keys only (Blender ignored Unicode input, 12-19).
                    self.sent.append(("type", text))
                    self._entered_since_type = False
                elif _send_unicode_text(text) == 0:
                    return {"error": "Windows rejected SendInput"}
                else:
                    self.sent.append(("type", text))
                    self._entered_since_type = False
                    import time as _t
                    fid = _focused_id()
                    self._typed_in = (fid[0], fid[1], _t.perf_counter()) if fid else None
            elif op == "key":
                if len(parts) != 2:
                    return {"error": "bad args for 'key'"}
                self._moved_key = parts[1].strip().lower() if parts[1].strip().lower() in ("enter", "return", "tab") else None
                if parts[1].strip().lower() in ("enter", "return") and getattr(self, "_typed_in", None):
                    self._entered_since_type = True
                combo = parts[1].lower()
                # Remember which field Tab leaves, so typing can check it really moved on.
                probe = getattr(self, "caret_probe", None)
                self.tab_from = None
                if combo == "tab" and probe is not None:
                    try:
                        self.tab_from = probe()
                    except Exception:
                        self.tab_from = None
                if file_delete_chord(combo) and (not delete_key_safe(self.target_root or self.fence_root)
                                                 or not delete_key_safe()):
                    return {"error": "refusing input: this shortcut can delete files in this window"}
                if self._send is not None:
                    self.sent.append(("key", combo))
                elif getattr(self, "background", False) and __import__("bg_input").browser_key(self._bg_root(), combo):
                    self.sent.append(("key", combo))           # done as a click on the browser's button
                elif getattr(self, "background", False):
                    import bg_input
                    vks = [0x2E] if combo in ("delete", "del") else _combo_vks(combo)
                    if not vks:
                        return {"error": f"unsupported key {combo!r}"}
                    bg_input.press(self._bg_root(), vks)
                    self.sent.append(("key", combo))
                elif combo in ("delete", "del"):
                    if _send_vk(0x2E, extended=True) == 0:
                        return {"error": "Windows rejected SendInput"}
                    self.sent.append(("key", combo))
                elif _send_key_combo(combo) == 0:
                    return {"error": f"unsupported or rejected key {combo!r}"}
                else:
                    self.sent.append(("key", combo))
            else:
                return {"error": f"unsupported op {op!r}"}
        return {"ok": True}


def suffix_would_double(value: str, sel_start: int, sel_end: int, typed: str) -> bool:
    """An Explorer rename box selects only the name ("old" of "old.slipdata"). Typing a full
    name with the extension then doubles it (live, twice: report.slipdata.slipdata)."""
    tail = value[sel_end:]
    return (sel_start == 0 and 0 < sel_end < len(value) and tail.startswith(".") and "." not in tail[1:]
            and len(typed) > len(tail) and typed.casefold().endswith(tail.casefold()))


def _edit_probe(root: int | None = None) -> tuple[int, str, int, int] | None:
    """(hwnd, text, selection start, end) of the focused classic Edit box, or None."""
    try:
        import ctypes
        from ctypes import wintypes
        import win32gui

        class GUITHREADINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD), ("hwndActive", wintypes.HWND),
                        ("hwndFocus", wintypes.HWND), ("hwndCapture", wintypes.HWND),
                        ("hwndMenuOwner", wintypes.HWND), ("hwndMoveSize", wintypes.HWND),
                        ("hwndCaret", wintypes.HWND), ("rcCaret", wintypes.RECT)]
        gi = GUITHREADINFO(cbSize=ctypes.sizeof(GUITHREADINFO))
        user32 = ctypes.windll.user32
        tid = 0
        if root:                                   # background: the target's thread, not the foreground's
            import win32process
            tid = win32process.GetWindowThreadProcessId(root)[0]
        if not user32.GetGUIThreadInfo(tid, ctypes.byref(gi)) or not gi.hwndFocus:
            return None
        hwnd = gi.hwndFocus
        if win32gui.GetClassName(hwnd) != "Edit":
            return None
        n = user32.SendMessageW(hwnd, 0x000E, 0, 0) + 1                # WM_GETTEXTLENGTH
        buf = ctypes.create_unicode_buffer(n)
        user32.SendMessageW(hwnd, 0x000D, n, buf)                       # WM_GETTEXT
        start, end = wintypes.DWORD(), wintypes.DWORD()
        user32.SendMessageW(hwnd, 0x00B0, ctypes.byref(start), ctypes.byref(end))   # EM_GETSEL
        return int(hwnd), buf.value, start.value, end.value
    except Exception:
        return None


def _edit_select_all(hwnd: int) -> bool:
    try:
        import ctypes
        ctypes.windll.user32.SendMessageW(hwnd, 0x00B1, 0, -1)          # EM_SETSEL all
        return True
    except Exception:
        return False


def _window_region(root: int | None, bounds: Rect) -> Rect:
    """Evidence for keyboard steps without an expected rect: the target window, not the display."""
    if root:
        try:
            import win32gui
            rect = _clamp(tuple(win32gui.GetWindowRect(root)), bounds)
            if rect is not None:
                return rect
        except Exception:
            pass
    return bounds


def _foreground_root() -> tuple[int | None, Rect | None]:
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetAncestor.restype = wintypes.HWND
        user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None, None
        root = user32.GetAncestor(hwnd, 2) or hwnd            # GA_ROOT
        r = wintypes.RECT()
        if not user32.GetWindowRect(root, ctypes.byref(r)):
            return int(root), None
        return int(root), (r.left, r.top, r.right, r.bottom)
    except (AttributeError, OSError):
        return None, None


def _to_virtual_abs(x: int, y: int) -> tuple[int, int]:
    import ctypes
    metrics = ctypes.windll.user32.GetSystemMetrics if hasattr(ctypes, "windll") else (lambda i: 0)
    vx, vy, vw, vh = (metrics(i) for i in (76, 77, 78, 79))
    vw, vh = max(vw, 2), max(vh, 2)
    return round((x - vx) * 65535 / (vw - 1)), round((y - vy) * 65535 / (vh - 1))


def _mouse_events(op: str, x: int, y: int) -> list[tuple[int, int, int]]:
    """(dx, dy, flags) absolute virtual-desktop mouse events for one op."""
    try:
        from input_trace import mark
        mark(op, x, y)
    except Exception:
        pass
    dx, dy = _to_virtual_abs(x, y)
    move = 0x0001 | 0x8000 | 0x4000          # MOVE | ABSOLUTE | VIRTUALDESK
    events = [(dx, dy, move)]
    if op == "clickpx":
        events += [(dx, dy, move | 0x0002), (dx, dy, move | 0x0004)]   # LEFTDOWN, LEFTUP
    elif op == "doublepx":
        events += [
            (dx, dy, move | 0x0002), (dx, dy, move | 0x0004),
            (dx, dy, move | 0x0002), (dx, dy, move | 0x0004),
        ]
    elif op == "rightpx":
        events += [(dx, dy, move | 0x0008), (dx, dy, move | 0x0010)]   # RIGHTDOWN, RIGHTUP
    return events


def _drag_events(x1: int, y1: int, x2: int, y2: int, steps: int = 6) -> list[tuple[int, int, int]]:
    """Absolute virtual-desktop SendInput drag from (x1, y1) to (x2, y2)."""
    move = 0x0001 | 0x8000 | 0x4000
    dx1, dy1 = _to_virtual_abs(x1, y1)
    events = [(dx1, dy1, move), (dx1, dy1, move | 0x0002)]
    for i in range(1, steps + 1):
        ix = round(x1 + (x2 - x1) * i / steps)
        iy = round(y1 + (y2 - y1) * i / steps)
        dxi, dyi = _to_virtual_abs(ix, iy)
        events.append((dxi, dyi, move))
    dx2, dy2 = _to_virtual_abs(x2, y2)
    events.append((dx2, dy2, move | 0x0004))
    return events


def _send_input(events: Sequence[tuple[int, ...]]) -> int:
    import ctypes

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long), ("mouseData", ctypes.c_ulong),
                    ("dwFlags", ctypes.c_ulong), ("time", ctypes.c_ulong), ("dwExtraInfo", ctypes.c_size_t)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", ctypes.c_ulong), ("mi", MOUSEINPUT)]   # MOUSEINPUT is the union's largest member

    items = [
        INPUT(0, MOUSEINPUT(ev[0], ev[1], ev[3] if len(ev) > 3 else 0, ev[2], 0, 0))
        for ev in events
    ]
    packet = (INPUT * len(items))(*items)
    return ctypes.windll.user32.SendInput(len(packet), packet, ctypes.sizeof(INPUT))


def _send_unicode_text(text: str) -> int:
    import ctypes

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", ctypes.c_ushort), ("wScan", ctypes.c_ushort), ("dwFlags", ctypes.c_ulong),
                    ("time", ctypes.c_ulong), ("dwExtraInfo", ctypes.c_size_t)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", ctypes.c_ulong), ("ki", KEYBDINPUT), ("padding", ctypes.c_byte * 8)]

    items: list[INPUT] = []
    for ch in text:
        code = ord(ch)
        items.append(INPUT(1, KEYBDINPUT(0, code, 0x0004, 0, 0)))          # KEYEVENTF_UNICODE
        items.append(INPUT(1, KEYBDINPUT(0, code, 0x0004 | 0x0002, 0, 0)))  # + KEYEVENTF_KEYUP
    if not items:
        return 0
    packet = (INPUT * len(items))(*items)
    return ctypes.windll.user32.SendInput(len(packet), packet, ctypes.sizeof(INPUT))



def _same_app(hwnd: int | None, root: int | None) -> bool:
    """hwnd is root, owned by it, or another window of root's process."""
    if not hwnd or not root:
        return False
    try:
        import win32gui
        import win32process
        top = win32gui.GetAncestor(hwnd, 2)
        return top == root or (win32process.GetWindowThreadProcessId(top)[1]
                               == win32process.GetWindowThreadProcessId(root)[1])
    except Exception:
        return False


def _focused_element(auto, root: int | None = None):
    """The element with keyboard focus; in background mode the one inside `root` (UIA's
    GetFocusedElement is the user's own window then)."""
    if root:
        import bg_input
        el = bg_input.focused_in(root)
        if el is None:
            raise LookupError("no focused element in the target window")
        return el
    return auto.GetFocusedElement()


def _single_line_value(root: int | None = None) -> str | None:
    """The text in the focused ONE-LINE edit box, or None (multi-line boxes, no value, no box)."""
    try:
        import comtypes.client
        lib = comtypes.client.GetModule("UIAutomationCore.dll")
        auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
        el = _focused_element(auto, root)
        if el.CurrentControlType not in (50004, 50003):
            return None
        rc = el.CurrentBoundingRectangle
        if rc.bottom - rc.top > 60:
            return None
        value = el.GetCurrentPropertyValue(30045)
        return value.strip() if isinstance(value, str) and value.strip() else None
    except Exception:
        return None


def _focused_id(root: int | None = None) -> tuple[str, str] | None:
    """(runtime id, name) of the element with keyboard focus."""
    try:
        import comtypes.client
        lib = comtypes.client.GetModule("UIAutomationCore.dll")
        auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
        el = _focused_element(auto, root)
        if el.CurrentControlType not in (50004, 50003):             # Edit, ComboBox (not Documents)
            return None
        rc = el.CurrentBoundingRectangle
        if rc.bottom - rc.top > 60:                                 # multi-line: Enter is a new line
            return None
        return str(tuple(el.GetRuntimeId())), (el.CurrentName or "").strip()[:40] or "field"
    except Exception:
        return None


def _focus_on_list(wait_s: float = 1.5, root: int | None = None) -> str | None:
    """Name of the focused list/tree/table item if keyboard focus stays on one for wait_s, else None."""
    import time as _t
    try:
        import comtypes.client
        lib = comtypes.client.GetModule("UIAutomationCore.dll")
        auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
    except Exception:
        return None
    end = _t.perf_counter() + wait_s
    name = None
    while True:
        try:
            el = _focused_element(auto, root)
            kind = el.CurrentControlType
            # ListItem, List, TreeItem, Tree, DataItem, DataGrid
            if kind not in (50007, 50008, 50024, 50023):   # ListItem, List, TreeItem, Tree (not cells)
                return None
            name = (el.CurrentName or "").strip()[:60] or "item"
        except Exception:
            return None
        if _t.perf_counter() >= end:
            return name
        _t.sleep(0.15)


WINUI_CLASSES = ("Windows.UI.Core.CoreWindow", "ApplicationFrameWindow", "ApplicationFrameInputSinkWindow",
                 "Microsoft.UI.Content.DesktopChildSiteBridge", "Windows.UI.Input.InputSite.WindowClass",
                 "InputSite", "XamlExplorerHostIslandWindow")


def _is_winui(hwnd: int) -> bool:
    """A WinUI/XAML surface: it reads real pointer input only, never posted mouse messages."""
    try:
        import win32gui
        h = hwnd
        for _ in range(4):
            if not h:
                break
            if win32gui.GetClassName(h) in WINUI_CLASSES:
                return True
            h = win32gui.GetParent(h)
        return False
    except Exception:
        return False

def _topmost_at(point: Point) -> int | None:
    """The top-level window really on top at a screen point, by z-order (ignores click-through
    overlays and tooltips, which WindowFromPoint also skips)."""
    import win32con
    import win32gui
    found: list[int] = []

    def visit(h, _):
        if found or not win32gui.IsWindowVisible(h):
            return
        try:
            ex = win32gui.GetWindowLong(h, win32con.GWL_EXSTYLE)
            if ex & 0x20 and ex & 0x80000:                 # WS_EX_TRANSPARENT + LAYERED: click-through
                return
            if win32gui.IsIconic(h) or win32gui.GetClassName(h) in (
                    "NyxWorkingOverlay", "NyxHighlight", "tooltips_class32"):
                return
            l, t, r, b = win32gui.GetWindowRect(h)
            if l <= point[0] < r and t <= point[1] < b:
                cloaked = ctypes.c_int(0)
                ctypes.windll.dwmapi.DwmGetWindowAttribute(h, 14, ctypes.byref(cloaked), 4)
                if not cloaked.value:
                    found.append(h)
        except Exception:
            return
    try:
        win32gui.EnumWindows(visit, None)
    except Exception:
        pass
    return found[0] if found else None


def return_foreground(hwnd: int) -> bool:
    """Give the foreground back to the user's window. Gentle on purpose: no synthetic key and
    no minimize/restore of THEIR window (the last resorts _force_foreground uses on a target)."""
    user = ctypes.windll.user32
    if not hwnd or not user.IsWindow(hwnd):
        return False
    if user.SetForegroundWindow(hwnd) and user.GetForegroundWindow() == hwnd:
        return True
    current = user.GetForegroundWindow()
    theirs = user.GetWindowThreadProcessId(current, None) if current else 0
    mine = ctypes.windll.kernel32.GetCurrentThreadId()
    attached = bool(theirs) and theirs != mine and bool(user.AttachThreadInput(mine, theirs, True))
    try:
        user.SetForegroundWindow(hwnd)
    finally:
        if attached:
            user.AttachThreadInput(mine, theirs, False)
    return user.GetForegroundWindow() == hwnd


def _force_foreground(hwnd: int) -> bool:
    """SetForegroundWindow, joined to the current foreground thread's input first.

    A background process is normally refused (live: F2 for rename never reached Explorer);
    sharing the foreground thread's input state for the call is the documented way through.
    """
    user = ctypes.windll.user32
    if user.SetForegroundWindow(hwnd) and user.GetForegroundWindow() == hwnd:
        return True
    current = user.GetForegroundWindow()
    theirs = user.GetWindowThreadProcessId(current, None) if current else 0
    mine = ctypes.windll.kernel32.GetCurrentThreadId()
    attached = bool(theirs) and theirs != mine and bool(user.AttachThreadInput(mine, theirs, True))
    try:
        user.BringWindowToTop(hwnd)
        user.SetForegroundWindow(hwnd)
    finally:
        if attached:
            user.AttachThreadInput(mine, theirs, False)
    if user.GetForegroundWindow() == hwnd:
        return True
    # Windows lets a process take the foreground when it sent the last input event. Live:
    # with a UWP app (Calculator) in front, attaching was not enough. F24 is a key no app
    # here uses, so the tap changes nothing but the foreground lock.
    user.keybd_event(0x87, 0, 0, 0)
    user.keybd_event(0x87, 0, 2, 0)
    user.SetForegroundWindow(hwnd)
    if user.GetForegroundWindow() == hwnd:
        return True
    # Last resort. Live night suite: an invisible "GameInputServiceWindow" held the
    # foreground and refused every call above (and SwitchToThisWindow); a window restored
    # from minimized is activated by the shell itself.
    if user.IsWindowVisible(hwnd):
        user.ShowWindow(hwnd, 6)                 # SW_MINIMIZE
        time.sleep(0.15)
        user.ShowWindow(hwnd, 9)                 # SW_RESTORE
        for _ in range(10):
            time.sleep(0.04)
            if user.GetForegroundWindow() == hwnd:
                return True
    return user.GetForegroundWindow() == hwnd


def ensure_foreground(hwnd: int, tries: int = 3) -> bool:
    """Bring a window to the front and make it active, checked and retried.

    Live: when the user was typing in another window, Windows refused activation and the
    test window sat grey behind it. Raise it to the top of the z-order even if activation
    is still refused, so it is at least visible to the video.
    """
    user = ctypes.windll.user32
    for _ in range(tries):
        if _force_foreground(hwnd):
            return True
        time.sleep(0.1)
    flags = 0x0001 | 0x0002 | 0x0040                       # NOSIZE | NOMOVE | SHOWWINDOW
    user.SetWindowPos(hwnd, -1, 0, 0, 0, 0, flags)          # HWND_TOPMOST
    user.SetWindowPos(hwnd, -2, 0, 0, 0, 0, flags)          # HWND_NOTOPMOST: on top, not pinned
    return _force_foreground(hwnd)


def focus_main_content(root: int) -> bool:
    """If the app's window frame itself has focus (Chrome: keys then go nowhere), give it
    to the page: the first Document inside the window."""
    import comtypes
    import comtypes.client
    import win32gui
    if win32gui.GetForegroundWindow() != root:
        return False
    comtypes.CoInitialize()
    try:
        lib = comtypes.client.GetModule("UIAutomationCore.dll")
        auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
        el = auto.GetFocusedElement()
        if el and el.CurrentControlType not in (50033, 50032):          # pane / window
            return False
        top = auto.ElementFromHandle(root)
        doc = top.FindFirst(4, auto.CreatePropertyCondition(30003, 50030)) if top else None
        if doc and not doc.CurrentIsOffscreen and win32gui.GetForegroundWindow() == root:
            doc.SetFocus()
            return True
    except Exception:
        return False
    finally:
        comtypes.CoUninitialize()
    return False


FILE_WINDOW_CLASSES = {"CabinetWClass", "ExploreWClass", "Progman", "WorkerW", "#32770"}


def file_delete_chord(combo: str) -> bool:
    parts = {k.strip().casefold() for k in combo.split("+")}
    return bool(parts & {"del", "delete"} or ("d" in parts and parts & {"ctrl", "control"}))


def delete_key_safe(hwnd: int | None = None) -> bool:
    """Delete is allowed outside file windows. Live (Excalidraw, twice): with Delete refused
    the model could not remove one stray arrow, spiralled for 20+ calls and cleared the
    canvas. In Explorer, the desktop or a file dialog it would delete files: still refused."""
    try:
        import win32gui
        h = hwnd or win32gui.GetForegroundWindow()
        cls = win32gui.GetClassName(win32gui.GetAncestor(h, 2)) if h else ""
        return bool(cls) and cls not in FILE_WINDOW_CLASSES
    except Exception:
        return False


def _send_vk_state(vk: int, *, down: bool) -> int:
    import ctypes

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", ctypes.c_ushort), ("wScan", ctypes.c_ushort), ("dwFlags", ctypes.c_ulong),
                    ("time", ctypes.c_ulong), ("dwExtraInfo", ctypes.c_size_t)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", ctypes.c_ulong), ("ki", KEYBDINPUT), ("padding", ctypes.c_byte * 8)]
    packet = (INPUT * 1)(INPUT(1, KEYBDINPUT(vk, 0, 0 if down else 2, 0, 0)))
    return ctypes.windll.user32.SendInput(1, packet, ctypes.sizeof(INPUT))


def _send_vk(vk: int, *, extended: bool = False) -> int:
    import ctypes

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", ctypes.c_ushort), ("wScan", ctypes.c_ushort), ("dwFlags", ctypes.c_ulong),
                    ("time", ctypes.c_ulong), ("dwExtraInfo", ctypes.c_size_t)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", ctypes.c_ulong), ("ki", KEYBDINPUT), ("padding", ctypes.c_byte * 8)]
    flag = 1 if extended else 0
    packet = (INPUT * 2)(INPUT(1, KEYBDINPUT(vk, 0, flag, 0, 0)), INPUT(1, KEYBDINPUT(vk, 0, flag | 2, 0, 0)))
    return ctypes.windll.user32.SendInput(2, packet, ctypes.sizeof(INPUT))


# Numpad keys and the rest of the F row (12-19 Blender: 'numpad_1' was typed as text). Behind
# SLIP_NUMPAD_KEYS (default on).
_EXTRA_VKS: dict[str, int] = ({**{f"numpad{n}": 0x60 + n for n in range(10)},
                               "numpadmultiply": 0x6A, "numpadplus": 0x6B, "numpadminus": 0x6D,
                               "numpaddecimal": 0x6E, "numpaddivide": 0x6F, "insert": 0x2D,
                               **{f"f{n}": 0x6F + n for n in range(13, 25)}}
                              if __import__("os").environ.get("SLIP_NUMPAD_KEYS", "1") != "0" else {})


def _combo_vks(combo: str) -> list[int]:
    from desktop import KEYS
    keys_map = {**KEYS, **{f"f{n}": 0x6F + n for n in range(1, 13)},
                "escape": 27, "pageup": 33, "pagedown": 34, "page_up": 33, "page_down": 34, "pgup": 33,
                "pgdn": 34, "return": 13, "space": 0x20, "spacebar": 0x20,
                "plus": 0xBB, "equal": 0xBB, "minus": 0xBD, **_EXTRA_VKS}
    out = []
    for k in (k.strip().lower() for k in combo.split("+") if k.strip()):
        if k in keys_map:
            out.append(keys_map[k])
        elif len(k) == 1 and k.isalnum():
            out.append(ord(k.upper()))
        else:
            return []
    return out


def _send_vk_text(text: str) -> int:
    """Type text as real key presses on the user's keyboard layout (VkKeyScanW), for apps that
    ignore Unicode (VK_PACKET) input. Returns 0 (sends nothing) if any character has no key."""
    import ctypes
    user = ctypes.windll.user32
    plan: list[tuple[int, int]] = []
    for ch in text:
        if ch == "\n":
            plan.append((0x0D, 0))
            continue
        code = user.VkKeyScanW(ord(ch))
        if code == -1 or code & 0xFF == 0xFF:
            return 0
        vk, shift = code & 0xFF, (code >> 8) & 0xFF
        if shift & ~1:                          # needs Ctrl/Alt (AltGr): leave it to Unicode typing
            return 0
        plan.append((vk, shift & 1))

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", ctypes.c_ushort), ("wScan", ctypes.c_ushort), ("dwFlags", ctypes.c_ulong),
                    ("time", ctypes.c_ulong), ("dwExtraInfo", ctypes.c_size_t)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", ctypes.c_ulong), ("ki", KEYBDINPUT), ("padding", ctypes.c_byte * 8)]
    items = []
    for vk, shift in plan:
        sc = user.MapVirtualKeyW(vk, 0)
        if shift:
            items.append(INPUT(1, KEYBDINPUT(0x10, user.MapVirtualKeyW(0x10, 0), 0, 0, 0)))
        items += [INPUT(1, KEYBDINPUT(vk, sc, 0, 0, 0)), INPUT(1, KEYBDINPUT(vk, sc, 2, 0, 0))]
        if shift:
            items.append(INPUT(1, KEYBDINPUT(0x10, user.MapVirtualKeyW(0x10, 0), 2, 0, 0)))
    packet = (INPUT * len(items))(*items)
    return user.SendInput(len(items), packet, ctypes.sizeof(INPUT))


def _send_key_combo(combo: str) -> int:
    import ctypes
    from desktop import KEYS
    KEYS = {**KEYS, **{f"f{n}": 0x6F + n for n in range(1, 13)}}   # F1-F12 (F2 = rename)
    # Names the model uses (live: "escape" was rejected and ended a step). Delete is
    # deliberately absent: deleting stays behind the approval check.
    KEYS.update({"escape": 27, "pageup": 33, "pagedown": 34, "page_up": 33, "page_down": 34,
                 "pgup": 33, "pgdn": 34, "return": 13,
                 "plus": 0xBB, "equal": 0xBB, "minus": 0xBD})          # zoom (instant commands)
    KEYS.update(_EXTRA_VKS)

    keys = [k.strip().lower() for k in combo.split("+") if k.strip()]
    if not keys or any(k not in KEYS for k in keys):
        return 0

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", ctypes.c_ushort), ("wScan", ctypes.c_ushort), ("dwFlags", ctypes.c_ulong),
                    ("time", ctypes.c_ulong), ("dwExtraInfo", ctypes.c_size_t)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", ctypes.c_ulong), ("ki", KEYBDINPUT), ("padding", ctypes.c_byte * 8)]

    ext = {"left", "right", "up", "down", "home", "end", "pageup", "pagedown", "page_up", "page_down", "pgup", "pgdn"}
    sc = lambda k: ctypes.windll.user32.MapVirtualKeyW(KEYS[k], 0)   # pages read event.code from it
    items = [INPUT(1, KEYBDINPUT(KEYS[k], sc(k), 1 if k in ext else 0, 0, 0)) for k in keys]
    items += [INPUT(1, KEYBDINPUT(KEYS[k], sc(k), (1 if k in ext else 0) | 2, 0, 0)) for k in reversed(keys)]
    packet = (INPUT * len(items))(*items)
    return ctypes.windll.user32.SendInput(len(packet), packet, ctypes.sizeof(INPUT))


def primary_bounds(desk: DeskLike) -> Rect:
    """Half-open primary-screen LTRB covered by ``desk.frame()``."""
    m = desk.monitor
    left, top = int(m["left"]), int(m["top"])
    return (left, top, left + int(m["width"]), top + int(m["height"]))


def _area(rect: Rect) -> int:
    return max(0, rect[2] - rect[0]) * max(0, rect[3] - rect[1])


def _clamp(rect: Rect, bounds: Rect) -> Rect | None:
    clamped = (max(rect[0], bounds[0]), max(rect[1], bounds[1]),
               min(rect[2], bounds[2]), min(rect[3], bounds[3]))
    return clamped if _area(clamped) > 0 else None


def _inflate(rect: Rect, px: int) -> Rect:
    return (rect[0] - px, rect[1] - px, rect[2] + px, rect[3] + px)


SYMBOL_WORDS = {
    "0": "zero", "1": "one", "2": "two", "3": "three", "4": "four", "5": "five", "6": "six",
    "7": "seven", "8": "eight", "9": "nine", "+": "plus", "-": "minus", "−": "minus",
    "=": "equals", "×": "multiply", "*": "multiply", "x": "multiply", "÷": "divide", "/": "divide",
    ".": "decimal", "%": "percent",
}
FILLER = {"the", "button", "btn", "key", "icon", "a", "an"}


def _words(text: str) -> list[str]:
    text = re.sub(r"(?<=[a-z])(?=[A-Z0-9])|(?<=[0-9])(?=[A-Za-z])", " ", text)   # num3Button -> num 3 Button
    return [w for w in re.split(r"[^a-z0-9]+", text.lower()) if w and w not in FILLER]


def label_matches(label: str, names: Sequence[str]) -> bool:
    """Does the model's target label name the UI Automation element found at the point?

    Matches whole words against the element's Name and AutomationId (camelCase split),
    with digit and operator words ("3" == "Three", "+" == "Plus"). Never partial words.
    """
    raw = label.strip()
    # The control list shows roles ("Item:notes", "Button: Save"): match the name part.
    head, sep, tail = raw.partition(":")
    if sep and tail.strip() and len(head) <= 14 and head.replace(" ", "").isalpha():
        raw = tail.strip()
    wanted = _words(raw)
    if raw in SYMBOL_WORDS:
        wanted = [raw if raw.isdigit() else SYMBOL_WORDS[raw]]
    if not wanted:
        return False
    alternatives = [wanted]
    if len(wanted) == 1 and wanted[0] in SYMBOL_WORDS:
        alternatives.append([SYMBOL_WORDS[wanted[0]]])
    for name in names:
        have = _words(name)
        for alt in alternatives:
            n = len(alt)
            if any(have[i:i + n] == alt for i in range(len(have) - n + 1)):
                return True
    return False


def uia_names_at(point: Point) -> tuple[str, ...] | None:
    """Name and AutomationId of the UIA element at a screen point and its parent.

    None when UI Automation has nothing there (canvas, failure): the caller cannot verify.
    """
    try:
        import comtypes.client
        from ctypes import wintypes
        lib = comtypes.client.GetModule("UIAutomationCore.dll")
        auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
        element = auto.ElementFromPoint(wintypes.POINT(int(point[0]), int(point[1])))
    except Exception:
        return None
    # The element's own names only. A parent's name counts only when the element has
    # none (an unnamed glyph inside a button): live, label "Tools" (the toolbar group)
    # validated a click that landed on the Color picker button inside it.
    def own(el) -> list[str]:
        return [v.strip() for v in (plain_name(el.CurrentName), el.CurrentAutomationId) if v and v.strip()]
    names = own(element) if element else []
    if element and not names:
        try:
            parent = auto.ControlViewWalker.GetParentElement(element)
            names = own(parent) if parent else []
        except Exception:
            names = []
    return tuple(names) or None


REPROMPT_REASONS = {"unverified_no_label", "label_mismatch", "between_controls"}
REPROMPT_RADIUS_PX = 160

CONTAINER_TYPES = {50008, 50021, 50023, 50025, 50026, 50028, 50033, 50036, 50018, 50010}  # list, toolbar, tree, custom, group, datagrid, pane, table, tab, menubar


def uia_gap_at(point: Point) -> bool | None:
    """True when the point hits a container that holds named controls (a gap between them).

    A click there names no control, whatever label the model gave (live: label "Colors"
    on the palette list). Containers with no named children, like Paint's canvas, are
    not gaps. None when UI Automation cannot tell.
    """
    try:
        import comtypes.client
        from ctypes import wintypes
        lib = comtypes.client.GetModule("UIAutomationCore.dll")
        auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
        element = auto.ElementFromPoint(wintypes.POINT(int(point[0]), int(point[1])))
        if not element or element.CurrentControlType not in CONTAINER_TYPES:
            return False
        kids = element.FindAll(2, auto.CreateTrueCondition())       # TreeScope_Children
        return any(kids.GetElement(i).CurrentName for i in range(kids.Length))
    except Exception:
        return None


def approach_zone(region: Rect, cursor: Point | None, bounds: Rect, *, margin_px: int = 260) -> Rect:
    """Where the pointer move itself may repaint: around the target AND where the pointer leaves.

    Hover-in glow lights the target's neighbours; hover-out fades the glow around the
    old pointer position. Measured live on Calculator (Fluent reveal): repaints reached
    120-250 px from the pointer, hence the 260 px default. The zone is the bounding box
    of both, clamped to the display. It only excuses dirty rects for the ~150 ms move
    and settle; new windows, focus changes and physical input still refuse, and the
    evidence region after the click stays strict.
    """
    grow = max(region[2] - region[0], region[3] - region[1], margin_px)
    zone = _inflate(region, grow)
    if cursor is not None and bounds[0] <= cursor[0] < bounds[2] and bounds[1] <= cursor[1] < bounds[3]:
        start = _inflate((cursor[0], cursor[1], cursor[0] + 1, cursor[1] + 1), margin_px)
        zone = (min(zone[0], start[0]), min(zone[1], start[1]), max(zone[2], start[2]), max(zone[3], start[3]))
    return _clamp(zone, bounds) or region


def evidence_region(
    point: Point,
    bounds: Rect,
    expected: Rect | None = None,
    *,
    pad_px: int = 48,
    max_area_fraction: float = 0.6,
) -> Rect | None:
    """Pick the dirty-rect region that counts as proof the click worked.

    Prefer the model's ``expected_change_rect`` when it is a localized prediction
    inside the captured bounds. A region covering most of the screen is not a
    prediction (any animation would fake evidence), and an unlocalized box that
    misses the capture is useless; both fall back to a pad around the point.
    """
    local = _clamp((point[0] - pad_px, point[1] - pad_px,
                    point[0] + pad_px, point[1] + pad_px), bounds)
    if local is None:
        return None
    if expected is not None:
        # Tolerance for 0..1000 -> screen rounding and small model boxes.
        tolerant = _clamp(_inflate(expected, max(4, pad_px // 6)), bounds)
        if tolerant is not None:
            limit = max(0.0, min(1.0, max_area_fraction)) * _area(bounds)
            if _area(tolerant) <= limit:
                return tolerant
    return local


class SceneFeed:
    """Thread-safe handoff: SceneBus callbacks append, the deciding thread syncs.

    ``LivePerceptionPipeline.apply_event`` mutates lists and is not thread-safe.
    The DXGI/WinEvent threads only append here; ``sync()`` applies queued events
    on the thread that is about to call ``pipeline.decide``.
    """

    def __init__(self, pipeline: LivePerceptionPipeline, *, maxlen: int = 1024) -> None:
        self.pipeline = pipeline
        self._events: deque[SceneEvent] = deque(maxlen=maxlen)
        self._lock = threading.Lock()
        self._dropped = 0

    def __call__(self, event: SceneEvent) -> None:
        with self._lock:
            if len(self._events) == self._events.maxlen:
                self._dropped += 1
            self._events.append(event)

    def sync(self) -> int:
        with self._lock:
            events = list(self._events)
            self._events.clear()
        for event in events:
            self.pipeline.apply_event(event)
        return len(events)

    @property
    def dropped(self) -> int:
        with self._lock:
            return self._dropped


@dataclass(frozen=True, slots=True)
class ActOutcome:
    """One instruction's result: abstain/preview, or an executor StepResult."""

    decision: Decision
    result: StepResult | None
    point: Point | None
    reason: str

    @property
    def status(self) -> str:
        return self.result.status if self.result is not None else self.reason


def resolve_label_only(label: str | None, candidates: Sequence[ControlCandidate]) -> Point | None:
    """Centre of the ONE enabled UIA control named label, else None (never guesses)."""
    if not label:
        return None
    matches = _label_candidates(label, candidates)
    return matches[0].center if len(matches) == 1 else None


def _label_candidates(label: str, candidates: Sequence[ControlCandidate]) -> list[ControlCandidate]:
    """Enabled controls named label; an exact full-name match beats word matches ("Red" vs "Dark red")."""
    enabled = [c for c in candidates if c.enabled]
    want = " ".join(_words(label))
    exact = [c for c in enabled if want and " ".join(_words(c.label)) == want]
    return exact or [c for c in enabled if label_matches(label, (c.label,))]


def snap_uia_candidate(
    point: Point,
    label: str | None,
    candidates: Sequence[ControlCandidate],
    *,
    proximity_px: int = 48,
) -> Point:
    """Snap a coarse point (e.g. from MEDIA_RESOLUTION_MEDIUM) to a unique UIA control.

    Uses `label_matches` (so '8' matches 'Eight'/'num8Button', '+' matches 'Plus').
    Refuses to guess on ambiguous controls: returns `point` unchanged so `_label_refusal`
    fails closed.
    """
    if not label or not candidates:
        return point
    matches = _label_candidates(label, candidates)
    if len(matches) == 1:
        # Snap corrects a near miss, it does not move the action somewhere else: live, a
        # canvas drag labelled "Pencil" (the tool in use) snapped ~300 px onto the button.
        c = matches[0]
        reach = max(proximity_px, (c.bounds[2] - c.bounds[0]), (c.bounds[3] - c.bounds[1]))
        near = (c.bounds[0] - reach <= point[0] < c.bounds[2] + reach
                and c.bounds[1] - reach <= point[1] < c.bounds[3] + reach)
        return c.center if near else point
    if len(matches) > 1:
        def _dist(c: ControlCandidate) -> float:
            cx, cy = c.center
            return ((cx - point[0]) ** 2 + (cy - point[1]) ** 2) ** 0.5
        ranked = sorted(matches, key=_dist)
        d0, d1 = _dist(ranked[0]), _dist(ranked[1])
        if d0 <= proximity_px and (d1 == 0 or d0 <= d1 * 0.5):
            return ranked[0].center
    return point


class V2Runtime:
    """One Live session + SceneBus + pipeline + executor over a real desktop."""

    def __init__(
        self,
        session: Any,
        desk: DeskLike,
        *,
        arm: str = "change_crop_overview",
        bus: SceneBus | None = None,
        pipeline: LivePerceptionPipeline | None = None,
        root_provider: Callable[[], int | None] | None = None,
        scope_provider: Callable[[], Rect | None] | None = None,
        uia_candidates_provider: Callable[[Observation], Sequence[ControlCandidate]] | None = None,
        snap_uia: bool = True,
        pad_px: int = 48,
        quiet_before_observe_ms: float = 150.0,
        quiet_ceiling_ms: float = 500.0,
        evidence_timeout_ms: float = 1000.0,
        approach_settle_ms: float = 150.0,
        approach_ceiling_ms: float = 400.0,
        verify_labels: bool = True,
    ) -> None:
        self.desk = desk
        self.bus = bus or SceneBus()
        self.pipeline = pipeline or LivePerceptionPipeline(
            transport=GeminiLiveTransport(session, ack_tool_calls=True),
            arm=arm,  # type: ignore[arg-type]
        )
        if isinstance(self.pipeline.transport, GeminiLiveTransport) and self.pipeline.transport.on_trailing_tokens is None:
            self.pipeline.transport.on_trailing_tokens = self.pipeline.meter.record
        self.feed = SceneFeed(self.pipeline)
        self.bus.subscribe(self.feed)
        self.executor = Executor(self.bus)
        self.root_provider = root_provider
        self.scope_provider = scope_provider
        self.snap_uia = bool(snap_uia)
        self.uia_candidates_provider = uia_candidates_provider or (
            build_uia_candidate_provider(root_provider) if (snap_uia and root_provider is not None) else None
        )
        self.pad_px = int(pad_px)
        self.quiet_before_observe_ms = float(quiet_before_observe_ms)
        self.quiet_ceiling_ms = float(quiet_ceiling_ms)
        self.evidence_timeout_ms = float(evidence_timeout_ms)
        self.approach_settle_ms = float(approach_settle_ms)
        self.approach_ceiling_ms = float(approach_ceiling_ms)
        self.verify_labels = bool(verify_labels)

    async def observe(self, instruction: str) -> tuple[Observation, Stamp]:
        # Typing the command itself is physical input. Let the console keystrokes
        # go quiet before stamping, or step 1 is refused by our own Enter key.
        if self.quiet_before_observe_ms > 0:
            await asyncio.to_thread(self.bus.wait_settled, self.quiet_before_observe_ms,
                                    self.quiet_ceiling_ms)
        self.feed.sync()
        stamp = self.bus.stamp()
        bounds = primary_bounds(self.desk)
        jpeg = await asyncio.to_thread(self.desk.frame)
        return Observation(
            timestamp_ns=self.bus.clock(),
            scene_id=stamp.scene_id,
            intent_id=stamp.intent_id,
            bounds=bounds,
            jpeg=jpeg,
            instruction=instruction,
        ), stamp

    def _desk_input(self, op: str, local_point: Point) -> dict[str, Any]:
        if not self.desk.execute:
            raise RuntimeError("preview only: input not dispatched")
        result = self.desk.run([f"{op} {local_point[0]} {local_point[1]}"])
        if result.get("error"):
            raise RuntimeError(str(result["error"]))
        if result.get("preview"):
            raise RuntimeError("preview only: input not dispatched")
        return result

    def _click_step(
        self,
        point: Point,
        stamp: Stamp,
        region: Rect,
        *,
        scene_id: int,
        intent_id: int,
    ) -> Step:
        m = self.desk.monitor
        local = (int(point[0] - m["left"]), int(point[1] - m["top"]))
        root = self.root_provider() if self.root_provider is not None else None
        return Step(
            name=f"v2_click_{scene_id}_{intent_id}",
            action=lambda: self._desk_input("clickpx", local),
            approach=lambda: self._desk_input("movepx", local),
            stamp=stamp,
            expected_region=region,
            approach_region=self._approach_zone(region, primary_bounds(self.desk)),
            root=root,
            require_capture=True,
            evidence_timeout_ms=self.evidence_timeout_ms,
            approach_settle_ms=self.approach_settle_ms,
            approach_ceiling_ms=self.approach_ceiling_ms,
        )

    async def _reprompt_by_name(self, point: Point, reason: str,
                                candidates: Sequence[ControlCandidate]) -> tuple[Point, str] | None:
        reprompt = getattr(getattr(self.pipeline, "transport", None), "reprompt_nearby_labels", None)
        if reprompt is None:
            return None

        def dist(c: ControlCandidate) -> float:
            return ((c.center[0] - point[0]) ** 2 + (c.center[1] - point[1]) ** 2) ** 0.5
        nearby = [c for c in sorted(candidates, key=dist) if c.enabled and dist(c) <= REPROMPT_RADIUS_PX][:10]
        if not nearby:
            return None
        try:
            intent = await reprompt([c.label for c in nearby], reason=reason)
        except Exception:
            return None
        label = getattr(intent, "target_label", None)
        chosen = resolve_label_only(label, nearby)
        return (chosen, label) if chosen is not None and label else None

    def _label_refusal(self, point: Point, label: str | None) -> str | None:
        """Refuse a click whose point is a UIA element other than the one the model named.

        No UIA element at the point (canvas apps) cannot be checked here and passes through.
        """
        if not self.verify_labels:
            return None
        gap_at = getattr(self.desk, "gap_at", None)
        if callable(gap_at) and gap_at(point):
            return "between_controls"
        names_at = getattr(self.desk, "names_at", None)
        names = names_at(point) if callable(names_at) else None
        if not names:
            return None
        if not label:
            if os.environ.get("SLIP_RESOLVE", "1") != "0":
                return None              # resolve, don't refuse: the model pointed at it
            return "unverified_no_label"
        if not label_matches(label, names):
            return "label_mismatch"
        return None

    def _approach_zone(self, region: Rect, bounds: Rect) -> Rect:
        """Physical pointer: target plus departure glow. Virtual pointer: the whole target window.

        A virtual move is a posted mouse message, and apps may repaint anywhere in their own
        window on it (Paint repaints its whole canvas, measured live). New windows, focus
        changes and physical input still refuse during the approach; post-click evidence
        stays strict.
        """
        zone = approach_zone(region, self._cursor(), bounds)
        if getattr(self.desk, "virtual_pointer", False) and self.scope_provider is not None:
            window = self.scope_provider()
            if window is not None:
                zone = (min(zone[0], window[0]), min(zone[1], window[1]),
                        max(zone[2], window[2]), max(zone[3], window[3]))
                zone = _clamp(zone, bounds) or zone
        return zone

    def _cursor(self) -> Point | None:
        cursor = getattr(self.desk, "cursor", None)
        return cursor() if callable(cursor) else None

    async def act_once(self, instruction: str) -> ActOutcome:
        """Observe, decide, and at most one evidence-gated click.

        With a ``scope_provider``, unrelated windows' dirty rects are ignored for
        this whole act (quiet wait, decide, dispatch, evidence) and the packaged
        frame is scoped to the target window, so a small target is not lost in a
        whole-screen overview. Scope is cleared afterwards so surprises return.
        """
        if self.scope_provider is None:
            return await self._act_once(instruction)
        scope = self.scope_provider()
        self.bus.scope(scope)
        self.pipeline.set_window_scope(scope)
        try:
            return await self._act_once(instruction)
        finally:
            self.bus.scope(None)
            self.pipeline.set_window_scope(None)

    def _desk_cmds(self, commands: Sequence[str], root: int | None = None) -> dict[str, Any]:
        if not self.desk.execute:
            raise RuntimeError("preview only: input not dispatched")
        if hasattr(self.desk, "target_root"):
            self.desk.target_root = root
        try:
            result = self.desk.run(list(commands))
        finally:
            if hasattr(self.desk, "target_root"):
                self.desk.target_root = None
        if result.get("error"):
            raise RuntimeError(str(result["error"]))
        if result.get("preview"):
            raise RuntimeError("preview only: input not dispatched")
        return result

    def _spec_to_step(
        self,
        spec: ActionSpec,
        stamp: Stamp,
        bounds: Rect,
        *,
        scene_id: int,
        intent_id: int,
        index: int = 0,
    ) -> tuple[Step | None, str | None]:
        m = self.desk.monitor
        ml, mt = int(m["left"]), int(m["top"])
        root = self.root_provider() if self.root_provider is not None else None

        if spec.op in ("click", "double", "right"):
            if spec.point is None:
                return None, "no_target"
            region = evidence_region(spec.point, bounds, spec.expected_change_rect, pad_px=self.pad_px)
            if region is None:
                return None, "point_outside_bounds"
            refusal = self._label_refusal(spec.point, spec.target_label)
            if refusal is not None:
                return None, refusal
            local = (int(spec.point[0] - ml), int(spec.point[1] - mt))
            op_cmd = {"click": "clickpx", "double": "doublepx", "right": "rightpx"}[spec.op]
            # Which text field this click means to put the cursor in (checked before typing).
            lab = spec.target_label or ""
            field = lab.split(":", 1)[1].strip() if lab.lower().startswith(("edit:", "cmb:")) else None

            def _click(c=op_cmd, p=local, f=field):
                self.desk.expect_field = f
                return self._desk_input(c, p)
            return Step(
                name=f"v2_{spec.op}_{scene_id}_{intent_id}_{index}",
                action=_click,
                approach=lambda p=local: self._desk_input("movepx", p),
                stamp=stamp,
                expected_region=region,
                approach_region=self._approach_zone(region, bounds),
                root=root,
                require_capture=True,
                evidence_timeout_ms=self.evidence_timeout_ms,
                approach_settle_ms=self.approach_settle_ms,
                approach_ceiling_ms=self.approach_ceiling_ms,
            ), None

        if spec.op == "drag":
            if spec.point is None or spec.end_point is None:
                return None, "no_target"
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
                name=f"v2_drag_{scene_id}_{intent_id}_{index}",
                action=lambda r=root: self._desk_cmds([f"dragpx {l1[0]} {l1[1]} {l2[0]} {l2[1]}"], root=r),
                stamp=stamp,
                expected_region=region,
                root=root,
                require_capture=True,
                evidence_timeout_ms=self.evidence_timeout_ms,
            ), None

        if spec.op == "type" and spec.text:
            region = (_clamp(spec.expected_change_rect, bounds) if spec.expected_change_rect
                      else _window_region(root, bounds))
            return Step(
                name=f"v2_type_{scene_id}_{intent_id}_{index}",
                action=lambda t=spec.text, r=root: self._desk_cmds([f"type {t}"], root=r),
                stamp=stamp,
                expected_region=region,
                root=root,
                require_capture=True,
                evidence_timeout_ms=self.evidence_timeout_ms,
            ), None

        if spec.op == "key" and spec.keys:
            region = (_clamp(spec.expected_change_rect, bounds) if spec.expected_change_rect
                      else _window_region(root, bounds))
            confirm = None
            action = lambda k=spec.keys, r=root: self._desk_cmds([f"key {k}"], root=r)
            if spec.keys.lower().replace(" ", "") in ("ctrl+c", "ctrl+x", "ctrl+insert", "control+c", "control+x"):
                # Copy changes nothing on screen: held-out explorer-copy (night 12-16) stopped at
                # Ctrl+C as "no_evidence" and Ctrl+V never ran. The clipboard changing is the proof.
                import ctypes
                seq = ctypes.windll.user32.GetClipboardSequenceNumber
                box = {}

                def action(k=spec.keys, r=root, box=box):
                    box["before"] = seq()
                    return self._desk_cmds([f"key {k}"], root=r)

                def confirm(box=box):
                    return seq() != box.get("before", seq())
            return Step(
                name=f"v2_key_{scene_id}_{intent_id}_{index}",
                action=action,
                stamp=stamp,
                expected_region=region,
                root=root,
                require_capture=True,
                evidence_timeout_ms=self.evidence_timeout_ms,
                confirm=confirm,
            ), None

        if spec.op == "scroll" and spec.scroll_delta:
            cmds: list[str] = []
            if spec.point is not None:
                cmds.append(f"movepx {int(spec.point[0] - ml)} {int(spec.point[1] - mt)}")
            cmds.append(f"scroll {spec.scroll_delta}")
            region = _clamp(spec.expected_change_rect, bounds) if spec.expected_change_rect else bounds
            return Step(
                name=f"v2_scroll_{scene_id}_{intent_id}_{index}",
                action=lambda c=cmds: self._desk_cmds(c),
                stamp=stamp,
                expected_region=region,
                root=root,
                require_capture=True,
                evidence_timeout_ms=self.evidence_timeout_ms,
            ), None

        return None, "unsupported_action"

    async def act_batch(self, instruction: str) -> tuple[Decision, list[StepResult], str]:
        """Observe, decide, and execute 1-4 ActionSpecs via Executor.arun_queue."""
        obs, stamp = await self.observe(instruction)
        decision = await self.pipeline.decide(obs)
        actions = getattr(self.pipeline.transport, "last_actions", ()) or ()
        if not actions:
            if decision.point is None:
                return decision, [], self.pipeline.last_reason or "abstain"
            intent = getattr(self.pipeline, "last_intent", None)
            actions = (
                ActionSpec(
                    op="click",
                    point=decision.point,
                    target_label=getattr(intent, "target_label", None),
                    expected_change_rect=getattr(intent, "expected_change_rect", None),
                    commit_barrier=bool(getattr(intent, "commit_barrier", False)),
                ),
            )

        steps: list[Step] = []
        for idx, spec in enumerate(actions):
            if spec.commit_barrier:
                return decision, [], "commit_barrier_unauthorized"
            step, refusal = self._spec_to_step(
                spec, stamp, obs.bounds, scene_id=obs.scene_id, intent_id=obs.intent_id, index=idx
            )
            if refusal is not None or step is None:
                return decision, [], refusal or "refused"
            steps.append(step)

        if not self.desk.execute:
            return decision, [], "preview"

        results = await self.executor.arun_queue(steps)
        final_reason = results[-1].reason if results else "empty"
        return decision, results, final_reason

    async def _act_once(self, instruction: str) -> ActOutcome:
        obs, stamp = await self.observe(instruction)
        decision = await self.pipeline.decide(obs)
        actions = getattr(self.pipeline.transport, "last_actions", ()) or ()

        # Handle non-click single actions (type/key/scroll/drag/double/right) cleanly
        # The pipeline also fills decision.point for drags (live: a canvas drag took the click
        # path and was refused for having no label), so route by op, not by point.
        if len(actions) == 1 and actions[0].op != "click":
            spec = actions[0]
            step, refusal = self._spec_to_step(
                spec, stamp, obs.bounds, scene_id=obs.scene_id, intent_id=obs.intent_id
            )
            if refusal is not None or step is None:
                return ActOutcome(decision, None, spec.point, refusal or "refused")
            if not self.desk.execute:
                return ActOutcome(decision, None, spec.point, "preview")
            result = await self.executor.aexecute(step)
            return ActOutcome(decision, result, spec.point, result.reason)

        intent = getattr(self.pipeline, "last_intent", None)
        label = getattr(intent, "target_label", None)
        candidates = (self.uia_candidates_provider(obs)
                      if self.snap_uia and self.uia_candidates_provider is not None else ())
        point = decision.point
        if point is None:
            # Label-only act ("click Pencil" with no coordinates): exactly one enabled UIA
            # control with that name is a better target than any guessed point.
            point = resolve_label_only(label, candidates)
            if point is None:
                return ActOutcome(decision, None, None, self.pipeline.last_reason or "abstain")
        elif candidates:
            point = snap_uia_candidate(point, label, candidates)
        expected = getattr(intent, "expected_change_rect", None)
        region = evidence_region(point, obs.bounds, expected, pad_px=self.pad_px)
        if region is None:
            return ActOutcome(decision, None, point, "point_outside_bounds")
        refusal = self._label_refusal(point, label)
        if refusal in REPROMPT_REASONS and candidates:
            # One text-only retry: name the controls around the point, let the model pick
            # one by name, and resolve that name to exactly one nearby UIA control.
            retry = await self._reprompt_by_name(point, refusal, candidates)
            if retry is not None:
                point, label = retry
                region = evidence_region(point, obs.bounds, None, pad_px=self.pad_px)
                refusal = ("point_outside_bounds" if region is None
                           else self._label_refusal(point, label))
        if refusal is not None:
            return ActOutcome(decision, None, point, refusal)
        if not self.desk.execute:
            return ActOutcome(decision, None, point, "preview")

        result = await self.executor.aexecute(
            self._click_step(point, stamp, region, scene_id=obs.scene_id, intent_id=obs.intent_id)
        )
        return ActOutcome(decision, result, point, result.reason)


def _popup_element_at(pop: int, pt: tuple[int, int]):
    """The smallest named element of popup window `pop` containing pt (UIA, the popup's own tree,
    so it cannot look through the popup to the page beneath)."""
    import comtypes.client
    lib = comtypes.client.GetModule("UIAutomationCore.dll")
    auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
    found = auto.ElementFromHandle(pop).FindAll(4, auto.CreateTrueCondition())
    best, area = None, None
    for i in range(int(found.Length) if found else 0):
        el = found.GetElement(i)
        try:
            r = el.CurrentBoundingRectangle
            if not (r.left <= pt[0] < r.right and r.top <= pt[1] < r.bottom):
                continue
            a = (r.right - r.left) * (r.bottom - r.top)
            if a > 0 and (area is None or a < area):
                best, area = el, a
        except Exception:
            continue
    return best, lib


def _popup_entry_kind(pop: int, pt: tuple[int, int]) -> str | None:
    """'menu' when the point is on a menu entry (or inside one), else None (list options etc.)."""
    try:
        el, lib = _popup_element_at(pop, pt)
        walker = None
        for _ in range(4):
            if el is None:
                return None
            if int(el.CurrentControlType) == 50011:          # MenuItem
                return "menu"
            if int(el.CurrentControlType) in (50007, 50008):  # ListItem / List: a dropdown list
                return None
            if walker is None:
                import comtypes.client
                auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
                walker = auto.ControlViewWalker
            el = walker.GetParentElement(el)
    except Exception:
        return None
    return None


def _invoke_popup_entry(pop: int, pt: tuple[int, int]) -> bool:
    try:
        el, lib = _popup_element_at(pop, pt)
        import comtypes.client
        auto = comtypes.client.CreateObject(lib.CUIAutomation, interface=lib.IUIAutomation)
        walker = auto.ControlViewWalker
        for _ in range(4):
            if el is None:
                return False
            if int(el.CurrentControlType) == 50011:
                try:
                    pat = el.GetCurrentPattern(10000)              # Invoke
                    if pat:
                        pat.QueryInterface(lib.IUIAutomationInvokePattern).Invoke()
                        return True
                except Exception:
                    pass
                try:
                    pat = el.GetCurrentPattern(10005)              # ExpandCollapse (submenu)
                    if pat:
                        pat.QueryInterface(lib.IUIAutomationExpandCollapsePattern).Expand()
                        return True
                except Exception:
                    pass
                return False
            el = walker.GetParentElement(el)
    except Exception:
        return False
    return False
