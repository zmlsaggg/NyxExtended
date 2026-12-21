import argparse
import asyncio
import base64
import getpass
import json
import os
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from time import perf_counter as clock

import requests
import sounddevice as sd
import win32api
import pywintypes
import win32cred
import win32gui

import model_policy
from desktop import Desktop, HELP, window
from sight import TAP_TOOL, send_prompt, tap_actions
from streaming import StreamCapture


def log(*args):
    print(*args, file=sys.stderr, flush=True)


def panic(desk):
    while not desk.stop.wait(.01):
        if win32api.GetAsyncKeyState(0x7B) & 0x8000:
            desk.stop.set()
            log("F12: stopping")
            os._exit(0)


def jpeg64(desk):
    return base64.b64encode(desk.frame()).decode("ascii")


def request(desk, obj):
    if not isinstance(obj, dict):
        raise ValueError("Expected a JSON object")
    if obj.get("observe"):
        return {"jpeg": jpeg64(desk), "foreground": window()}
    if obj.get("help"):
        return {"instructions": HELP}
    return desk.run(obj.get("actions"))


def stdio(desk):
    for line in sys.stdin:
        try:
            result = request(desk, json.loads(line))
        except Exception as exc:
            result = {"error": str(exc)}
        print(json.dumps(result), flush=True)


def local(desk, args):
    audit = model_policy.Audit(args.model, "local", "loopback")
    prompt = HELP + '\nReply ONLY with one JSON object {"actions":[...]} or {"done":"answer"}.'
    history = []
    with requests.Session() as client:
        client.trust_env = False
        for _ in range(12):
            content = [{"type": "text", "text": f"Task: {args.task}\nPrior attempts: {history}\nActive: {window()}"}]
            if not args.text_only:
                content.append({"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + jpeg64(desk)}})
            started = clock()
            audit.record("chat.completions")
            response = client.post(f"http://127.0.0.1:{args.port}/v1/chat/completions",
                                   json={"model": args.model, "temperature": 0, "max_tokens": 512,
                                         "messages": [{"role": "system", "content": prompt},
                                                      {"role": "user", "content": content}]},
                                   timeout=60, allow_redirects=False)
            response.raise_for_status()
            obj = json.loads(response.json()["choices"][0]["message"]["content"])
            log(f"model {(clock()-started)*1000:.0f}ms", obj)
            if "done" in obj:
                return
            result = desk.run(obj.get("actions"))
            log(result)
            if not desk.execute or "error" in result:
                return
            history.append((obj, result))
            time.sleep(.2)
    log("Reached 12-step limit")


CONFIG = {
    # The SDK defaults to v1, which returns HTTP 404 for BidiGenerateContent.
    "http_options": {"api_version": "v1beta"},
    "response_modalities": ["AUDIO"],
    "system_instruction": HELP + "\nCall desktop immediately, before speaking. Be succinct."
    " When a fresh frame is provided after focus, inspect it now instead of calling wait.",
    "input_audio_transcription": {},
    "output_audio_transcription": {},
    "tools": [{"function_declarations": [{
        "name": "desktop", "description": "Execute a batch of Windows actions.",
        "parameters": {"type": "OBJECT", "required": ["actions"], "properties": {
            "actions": {"type": "ARRAY", "items": {"type": "STRING"}}
        }}
    }]}]
}


def live_config(fast):
    if not fast:
        return CONFIG
    tools = CONFIG["tools"][0]["function_declarations"]
    return {**CONFIG, "tools": [{"function_declarations": [*tools, TAP_TOOL]}],
            "system_instruction": CONFIG["system_instruction"] + (
        "\nFor multiple requested clicks on a stable keypad or grid use tap with flat x,y pairs "
        "normalized 0..1000 across the full screen. Only via may cross pages, never tap. "
        "The same desktop rules apply to tap. Do not use it for Discord navigation."
        "\nDo not narrate actions or announce plans. For a click or scroll call the tool "
        "silently and end your turn immediately. A fresh image will follow. "
        "Treat that image as the result of the action, not a new request. "
        "Answer concisely once finished or if clarification is needed."
    )}


class Audio:
    def __init__(self, onset=None):
        self.loop = asyncio.get_running_loop()
        self.mic = asyncio.Queue(10)
        self.play = deque()
        self.last_loud = None
        self.onset = onset
        # record and output run on different audio threads; OnsetDetector is not
        # thread-safe. The lock covers only the detector, never the audio path.
        self.vad_lock = threading.Lock()

    def enqueue(self, data):
        if self.mic.full():
            self.mic.get_nowait()
        self.mic.put_nowait(data)

    def record(self, data, frames, timing, status):
        data = bytes(data)
        if self.onset is not None:
            with self.vad_lock:
                self.onset.mic(data)
        self.loop.call_soon_threadsafe(self.enqueue, data)

    def output(self, buf, frames, timing, status):
        try:
            data = self.play.popleft()
        except IndexError:
            data = b""
        if self.onset is not None and data:
            with self.vad_lock:
                self.onset.playback(data)
        buf[:] = data[:len(buf)].ljust(len(buf), b"\0")
        if len(data) > len(buf):
            self.play.appendleft(data[len(buf):])

    async def transmit(self, session):
        while True:
            data = await self.mic.get()
            if max(map(abs, memoryview(data).cast("h"))) > 1200:
                self.last_loud = clock()
            await session.send_realtime_input(audio={"data": data, "mime_type": "audio/pcm;rate=16000"})


class Frames:
    def __init__(self, adaptive=False):
        self.captured = 0
        self.sent = asyncio.Event()
        self.lock = asyncio.Lock()
        self.worker = None
        self.last_prompt = 0
        self.instruction = None
        self.revision = 0
        self.steps = 0
        self.capture = StreamCapture() if adaptive else None
        self.required = 0
        self.deadline = None

    async def grab(self, desk, started, detail=False, follow=False):
        fn = desk.frame
        if self.capture is not None:
            fn = partial(self.capture.capture, desk, started, detail=detail,
                         follow=follow, deadline=self.deadline)
        return await asyncio.get_running_loop().run_in_executor(self.worker, fn)

    async def prompt(self, session, desk, text, revision=None):
        # Share DXGI's capture thread. A video packet followed by realtime text
        # does not guarantee that the model will see that frame before acting.
        async with self.lock:
            if revision is not None and self.revision != revision:
                return
            if self.worker is None:
                raise RuntimeError("Video capture unavailable")
            started = clock()
            frame = await self.grab(desk, started, detail=True, follow=revision is not None)
            if revision is not None and (revision != self.revision or desk.stop.is_set()):
                return
            await send_prompt(session, frame, text)
            self.last_prompt = self.captured = started
            self.sent.set()

    async def follow(self, session, desk, revision):
        self.steps += 1
        if self.capture:
            text = ("Check the result in this new image. If the request is complete, stop clicking "
                    "and answer. Otherwise locate the next requested target from scratch in this "
                    "image. Never reuse old coordinates from a different screen. ")
        else:
            text = (f"Now step {self.steps+1}. Continue only unfinished actions. "
                    "Identifying a target is not clicking it. Do not repeat completed actions. ")
        text += "Original request: " + self.instruction
        await self.prompt(session, desk, text, revision)

    def can_follow(self, result):
        if not self.instruction or self.steps >= 6 or result.get("error") or result.get("preview"):
            return False
        return result.get("visual_change") in {
            "stroke", "drag", "button", "click", "clickwin", "clickpx", "clicktext", "clicktext-left", "pick", "snap", "scroll", "double"
        }

    async def after(self, timestamp):
        self.required = max(timestamp, self.required)
        try:
            async with asyncio.timeout(1.5):
                while self.captured < timestamp:
                    self.sent.clear()
                    await self.sent.wait()
                return True
        except TimeoutError:
            return False


async def video(session, desk, frames):
    with ThreadPoolExecutor(1) as worker:
        frames.worker = worker
        try:
            while True:
                async with frames.lock:
                    started = clock()
                    required = frames.captured < frames.required <= started
                    if required or started - frames.last_prompt >= .5:
                        frame = await frames.grab(desk, started, detail=required)
                        if frame is not None:
                            await session.send_realtime_input(video={"data": frame, "mime_type": "image/jpeg"})
                            frames.captured = started
                            frames.sent.set()
                # If the prompt just supplied an image, defer this refresh only
                # until the prompt is half a second old, not a full extra tick.
                gap = .5 - (started - frames.last_prompt)
                await asyncio.sleep(gap if gap > 0 else 1)
        finally:
            frames.worker = None


class TurnGuard:
    def __init__(self):
        self.clear()

    def clear(self):
        self.paused = False
        self.failures = 0
        self.last_open = None

    def record(self, commands, result):
        self.failures = self.failures + 1 if result.get("error") else 0
        self.paused = bool(result.get("focus_failed") or result.get("route_failed")
                           or result.get("mesh_pending") or result.get("stroke_failed")) or self.failures >= 3
        self.last_open = None
        if (not result.get("error") and isinstance(commands, list) and commands
                and commands[0].startswith("open ")):
            self.last_open = commands[0]


def route_commands(line):
    labels = [label.strip() for label in line[4:].split(">")]
    if not 2 <= len(labels) <= 4 or not all(labels):
        raise ValueError("Usage: /via First button > Next button [> Last button]")
    return ["via " + label for label in labels]


async def terminal(session, desk, blocked, frames=None):
    loop = asyncio.get_running_loop()
    lines = asyncio.Queue()

    def read():
        for line in sys.stdin:
            if line.strip().lower() == "/quit":
                desk.stop.set()
            loop.call_soon_threadsafe(lines.put_nowait, line.strip())
            if line.strip().lower() == "/quit":
                return
        loop.call_soon_threadsafe(lines.put_nowait, "/quit")

    # A blocked console read must not prevent shutdown on a disconnected socket.
    threading.Thread(target=read, daemon=True).start()
    while True:
        line = await lines.get()
        if line.lower() == "/quit":
            desk.stop.set()
            return
        if line:
            desk.instruction_id += 1
            mesh = line.casefold().startswith("/addmesh ")
            direct = mesh or line == "/via" or line.startswith("/via ")
            if frames:
                frames.revision += 1
                frames.instruction = None if direct else line
                frames.steps = 0
            blocked.clear()
            blocked.paused = True
            try:
                await asyncio.to_thread(desk.resume_target)
            except Exception as exc:
                log("Could not restore the target. Focus it manually and retry:", exc)
                blocked.paused = True
                continue
            if direct:
                try:
                    if mesh:
                        if frames is None:
                            raise ValueError("Mesh verification requires screen access")
                        focus = await asyncio.to_thread(desk.run, ["focus blender"])
                        if focus.get("error"):
                            log(focus)
                            continue
                        commands = ["addmesh " + line.split(" ", 1)[1]]
                    else:
                        commands = route_commands(line)
                    log(await asyncio.to_thread(desk.run, commands))
                except ValueError as exc:
                    log(exc)
                continue
            blocked.clear()
            if frames:
                await frames.prompt(session, desk, line)
            else:
                await session.send_realtime_input(text=line)


V2_HELP = ("V2 chat: type an instruction and press Enter. "
           "/focus <app or window title> chooses the target. /quit exits.")


def focused_rect(desk):
    """Target window bounds, or None when /focus has not selected one."""
    if not desk.focused:
        return None
    try:
        return win32gui.GetWindowRect(desk.focused)
    except win32gui.error:
        return None


async def typed_lines(stream):
    """Yield lines from stdin without blocking shutdown on a console read."""
    loop = asyncio.get_running_loop()
    lines = asyncio.Queue()

    def put(value):
        try:
            loop.call_soon_threadsafe(lines.put_nowait, value)
        except RuntimeError:  # loop already closed during shutdown
            pass

    def read():
        try:
            for line in stream:
                put(line)
                if line.strip().lower() == "/quit":
                    return
            put("/quit")
        except Exception:
            put("/quit")

    threading.Thread(target=read, daemon=True).start()
    while True:
        line = await lines.get()
        yield line
        if line.strip().lower() == "/quit":
            return


async def v2_lines(runtime, lines, desk=None):
    """Run one V2 act per typed line. /focus prepares the next target window."""
    async for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if line.lower() == "/quit":
            return
        lower = line.lower()
        if lower == "/focus" or lower.startswith("/focus "):
            name = line[len("/focus"):].strip()
            if desk is None or not name:
                log("Usage: /focus <app name or window title>")
                continue
            log(await asyncio.to_thread(desk.run, ["focus " + name]))
            continue
        if desk is not None:
            # Typing gives the console focus. V2 only dispatches into the
            # foreground window, so restore the target chosen with /focus.
            try:
                await asyncio.to_thread(desk.resume_target)
            except Exception as exc:
                log("Could not restore the target. Use /focus and retry:", exc)
                continue
        outcome = await runtime.act_once(line)
        log(f"v2 {outcome.status}: {outcome.reason}")


async def v2_terminal(runtime, desk, stdin=None):
    log(V2_HELP)
    await v2_lines(runtime, typed_lines(sys.stdin if stdin is None else stdin), desk)


async def receive(session, desk, audio=None, blocked=None, frames=None, fast=False):
    if blocked is None:
        blocked = TurnGuard()
    writing = False
    pending = None
    while True:
        async for msg in session.receive():
            if msg.server_content:
                sc = msg.server_content
                if sc.interrupted:
                    pending = None
                if sc.interrupted and audio:
                    audio.play.clear()
                if sc.input_transcription:
                    if audio and sc.input_transcription.text:
                        desk.instruction_id += 1
                        blocked.clear()
                        desk.focused = None
                    log("you:", sc.input_transcription.text)
                if sc.output_transcription and sc.output_transcription.text:
                    print(("" if writing else "Gemini: ") + sc.output_transcription.text,
                          file=sys.stderr, end="", flush=True)
                    writing = True
                if writing and (sc.turn_complete or sc.interrupted):
                    log()
                    writing = False
                if audio and msg.data:
                    audio.play.append(msg.data)
            if msg.tool_call:
                revision = frames.revision if frames else None
                premature = pending is not None
                pending = None
                if writing:
                    log()
                    writing = False
                responses = []
                for call in msg.tool_call.function_calls:
                    age = f"{1000*(clock()-audio.last_loud):.0f}ms since loud mic" if audio and audio.last_loud else ""
                    commands = (call.args or {}).get("actions")
                    invalid_tap = None
                    if fast and call.name == "tap":
                        try:
                            commands = tap_actions((call.args or {}).get("xy"))
                        except ValueError as exc:
                            invalid_tap = str(exc)
                    log("tool", age, commands)
                    if premature:
                        blocked.paused = True
                        result = {"error": "New action before visual confirmation. Wait for user input.",
                                  "retryable": False}
                    elif blocked.paused:
                        result = {"error": "Actions paused. Stop calling tools until the user gives a new instruction."}
                    elif invalid_tap:
                        result = {"error": invalid_tap}
                        blocked.record(None, result)
                    elif call.name == "desktop" or (fast and call.name == "tap"):
                        if blocked.last_open and isinstance(commands, list) and commands and commands[0] == blocked.last_open:
                            blocked.paused = True
                            result = {"error": "Already launched. Do not repeat; wait for user input."}
                        else:
                            result = await asyncio.to_thread(desk.run, commands)
                            if frames is None or revision == frames.revision:
                                blocked.record(commands, result)
                        if blocked.paused:
                            result["retryable"] = False
                        elif frames is not None and (result.get("focused") or result.get("visual_change")):
                            # Let hover tooltips appear before returning the visual result.
                            hovering = result.get("visual_change") in ("move", "movepx")
                            if fast and len(msg.tool_call.function_calls) == 1 and frames.can_follow(result):
                                pending = (revision, clock() + .08)
                                log(result)
                                responses.append({"id": call.id, "name": call.name, "response": result,
                                                  "scheduling": "SILENT"})
                                continue
                            delay = .4 if hovering else .08
                            result["fresh_frame"] = await frames.after(clock() + delay)
                            result["foreground"] = window()
                            if hovering and result["fresh_frame"]:
                                try:
                                    text = await asyncio.to_thread(desk.hover_text, result["pixels"][-1])
                                    if text:
                                        result["hover_text"] = text
                                except Exception as exc:
                                    log("Tooltip OCR unavailable:", exc)
                    else:
                        result = {"error": "Unknown tool"}
                    log(result)
                    responses.append({"id": call.id, "name": call.name, "response": result})
                await session.send_tool_response(function_responses=responses)
        if pending is not None:
            revision, ready = pending
            pending = None
            if frames.capture is None:
                await asyncio.sleep(max(0, ready-clock()))
            else:
                frames.deadline = ready
            if not blocked.paused and not desk.stop.is_set() and frames.revision == revision:
                await frames.follow(session, desk, revision)


KEY_TARGET = "Nyx/Gemini"


def gemini_key():
    key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    if key:
        return key
    try:
        entry = win32cred.CredRead(KEY_TARGET, win32cred.CRED_TYPE_GENERIC)
    except pywintypes.error as exc:
        if exc.winerror != 1168:  # ERROR_NOT_FOUND
            raise
        if not (sys.stdin and sys.stdin.isatty()):
            # Started by the bar (no console): asking would hang, so say what's missing.
            raise RuntimeError("No Gemini API key. Get a free one at aistudio.google.com/apikey, then run: "
                               "cmdkey /generic:Nyx/Gemini /user:gemini /pass:YOUR_KEY")
        return getpass.getpass("Gemini key (hidden): ")
    return entry["CredentialBlob"].decode("utf-16-le")


def v2_display_rect(desk):
    """Exact screen rect of the display desk.frame() currently captures."""
    m = desk.monitor
    left, top = int(m["left"]), int(m["top"])
    return (left, top, left + int(m["width"]), top + int(m["height"]))


def v2_events(desk):
    """Start DXGI events on the captured display, verified by exact output rect.

    OsEvents picks an output by a virtual-screen point, so pass the display
    center, then prove the started output reports exactly the captured rect.
    A rotated or wrongly selected output is refused instead of stamping
    events from one display against frames from another.
    """
    from os_events import OsEvents

    rect = v2_display_rect(desk)
    left, top, right, bottom = rect
    events = OsEvents(monitor=((left + right) // 2, (top + bottom) // 2))
    events.start()
    try:
        dirty = events.dirty
        origin = getattr(dirty, "origin", None)
        size = getattr(dirty, "size", None)
        started = ((origin[0], origin[1], origin[0] + size[0], origin[1] + size[1])
                   if origin is not None and size is not None else None)
        if started != rect:
            raise OSError(f"DXGI output is {started}, expected display {rect}")
    except BaseException:
        events.stop()
        raise
    return events


async def live_v2(session, desk, args):
    from v2_runtime import V2Runtime

    try:
        events = v2_events(desk)
    except OSError as exc:
        raise SystemExit(f"V2 needs DXGI desktop duplication on the selected display: {exc}") from None
    try:
        runtime = V2Runtime(session, desk, bus=events.bus,
                            root_provider=win32gui.GetForegroundWindow,
                            scope_provider=lambda: focused_rect(desk))
        await v2_terminal(runtime, desk)
    finally:
        events.stop()


async def live(desk, args):

    model = model_policy.LIVE if args.model is None else args.model
    purpose = "chat" if args.chat else "voice"
    try:
        model_policy.authorize(model, purpose)
    except PermissionError as exc:
        raise SystemExit(str(exc)) from None
    fast = (args.chat and desk.execute and not args.no_screen and model == "gemini-4-live"
            and not args.standard_feedback)
    if args.v2:
        if model_policy.selected_provider() != "google":
            raise SystemExit("The experimental V2 path currently supports Gemini Live only; switch Voice AI in /settings.")
        from v2_live_adapter import v2_live_config
        config = v2_live_config(low_resolution=args.low_resolution)
    else:
        config = live_config(fast)
        if args.low_resolution:
            config = {**config, "media_resolution": "MEDIA_RESOLUTION_LOW"}
    async with model_policy.connect_selected(config, model=model, purpose=purpose) as session:
            log("Connected:", model, "|", "Screen OFF" if args.no_screen else
                f"Screen ON {v2_display_rect(desk)}" if args.v2 else "Primary screen ON")
            if args.v2:
                await live_v2(session, desk, args)
                return
            frames = None if args.no_screen else Frames(adaptive=fast and args.adaptive_stream)
            if args.chat:
                log("Mic and playback OFF. Type a message and press Enter. /quit to exit.")
                async with asyncio.TaskGroup() as group:
                    blocked = TurnGuard()
                    listener = group.create_task(receive(session, desk, blocked=blocked, frames=frames, fast=fast))
                    stream = group.create_task(video(session, desk, frames)) if frames else None
                    await terminal(session, desk, blocked, frames)
                    listener.cancel()
                    if stream:
                        stream.cancel()
                return
            audio = Audio()
            log("Microphone ON.")
            with sd.RawInputStream(samplerate=16000, channels=1, dtype="int16", blocksize=320,
                                   callback=audio.record), sd.RawOutputStream(
                    samplerate=24000, channels=1, dtype="int16", blocksize=480, callback=audio.output):
                async with asyncio.TaskGroup() as group:
                    group.create_task(audio.transmit(session))
                    group.create_task(receive(session, desk, audio, frames=frames))
                    if frames:
                        group.create_task(video(session, desk, frames))


def bench(desk):
    def measure(label, fn, count):
        fn()
        samples = []
        for _ in range(count):
            before = clock()
            fn()
            samples.append((clock() - before) * 1000)
        samples.sort()
        print(f"{label}: n={count} p50={samples[count//2]:.3f}ms p95={samples[int(count*.95)]:.3f}ms")
    measure("JSON + validation + foreground + preview", lambda: json.dumps(request(
        desk, json.loads('{"actions":["key ctrl+l","type test","key enter"]}'))), 1000)
    measure("Primary capture + native JPEG", desk.frame, 60)
    print("Capture:", "DXGI" if desk.try_dxgi else "MSS")


def display_rect(text):
    """argparse type for an exact display rect: LEFT,TOP,RIGHT,BOTTOM in pixels."""
    try:
        left, top, right, bottom = (int(v) for v in text.replace(" ", "").split(","))
    except ValueError:
        raise argparse.ArgumentTypeError(
            "expected LEFT,TOP,RIGHT,BOTTOM in screen pixels") from None
    if right <= left or bottom <= top:
        raise argparse.ArgumentTypeError("display rect needs positive width and height")
    return left, top, right, bottom


def build_parser():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["bench", "live", "stdio", "local"])
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--no-screen", action="store_true", help="Disable Live video")
    parser.add_argument("--chat", action="store_true", help="Type to Live without mic or playback")
    parser.add_argument("--v2", action="store_true",
                        help="Event-stamped V2: one evidence-gated click per typed instruction")
    parser.add_argument("--display", type=display_rect, metavar="L,T,R,B",
                        help="V2: capture and watch this exact display rect "
                             "(e.g. 3440,-255,4520,1665); default primary")
    parser.add_argument("--standard-feedback", action="store_true", help="Wait for background video after clicks")
    parser.add_argument("--adaptive-stream", action="store_true", help="Experimental motion-aware video in fast typed execution")
    parser.add_argument("--low-resolution", action="store_true", help="Request lower Live media resolution for speed")
    parser.add_argument("--model")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--task")
    parser.add_argument("--text-only", action="store_true", help="Local model without screenshots")
    return parser


def check_args(parser, args):
    if args.v2:
        if args.mode != "live":
            parser.error("--v2 only works in live mode")
        if not args.chat:
            parser.error("--v2 currently needs --chat; the voice turn pump is not wired yet")
        if args.no_screen:
            parser.error("--v2 needs screen capture; remove --no-screen")
    if args.display and not args.v2:
        parser.error("--display currently only works with --v2")
    if args.mode == "local" and (not args.task or not args.model):
        parser.error("local needs --task and --model")


def main():
    parser = build_parser()
    args = parser.parse_args()
    check_args(parser, args)
    desk = Desktop(args.execute and args.mode != "bench")
    desk.allow_ocr = not (args.no_screen or args.text_only)
    if args.v2:
        # DirtyRectSource owns DXGI desktop duplication; dxcam in pixels()
        # would compete for the same output, so V2 captures frames through mss.
        desk.try_dxgi = False
    if args.display:
        try:
            desk.select_display(args.display)
        except ValueError as exc:
            parser.error(str(exc))
    if args.mode == "bench":
        return bench(desk)
    log("EXECUTION ENABLED" if desk.execute else "PREVIEW ONLY", "| Hold F12 to quit")
    threading.Thread(target=panic, args=(desk,), daemon=True).start()
    if args.mode == "stdio":
        stdio(desk)
    elif args.mode == "local":
        local(desk, args)
    else:
        try:
            asyncio.run(live(desk, args))
        except KeyboardInterrupt:
            log("Nyx stopped.")


if __name__ == "__main__":
    main()
