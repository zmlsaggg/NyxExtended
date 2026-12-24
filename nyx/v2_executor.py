"""Interruptible executor: the only path from a queued step to real input.

A step is planned against a `Stamp` (scene + intent generations from
os_events.SceneBus) plus the screen region its dispatch is expected to change.
Immediately before dispatch the executor rechecks the generations and the
target identity through `SceneBus.check`; an ambiguous target or a failing
target check means refuse, never dispatch. After dispatch it advances only on
positive evidence: dirty rects inside the expected region, with the intent
generation still current (review #210: a scene change after dispatch is the
click's own consequence, e.g. a result display outside the evidence region
racing the evidence, so it must not negate a landed click; the NEXT step
rechecks the full stamp). Quiet, a timeout, or a missing expected region all
mean "take a fresh observation", never success.

Virtual pointer (Kryzern #252, review #259): a posted click or synthetic pen
stroke may land without repainting anything the evidence region can see. For
that path a step may carry `confirm`, a positive non-pixel check (UIA control
value or state, window title, control count). It is polled in slices while
the pixel window stays open, either signal advances, and a False or raising
`confirm` never advances: it is a positive check, not an absence check.

Hover hazard (review #122): moving the pointer onto a target triggers a hover
highlight repaint (and a fade after the click) inside the expected region.
That repaint is not proof the click landed, yet pixel evidence cannot tell
it from a real result. For pointer steps the caller therefore splits dispatch:
`approach` moves the pointer, the executor then waits for the region to go
quiet (or a short ceiling), rechecks the stamp, and only then opens the
evidence window and runs `action` (the click). Evidence seen before that
window never counts. Even so, a slow hover-out fade can leak past the ceiling:
hover-only fades yield `no_evidence`, so a click the app ignored reads as
observe, not advance. When a distinct signal exists (focus/selection change
via WinEvent, or an expected region excluding the hovered button itself),
prefer it over the button's own box.

Halting is `SceneBus.halt()` (speech onset, typed correction, F12, physical
mouse/key override): it bumps the intent generation, so every queued step
carrying an older stamp is refused at its pre-dispatch check and any step
already waiting for evidence ends as "halted" instead of advancing.

Lenient scene gate (Kryzern #293, review #294): a scene bump caused by a
paint outside the predicted region (hover glow, canvas repaint, animation
in an unrelated window) is the app reacting, not a surprise. A step may set
`strict_scene=False` to keep the intent gate and every target check, and to
keep `capture_lost` fatal, while letting those dirty-rect bumps pass, so a
safe click can be retried instead of freezing V2. A `window` event is also
excused when it is the target app's own menu or tooltip popup (same process
as the step root, class #32768 or tooltips); a dialog (#32770), another
app's window or an unknown root still refuses (Kryzern #322: real menu
workflows). Steps
for destructive or external actions must keep strict_scene=True;
`commit_barrier=True` forces strict behaviour so they cannot opt in.

`run_queue` stops at the first step that does not advance, so queued input
freezes behind a refusal until a fresh observation and a fresh plan.

The core is synchronous and pure of OS calls: dispatch is an injected
callback. `aexecute`/`arun_queue` run it on a thread for asyncio callers
(slip.py wiring later); nothing here touches the network or a live model.
`run_specs` turns Gemini `ActionSpec`s (v2_live_adapter) into Steps and runs
them through `run_queue`, so a 2-4 step batch cannot skip evidence checks.
"""
from __future__ import annotations

import asyncio
import threading
import os
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from typing import Any, Literal

from os_events import SceneBus, Stamp, Verdict, inflate
from v2_contract import Rect
# Type-only home for spec fields; the runtime uses duck typing so tests stay
# free of the adapter's numpy/PIL imports.
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from v2_live_adapter import ActionSpec

Status = Literal["advanced", "refused", "no_evidence", "halted", "error"]


@dataclass(frozen=True, slots=True)
class Step:
    """One planned input, stamped and region-bound at plan time.

    `ambiguous=True` marks a target the planner could not uniquely identify:
    the executor refuses it without dispatching, whatever `target_ok` says.
    `target_ok` is re-run immediately before dispatch (target identity
    recheck); False or an exception both refuse (fail closed).
    `stamp=None` means stamp at execution time, for callers that plan and
    dispatch in one breath.

    `approach` is an optional pointer move that runs before the evidence
    window opens: after it, the executor waits for the hover area to go
    quiet (`approach_settle_ms`, capped by `approach_ceiling_ms`) and
    rechecks the stamp before running `action`. Paint that the approach
    itself caused (hover highlight) then cannot count as evidence.
    The settle region is `hover_region` when set, else `expected_region`.
    Set `hover_region` to the target button box when `expected_region` is
    a larger consequence region (model box or padded point): settling on
    the large region can wait for unrelated animation, and hover paint
    outside the small box then leaks into evidence.
    `confirm` is an optional positive, non-pixel proof that the dispatch
    landed (for virtual clicks and synthetic strokes that repaint nothing
    the evidence region can see). It is polled while the evidence window is
    open; either signal advances. False, an exception, or no signal at all
    never advances. `expected_region` may be omitted only when `confirm` is
    given, and the intent recheck still runs after it.
    `approach_region` widens the surprise tolerance ONLY during approach +
    settle (review #186): moving onto a Fluent/WinUI target makes the
    reveal glow repaint a neighbourhood of neighbouring buttons, far
    outside `expected_region`; those own-hover repaints must not bump the
    scene or the click is refused for every such app. When unset it is
    derived as `expected_region` inflated by about one target width.
    Evidence stays strict: before `action` runs the executor narrows
    `expect` back to `expected_region`, rechecks the stamp, and only
    in-region paint after dispatch advances. A real surprise (new window,
    foreground change, override) still bumps scene/intent during approach
    and refuses; only dirty rects inside `approach_region` are excused.
    `strict_scene=False` opts a safe, reversible step into the lenient scene
    gate (Kryzern #293, review #294): a "scene" verdict is excused when the
    events since the stamp are only dirty rects, focus moves, or the target
    app's own menu/tooltip popups (`Executor.window_ok`). Intent, target and
    capture verdicts still refuse, and so does a dialog/foreign/lost-capture
    event. `commit_barrier=True` forces strict behaviour, so a destructive
    step cannot opt in by mistake.
    """

    name: str
    action: Callable[[], Any]
    stamp: Stamp | None = None
    expected_region: Rect | None = None
    root: int | None = None
    target_ok: Callable[[], bool] | None = None
    ambiguous: bool = False
    require_capture: bool = False
    evidence_timeout_ms: float = 1000.0
    approach: Callable[[], Any] | None = None
    approach_settle_ms: float = 150.0
    approach_ceiling_ms: float = 400.0
    hover_region: Rect | None = None
    approach_region: Rect | None = None
    confirm: Callable[[], bool] | None = None
    strict_scene: bool = True
    commit_barrier: bool = False


@dataclass(frozen=True, slots=True)
class StepResult:
    name: str
    status: Status
    # "ok" | Verdict reason ("intent"/"scene"/"target"/"no_capture")
    # | "ambiguous" | "target_error" | "timeout" | "no_expected_region"
    # | "error: <exc>"
    reason: str
    stamp: Stamp
    value: Any = None  # dispatch return value, when dispatch happened


# Popups an app opens as part of its own UI. A menu is a top-level window
# (#32768) and fires a window event, but opening it is the app reacting to
# the current click, not a surprise (Kryzern #322: real menu workflows).
# WinUI/XAML menus and flyouts are separate top-level windows too (Claude
# #338): same process plus one of these classes, so the next batched act
# can follow without a refusal. Dialogs (#32770) are never listed here.
OWN_POPUP_CLASSES = frozenset({
    "#32768",
    "tooltips_class32",
    "Xaml_WindowedPopupClass",
    "PopupHost",
    "DropDown",
    "ComboLBox",
    "Microsoft.UI.Content.PopupWindowSiteBridge",
})


def window_is_own_ui(hwnd: int, root: int | None) -> bool:
    """True when hwnd is a menu/tooltip/flyout popup of the target's own process.

    Dialogs (#32770), windows of other processes and an unknown root all
    return False, so they stay hard surprises on a lenient step. Any OS
    error also returns False: fail closed, refuse the click.
    """
    if not hwnd or not root or hwnd == root:
        return False
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        buf = ctypes.create_unicode_buffer(256)
        if not user32.GetClassNameW(wintypes.HWND(hwnd), buf, 256):
            return False
        if buf.value not in OWN_POPUP_CLASSES:
            # A popup the target window itself owns (Chrome's suggestion list or <select>
            # menu: Chrome_WidgetWin_1, owned by the browser window). 12-18: one under the
            # search box refused the ctrl+a right after the click. A new browser window or
            # another app's window is not owned by the target, so it still refuses.
            import os
            if os.environ.get("SLIP_OWNED_POPUPS", "1") == "0" or buf.value == "#32770":
                return False
            GW_OWNER = 4
            if user32.GetWindow(wintypes.HWND(hwnd), GW_OWNER) != root:
                return False
        popup_pid = wintypes.DWORD()
        root_pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(popup_pid))
        user32.GetWindowThreadProcessId(wintypes.HWND(root), ctypes.byref(root_pid))
        return bool(popup_pid.value) and popup_pid.value == root_pid.value
    except Exception:
        return False


class Executor:
    """Dispatches Steps through a SceneBus guard. Thread-safe via the bus."""

    def __init__(self, bus: SceneBus,
                 window_ok: Callable[[int, int | None], bool] | None = None):
        self.bus = bus
        # Called for a window event on a lenient step: True means it is the
        # target app's own menu or tooltip and does not abort the click.
        self.window_ok = window_ok or window_is_own_ui
        # Optional region grab (live runs only). When no dirty-rect evidence arrives, a
        # before/after picture of the expected region that clearly differs still proves the
        # step landed. Live (Windows Sandbox): its remote display reports few dirty rects, so
        # ten Excalidraw arrows that were drawn each came back "no_evidence" and the model,
        # told it had failed, drew them again.
        self.snapshot: Callable[[Rect], Any] | None = None

    def halt(self, reason: str = "halt") -> None:
        """Freeze every queued step: speech onset, typed correction, F12."""
        self.bus.halt(reason)

    def execute(self, step: Step) -> StepResult:
        bus = self.bus
        stamp = step.stamp if step.stamp is not None else bus.stamp()
        if step.ambiguous:
            return StepResult(step.name, "refused", "ambiguous", stamp)

        def guard() -> bool:
            return step.target_ok is None or bool(step.target_ok())

        try:
            verdict = bus.check(stamp, target_ok=guard, require_capture=step.require_capture)
        except Exception:
            return StepResult(step.name, "refused", "target_error", stamp)
        refusal = self._refusal(step, stamp, verdict)
        if refusal is None and not verdict.ok:
            # The lenient gate excused a scene bump, and SceneBus.check
            # returns before the target guard in that case: run it now.
            refusal = self._target_refusal(step)
        if refusal is not None:
            return StepResult(step.name, "refused", refusal, stamp)

        bus.expect(step.expected_region, step.root)
        try:
            if step.approach is not None:
                # Own-hover zone (review #186): Fluent reveal glow repaints
                # neighbouring buttons when the pointer lands, well outside
                # the strict evidence region. Excuse dirty rects inside the
                # approach zone during move+settle only; window/focus/
                # override surprises still bump generations and refuse at
                # the recheck below.
                zone = step.approach_region
                if zone is None and step.expected_region is not None:
                    er = step.expected_region
                    zone = inflate(er, max(er[2] - er[0], er[3] - er[1], 100))
                if zone is not None:
                    bus.expect(zone, step.root)
                try:
                    step.approach()
                except Exception as exc:
                    return StepResult(step.name, "error", f"error: {exc}", stamp)
                # Let the hover repaint finish before the evidence window
                # opens, so it cannot pass as proof the click worked. Quiet
                # is measured only inside the expected region (review #139):
                # whole-desktop settle never fires on a busy desktop, while
                # the target box settles in ~150 ms. Quiet is only the
                # trigger to look again, never permission: the stamp is
                # rechecked right before `action` runs either way, and a
                # ceiling timeout still proceeds to that recheck (any late
                # hover fade that slips past it reads as no_evidence,
                # fail-closed, never as advance).
                bus.wait_settled(step.approach_settle_ms, step.approach_ceiling_ms,
                                 region=step.hover_region or step.expected_region)
                # Narrow back to the strict evidence region BEFORE the
                # recheck/dispatch: post-click paint outside it is a
                # surprise again, and evidence must stay in-region.
                bus.expect(step.expected_region, step.root)
                verdict = bus.check(stamp)
                refusal = self._refusal(step, stamp, verdict)
                if refusal is None and not verdict.ok:
                    refusal = self._target_refusal(step)
                if refusal is not None:
                    return StepResult(step.name, "refused", refusal, stamp)
            # action returns. A paint that lands while SendInput / PostMessage
            # is still running is real result evidence; taking `since`
            # after the call would miss it (review #89). Changes from the
            # approach/settle above stay outside: `since` is taken after the
            # settle and after the final stamp recheck, immediately before
            # action runs.
            since = bus.clock()
            before = None
            if self.snapshot is not None and step.expected_region is not None:
                try:
                    before = self.snapshot(step.expected_region)
                except Exception:
                    before = None
            try:
                value = step.action()
            except Exception as exc:
                return StepResult(step.name, "error", f"error: {exc}", stamp)

            if step.expected_region is None and step.confirm is None:
                return StepResult(step.name, "no_evidence", "no_expected_region", stamp, value)
            if not self._await_change(since, step):
                if not self._pixels_changed(before, step):
                    return StepResult(step.name, "no_evidence", "timeout", stamp, value)
            # Post-evidence recheck is intent-only (review #210). The full
            # stamp is checked before dispatch and again after approach,
            # so nothing stale dispatches; but after dispatch a scene bump
            # is usually the click's own consequence landing outside the
            # strict evidence region (a result display updating 13 ms
            # after the in-region paint at 7 ms). Negating landed clicks
            # for that made correct acts read as halted. An intent bump
            # (user override, halt, speech) during the evidence wait still
            # means the user took over mid-step: halted, never advanced.
            # The next queued step carries the old stamp and refuses at
            # its pre-dispatch full check, so the queue stays frozen.
            if bus.ids[1] != stamp.intent_id:
                return StepResult(step.name, "halted", "intent", stamp, value)
            return StepResult(step.name, "advanced", "ok", stamp, value)
        finally:
            # A stale predicted region would keep suppressing surprises
            # (changes outside it bump the scene) long after this step ended.
            bus.expect(None)

    def _refusal(self, step: Step, stamp: Stamp, verdict: Verdict) -> str | None:
        """The reason this verdict must refuse, or None to continue.

        Strict steps refuse on any failed verdict, as before. With
        `strict_scene=False` exactly one reason is relaxed: "scene". It is
        excused when the events since the stamp are dirty rects, focus
        moves, or the target app's own menu/tooltip popups (`window_ok`).
        A dialog, another app's window or a lost capture still refuses, and
        so do intent, target and capture verdicts. `commit_barrier` steps
        excuse only pixel changes (dirty rects), never a window or focus event.
        """
        if verdict.ok:
            return None
        if verdict.reason != "scene":
            return verdict.reason
        if step.commit_barrier:
            # Pixel-only changes (a blinking caret, the text just typed) are excused; a new
            # window, a focus move or a lost capture still refuses. Live night suite: a caret
            # blinking in the message box refused every Send and Submit, so no form finished.
            events = list(self.bus.events(stamp.timestamp_ns))
            return None if all(e.kind == "dirty" for e in events) else verdict.reason
        if step.strict_scene:
            return verdict.reason
        for event in self.bus.events(stamp.timestamp_ns):
            if event.kind == "capture_lost":
                return verdict.reason
            if event.kind == "window" and not self.window_ok(event.hwnd, step.root):
                # A new top-level window: a dialog, another app, or an
                # unknown owner. Only the target app's own menu/tooltip
                # popups are excused for a safe click.
                return verdict.reason
        return None

    @staticmethod
    def _target_refusal(step: Step) -> str | None:
        """Run the target identity guard; None only when it positively holds."""
        if step.target_ok is None:
            return None
        try:
            return None if bool(step.target_ok()) else "target"
        except Exception:
            return "target_error"

    def _pixels_changed(self, before: Any, step: Step) -> bool:
        if before is None or self.snapshot is None or step.expected_region is None:
            return False
        try:
            after = self.snapshot(step.expected_region)
            return pixels_differ(before, after)
        except Exception:
            return False

    def _await_change(self, since: int, step: Step) -> bool:
        """True when the dispatch is proven to have landed.

        In-region paint is proof as before. When `confirm` is set it is
        polled in short slices, so a virtual click that repaints nothing
        does not have to wait out the whole pixel timeout. Either signal
        advances; neither is inferred from quietness or from absence.
        """
        bus = self.bus
        region = step.expected_region
        timeout_ms = max(0.0, float(step.evidence_timeout_ms))
        deadline = bus.clock() + int(timeout_ms * 1e6)
        slice_ms = min(timeout_ms, 50.0) if step.confirm is not None else timeout_ms
        while True:
            remaining_ms = max(0.0, (deadline - bus.clock()) / 1e6)
            if region is not None and bus.wait_evidence(since, min(slice_ms, remaining_ms), region):
                return True
            if step.confirm is not None:
                try:
                    if step.confirm():
                        return True
                except Exception:  # a broken check is no proof, not an advance
                    pass
            if bus.clock() >= deadline:
                return False
            # Nothing to block on between slices (no region, or a confirm-only
            # step): sleep so the poll cannot spin the CPU.
            wait_ms = min(slice_ms, max(0.0, (deadline - bus.clock()) / 1e6))
            if wait_ms > 0:
                time.sleep(wait_ms / 1000)

    def run_queue(self, steps: Iterable[Step]) -> list[StepResult]:
        """Run steps in order; stop at the first that does not advance.

        The rest of the queue is frozen, not dropped silently: the caller
        re-observes, replans with fresh stamps, and resubmits what still fits.
        """
        import os
        import re
        results: list[StepResult] = []
        steps = list(steps)
        nav = re.compile(r"agent_key_.*:(?:up|down|left|right|arrow(?:up|down|left|right)|w|a|s|d|space)", re.I)
        for i, step in enumerate(steps):
            result = self.execute(step)
            if (result.status == "no_evidence" and os.environ.get("SLIP_KEY_RUN", "1") != "0"
                    and nav.fullmatch(str(step.name or ""))
                    and (i + 1 < len(steps) and nav.fullmatch(str(steps[i + 1].name or ""))
                         or any(r.status == "advanced" and r.reason != "ran; no visible change" for r in results))):
                # A run of arrow/WASD presses (a game): one press that moved nothing ran fine and
                # must not drop the rest of the run (12-19 2048: 'no_evidence timeout' cost a turn).
                result = StepResult(step.name, "advanced", "ran; no visible change", result.stamp, result.value)
            results.append(result)
            if result.status != "advanced":
                break
        return results

    def run_specs(
        self,
        specs: Iterable["ActionSpec"],
        *,
        build,
        stamp: Stamp | None = None,
    ) -> list[StepResult]:
        """Run Gemini ActionSpecs as evidence-gated Steps via `run_queue`.

        `build(spec) -> Step` in the runtime creates the dispatch callback
        (desk.run / virtual pointer / synthetic pen), the approach split, the
        target guard and any `confirm` check. The executor owns the safety
        contract: fresh `since` per step, stamp recheck, stop on first
        non-advance. `build` may read `spec.expected_change_rect` /
        `spec.commit_barrier` / `spec.point`, and should pass
        `strict_scene=spec.commit_barrier`: barriers stay strict, safe acts
        get the lenient scene gate.

        `stamp` is only a fallback for steps the builder leaves unstamped;
        every other field belongs to the builder, because only it knows the
        region, the approach zone and how that action can be proven. Earlier
        versions accepted root/target_ok/evidence_timeout_ms/require_capture
        here and ignored them, which could make a caller believe a timeout
        was applied when it was not.
        """
        steps = []
        for i, spec in enumerate(specs):
            st = build(spec)
            if not isinstance(st, Step):
                raise TypeError(f"build must return Step, got {type(st).__name__} at spec {i}")
            if st.stamp is None:
                st = replace(st, stamp=stamp if stamp is not None else self.bus.stamp())
            steps.append(st)
        return self.run_queue(steps)

    async def aexecute(self, step: Step) -> StepResult:
        return await asyncio.to_thread(self.execute, step)

    async def arun_queue(self, steps: Iterable[Step]) -> list[StepResult]:
        return await asyncio.to_thread(self.run_queue, list(steps))


_grab_tls = threading.local()


def grab_region(region: Rect):
    """Pixels of a screen region (virtual-screen coordinates), as a grey numpy array.

    Only the region is captured (mss). ImageGrab(all_screens=True) captured every monitor and
    then cropped: ~200 ms before EVERY step on a three-monitor desk (12-18 profile)."""
    import numpy as np
    if os.environ.get("SLIP_FAST_GRAB", "1") != "0":
        try:
            sct = getattr(_grab_tls, "sct", None)
            if sct is None:
                import mss
                sct = _grab_tls.sct = mss.mss()
            l, t, r, b = (int(v) for v in region)
            shot = sct.grab({"left": l, "top": t, "width": max(1, r - l), "height": max(1, b - t)})
            a = np.frombuffer(shot.raw, dtype=np.uint8).reshape(shot.height, shot.width, 4)
            # Same grey levels as PIL's "L" (ITU-R 601), from BGRA.
            return ((a[..., 2].astype(np.int32) * 299 + a[..., 1].astype(np.int32) * 587
                     + a[..., 0].astype(np.int32) * 114) // 1000).astype(np.int16)
        except Exception:
            pass
    from PIL import ImageGrab
    return np.asarray(ImageGrab.grab(bbox=tuple(region), all_screens=True).convert("L"), dtype=np.int16)


def pixels_differ(a, b, *, level: int = 24, share: float = 0.002, least: int = 30) -> bool:
    """True when enough pixels changed clearly (not noise or a blinking caret)."""
    if a is None or b is None or getattr(a, "shape", None) != getattr(b, "shape", None):
        return False
    import numpy as np
    changed = int(np.count_nonzero(np.abs(a - b) > level))
    return changed >= max(least, int(a.size * share))
