"""Small, local preferences shared by the Nyx live runtime and pointer renderer."""
from __future__ import annotations

import os
from pathlib import Path


_MOUSE_SPEED = {"slow": 2.0, "normal": 1.0, "fast": 0.65}


def mouse_speed_factor(value: object) -> float:
    """Map the HUD speed choice to cursor animation duration, with safe numeric bounds."""
    key = str(value or "Normal").strip().casefold()
    if key in _MOUSE_SPEED:
        return _MOUSE_SPEED[key]
    try:
        return min(3.0, max(0.45, float(key)))
    except (TypeError, ValueError):
        return 1.0


def custom_instructions_path() -> Path:
    override = os.environ.get("NYX_CUSTOM_INSTRUCTIONS_PATH")
    if override:
        return Path(override).expanduser()
    base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / ".local" / "share"))
    return base / "Nyx" / "custom_instructions.md"


def load_custom_instructions(path: str | Path | None = None, *, limit: int = 4000) -> str:
    """Read optional user-authored preferences; never follow symlinks or huge files."""
    source = Path(path) if path is not None else custom_instructions_path()
    try:
        if source.is_symlink() or not source.is_file() or source.stat().st_size > 16_384:
            return ""
        return source.read_text(encoding="utf-8").strip()[:max(0, min(8000, int(limit)))]
    except (OSError, UnicodeError, ValueError):
        return ""
