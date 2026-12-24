"""Shared V2 records. perf_counter_ns clock; primary screen pixels, half-open LTRB."""
import os
import re
from dataclasses import dataclass
from typing import Literal


Rect = tuple[int, int, int, int]
Point = tuple[int, int]


@dataclass(frozen=True, slots=True)
class SceneEvent:
    timestamp_ns: int
    kind: Literal["dirty", "window", "focus", "override", "capture_lost"]
    scene_id: int
    intent_id: int
    rects: tuple[Rect, ...] = ()
    hwnd: int | None = None


@dataclass(frozen=True, slots=True)
class Observation:
    """JPEG of bounds, possibly scaled. IDs are copied from the capture snapshot."""
    timestamp_ns: int
    scene_id: int
    intent_id: int
    bounds: Rect
    jpeg: bytes
    instruction: str = ""


@dataclass(frozen=True, slots=True)
class Decision:
    """Echo observation IDs; point=None means abstain. Times optional for local arms."""
    scene_id: int
    intent_id: int
    point: Point | None
    sent_ns: int | None = None
    first_output_ns: int | None = None
    tool_ns: int | None = None
    tokens: int | None = None


_MARKUP = re.compile(r"</?[a-z][^<>]*>", re.I)


def plain_name(name: str | None) -> str:
    """A control's name without web markup (12-23 Piskel: every tool is named "<div class='tooltip-container'>
    <div>Eraser tool <span ...", so none could be asked for by name). SLIP_PLAIN_NAMES=0 keeps it raw."""
    name = (name or "").strip()
    if "<" not in name or not _MARKUP.search(name) or os.environ.get("SLIP_PLAIN_NAMES", "1") == "0":
        return name
    return " ".join(_MARKUP.sub(" ", name).split()) or name
