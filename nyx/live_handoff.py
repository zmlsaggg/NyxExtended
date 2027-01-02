"""Pure helpers for seamless Gemini Live reconnects.

Everything here tolerates both google-genai objects and plain dicts (tests),
and camelCase wire keys. The rules these encode:

- ``session_resumption_update`` carries a handle: store the latest resumable
  one and pass it back on the next connect so the server restores context
  instead of starting the model fresh;
- ``go_away`` means the server will end the session soon: finish the current
  step, then reconnect deliberately — never let a background frame or a
  speech interruption throw the step plan away;
- a SAFETY finish is a refusal, not a transport failure: it must not trigger
  a blind reconnect-retry of the same prompt.
"""
from __future__ import annotations


def _get(obj, key, default=None):
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def resumption_handle(msg) -> str | None:
    """Latest resumable handle from a Live message, or None."""
    upd = _get(msg, "session_resumption_update") or _get(msg, "sessionResumptionUpdate")
    if upd is None:
        return None
    if _get(upd, "resumable") is False:
        return None
    handle = _get(upd, "handle") or _get(upd, "new_handle") or ""
    return str(handle) if handle else None


def go_away(msg) -> str | None:
    """Time-left marker if the server announced the end of this session."""
    ga = _get(msg, "go_away") or _get(msg, "goAway")
    if ga is None:
        sc = _get(msg, "server_content")
        ga = _get(sc, "go_away") or _get(sc, "goAway") if sc is not None else None
    if ga is None:
        return None
    left = _get(ga, "time_left") or _get(ga, "timeLeft") or ""
    return str(left) or "soon"


def finish_reason(msg) -> str | None:
    sc = _get(msg, "server_content")
    for src in (sc, msg):
        reason = _get(src, "finish_reason") or _get(src, "finishReason")
        if reason:
            return str(reason)
    return None


def is_safety_refusal(msg) -> bool:
    """A SAFETY finish: the model refused this turn. Not a disconnect."""
    reason = (finish_reason(msg) or "").upper()
    return reason == "SAFETY"


def should_reconnect_after_go_away(*, busy: bool, open_call: bool) -> bool:
    """Reconnect only between steps: a running tool call finishes first."""
    return not busy and not open_call


_TRANSIENT_WORDS = (
    "1011", "1006", "1013", "1014", "high demand", "unavailable", "503",
    "internal error", "connectionclosed", "deadline expired",
    "go_away", "go away", "session resumption", "connection closed",
    "websocket", "temporarily unavailable", "resource exhausted",
)


def is_transient_disconnect(exc_or_text) -> bool:
    """Worth a reconnect-with-resume (never a SAFETY refusal, which is final)."""
    text = f"{type(exc_or_text).__name__} {exc_or_text}".lower() \
        if isinstance(exc_or_text, BaseException) else str(exc_or_text).lower()
    if "safety" in text and "go_away" not in text:
        return False
    return any(k in text for k in _TRANSIENT_WORDS)


def reconnect_step_note(interrupted_step: str = "", *, done_steps=()) -> str:
    """Sentence for the reconnect intro: redo only the interrupted step."""
    step = str(interrupted_step or "").strip()
    if not step:
        return ""
    done = "; ".join(str(s) for s in (done_steps or [])[-5:])
    note = (f"The step that was in progress when the connection dropped was: {step}. "
            "It did not finish: redo only that step from the current screen")
    note += f" (already completed: {done})" if done else ""
    return note + ", do not repeat completed actions."
