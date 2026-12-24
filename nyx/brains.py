"""Which model(s) do a Nyx request. Gemini Live is the default and always works alone.

brains.json (next to this file) lists what else can be picked in the bar's /settings (Brain row)
or with a prefix ("haiku: ..."). Anyone can add their own:

  drivers   a coding-agent CLI that drives the window itself through Nyx's MCP tools
            (slip_attach / slip_act / slip_done ...). cmd is the argument list; placeholders:
              {prompt}        the task prompt
              {mcp_config}    path of an MCP config JSON for this run (clients that take one)
              {claude_tools}  comma list of mcp__nyx__* tool names (Claude Code)
              {agy_settings}  JSON that pre-approves only the Nyx tools (agy)
              {python} {root} this Python and Nyx's folder (api_brain.py: any
                              OpenAI-compatible API, e.g. DeepSeek on Fireworks)
              {goal} {window} {sandbox} {context} {confirm}   the request's own fields
            Clients without a per-run MCP config need Nyx registered once:
              python slip_connect.py <client>
  planners  a model that plans for Live and checks its "done" (Live still acts and talks).
            {"claude_model": "haiku"}, or {"cmd": [..., "{prompt}"]} for any CLI that prints
            the reply (plain text or a JSON envelope with response/result/text).

Status in the bar comes from Nyx's own MCP event log (results/mcp_events.jsonl), so it
works the same whichever client drives.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]   # the repo (code in nyx/)
CONFIG = Path(__file__).resolve().parent / "brains.json"
SETTINGS = ROOT / "results" / "settings.json"
EVENTS = ROOT / "results" / "mcp_events.jsonl"
WORK = ROOT / "results" / "brain_runs"
TOOLS = ["slip_windows", "slip_attach", "slip_act", "slip_observe", "slip_open", "slip_done", "slip_instant"]
LIVE, LIVE1 = "Gemini Live", "Gemini Live 1 (preview)"
NYX1 = "nyx-1"                               # the local model does everything (nyx1_brain.py)

DEFAULT = {
    "drivers": {
        "Haiku": {"prefix": "haiku", "cmd": [
            "claude", "-p", "{prompt}", "--model", "haiku", "--effort", "medium", "--mcp-config", "{mcp_config}",
            "--strict-mcp-config", "--tools", "", "--allowedTools", "{claude_tools}",
            "--output-format", "stream-json", "--verbose"]},
        "Hydrogen": {"prefix": "hydrogen", "cmd": [
            "agy", "-p", "{prompt}", "--model", "gemini-4-hydrogen-medium", "--output-format", "json",
            "--settings", "{agy_settings}", "--print-timeout", "600s"]},
    },
    "planners": {
        "Haiku": {"claude_model": "haiku"},
        "Hydrogen": {"cmd": ["agy", "-p", "{prompt}", "--model", "gemini-4-hydrogen-medium", "--output-format", "json"]},
    },
}

PROMPT = """You control one Windows app window through the nyx tools. The user typed this request
into Nyx's bar:

  {goal}

1. Call slip_attach with window="{window}" and the request as goal. Read the controls and the frame.
   That is the window the user was in. If the request is for a different app (a website when
   this window is not a browser, a file task when it is not File Explorer, ...), call slip_open
   with that app's name (e.g. "Chrome"); it switches to an open window or starts the app.
2. Call slip_act with the steps. Put the whole known sequence in one act (click a field, type,
   click the next field, type ...). Read each result; a refusal says why and nothing ran.
3. When the screen shows the request is done, call slip_done. If the user asked a question,
   put the answer in slip_done's answer, short and plain.
Only work in the attached window (or the one slip_open gave you). Use only the nyx tools.
Do not ask the user anything; do your best and finish."""


BROWSER = "Browser playground"


def config() -> dict[str, Any]:
    if not CONFIG.exists():
        try:
            CONFIG.write_text(json.dumps(DEFAULT, indent=2), encoding="utf-8")
        except OSError:
            pass
        cfg = DEFAULT
    else:
        try:
            cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cfg = DEFAULT
    drivers = dict(cfg.get("drivers") or {})
    # Built in: it uses the public playground UI in the user's browser, not an API key.
    drivers.setdefault(BROWSER, {"prefix": "browser", "builtin": "browser-playground"})
    return {"drivers": drivers, "planners": cfg.get("planners") or {}}


def no_api_enabled() -> bool:
    from no_api_browser import no_api_enabled as resolve
    return resolve()


def _has_api_key(env_name: str) -> bool:
    try:
        from api_brain import find_api_key
        return bool(find_api_key(env_name))
    except Exception:
        return bool(os.environ.get(env_name, "").strip())


def _nyx1_here() -> bool:
    return (ROOT / "results" / "nyx1.json").exists()


def _driver_available(spec: dict[str, Any]) -> bool:
    """Only show a brain in /settings if its API key or backing CLI is actually present."""
    if spec.get("builtin") == "browser-playground":
        return True
    cmd = [str(x) for x in (spec.get("cmd") or [])]
    if not cmd:
        return False
    if any("api_brain.py" in a for a in cmd):
        key_env = "FIREWORKS_API_KEY"
        for i, a in enumerate(cmd):
            if a == "--key-env" and i + 1 < len(cmd):
                key_env = cmd[i + 1]
                break
        # API-backed brains remain selectable before a key is entered; the run itself
        # reports a clear missing-key error if the user starts one without credentials.
        return True
    exe = cmd[0]
    if exe.startswith("{"):
        return True
    return shutil.which(exe) is not None


def _planner_available(spec: dict[str, Any]) -> bool:
    if spec.get("claude_model"):
        return shutil.which("claude") is not None
    cmd = [str(x) for x in (spec.get("cmd") or [])]
    return bool(cmd) and (cmd[0].startswith("{") or shutil.which(cmd[0]) is not None)


def options() -> list[str]:
    """Every available choice for the Brain setting, in order. Only includes brains whose keys/CLIs exist."""
    cfg = config()
    avail_drivers = [n for n, s in cfg["drivers"].items()
                     if n != BROWSER and _driver_available(s)]
    avail_planners = [n for n, s in cfg["planners"].items() if _planner_available(s)]
    return ([LIVE, LIVE1] + ([NYX1] if _nyx1_here() else []) + avail_drivers
            + [f"Live + {p} planner" for p in avail_planners])


def write_options() -> list[str]:
    opts = options()
    p = ROOT / "results" / "brain_options.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(opts), encoding="utf-8")
    return opts


def saved_choice() -> str:
    try:
        return str(json.loads(SETTINGS.read_text(encoding="utf-8")).get("brain") or "")
    except (OSError, ValueError):
        return ""


def pick(goal: str, use_settings: bool = True) -> tuple[str, str]:
    """(choice, goal without its prefix). choice is LIVE, LIVE1, a driver name or
    'Live + X planner'. A prefix ('haiku: ...', 'live: ...') wins; the saved setting counts only
    for requests from the bar (use_settings), never for benchmark runs."""
    drivers = config()["drivers"]
    prefixes = {str(d.get("prefix") or n).lower(): n for n, d in drivers.items()}
    m = re.match(r"^\s*/?([a-z0-9][\w-]*)\s*[:,]\s*(.+)$", goal or "", re.I | re.S)
    if m:
        word = m.group(1).lower()
        if word in ("live", "gemini"):
            return LIVE, m.group(2).strip()
        if word in ("nyx-1", "nyx1") and _nyx1_here():
            return NYX1, m.group(2).strip()
        if word in prefixes:
            return prefixes[word], m.group(2).strip()
    if not use_settings:
        return LIVE, goal
    # Auto enables the browser playground only when every supported API credential is absent.
    # A user can force it On/Off in settings; explicitly typed prefixes above still take priority.
    if no_api_enabled():
        return BROWSER, goal
    choice = saved_choice()
    if choice.lower() == "haiku" and "Haiku" in drivers:        # older settings files
        choice = "Haiku"
    return (choice if choice in options() else LIVE), goal


def planner_cfg(choice: str) -> dict[str, Any] | None:
    m = re.fullmatch(r"Live \+ (.+) planner", choice or "")
    return config()["planners"].get(m.group(1)) if m else None


def _caption(steps: list[dict[str, Any]]) -> str:
    parts = []
    for s in steps or []:
        op = s.get("op", "")
        label = str(s.get("target_label") or "").split(":", 1)[-1]
        if op == "type":
            parts.append(f"Typing {str(s.get('text', ''))[:30]}")
        elif op == "key":
            parts.append(f"Pressing {s.get('keys', '')}")
        elif op in ("click", "double", "right"):
            parts.append(f"Clicking {label}" if label else "Clicking")
        elif op == "scroll":
            parts.append("Scrolling")
        elif op == "drag":
            parts.append("Dragging")
    return " · ".join(dict.fromkeys(parts))[:120] or "Working"


def _cmd(spec: list[str], prompt: str, confirm: str, extra: dict[str, str] | None = None) -> list[str]:
    WORK.mkdir(parents=True, exist_ok=True)
    cfg = WORK / "mcp.json"
    cfg.write_text(json.dumps({"mcpServers": {"nyx": {
        "command": sys.executable, "args": [str(ROOT / "nyx" / "slip_mcp.py")],
        "env": {"SLIP_MCP_CONFIRM": "auto" if confirm == "auto" else "block"}}}}), encoding="utf-8")
    subs = {"{prompt}": prompt, "{mcp_config}": str(cfg), "{python}": sys.executable, "{root}": str(ROOT),
            "{claude_tools}": ",".join(f"mcp__nyx__{t}" for t in TOOLS),
            "{agy_settings}": json.dumps({"permissions": {"allow": [f"mcp(nyx/{t})" for t in TOOLS]}})}
    subs.update(extra or {})
    out = []
    for a in spec:
        for k, v in subs.items():
            a = a.replace(k, v)
        out.append(a)
    return out


def run_driver(name: str, goal: str, window: int, *, confirm: str = "block",
               status: Callable[[str, str], None] | None = None, timeout_s: float = 300,
               context: str = "", sandbox: str = "") -> dict[str, Any]:
    """A coding-agent CLI drives the window through Nyx's MCP tools; no Gemini Live."""
    spec = config()["drivers"][name]
    if spec.get("builtin") == "browser-playground":
        from no_api_browser import run as run_browser
        return run_browser(goal, window, confirm=confirm, status=status,
                           timeout_s=timeout_s, context=context, sandbox=sandbox)
    prompt = PROMPT.format(goal=goal, window=window) + (("\n" + context.strip()) if context else "")
    if sandbox:
        prompt += (f'\nThis is a File Explorer task: pass sandbox="{sandbox}" to slip_attach. Every file and '
                   "folder you touch must stay inside that folder.")
    cmd = _cmd(list(spec["cmd"]), prompt, confirm, {
        "{goal}": goal, "{window}": str(window), "{sandbox}": sandbox, "{context}": context.strip(),
        "{confirm}": "auto" if confirm == "auto" else "block"})
    say = status or (lambda state, caption: None)
    say("working", f"{name} is looking")
    EVENTS.parent.mkdir(parents=True, exist_ok=True)
    start = EVENTS.stat().st_size if EVENTS.exists() else 0
    t0 = time.perf_counter()
    proc = subprocess.Popen(cmd, cwd=WORK, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
                            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    stopped = threading.Event()

    def kill() -> None:
        stopped.set()
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)

    def watch_stop() -> None:                      # the bar sends "stop" on stdin
        for line in sys.stdin:
            if line.strip() == "stop":
                kill()
                return
    threading.Thread(target=watch_stop, daemon=True).start()
    timer = threading.Timer(timeout_s, kill)
    timer.start()
    out_chunks: list[str] = []
    reader = threading.Thread(target=lambda: out_chunks.append(proc.stdout.read()), daemon=True)
    reader.start()
    done: dict[str, Any] | None = None
    acts, steps, pos = 0, [], start
    while True:                                    # follow Nyx's own MCP event log
        finished = proc.poll() is not None
        try:
            with open(EVENTS, "r", encoding="utf-8") as f:
                f.seek(pos)
                new = f.read()
                pos = f.tell()
        except OSError:
            new = ""
        for line in new.splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            kind = ev.get("kind")
            if kind == "act":
                acts += 1
                cap = _caption(ev.get("steps") or [])
                steps.append(cap)
                say("working", cap)
            elif kind == "open":
                say("working", f"Opening {ev.get('app', '')}")
            elif kind == "observe":
                say("working", "Looking again")
            elif kind == "done":
                done = ev
        if finished:
            break
        time.sleep(0.15)
    timer.cancel()
    reader.join(timeout=5)
    wall = round(time.perf_counter() - t0, 1)
    if stopped.is_set() and done is None:
        return {"status": "halted" if wall < timeout_s else "timeout", "answer": "", "brain": name,
                "calls": acts, "total_tokens": 0, "seconds": wall, "steps": steps}
    raw = "".join(out_chunks)
    tokens, cost, client_error = 0, None, ""
    for line in raw.splitlines():                  # usage, when the client prints it
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        if ev.get("error") or ev.get("is_error") or str(ev.get("status", "")).upper() == "ERROR":
            client_error = str(ev.get("error") or ev.get("result") or "the client reported an error")[:200]
        u = ev.get("usage") or {}
        if ev.get("type") == "result" or "conversation_id" in ev:
            tokens = sum(int(u.get(k) or 0) for k in ("input_tokens", "output_tokens", "cache_read_input_tokens",
                                                       "cache_creation_input_tokens", "cache_read_tokens"))
            cost = ev.get("total_cost_usd", cost)
    answer = str((done or {}).get("answer") or "")
    if done is None and client_error:
        return {"status": "error", "answer": f"{name} could not run: {client_error}", "brain": name,
                "calls": acts, "total_tokens": tokens, "cost_usd": cost, "seconds": wall, "steps": steps}
    return {"status": "done" if done else "unverified", "answer": answer[:800], "brain": name,
            "calls": acts, "total_tokens": tokens, "cost_usd": cost, "seconds": wall, "steps": steps}


if __name__ == "__main__":
    if "--write-options" in sys.argv:
        print(json.dumps(write_options()))
