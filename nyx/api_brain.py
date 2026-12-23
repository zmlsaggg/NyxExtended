"""Any OpenAI-compatible chat API as a Nyx driver brain (DeepSeek on Fireworks by default).

The model drives the window through Nyx's own MCP tools (slip_mcp.py), exactly like the
Haiku driver, but there is no CLI agent in between: this file is the whole client loop.

Speed (each behind a flag, all on by default):
  warm server   a resident process (127.0.0.1:8793) keeps the slip_mcp child and the HTTPS
                connection alive between requests. The bar's call is a thin client that hands
                the job over; it starts the server the first time. Any .py edit in Nyx
                restarts the child (or the server, if this file changed), so edits still apply
                on the next request. Exits after 30 min idle. --no-warm runs in-process.
  pre-attach    with --window, this file attaches before the first model call, so the model
                starts with the controls and the frame (saves one round trip). --no-preattach.
  same-turn     the model may send slip_done together with its last slip_act; the done only
                counts when that act ran clean (no refusal/error), else the model is told why.
  batching      the prompt asks for the whole known sequence in one act.

  python api_brain.py --goal "..." --window 1234 [--sandbox DIR] [--context "..."] [--confirm block]
  python api_brain.py --prompt "..."          free prompt, the model attaches itself
  python api_brain.py --selftest              one text + one image call, prints latency
  python api_brain.py --serve                 the warm server (normally started on demand)
  [--model M] [--base-url U] [--key-env FIREWORKS_API_KEY] [--reasoning-effort low|medium|high]

Key: the --key-env variable, else .secrets/<key-env lowercase>.key next to this file.
Only the newest frame stays in the conversation (older ones are dropped to save tokens).
The last stdout line is {"type":"result", "usage":{...}, "result": ...} for brains.run_driver.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import http.client
import io
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]   # the repo (code in nyx/)
LOG = ROOT / "results" / "brain_runs" / "api_brain.log"
DEFAULT_MODEL = "accounts/fireworks/routers/deepseek-v4p1-flash-1214-ultrafast"
DEFAULT_BASE = "https://api.fireworks.ai/inference/v1"
TOOLS = {"slip_windows", "slip_attach", "slip_act", "slip_observe", "slip_open", "slip_done", "slip_instant",
         "slip_find", "slip_wait", "slip_paste_diagram"}
PORT = int(os.environ.get("SLIP_API_BRAIN_PORT", "8793"))
IDLE_EXIT_S = 1800
BAD_ACT = re.compile(r"refus|\"error\"|error:|failed|not found|no such|did not|could not", re.I)

SYSTEM_EXTRA = """
How to be fast (every model call costs time):
- Put the WHOLE known sequence in ONE slip_act (up to 8 steps): click field, type, click next
  field, type, pick, click the button ... Only stop early where the next screen is unknown.
- When you are sure your slip_act finishes the request, send slip_done in the SAME response,
  right after that slip_act. It only counts if the act runs clean; otherwise you get the result
  and keep going.
- Never re-check with slip_observe when the act result already shows the change.
Always act through tool calls; never ask the user anything."""

ATTACHED_PROMPT = """The user typed this request into Nyx's bar:

  {goal}

You are already attached to the window the user was in (step 1 is done): its controls are below
and its frame follows. If the request is for a different app (a website when this window is not a
browser, a file task when it is not File Explorer ...), call slip_open with that app's name.
Then slip_act, then slip_done (with a short plain answer if the user asked a question).
Only work in the attached window (or the one slip_open gave you)."""


def log(msg: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(f"{time.strftime('%H:%M:%S')} {msg}\n")


_CRED_MAP = {
    "GEMINI_API_KEY": "Nyx/Gemini",
    "GOOGLE_API_KEY": "Nyx/Gemini",
    "OPENAI_API_KEY": "Nyx/OpenAI",
    "FIREWORKS_API_KEY": "Nyx/Fireworks",
    "OPENROUTER_API_KEY": "Nyx/OpenRouter",
    "ANTHROPIC_API_KEY": "Nyx/Anthropic",
    "XAI_API_KEY": "Nyx/xAI",
}


def read_win_cred(target: str) -> str:
    """Read a generic password from Windows Credential Manager (fast ctypes, no subprocess)."""
    if sys.platform != "win32" or not target:
        return ""
    try:
        import ctypes
        from ctypes import wintypes

        class CREDENTIAL(ctypes.Structure):
            _fields_ = [
                ("Flags", wintypes.DWORD), ("Type", wintypes.DWORD),
                ("TargetName", wintypes.LPWSTR), ("Comment", wintypes.LPWSTR),
                ("LastWritten", wintypes.FILETIME), ("CredentialBlobSize", wintypes.DWORD),
                ("CredentialBlob", ctypes.POINTER(ctypes.c_byte)), ("Persist", wintypes.DWORD),
                ("AttributeCount", wintypes.DWORD), ("Attributes", ctypes.c_void_p),
                ("TargetAlias", wintypes.LPWSTR), ("UserName", wintypes.LPWSTR),
            ]
        adv = ctypes.windll.advapi32
        adv.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.POINTER(CREDENTIAL))]
        adv.CredReadW.restype = wintypes.BOOL
        adv.CredFree.argtypes = [ctypes.c_void_p]
        p = ctypes.POINTER(CREDENTIAL)()
        if not adv.CredReadW(target, 1, 0, ctypes.byref(p)):
            return ""
        try:
            n = p.contents.CredentialBlobSize
            raw = ctypes.string_at(p.contents.CredentialBlob, n)
            return raw.decode("utf-16-le", errors="ignore").strip("\x00").strip()
        finally:
            adv.CredFree(p)
    except Exception:
        return ""


def find_api_key(env: str) -> str:
    key = os.environ.get(env, "").strip()
    if key:
        return key
    cred = _CRED_MAP.get(env.upper())
    if cred:
        key = read_win_cred(cred)
        if key:
            return key
    p = ROOT / ".secrets" / f"{env.lower()}.key"
    if p.exists():
        return p.read_text(encoding="utf-8").strip()
    return ""


def api_key(env: str) -> str:
    key = find_api_key(env)
    if not key:
        raise SystemExit(f"no API key: set {env} (or add it in /settings)")
    return key


class Api:
    """One kept-alive HTTPS connection (saves the TLS handshake on every call)."""

    def __init__(self, base: str, key: str) -> None:
        u = urllib.parse.urlsplit(base.rstrip("/"))
        self.host, self.path, self.key = u.netloc, u.path, key
        self.conn: http.client.HTTPSConnection | None = None

    def chat(self, body: dict[str, Any], timeout: float = 120) -> dict[str, Any]:
        data = json.dumps(body).encode()
        for attempt in range(4):
            try:
                if self.conn is None:
                    self.conn = http.client.HTTPSConnection(self.host, timeout=timeout)
                self.conn.request("POST", self.path + "/chat/completions", body=data, headers={
                    "Authorization": f"Bearer {self.key}", "Content-Type": "application/json"})
                r = self.conn.getresponse()
                raw = r.read()
            except (OSError, http.client.HTTPException):
                self.close()                       # stale keep-alive socket: reconnect once or twice
                if attempt < 3:
                    continue
                raise
            if r.status == 200:
                return json.loads(raw)
            if r.status in (429, 500, 502, 503) and attempt < 3:
                time.sleep(1.0 * (attempt + 1))
                continue
            raise RuntimeError(f"HTTP {r.status}: {raw.decode('utf-8', 'replace')[:400]}")
        raise RuntimeError("unreachable")

    def close(self) -> None:
        try:
            if self.conn:
                self.conn.close()
        finally:
            self.conn = None


def to_openai_tool(t: Any) -> dict[str, Any]:
    schema = dict(t.input_schema or {"type": "object", "properties": {}})
    schema.pop("title", None)
    return {"type": "function", "function": {"name": t.name, "description": (t.description or "")[:1500],
                                             "parameters": schema}}


def drop_old_frames(messages: list[dict[str, Any]], win: str = "") -> None:
    """Keep the newest frame of each of the last two windows (switching to Calculator must not
    lose the invoice: DeepSeek flipped back 38 times to look again). Called before adding a
    new frame for `win`."""
    framed = [m for m in messages if m.get("_frame")]
    other = next((m for m in reversed(framed) if m.get("_win") != win), None)
    for m in framed:
        if m is not other:
            m["content"] = "(older frame removed)"
            m.pop("_frame", None)



def compact_context(messages: list[dict[str, Any]], *, keep_recent_tools: int = 8,
                    max_old_tool_chars: int = 1200, max_old_assistant_chars: int = 700) -> None:
    """Bound conversation growth without losing current window state or tool-call pairing.

    Recent tool results stay verbatim. Older results retain their leading evidence and a clear
    truncation marker. Screenshot payloads are pruned separately by drop_old_frames().
    """
    tool_indices = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
    keep_tools = set(tool_indices[-keep_recent_tools:])
    for i, message in enumerate(messages):
        role = message.get("role")
        content = message.get("content")
        if role == "tool" and i not in keep_tools and isinstance(content, str):
            if len(content) > max_old_tool_chars:
                message["content"] = (content[:max_old_tool_chars].rstrip()
                                      + "\n[older tool output compacted; use the newest frame and recent results]")
        elif role == "assistant" and i < len(messages) - 12 and isinstance(content, str):
            if len(content) > max_old_assistant_chars:
                message["content"] = content[:max_old_assistant_chars].rstrip() + " [older narration compacted]"

def frame_msg(text: str, frame: str, win: str = "") -> dict[str, Any]:
    return {"role": "user", "_frame": True, "_win": win, "content": [
        {"type": "text", "text": text + (f" (window {win})" if win else "")},
        {"type": "image_url", "image_url": {"url": frame}}]}


WIN_RE = re.compile(r'"window":\s*(\d+)|attached to window (\d+)')


def split_result(res: Any) -> tuple[str, list[str]]:
    parts, frames = [], []
    for p in res.content:
        if getattr(p, "type", "") == "image":
            frames.append(f"data:{p.mime_type};base64,{p.data}")
        elif getattr(p, "type", "") == "text":
            parts.append(p.text)
    text = "\n".join(parts) or ("error" if res.is_error else "ok")
    return ("ERROR: " + text if res.is_error else text), frames


# ---------------------------------------------------------------- the MCP side (slip_mcp child)

def mcp_params(confirm: str) -> Any:
    from mcp import StdioServerParameters
    # The MCP server calls this mode "ask"; the bar exposes the same policy as "countdown".
    confirm_mode = "auto" if confirm == "auto" else "ask" if confirm in ("ask", "countdown") else "block"
    return StdioServerParameters(command=sys.executable, args=[str(ROOT / "nyx" / "slip_mcp.py")],
                                 env={**os.environ, "PYTHONIOENCODING": "utf-8",
                                      "SLIP_MCP_CONFIRM": confirm_mode})


class Slip:
    """A live MCP session to slip_mcp.py, kept open (warm server) or used once."""

    def __init__(self, confirm: str) -> None:
        self.confirm = confirm
        self._task: Any = None
        self.session: Any = None
        self.instructions = ""
        self.tools: list[dict[str, Any]] = []
        self.stamp = 0.0

    async def open(self) -> "Slip":
        """The session lives in its own task from open to close: anyio needs its contexts left in
        the task that entered them (closing from a job task used to crash the warm server)."""
        loop = asyncio.get_running_loop()
        self._ready: asyncio.Future = loop.create_future()
        self._closing = asyncio.Event()
        self._task = asyncio.create_task(self._own())
        await self._ready
        self.stamp = code_stamp()
        return self

    async def _own(self) -> None:
        from mcp import ClientSession
        from mcp.client.stdio import stdio_client
        errlog = open(LOG.with_name("api_brain_mcp.log"), "a", encoding="utf-8")
        try:
            async with stdio_client(mcp_params(self.confirm), errlog=errlog) as (read, write):
                async with ClientSession(read, write) as session:
                    init = await session.initialize()
                    self.instructions = init.instructions or ""
                    listed = await session.list_tools()
                    self.tools = [to_openai_tool(t) for t in listed.tools if t.name in TOOLS]
                    self.session = session
                    self._ready.set_result(True)
                    await self._closing.wait()
        except BaseException as e:
            if not self._ready.done():
                self._ready.set_exception(e if isinstance(e, Exception) else RuntimeError(repr(e)))
            elif not isinstance(e, (Exception, asyncio.CancelledError)):
                raise
        finally:
            self.session = None
            errlog.close()

    async def close(self) -> None:
        if getattr(self, "_task", None) is None:
            return
        self._closing.set()
        try:
            await asyncio.wait_for(asyncio.shield(self._task), timeout=5)
        except BaseException:
            self._task.cancel()
        self._task = None
        self.session = None

    async def call(self, name: str, args: dict[str, Any]) -> tuple[str, list[str]]:
        try:
            return split_result(await self.session.call_tool(name, args))
        except Exception as e:                    # tool raised: tell the model, keep going
            return f"ERROR: {e}", []


def code_stamp() -> float:
    """Newest mtime of Nyx's own .py files: a change means the warm child is stale."""
    best = 0.0
    for p in ROOT.glob("*.py"):
        try:
            best = max(best, p.stat().st_mtime)
        except OSError:
            pass
    return best


# ---------------------------------------------------------------- one request

SWITCH_GUARD = os.environ.get("SLIP_API_SWITCH_GUARD", "1") != "0"


def _switch_key(name: str, a: dict[str, Any]) -> str:
    v = a.get("app") if name == "slip_open" else a.get("window")
    return f"{name}:{str(v or '').strip().lower()}"


async def run_job(job: dict[str, Any], slip: Slip, api: Api, emit_line: Any = None) -> dict[str, Any]:
    model = job.get("model") or DEFAULT_MODEL
    usage = {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0}
    t0 = time.perf_counter()
    log(f"--- start model={model} window={job.get('window')} preattach={job.get('preattach', True)}")
    messages: list[dict[str, Any]] = [{"role": "system", "content": slip.instructions + SYSTEM_EXTRA}]
    extra, cur_win = "", ""
    if job.get("context"):
        extra += "\n" + str(job["context"]).strip()
    if job.get("sandbox"):
        extra += (f'\nThis is a File Explorer task: every file and folder you touch must stay inside '
                  f'{job["sandbox"]}.')
    if job.get("window") and job.get("preattach", True):
        ta = time.perf_counter()
        text, frames = await slip.call("slip_attach", {"window": str(job["window"]), "goal": job.get("goal", ""),
                                                       "sandbox": job.get("sandbox", "")})
        log(f"  pre-attach {round(time.perf_counter() - ta, 2)}s -> {text[:160]!r}")
        if job.get("sandbox"):
            extra += f' (slip_attach was given sandbox="{job["sandbox"]}")'
        messages.append({"role": "user", "content": ATTACHED_PROMPT.format(goal=job.get("goal", "")) + extra
                         + "\n\nslip_attach result:\n" + text[:12000]})
        m = WIN_RE.search(text)
        cur_win = (m.group(1) or m.group(2)) if m else str(job["window"])
        if frames:
            messages.append(frame_msg("Frame of the attached window:", frames[-1], cur_win))
    else:
        messages.append({"role": "user", "content": (job.get("prompt") or job.get("goal", "")) + extra})
    switches: list[str] = []                       # window switches since the last act
    done, final_text = False, ""
    max_turns = int(job.get("max_turns") or 40)
    for turn in range(max_turns):
        body: dict[str, Any] = {"model": model, "messages": [{k: v for k, v in m.items() if not k.startswith("_")}
                                                             for m in messages],
                                "tools": slip.tools, "tool_choice": "auto", "temperature": 0.2, "max_tokens": 4096}
        if job.get("reasoning_effort"):
            body["reasoning_effort"] = job["reasoning_effort"]
        tc = time.perf_counter()
        resp = await asyncio.to_thread(api.chat, body)
        u = resp.get("usage") or {}
        usage["input_tokens"] += int(u.get("prompt_tokens") or 0)
        usage["output_tokens"] += int(u.get("completion_tokens") or 0)
        usage["cache_read_input_tokens"] += int((u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
        msg = resp["choices"][0]["message"]
        calls = msg.get("tool_calls") or []
        log(f"turn {turn} {round(time.perf_counter() - tc, 2)}s in={u.get('prompt_tokens')} "
            f"out={u.get('completion_tokens')} calls={[c['function']['name'] for c in calls]}")
        messages.append({"role": "assistant", "content": msg.get("content") or "",
                         **({"tool_calls": calls} if calls else {})})
        if not calls:
            final_text = msg.get("content") or ""
            if final_text.strip() or turn == max_turns - 1:
                break                              # answered in text: take it
            messages.append({"role": "user", "content": "Keep going with the nyx tools. "
                                                        "When the request is done, call slip_done."})
            continue
        frames: list[str] = []
        act_clean = True
        for c in calls:
            name = c["function"]["name"]
            try:
                a = json.loads(c["function"].get("arguments") or "{}")
            except ValueError:
                a = {}
            if name not in TOOLS:
                text = f"unknown tool {name}"
            elif (name in ("slip_open", "slip_attach") and SWITCH_GUARD
                  and len(switches) >= 3 and _switch_key(name, a) in switches):
                text = ("NOT switched: you already went back and forth between these windows without "
                        "doing anything. The newest frame of both windows is above and your earlier results "
                        "hold their text. Act now in the current window with slip_act (or slip_done).")
            elif name == "slip_done" and not act_clean:
                text = ("slip_done NOT accepted: the slip_act sent with it had a refusal or error (see its "
                        "result). Fix that first, then call slip_done again.")
            else:
                ts = time.perf_counter()
                text, fr = await slip.call(name, a)
                frames += fr
                if name == "slip_act" and BAD_ACT.search(text):
                    act_clean = False
                if name == "slip_act":
                    switches.clear()
                elif name in ("slip_open", "slip_attach"):
                    switches.append(_switch_key(name, a))
                    m = WIN_RE.search(text)
                    if m:
                        cur_win = m.group(1) or m.group(2)
                log(f"  {name} {round(time.perf_counter() - ts, 2)}s {json.dumps(a, ensure_ascii=False)[:300]}"
                    f" -> {text[:200]!r}")
                try:
                    # Everything the model was told, per step (12-18: the 200-char log could not
                    # show whether a menu was in its control list).
                    with open(LOG.with_name("api_brain_steps.jsonl"), "a", encoding="utf-8") as _f:
                        _f.write(json.dumps({"t": time.strftime("%H:%M:%S"), "tool": name, "args": a,
                                             "result": text[:12000]}, ensure_ascii=False) + "\n")
                except Exception:
                    pass
                if name == "slip_done" and "not_done_yet" not in text:
                    # The end check can send it back (12-18 parity with Live): keep going then.
                    m = re.search(r'"answer":\s*"((?:[^"\\]|\\.)*)"', text)
                    done, final_text = True, (json.loads(f'"{m.group(1)}"') if m else str(a.get("answer") or ""))
            messages.append({"role": "tool", "tool_call_id": c["id"], "content": text[:12000]})
        if done:
            break
        if frames:
            drop_old_frames(messages, cur_win)
            messages.append(frame_msg("Latest frame of the window:", frames[-1], cur_win))
        compact_context(messages)
    if not done and os.environ.get("SLIP_HOOKS_LATE", "1") != "0":
        # Release the window (and slip_mcp's system-wide mouse/keyboard hooks) when the run ends
        # without slip_done: the warm server lives on for 30 min and kept them installed (12-18).
        try:
            await asyncio.wait_for(slip.call("slip_done", {"answer": ""}), 5)
        except Exception:
            pass
    wall = round(time.perf_counter() - t0, 1)
    log(f"--- end done={done} {wall}s usage={usage}")
    return {"type": "result", "subtype": "success" if done else "unfinished", "result": final_text,
            "usage": usage, "duration_s": wall, "model": model}


# ---------------------------------------------------------------- warm server

async def serve(args: argparse.Namespace) -> int:
    api = Api(args.base_url, api_key(args.key_env))
    my_stamp = (Path(__file__).resolve()).stat().st_mtime
    slips: dict[str, Slip] = {}
    busy = asyncio.Lock()
    last = [time.monotonic()]
    stop = asyncio.Event()

    async def get_slip(confirm: str) -> Slip:
        s = slips.get(confirm)
        if s is not None and (s.session is None or code_stamp() > s.stamp):
            await s.close()                        # code edited since: fresh child
            s = None
        if s is None:
            s = slips[confirm] = await Slip(confirm).open()
            log(f"[serve] slip_mcp child up (confirm={confirm})")
        return s

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            job = json.loads((await reader.readline()).decode("utf-8"))
        except ValueError:
            writer.close()
            return
        if job.get("ping"):
            writer.write(b'{"pong": true}\n')
            await writer.drain()
            writer.close()
            return
        async with busy:
            last[0] = time.monotonic()
            if (Path(__file__).resolve()).stat().st_mtime != my_stamp:
                writer.write(b'{"restart": true}\n')   # this file changed: the client runs it fresh
                await writer.drain()
                writer.close()
                stop.set()
                return
            confirm = job.get("confirm", "block")
            task = asyncio.create_task(_job(job, confirm))
            gone = asyncio.create_task(reader.read())  # EOF = client killed (bar's stop button)
            fin, _ = await asyncio.wait({task, gone}, return_when=asyncio.FIRST_COMPLETED)
            if task not in fin:
                task.cancel()
                log("[serve] client went away: run stopped")
                s = slips.pop(confirm, None)       # session state unknown after a cancel
                if s:
                    await s.close()
                return
            gone.cancel()
            try:
                out = task.result()
            except Exception as e:
                out = {"type": "result", "is_error": True, "result": f"{type(e).__name__}: {e}"[:400]}
                s = slips.pop(confirm, None)
                if s:
                    await s.close()
            writer.write((json.dumps(out, ensure_ascii=False) + "\n").encode("utf-8"))
            await writer.drain()
            writer.close()
            last[0] = time.monotonic()

    async def _job(job: dict[str, Any], confirm: str) -> dict[str, Any]:
        return await run_job(job, await get_slip(confirm), api)

    for attempt in range(25):                      # an old server may still hold the port for a moment
        try:
            server = await asyncio.start_server(handle, "127.0.0.1", PORT)
            break
        except OSError:
            if attempt == 24:
                raise
            await asyncio.sleep(0.2)
    log(f"[serve] listening on {PORT}")
    await get_slip("block")                        # warm up the usual child right away
    async with server:
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=30)
            except asyncio.TimeoutError:
                pass
            if not busy.locked() and time.monotonic() - last[0] > IDLE_EXIT_S:
                log("[serve] idle, exiting")
                break
    for s in slips.values():
        await s.close()
    return 0


def _send(job: dict[str, Any], timeout: float) -> dict[str, Any] | None:
    """Hand the job to the warm server; None when there is none (or it asked for a restart)."""
    try:
        sock = socket.create_connection(("127.0.0.1", PORT), timeout=1.0)
    except OSError:
        return None
    with sock:
        sock.settimeout(timeout)
        sock.sendall((json.dumps(job) + "\n").encode("utf-8"))
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = sock.recv(65536)
            if not chunk:
                break
            buf += chunk
    try:
        out = json.loads(buf.decode("utf-8"))
    except ValueError:
        return None
    return None if out.get("restart") else out


def _start_server(args: argparse.Namespace) -> bool:
    # Through a short-lived middle process: the server's parent is then gone, so the bar's stop
    # (taskkill /T on this client) never reaches the warm server.
    subprocess.run([sys.executable, str(Path(__file__).resolve()), "--spawn-server", "--base-url", args.base_url,
                    "--key-env", args.key_env], cwd=ROOT, stdin=subprocess.DEVNULL, timeout=20,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return _wait_server()


def _spawn_server(args: argparse.Namespace) -> int:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0) \
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--serve", "--base-url", args.base_url,
                      "--key-env", args.key_env], cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=open(LOG.with_name("api_brain_serve.log"), "a"), creationflags=flags, close_fds=True)
    return 0


def _wait_server() -> bool:
    for _ in range(100):                            # up to ~20 s (first import of the agent stack)
        time.sleep(0.2)
        try:
            with socket.create_connection(("127.0.0.1", PORT), timeout=0.5) as s:
                s.sendall(b'{"ping": true}\n')
                if b"pong" in s.recv(100):
                    return True
        except OSError:
            continue
    return False


async def run_once(job: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    slip = await Slip(job.get("confirm", "block")).open()
    api = Api(args.base_url, api_key(args.key_env))
    try:
        return await run_job(job, slip, api)
    finally:
        await slip.close()
        api.close()


# ---------------------------------------------------------------- selftest / main

def selftest(args: argparse.Namespace) -> int:
    api = Api(args.base_url, api_key(args.key_env))
    for i in range(2):                               # second call shows the kept-alive connection
        t = time.perf_counter()
        r = api.chat({"model": args.model, "max_tokens": 300,
                      "messages": [{"role": "user", "content": "Reply with just: ok"}],
                      **({"reasoning_effort": args.reasoning_effort} if args.reasoning_effort else {})})
        print(f"text#{i}: {time.perf_counter() - t:.2f}s -> {r['choices'][0]['message'].get('content')!r} "
              f"out={r['usage'].get('completion_tokens')}")
    try:
        from PIL import Image as PImage
        buf = io.BytesIO()
        PImage.new("RGB", (64, 64), (220, 30, 30)).save(buf, "JPEG")
        url = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
        t = time.perf_counter()
        r = api.chat({"model": args.model, "max_tokens": 300, "messages": [{"role": "user", "content": [
            {"type": "text", "text": "What colour is this square? One word."},
            {"type": "image_url", "image_url": {"url": url}}]}]})
        print(f"image: {time.perf_counter() - t:.2f}s -> {r['choices'][0]['message'].get('content')!r}")
    except Exception as e:
        print(f"image test failed: {e}")
    return 0


def emit(obj: dict[str, Any]) -> None:
    print(json.dumps(obj, ensure_ascii=False), flush=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--prompt", default="")
    ap.add_argument("--goal", default="")
    ap.add_argument("--window", default="")
    ap.add_argument("--sandbox", default="")
    ap.add_argument("--context", default="")
    ap.add_argument("--confirm", default="block")
    ap.add_argument("--mcp-config", default="", help="ignored (kept for older brains.json entries)")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--base-url", default=DEFAULT_BASE)
    ap.add_argument("--key-env", default="FIREWORKS_API_KEY")
    ap.add_argument("--reasoning-effort", default=os.environ.get("SLIP_API_REASONING", ""))
    ap.add_argument("--max-turns", type=int, default=40)
    ap.add_argument("--no-warm", action="store_true", default=os.environ.get("SLIP_API_WARM", "1") == "0")
    ap.add_argument("--no-preattach", action="store_true", default=os.environ.get("SLIP_API_PREATTACH", "1") == "0")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--serve", action="store_true")
    ap.add_argument("--spawn-server", action="store_true")
    args = ap.parse_args()
    if args.spawn_server:
        return _spawn_server(args)
    if args.selftest:
        return selftest(args)
    if args.serve:
        return asyncio.run(serve(args))
    job = {"prompt": args.prompt, "goal": args.goal, "window": args.window, "sandbox": args.sandbox,
           "context": args.context, "confirm": args.confirm, "model": args.model,
           "reasoning_effort": args.reasoning_effort, "max_turns": args.max_turns,
           "preattach": not args.no_preattach}
    try:
        out = None
        if not args.no_warm:
            out = _send(job, timeout=900)
            if out is None:
                time.sleep(0.3)                     # a restarting server lets go of the port
            if out is None and _start_server(args):
                out = _send(job, timeout=900)
        if out is None:
            out = asyncio.run(run_once(job, args))
        emit(out)
        return 0 if not out.get("is_error") else 1
    except Exception as e:
        log(f"ERROR {e!r}")
        emit({"type": "result", "is_error": True, "result": f"{type(e).__name__}: {e}"[:400]})
        return 1


if __name__ == "__main__":
    sys.exit(main())
