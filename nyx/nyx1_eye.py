"""nyx-1 finds a control from a few words and the pixels, for targets no accessibility name matches.

Off unless the bar's /settings row "nyx-1 eyes" is On (or SLIP_NYX1=1). The model lives in its own process
(forge/nyx1_server.py) and is asked over 127.0.0.1. When it is not running, slow, or not sure enough, the answer is None
and Nyx goes on as if this file did not exist.

  python nyx/nyx1_eye.py --start | --stop      load it, or free its graphics memory
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

RESULTS = Path(__file__).resolve().parents[1] / "results"
HOW = RESULTS / "nyx1.json"         # {"command": [python, script]}: only on a PC that has the model
URL = os.environ.get("SLIP_NYX1_URL", "http://127.0.0.1:8799")
SURE = float(os.environ.get("SLIP_NYX1_SURE", "0.6"))
SURE_FAR = float(os.environ.get("SLIP_NYX1_SURE_FAR", "0.9"))   # to overrule Gemini's point by more than NEAR
SAME = 8                        # pixels: they mean the same thing, and Gemini's point is the finer one
NEAR = 160                      # pixels: Gemini's usual slip is to the icon next door
_away_until = 0.0
last: dict = {}                 # the newest answer, for the run log


def on() -> bool:
    env = os.environ.get("SLIP_NYX1")
    if env is not None:
        return env not in ("", "0")
    try:
        return json.loads((RESULTS / "settings.json").read_text(encoding="utf8")).get("nyx1") == "on"
    except Exception:
        return False


def running() -> bool:
    """A closed port takes Windows two seconds to refuse; do not make a click wait for that."""
    at = urllib.parse.urlsplit(URL)
    try:
        socket.create_connection((at.hostname, at.port), timeout=0.25).close()
        return True
    except OSError:
        return False


def ask(bgra: bytes, w: int, h: int, words: str, timeout: float = 5.0) -> dict:
    q = urllib.parse.urlencode({"say": words, "w": w, "h": h})
    with urllib.request.urlopen(urllib.request.Request(f"{URL}/where?{q}", bgra), timeout=timeout) as r:
        return json.load(r)


def point(root: int, words: str, rough: tuple[int, int] | None = None) -> tuple[int, int] | None:
    """Screen point of what `words` describe inside the window, or None. `rough` is where Gemini pointed."""
    global _away_until
    words = " ".join((words or "").split())
    if not on() or not words or len(words) > 200 or time.monotonic() < _away_until:
        return None
    if not running():
        _away_until = time.monotonic() + 20.0
        return None
    try:
        import mss
        import win32gui
        l, t, r, b = win32gui.GetWindowRect(root)
        with mss.mss() as sct:
            v = sct.monitors[0]
            l, t = max(l, v["left"]), max(t, v["top"])
            r, b = min(r, v["left"] + v["width"]), min(b, v["top"] + v["height"])
            if r - l < 40 or b - t < 40:
                return None
            shot = sct.grab({"left": l, "top": t, "width": r - l, "height": b - t})
        got = ask(bytes(shot.bgra), shot.width, shot.height, words)
    except OSError:
        _away_until = time.monotonic() + 20.0       # stopped or stuck: leave it alone for a while
        return None
    except Exception:
        return None
    last.clear()
    last.update(got, say=words)
    print(f"[nyx-1] {words!r} -> ({l + got.get('x', 0):.0f}, {t + got.get('y', 0):.0f}) sure {got.get('sure')} in "
          f"{got.get('ms')} ms; Gemini pointed at {rough}", flush=True)
    spot = l + round(got["x"]), t + round(got["y"])
    # Gemini gave no point of its own: nothing to check him against, so he has to be as sure as for a long jump.
    apart = NEAR + 1 if rough is None else max(abs(spot[0] - rough[0]), abs(spot[1] - rough[1]))
    if got.get("sure", 0) < (SURE_FAR if apart > NEAR else SURE):
        return None
    return rough if rough is not None and apart <= SAME else spot


_set: dict[str, str] = {}


def switches(brain: bool) -> None:
    """The settings nyx-1 was taught with ("env" in results/nyx1.json) hold only while he is the brain. What is already set in
    the environment wins, and another brain in the same process gets none of them."""
    for k, v in list(_set.items()):
        if os.environ.get(k) == v:
            del os.environ[k]
        del _set[k]
    if not brain:
        return
    try:
        want = json.loads(HOW.read_text(encoding="utf8")).get("env") or {}
    except (OSError, ValueError):
        return
    for k, v in want.items():
        if k not in os.environ:
            os.environ[k] = _set[k] = str(v)


def start() -> int:
    if running():
        return 0
    how = json.loads(HOW.read_text(encoding="utf8"))
    with (RESULTS / "nyx1_server.log").open("w", encoding="utf8") as log:
        subprocess.Popen(how["command"], cwd=RESULTS.parent, stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                         env={**os.environ, "HF_HUB_OFFLINE": "1", "PYTHONUTF8": "1", "PYTHONWARNINGS": "ignore"},
                         creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)
    return 0


def stop() -> int:
    try:
        urllib.request.urlopen(urllib.request.Request(f"{URL}/quit", b"{}"), timeout=3).close()
    except OSError:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(start() if "--start" in sys.argv else stop() if "--stop" in sys.argv else (print(__doc__) or 1))
