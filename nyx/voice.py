"""Voice I/O for the streaming agent (Skydive-style: talk to it, talk over it).

MicSource streams 16 kHz int16 mono audio to Gemini Live in 20 ms blocks, from the
microphone or, for tests, from a WAV file played in real time (so the whole voice path can
be exercised without opening the mic). An energy onset detector (vad_halt) watches the
same blocks: when the user starts talking it calls on_onset at once, so queued input is
dropped locally before any cloud round trip.

Speaker plays the model's 24 kHz voice replies (optional) and feeds them to the detector's
echo guard, so the agent's own voice does not interrupt it.
"""
from __future__ import annotations

import asyncio
import atexit
import os
import threading
import time
import wave
from collections import deque
from pathlib import Path
from typing import Callable

import numpy as np

from vad_halt import OnsetDetector

RATE = 16000
BLOCK = 320                      # 20 ms
OUT_RATE = 24000


def load_wav_16k(path: str | Path) -> bytes:
    """Mono int16 at 16 kHz, resampled linearly if needed."""
    with wave.open(str(path), "rb") as w:
        ch, width, rate, n = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
        raw = w.readframes(n)
    if width != 2:
        raise ValueError("need 16-bit PCM")
    a = np.frombuffer(raw, np.int16).astype(np.float32)
    if ch > 1:
        a = a.reshape(-1, ch).mean(axis=1)
    if rate != RATE:
        x = np.linspace(0, len(a) - 1, int(len(a) * RATE / rate))
        a = np.interp(x, np.arange(len(a)), a)
    return np.clip(a, -32768, 32767).astype(np.int16).tobytes()


class EchoCanceller:
    """WebRTC's echo canceller (the one Chrome and Meet use, via LiveKit's wheel): the speaker
    output is the reference, and the agent's own voice is subtracted from the mic. Offline
    12-18: 40 dB of echo removed, the user's voice over it kept, 0.1 ms per 10 ms frame. With
    it the mic stays open while the agent talks (full duplex): talking over it works, and its
    own voice no longer cuts it off. SLIP_AEC=0 turns it off (the old silence gate then)."""

    FRAME = 160                                  # 10 ms at 16 kHz

    def __init__(self) -> None:
        from livekit import rtc
        self.rtc = rtc
        self.apm = rtc.AudioProcessingModule(echo_cancellation=True, noise_suppression=True,
                                             high_pass_filter=True, auto_gain_control=False)
        self.lock = threading.Lock()
        self._far = np.zeros(0, np.int16)
        self.delay_ms = 0
        self.uses_loopback = False       # SystemAudioRef is feeding the far reference (not Speaker TTS)
        self.last_far_loud_at = 0.0      # monotonic: when system audio/TTS was last loud

    @staticmethod
    def create() -> "EchoCanceller | None":
        import os
        if os.environ.get("SLIP_AEC", "1") == "0":
            return None
        try:
            return EchoCanceller()
        except Exception:
            return None

    def far16(self, pcm16: bytes) -> None:
        """Far reference already at the mic's 16 kHz (system audio loopback)."""
        a = np.frombuffer(pcm16, np.int16)
        if not a.size:
            return
        try:
            if float(np.sqrt(np.mean(a.astype(np.float32) ** 2))) > 160.0:
                self.last_far_loud_at = time.monotonic()
        except Exception:
            pass
        with self.lock:
            self._far = np.concatenate([self._far, a])
            while self._far.size >= self.FRAME:
                fr, self._far = self._far[:self.FRAME], self._far[self.FRAME:]
                self.apm.process_reverse_stream(self.rtc.AudioFrame(fr.tobytes(), RATE, 1, self.FRAME))

    def far(self, pcm24: bytes) -> None:
        """What the speaker is playing now (24 kHz), resampled to the mic's 16 kHz."""
        a = np.frombuffer(pcm24, np.int16)
        if not a.size:
            return
        n = int(round(a.size * RATE / OUT_RATE))
        b = np.interp(np.linspace(0, a.size - 1, n), np.arange(a.size), a.astype(np.float32)).astype(np.int16)
        self.far16(b.tobytes())

    def near(self, pcm16: bytes) -> bytes:
        out = bytearray()
        step = self.FRAME * 2
        with self.lock:
            for i in range(0, len(pcm16) - step + 1, step):
                fr = self.rtc.AudioFrame(pcm16[i:i + step], RATE, 1, self.FRAME)
                if self.delay_ms:
                    self.apm.set_stream_delay_ms(self.delay_ms)
                self.apm.process_stream(fr)
                out += bytes(fr.data)
        return bytes(out) if out else pcm16


class MediaDucker:
    """Lower other apps' volume while the user is talking (phone-style ducking), then restore.
    Best effort and off with SLIP_DUCK_MEDIA=0; any failure leaves volumes untouched."""

    LEVEL = 0.22
    HOLD_S = 0.9

    def __init__(self) -> None:
        self.until = 0.0
        self.saved: list[tuple[object, float]] = []
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        if os.environ.get("SLIP_DUCK_MEDIA", "1") == "0":
            return
        # Don't import pycaw/comtypes here: soundcard (loopback) may already have set this
        # thread's COM mode, and comtypes then refuses to import ("Cannot change thread mode
        # after it is set"), which silently disabled ducking. The worker imports in its own
        # thread with its own COM apartment.
        import importlib.util
        if importlib.util.find_spec("pycaw") is None or importlib.util.find_spec("comtypes") is None:
            return
        self.thread = threading.Thread(target=self._run, name="nyx-media-duck", daemon=True)
        self.thread.start()
        atexit.register(self.close)

    def _restore(self) -> None:
        with self.lock:
            saved, self.saved = self.saved, []
        for vol, cur in saved:
            try:
                vol.SetMasterVolume(cur, None)
            except Exception:
                pass

    def _run(self) -> None:
        try:
            import comtypes
            try:
                comtypes.CoInitialize()
            except Exception:
                pass
            from pycaw.pycaw import AudioUtilities
            own = os.getpid()
            while not self.stop.wait(0.05):
                if time.monotonic() < self.until:
                    with self.lock:
                        if self.saved:
                            continue
                    try:
                        sessions = AudioUtilities.GetAllSessions()
                    except Exception:
                        sessions = []
                    for s in sessions:
                        try:
                            if not getattr(s, "Process", None) or getattr(s, "ProcessId", own) == own:
                                continue
                            vol = getattr(s, "SimpleAudioVolume", None)
                            if vol is None:
                                continue
                            cur = float(vol.GetMasterVolume())
                            if cur > self.LEVEL:
                                vol.SetMasterVolume(self.LEVEL, None)
                                with self.lock:
                                    self.saved.append((vol, cur))
                        except Exception:
                            continue
                elif self.saved:
                    self._restore()
        except Exception:
            self._restore()
        finally:
            self._restore()

    def poke(self, seconds: float = HOLD_S) -> None:
        self.until = max(self.until, time.monotonic() + seconds)

    def close(self) -> None:
        self.stop.set()
        self.until = 0.0
        self._restore()


class MicSource:
    """Audio blocks for Live. `script` is a list of (start_seconds, wav_path) to play instead
    of the microphone; silence fills the gaps."""

    def __init__(self, on_onset: Callable[[], None] | None = None, *,
                 script: list[tuple[float, str]] | None = None) -> None:
        self.loop = asyncio.get_running_loop()
        # 12-18: the mic opened only after Live had connected and the run had started, and the
        # queue held 1 s, so "play" in "play Back in Black" never reached it. Now it opens at
        # once and keeps up to 12 s until the session reads it (see pump).
        self.queue: asyncio.Queue[bytes] = asyncio.Queue(600)
        self.aec: EchoCanceller | None = None
        self._pumped = False
        self._on_onset = on_onset
        self.detector = OnsetDetector(on_onset=self._gate)
        self._utterance_end = -1e9        # when the user last stopped talking (monotonic)
        self._quiet_before = 1e9
        self.lock = threading.Lock()
        self.script = sorted(script or [])
        self.stream = None
        self.onsets = 0
        self._task: asyncio.Task | None = None
        self.ducker: MediaDucker | None = None
        self._text_active = False
        self._text_cancel = threading.Event()
        self._text_started_at = 0.0
        self._text_send_lock = asyncio.Lock()
        self._pump_ready = asyncio.Event()

    # A pause inside one spoken instruction ("...United States. Then submit it.") makes a
    # new onset too. Only speech after a real silence counts as cutting in; otherwise the
    # rest of the user's own sentence halted the act it had just started (live: the form
    # lost its country). Below this gap the onset is treated as the same utterance.
    SAME_UTTERANCE_S = 1.2

    def set_onset(self, fn: Callable[[], None] | None) -> None:
        self._on_onset = fn

    def _gate(self, ts) -> None:
        if self._on_onset is not None and self._quiet_before >= self.SAME_UTTERANCE_S:
            # Runs in the audio callback thread: hand the agent's onset handler to the event
            # loop so its state is only touched there.
            try:
                self.loop.call_soon_threadsafe(self._on_onset)
            except RuntimeError:
                pass

    def _enqueue(self, data: bytes) -> None:
        if self.queue.full():
            try:
                self.queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        self.queue.put_nowait(data)

    def _block(self, data: bytes) -> None:
        import time as _t
        now = _t.monotonic()
        # Runs in the sounddevice callback thread, not the asyncio loop: the echo canceller
        # needs every 20 ms block at the moment it was captured, aligned with what the speaker
        # is playing. Going through call_soon_threadsafe meant a busy event loop (a tool call,
        # a screenshot) delayed blocks and fed the canceller out of sync (live: its own voice
        # came back through and interrupted it).
        if self.aec is not None:
            data = self.aec.near(data)           # its own voice removed before anything else hears it
        with self.lock:
            was_speaking = self.detector._speaking
            self._quiet_before = now - self._utterance_end
            onset = self.detector.mic(data)      # echo-guarded: its own voice is not an onset
            if was_speaking and not self.detector._speaking:
                # the hangover has run out: the utterance ended this long before now
                self._utterance_end = now - self.detector.hangover_ns / 1e9
            if onset:
                self.onsets += 1
                self._barge_until = now + 2.5    # the user is talking over it: let them through
            text_active = self._text_active
            text_started_at = self._text_started_at
            if text_active and (onset or (self.detector._speaking and now - text_started_at > 0.45)):
                # A fresh voice onset cancels at once; a sustained utterance also cancels after
                # a short grace period so residual VAD hangover/echo cannot kill TTS instantly.
                self._text_cancel.set()
        if self.ducker is not None and (onset or self.detector._speaking):
            self.ducker.poke(self.ducker.HOLD_S)
        if onset and getattr(self, "_speaker", None) is not None:
            # Possible barge-in: turn its voice down at once, but keep the reply. Words from the
            # user (or Live's own interrupt) confirm it and stop it; a cough, a key or a stray
            # "mm" lets it carry on at full volume (12-18: it cut itself off mid-sentence).
            self._speaker.duck()
        # While text is being spoken into Live, drop room noise from the physical mic. A
        # detected human voice takes priority and cancels the synthetic utterance above.
        if text_active and not (onset or self.detector._speaking):
            return
        # Without echo cancelling: while it is speaking the mic hears its own voice, so send
        # silence unless the user has started talking over it.
        if (self.aec is None and now < getattr(self, "_speaking_until", 0.0)
                and now >= getattr(self, "_barge_until", 0.0)):
            data = bytes(len(data))
        try:
            self.loop.call_soon_threadsafe(self._enqueue, data)
        except RuntimeError:
            pass

    async def inject_pcm(self, pcm: bytes) -> int:
        """Stream synthesized 16 kHz PCM through the same Live microphone input, in real time.

        No Windows virtual audio device is created. Physical microphone speech can still barge
        in and cancel this utterance; background room noise is suppressed while it is injected.
        """
        pcm = bytes(pcm[:len(pcm) - (len(pcm) % 2)])
        if not pcm:
            return 0
        await self._pump_ready.wait()
        async with self._text_send_lock:
            speaker = getattr(self, "_speaker", None)
            if speaker is not None:
                speaker.duck()
            if self._on_onset is not None:
                try:
                    self._on_onset()
                except Exception:
                    pass
            # Let a voice utterance already in progress finish before mixing in synthetic speech.
            for _ in range(20):
                with self.lock:
                    mic_speaking = self.detector._speaking
                if not mic_speaking:
                    break
                await asyncio.sleep(0.05)
            with self.lock:
                self._text_cancel.clear()
                self._text_active = True
                self._text_started_at = time.monotonic()
                self._barge_until = self._text_started_at + 2.5
            sent = 0
            block_bytes = BLOCK * 2
            try:
                for offset in range(0, len(pcm), block_bytes):
                    if self._text_cancel.is_set():
                        break
                    if speaker is not None:
                        speaker.duck()
                    self._enqueue(pcm[offset:offset + block_bytes].ljust(block_bytes, b"\\0"))
                    sent += 1
                    await asyncio.sleep(BLOCK / RATE)
            finally:
                with self.lock:
                    self._text_active = False
            return sent

    async def inject_text(self, text: str) -> int:
        """Use Windows' built-in System.Speech voice, then feed its PCM into the Live session."""
        text = str(text).strip()
        if not text:
            return 0
        import tempfile

        def render() -> bytes:
            with tempfile.TemporaryDirectory(prefix="nyx-live-text-") as directory:
                path = Path(directory) / "typed-input.wav"
                synthesize(text[:12000], path)
                return load_wav_16k(path)

        pcm = await asyncio.to_thread(render)
        return await self.inject_pcm(pcm)

    def start(self) -> None:
        import time as _t
        self.opened_at = _t.monotonic()
        if self.script:
            self._task = asyncio.create_task(self._play_script())
            return
        if os.environ.get("SLIP_DUCK_MEDIA", "1") != "0":
            try:
                self.ducker = MediaDucker()
                self.ducker.start()
            except Exception:
                self.ducker = None
        import sounddevice as sd
        self.stream = sd.RawInputStream(samplerate=RATE, blocksize=BLOCK, channels=1, dtype="int16",
                                        device=chosen_device("mic"),
                                        callback=lambda d, f, t, s: self._block(bytes(d)))
        self.stream.start()

    async def _play_script(self) -> None:
        t0 = self.loop.time()
        clips = [(at, load_wav_16k(p)) for at, p in self.script]
        silence = bytes(BLOCK * 2)
        sent = 0
        while True:
            now = self.loop.time() - t0
            pcm = silence
            for at, clip in clips:
                off = int((now - at) * RATE) * 2
                if 0 <= off < len(clip):
                    pcm = clip[off:off + BLOCK * 2].ljust(BLOCK * 2, b"\0")
                    break
            self._block(pcm)
            sent += 1
            await asyncio.sleep(max(0.0, t0 + sent * BLOCK / RATE - self.loop.time()))

    def playback(self, pcm24: bytes) -> None:
        import time as _t
        with self.lock:
            self.detector.playback(pcm24)
            self._speaking_until = _t.monotonic() + len(pcm24) / 2 / OUT_RATE + 0.35

    async def pump(self, session) -> None:
        if not self._pumped:
            # First read: send what was said before the session was ready. 12-18: trimming at a
            # fixed loudness (300) cut 'Open X and' off a quiet mic, so the request became 'see
            # how many followers'. Speech is now judged against this mic's own room noise, and
            # the held audio goes out at 3x real time (a burst confused the transcript).
            import time as _t
            self._pumped = True
            held = []
            while not self.queue.empty():
                held.append(self.queue.get_nowait())
            held = held[-400:]                                       # at most 8 s
            levels = [_rms(b) for b in held]
            start, first = max(0, len(held) - 10), None
            if levels:
                floor = float(np.percentile(levels, 20))
                thr = max(3.0 * floor, 90.0)
                first = next((i for i, v in enumerate(levels) if v > thr), None)
                if first is not None:
                    start = max(0, first - 35)                       # 0.7 s before the first speech
            self.preroll = b"".join(held[start:])
            self.preroll_info = {"held_s": round(len(held) * BLOCK / RATE, 2),
                                 "speech_at_s": None if first is None else round(first * BLOCK / RATE, 2),
                                 "sent_s": round((len(held) - start) * BLOCK / RATE, 2),
                                 "opened_ago_s": round(_t.monotonic() - getattr(self, "opened_at", _t.monotonic()), 2)}
            for data in held[start:]:
                await session.send_realtime_input(audio={"data": data, "mime_type": f"audio/pcm;rate={RATE}"})
                await asyncio.sleep(BLOCK / RATE / 3)
        self._pump_ready.set()
        import collections
        import time as _t2
        self.sent_log = collections.deque(maxlen=600)          # (monotonic, block): the last 12 s
        while True:
            data = await self.queue.get()
            self.sent_log.append((_t2.monotonic(), data))
            await session.send_realtime_input(audio={"data": data, "mime_type": f"audio/pcm;rate={RATE}"})

    def speech_between(self, t0: float, t1: float) -> bytes | None:
        """Audio already sent between two moments that holds speech (judged against this mic's
        own noise), from 0.3 s before the first loud block to the end; None if it was quiet."""
        log = list(getattr(self, "sent_log", ()))
        if not log:
            return None
        floor = float(np.percentile([_rms(b) for _, b in log], 20))
        thr = max(3.0 * floor, 150.0)
        win = [(t, b) for t, b in log if t0 <= t <= t1]
        loud = [i for i, (_, b) in enumerate(win) if _rms(b) > thr]
        if len(loud) < 10:                                      # under 0.2 s of speech: a cough, a click
            return None
        start = max(0, loud[0] - 15)
        return b"".join(b for _, b in win[start:])

    def close(self) -> None:
        if self._task:
            self._task.cancel()
        if self.ducker is not None:
            try:
                self.ducker.close()
            except Exception:
                pass
            self.ducker = None
        if self.stream is not None:
            self.stream.stop()
            self.stream.close()


def _rms(b: bytes) -> float:
    a = np.frombuffer(b, np.int16).astype(np.float32)
    return float(np.sqrt(np.mean(a * a))) if a.size else 0.0


SETTINGS = Path(__file__).resolve().parents[1] / "results" / "settings.json"


def _chosen_device_name(kind: str) -> str:
    try:
        import json
        return str(json.loads(SETTINGS.read_text(encoding="utf-8")).get(kind) or "")
    except Exception:
        return ""


def chosen_device(kind: str) -> int | None:
    """Device index for the mic or speaker picked in the launcher's /settings (by name), else default."""
    try:
        import sounddevice as sd
        want = _chosen_device_name(kind)
        if not want:
            return None
        key = "max_input_channels" if kind == "mic" else "max_output_channels"
        for i, d in enumerate(sd.query_devices()):
            if d[key] > 0 and d["name"] == want:
                return i
    except Exception:
        pass
    return None


class LoopbackRef:
    """System audio (YouTube, ads, calls) as the echo canceller's far reference, so media
    playing through the speakers is cancelled from the mic just like our own TTS. Captures
    the selected speaker's WASAPI loopback in its own thread. If it cannot start, Speaker
    keeps feeding its own TTS output as the reference."""

    def __init__(self, aec: EchoCanceller | None = None, speaker_name: str = "", mic=None) -> None:
        self.aec = aec
        self.speaker_name = speaker_name or ""
        self.mic = mic
        self.device = ""
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None

    def _pick(self):
        if self.mic is not None:
            self.device = getattr(self.mic, "name", "test loopback")
            return self.mic
        import soundcard as sc
        spk = None
        if self.speaker_name:
            key = self.speaker_name.casefold()
            spk = next((s for s in sc.all_speakers() if s.name == self.speaker_name), None) or \
                  next((s for s in sc.all_speakers()
                        if key in s.name.casefold() or s.name.casefold() in key), None)
        if spk is None:
            spk = sc.default_speaker()
        if spk is None:
            return None
        loops = [m for m in sc.all_microphones(include_loopback=True)
                 if getattr(m, "isloopback", False)
                 and (m.id == spk.id or m.name == spk.name
                      or m.name.casefold() == f"loopback {spk.name}".casefold())]
        if not loops:
            return None
        self.device = loops[0].name
        return loops[0]

    def start(self) -> bool:
        if self.aec is None:
            return False
        try:
            mic = self._pick()
            if mic is None:
                return False
            self.mic = mic
            self.aec.uses_loopback = True
            self.thread = threading.Thread(target=self._run, name="slip-loopback", daemon=True)
            self.thread.start()
            return True
        except Exception:
            self.aec.uses_loopback = False
            return False

    def _run(self) -> None:
        try:
            with self.mic.recorder(samplerate=RATE, channels=1, blocksize=BLOCK) as rec:
                while not self.stop_event.is_set():
                    data = rec.record(numframes=BLOCK)
                    if data is None:
                        continue
                    a = np.asarray(data, dtype=np.float32).reshape(-1)
                    if a.size == 0:
                        continue
                    pcm = np.clip(a * 32767.0, -32768, 32767).astype(np.int16).tobytes()
                    self.aec.far16(pcm)
        except Exception:
            pass
        finally:
            if self.aec is not None:
                self.aec.uses_loopback = False

    def close(self) -> None:
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=0.6)
        if self.aec is not None:
            self.aec.uses_loopback = False


def list_devices() -> dict:
    """Unique input and output device names (WASAPI first, as Windows shows them)."""
    import sounddevice as sd
    apis = [a["name"] for a in sd.query_hostapis()]
    out = {"mic": [], "speaker": []}
    for d in (d for d in sd.query_devices() if apis[d["hostapi"]] == "Windows WASAPI"):
        for kind, key in (("mic", "max_input_channels"), ("speaker", "max_output_channels")):
            if d[key] > 0 and d["name"] not in out[kind] and "Mapper" not in d["name"]:
                out[kind].append(d["name"])
    return out


class Speaker:
    """Plays the model's voice; every chunk also goes to the mic's echo guard.

    Smooth playback: audio arrives from the network in bursts, so it is buffered before it
    starts (PRIME) and re-primed after any gap instead of clicking out a few ms at a time.
    The device runs with a large, high-latency block so a busy agent process can't starve it.
    After a barge-in the rest of the interrupted reply is dropped, not finished."""

    PRIME_S = 0.28          # buffer this much before starting (or less if the reply is short)
    SETTLE_S = 0.15         # a short reply: start once no new audio has come for this long
    MUTE_AFTER_BARGE_S = 0.5   # 1.2 dropped the start of the reply to the user's barge-in
    DUCK_S = 0.9               # a possible barge-in turns the voice down this long, then back up
    DUCK_GAIN = 0.2

    def __init__(self, mic: MicSource | None = None) -> None:
        import sounddevice as sd
        import time as _t
        self._t = _t
        self.buf: deque[bytes] = deque()
        self.buffered = 0
        self.playing = False
        self.last_in = 0.0
        self.mute_until = 0.0
        self.duck_until = 0.0
        self.lock = threading.Lock()
        self.mic = mic
        self.aec: EchoCanceller | None = None
        self.loopback: LoopbackRef | None = None
        if mic is not None:
            mic._speaker = self
            if mic.aec is None:
                mic.aec = EchoCanceller.create()
            self.aec = mic.aec
        # 100 ms device blocks (was 50): more slack for the Python callback when the agent
        # process is busy, without changing the streaming buffer below.
        self.stream = sd.RawOutputStream(samplerate=OUT_RATE, blocksize=2400, channels=1, dtype="int16",
                                         device=chosen_device("speaker"), latency="high",
                                         callback=self._out)
        self.stream.start()
        if self.aec is not None and mic is not None and mic.stream is not None:
            try:                                 # a hint; the canceller also finds the delay itself
                out_lat, in_lat = self.stream.latency, mic.stream.latency
                if isinstance(out_lat, tuple):
                    out_lat = out_lat[-1]
                if isinstance(in_lat, tuple):
                    in_lat = in_lat[0]
                self.aec.delay_ms = int((out_lat + in_lat) * 1000)
            except Exception:
                pass
        if self.aec is not None and os.environ.get("SLIP_LOOPBACK", "1") != "0":
            try:
                lb = LoopbackRef(self.aec, _chosen_device_name("speaker"))
                if lb.start():
                    self.loopback = lb
                    print(f"[voice] echo reference: system audio loopback ({lb.device})", flush=True)
                else:
                    print("[voice] echo reference: TTS only (system loopback unavailable)", flush=True)
            except Exception as exc:
                print(f"[voice] echo reference: TTS only ({exc!r})"[:160], flush=True)

    def duck(self) -> None:
        self.duck_until = self._t.monotonic() + self.DUCK_S

    def unduck(self) -> None:
        self.duck_until = 0.0

    @property
    def ducked(self) -> bool:
        return self._t.monotonic() < self.duck_until

    def _out(self, out, frames, timing, status) -> None:
        need = len(out)
        now = self._t.monotonic()
        data = b""
        with self.lock:
            if not self.playing and self.buffered and (
                    self.buffered >= self.PRIME_S * OUT_RATE * 2 or now - self.last_in > self.SETTLE_S):
                self.playing = True
            if self.playing:
                while self.buf and len(data) < need:
                    data += self.buf.popleft()
                if len(data) > need:
                    self.buf.appendleft(data[need:])
                    data = data[:need]
                self.buffered -= len(data)
                if not self.buf:
                    self.playing = False         # ran dry: re-prime before speaking again
        if data and now < self.duck_until:
            data = (np.frombuffer(data, np.int16) * self.DUCK_GAIN).astype(np.int16).tobytes()
        if data and self.mic is not None:
            self.mic.playback(data)
        played = data.ljust(need, b"\0")
        if self.aec is not None and not getattr(self.aec, "uses_loopback", False):
            self.aec.far(played)                 # fallback reference: our TTS only
        out[:] = played

    muted = False            # silent mode (the bar's speaker button): replies show as text only

    def play(self, pcm: bytes) -> None:
        now = self._t.monotonic()
        if self.muted or now < self.mute_until:
            return                               # the tail of a reply the user talked over
        with self.lock:
            self.buf.append(pcm)
            self.buffered += len(pcm)
            self.last_in = now

    def flush(self) -> None:
        """The user talked over it: stop speaking at once and drop the rest of that reply."""
        with self.lock:
            self.buf.clear()
            self.buffered = 0
            self.playing = False
        self.duck_until = 0.0
        self.mute_until = self._t.monotonic() + self.MUTE_AFTER_BARGE_S

    def close(self) -> None:
        if self.loopback is not None:
            try:
                self.loopback.close()
            except Exception:
                pass
            self.loopback = None
        self.stream.stop()
        self.stream.close()


def synthesize(text: str, path: str | Path, rate: int = 0) -> Path:
    """Windows' built-in speech synthesizer to a 16 kHz WAV: a test voice, no microphone."""
    import subprocess
    path = Path(path)
    safe_path = str(path).replace("'", "''")
    culture = "ru-RU" if any("\u0400" <= ch <= "\u04ff" for ch in text) else ""
    ps = ("Add-Type -AssemblyName System.Speech; $s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
          f"$s.Rate = {int(rate)}; "
          "if ($env:SLIP_LANG) { $v = $s.GetInstalledVoices() | Where-Object { $_.VoiceInfo.Culture.Name -eq $env:SLIP_LANG } | Select-Object -First 1; "
          "if ($v) { $s.SelectVoice($v.VoiceInfo.Name) } }; "
          "$f = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000, "
          "[System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono); "
          f"$s.SetOutputToWaveFile('{safe_path}', $f); $s.Speak($env:SLIP_SAY); $s.Dispose()")
    import os
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], check=True, timeout=60,
                   env={**os.environ, "SLIP_SAY": text, "SLIP_LANG": culture}, creationflags=0x08000000)
    return path


if __name__ == "__main__":
    import json, sys
    if "--list-devices" in sys.argv:
        print(json.dumps(list_devices()))
