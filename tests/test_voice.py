"""Voice I/O without a microphone: WAV scripts drive the same path the mic does."""
import sys as _sys, pathlib as _pl  # code lives in nyx/, benchmarks in bench/, tests in tests/
_sys.path[:0] = [str(_pl.Path(__file__).resolve().parents[1] / _d) for _d in ("nyx", "bench", "tests") if str(_pl.Path(__file__).resolve().parents[1] / _d) not in _sys.path]
import asyncio
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
import tempfile

import numpy as np

from voice import MicSource, load_wav_16k, RATE


def _tone(path: Path, seconds: float, rate: int = 22050, amp: int = 6000) -> None:
    t = np.arange(int(seconds * rate)) / rate
    a = (amp * np.sin(2 * np.pi * 220 * t) * (1 + 0.5 * np.sin(2 * np.pi * 3 * t))).astype(np.int16)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate); w.writeframes(a.tobytes())


class VoiceTests(unittest.TestCase):
    def test_wav_is_resampled_to_16k(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "t.wav"
            _tone(p, 1.0)
            self.assertAlmostEqual(len(load_wav_16k(p)) / 2 / RATE, 1.0, places=2)

    def test_text_pcm_is_injected_as_live_microphone_audio(self):
        async def go():
            hits = []
            sent = []
            mic = MicSource(lambda: hits.append("typed"))
            class S:
                async def send_realtime_input(self, audio):
                    sent.append(audio)
            pump = asyncio.create_task(mic.pump(S()))
            await asyncio.sleep(0)
            pcm = np.full(RATE // 10, 4200, dtype=np.int16).tobytes()
            blocks = await mic.inject_pcm(pcm)
            await asyncio.sleep(0.03)
            pump.cancel()
            try:
                await pump
            except asyncio.CancelledError:
                pass
            return hits, sent, blocks, pcm
        hits, sent, blocks, pcm = asyncio.run(go())
        self.assertEqual(hits, ["typed"])
        self.assertEqual(blocks, 5)
        self.assertEqual(len(sent), 5)
        self.assertTrue(all(x["mime_type"] == "audio/pcm;rate=16000" for x in sent))
        self.assertEqual(b"".join(x["data"] for x in sent), pcm)

    def test_typed_text_uses_windows_synth_and_enters_live_stream(self):
        async def go():
            sent = []
            mic = MicSource()
            class S:
                async def send_realtime_input(self, audio):
                    sent.append(audio)
            pump = asyncio.create_task(mic.pump(S()))
            await asyncio.sleep(0)
            pcm = np.full(RATE // 10, 2500, dtype=np.int16).tobytes()
            with mock.patch("voice.synthesize") as synth, mock.patch("voice.load_wav_16k", return_value=pcm):
                blocks = await mic.inject_text("Hello from Nyx")
            await asyncio.sleep(0.02)
            pump.cancel()
            try:
                await pump
            except asyncio.CancelledError:
                pass
            return synth.call_args, blocks, sent
        call, blocks, sent = asyncio.run(go())
        self.assertEqual(call.args[0], "Hello from Nyx")
        self.assertEqual(blocks, 5)
        self.assertEqual(len(sent), 5)
        self.assertTrue(all(x["mime_type"] == "audio/pcm;rate=16000" for x in sent))

    def test_script_plays_in_real_time_and_fires_onsets(self):
        async def go():
            with tempfile.TemporaryDirectory() as d:
                a, b = Path(d) / "a.wav", Path(d) / "b.wav"
                _tone(a, 0.5); _tone(b, 0.5)
                hits = []
                # 2.2 s apart: a real silence, so two utterances (a shorter pause is one)
                mic = MicSource(lambda: hits.append(1), script=[(0.2, str(a)), (2.4, str(b))])
                mic.start()
                sent = []

                class S:
                    async def send_realtime_input(self, audio):
                        sent.append(audio)
                pump = asyncio.create_task(mic.pump(S()))
                await asyncio.sleep(3.2)
                mic.close(); pump.cancel()
                return hits, sent
        hits, sent = asyncio.run(go())
        self.assertEqual(len(hits), 2)                       # one onset per utterance
        self.assertGreater(len(sent), 130)                   # ~20 ms blocks in real time
        self.assertEqual(sent[0]["mime_type"], "audio/pcm;rate=16000")


class EchoLoopbackTests(unittest.TestCase):
    def test_far16_cancels_echo_offline(self):
        from voice import EchoCanceller, RATE
        rng = np.random.default_rng(3)
        n = RATE * 3
        t = np.arange(n) / RATE
        far = ((np.sin(2 * np.pi * 180 * t) + 0.4 * np.sin(2 * np.pi * 420 * t)) * 5000).astype(np.int16)
        echo = (far.astype(np.float32) * 0.45).astype(np.int16)
        near = (echo.astype(np.int32) + (rng.standard_normal(n) * 30).astype(np.int32)).clip(
            -32768, 32767).astype(np.int16)
        aec = EchoCanceller()
        aec.delay_ms = 40
        out = []
        for i in range(0, n - 160, 160):
            aec.far16(far[i:i + 160].tobytes())
            out.append(aec.near(near[i:i + 160].tobytes()))
        out_a = np.frombuffer(b"".join(out), np.int16).astype(np.float32)
        rms = lambda a: float(np.sqrt(np.mean(a.astype(np.float32) ** 2)))
        self.assertLess(rms(out_a[len(out_a) // 3:]), rms(near[len(near) // 3:]) * 0.5)

    def test_loopback_ref_feeds_far_and_toggles_flag(self):
        from voice import EchoCanceller, LoopbackRef
        aec = EchoCanceller()

        class Recorder:
            def __init__(self):
                self.calls = 0

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def record(self, numframes):
                self.calls += 1
                return np.zeros((numframes, 1), np.float32)

        class Mic:
            name = "test loopback"

            def recorder(self, **kw):
                return Recorder()

        lb = LoopbackRef(aec, mic=Mic())
        self.assertTrue(lb.start())
        self.assertTrue(aec.uses_loopback)
        self.assertEqual(lb.device, "test loopback")
        lb.close()
        self.assertFalse(aec.uses_loopback)


class VoiceReplyTests(unittest.TestCase):
    def test_spoken_answer_ignores_filler(self):
        from v2_stream import _has_spoken_answer
        self.assertFalse(_has_spoken_answer(""))
        self.assertFalse(_has_spoken_answer("On it."))
        self.assertFalse(_has_spoken_answer("Sure."))
        self.assertTrue(_has_spoken_answer("On it. You have 24 followers on X."))
        self.assertTrue(_has_spoken_answer("Back in Black was released in 1980."))

    def test_early_open_recognises_google_calendar(self):
        from v2_stream import early_target
        self.assertEqual(early_target("Open my Google Calendar and tell me what I have on Friday."),
                         ("site", "google calendar"))
        self.assertIsNone(early_target("open spot"))
        self.assertIsNone(early_target("what is open on x"))

    def test_speculate_tier_a_targets(self):
        from v2_stream import Spec, speculate
        self.assertEqual(speculate("open x and tell me how many followers I have"),
                         Spec("site", name="x"))
        self.assertEqual(speculate("You open YouTube and play some lo-fi beats."),
                         Spec("site", name="youtube"))
        self.assertEqual(speculate("open example.com and tell me what it says"),
                         Spec("url", name="example.com", url="https://example.com"))
        self.assertEqual(
            speculate("search YouTube for lofi beats and play the first one"),
            Spec("search", name="youtube", query="lofi beats",
                 url="https://www.youtube.com/results?search_query=lofi+beats"))
        # "and" inside a query is kept; only a clause break ("and play") ends it
        self.assertEqual(speculate("search YouTube for rock and roll and play it").query,
                         "rock and roll")
        self.assertEqual(speculate("search my email for invoices and summarize").name, "gmail")
        self.assertEqual(speculate("look up the weather in Paris and tell me").query,
                         "the weather in Paris")
        self.assertEqual(speculate("look up mechanical keyboards on amazon."),
                         Spec("search", name="amazon", query="mechanical keyboards",
                              url="https://www.amazon.com/s?k=mechanical+keyboards"))
        self.assertEqual(speculate("search for black and white photography.").kind, "lookup")
        # a half-spoken name/query does not fire until a boundary or the settled fallback
        self.assertIsNone(speculate("open spot"))
        self.assertIsNone(speculate("open spot", settled=True))
        self.assertIsNone(speculate("search youtube for lofi"))
        self.assertEqual(speculate("search youtube for lofi", settled=True).query, "lofi")
        self.assertIsNone(speculate("what is open on x", settled=True))

    def test_spec_cancelled(self):
        from v2_stream import spec_cancelled
        self.assertFalse(spec_cancelled("open x and tell me how many followers I have"))
        self.assertFalse(spec_cancelled("open x and don't click anything"))
        self.assertTrue(spec_cancelled("open x and actually never mind"))
        self.assertTrue(spec_cancelled("search youtube for lofi, wait no, search amazon"))

    def test_close_window_guard_does_not_treat_named_tab_as_whole_browser(self):
        from v2_stream import asks_to_close_window
        title = "lo-fi beats - YouTube - Google Chrome"
        self.assertFalse(asks_to_close_window(
            "Can you hit the skip button? Scrap that. Can you close the lo-fi window and instead "
            "play Black in Black on YouTube?", title))
        self.assertFalse(asks_to_close_window("close the lo-fi tab", title))
        self.assertTrue(asks_to_close_window("close the whole window", title))
        self.assertTrue(asks_to_close_window("close the browser", title))
        self.assertTrue(asks_to_close_window("close Chrome", title))
        self.assertTrue(asks_to_close_window("close all tabs", title))

    def test_speculate_close_and_play_multi_clause(self):
        from v2_stream import Spec, speculate_all
        specs = speculate_all("Scrap that. Can you close the lo-fi window and instead play "
                              "Black in Black on YouTube?")
        self.assertEqual(specs, [
            Spec("close_tab", query="lo-fi"),
            Spec("search", name="youtube", query="Black in Black",
                 url="https://www.youtube.com/results?search_query=Black+in+Black")])
        # "play one" after a search is not a second head start
        self.assertEqual(len(speculate_all("Search YouTube for lo-fi beats and play one.")), 1)
        self.assertEqual(speculate_all("close the window"), [])
        self.assertEqual(speculate_all("close chrome"), [])
        # "open a new tab" is not an app named "a new"; close fires early, bare "play X"
        # without a named site is left to the model (cc89cc7: do not guess YouTube)
        self.assertEqual(
            speculate_all("Open a new tab, close Solitude, and play Back in Black by AC/DC."),
            [Spec("close_tab", query="solitude")])
        self.assertEqual(
            speculate_all("Open a new tab and play Back in Black on YouTube."),
            [Spec("search", name="youtube", query="Back in Black",
                  url="https://www.youtube.com/results?search_query=Back+in+Black")])
        self.assertEqual(speculate_all("Play lo-fi beats."), [])
        self.assertEqual(
            speculate_all("Actually, can you close this tab and play Back in Black by AC/DC?"),
            [Spec("close_current_tab")])
        self.assertEqual(speculate_all("play one."), [])
        self.assertEqual(speculate_all("play it."), [])
        self.assertEqual(speculate_all("No, no, play the game until the tile is 64."), [])

    def test_site_host_normalizes_urls(self):
        from v2_stream import site_host
        self.assertEqual(site_host("https://www.YouTube.com/results?x=1"), "youtube.com")
        self.assertEqual(site_host("youtube.com"), "youtube.com")
        self.assertEqual(site_host("Back in Black AC/DC"), "")
        self.assertEqual(site_host("localhost:3000"), "")

    def test_dedupe_pending_typing(self):
        from types import SimpleNamespace
        from v2_stream import dedupe_pending_typing
        A = lambda **kw: SimpleNamespace(**kw)
        text = "Look at the latest log and tell me why the new run was so choppy"
        acts = [A(op="click", text="", keys=""), A(op="type", text=text, keys=""),
                A(op="key", text="", keys="enter")]
        kept, dropped = dedupe_pending_typing(acts, text)
        self.assertTrue(dropped)
        self.assertEqual([a.op for a in kept], ["click", "key"])
        kept2, dropped2 = dedupe_pending_typing(
            [A(op="type", text="John", keys=""), A(op="key", text="", keys="enter")], "John")
        self.assertFalse(dropped2)
        self.assertEqual(len(kept2), 2)

    def test_next_task_does_not_wipe_utterance_arriving_during_send_frame(self):
        a = self._agent()
        async def send_frame(**kw):
            # a transcription arriving while send_frame awaits must survive the task reset
            a._awaiting_speech = False
            a._task_words = "Open a new tab, close Solitude"
            a._spec_done = {"pending": ["x"]}
            await asyncio.sleep(0)
        a.send_frame = send_frame
        asyncio.run(a._next_task("done", ""))
        self.assertFalse(a._awaiting_speech)
        self.assertEqual(a._task_words, "Open a new tab, close Solitude")
        self.assertEqual(a._spec_done, {"pending": ["x"]})

    def test_open_app_focuses_existing_window_by_title(self):
        from v2_stream import StreamAgent
        a = StreamAgent.__new__(StreamAgent)
        a.allow_launch = True
        a.desk = SimpleNamespace(execute=True, background=True, rect=(0, 0, 1920, 1080))
        a.root = 111
        a.logs = []
        a.log = a.logs.append
        a._open_failed = {}
        retargeted = []

        async def retarget(win, app, how):
            retargeted.append((win, app, how))
            return {"ok": True, "status": how, "window": app}
        a._retarget = retarget
        hwnd = 555
        with mock.patch("v2_stream.start_apps", return_value=[]), \
             mock.patch("v2_stream.find_app", return_value=None), \
             mock.patch("win32gui.IsWindowVisible", return_value=True), \
             mock.patch("win32gui.GetWindow", return_value=0), \
             mock.patch("win32gui.GetClassName", return_value="CASCADIA_HOSTING_WINDOW_CLASS"), \
             mock.patch("win32gui.GetWindowText", return_value="OC | Nyx voice echo and early ope"), \
             mock.patch("win32gui.GetWindowRect", return_value=(0, 0, 1200, 800)), \
             mock.patch("win32gui.IsIconic", return_value=False), \
             mock.patch("ctypes.windll.dwmapi.DwmGetWindowAttribute", return_value=0):
            with mock.patch("win32gui.EnumWindows", side_effect=lambda fn, extra: fn(hwnd, extra)):
                r = asyncio.run(a.open_app("OC | Nyx voice echo and early ope"))
        self.assertTrue(r["ok"])
        self.assertEqual(retargeted[0][0], hwnd)
        self.assertEqual(retargeted[0][2], "switched")

    def test_early_close_tab_closes_matching_tab_only(self):
        from v2_stream import Spec
        a = self._spec_agent()
        spec = Spec("close_tab", query="lo-fi")
        entry = {"spec": spec, "did": "", "undo": None, "cancelled": False}
        with mock.patch("bg_input.is_chromium", return_value=True), \
             mock.patch("win32gui.GetWindowText", return_value="lo-fi beats - YouTube - Google Chrome"), \
             mock.patch("v2_stream.select_tab_matching", return_value=("lo-fi beats - YouTube", 3)):
            asyncio.run(a._early_open(spec, entry))
        self.assertEqual(a.desk.actions, ["key ctrl+w"])
        self.assertIn("closed the 'lo-fi' tab", entry["did"])
        self.assertEqual(entry["undo"], ("reopen_tab", []))
        # the only tab: never close it (that would close the browser window)
        a2 = self._spec_agent()
        entry2 = {"spec": spec, "did": "", "undo": None, "cancelled": False}
        with mock.patch("bg_input.is_chromium", return_value=True), \
             mock.patch("win32gui.GetWindowText", return_value="lo-fi beats - YouTube - Google Chrome"), \
             mock.patch("v2_stream.select_tab_matching", return_value=("lo-fi beats - YouTube", 1)):
            asyncio.run(a2._early_open(spec, entry2))
        self.assertEqual(a2.desk.actions, [])
        self.assertEqual(entry2["did"], "")
        # no matching tab: leave it to the model
        a3 = self._spec_agent()
        entry3 = {"spec": spec, "did": "", "undo": None, "cancelled": False}
        with mock.patch("bg_input.is_chromium", return_value=True), \
             mock.patch("win32gui.GetWindowText", return_value="Other - Google Chrome"), \
             mock.patch("v2_stream.select_tab_matching", return_value=None):
            asyncio.run(a3._early_open(spec, entry3))
        self.assertEqual(a3.desk.actions, [])
        self.assertEqual(entry3["did"], "")

    def test_close_and_play_fire_together_while_talking(self):
        async def go():
            a = self._spec_agent()
            a.heard = []
            a._busy = False
            a._open_call = None
            a._spec_done = None
            a._early_for = None
            a._hold_since = None
            a._speaker_ref = None
            a._awaiting_speech = False
            a._mute_speech = False
            a._mute_on_turn_end = False
            a._spoke_since_user = ""
            a._task_words = ""
            a.goal = ""
            a._active = False
            a._last_activity = 0.0
            a._instant = lambda said, speaker=None: None
            a.overlay = None
            a._planner = None
            with mock.patch("bg_input.is_chromium", return_value=True), \
                 mock.patch("bg_input.enabled", return_value=True), \
                 mock.patch("win32gui.IsWindow", return_value=True), \
                 mock.patch("win32gui.GetWindowText", return_value="lo-fi beats - YouTube - Google Chrome"), \
                 mock.patch("v2_stream.select_tab_matching", return_value=("lo-fi beats - YouTube", 3)), \
                 mock.patch("v2_stream.select_tab", return_value=None):
                a._on_server_content({"input_transcription": {
                    "text": "Scrap that. Can you close the lo-fi window and instead play "
                            "Black in Black on YouTube?"}}, None)
                await asyncio.sleep(0.25)
            self.assertEqual(a.desk.actions, [
                "key ctrl+w",
                "key ctrl+t",
                "type https://www.youtube.com/results?search_query=Black+in+Black",
                "key enter"])
            self.assertTrue(any("[spec] closed the 'lo-fi' tab" in line for line in a.logs))
            self.assertTrue(any("opened youtube search for 'Black in Black'" in line for line in a.logs))
            self.assertIn("closed the 'lo-fi' tab", a.session.notes[-1])
            self.assertIn("opened youtube search", a.session.notes[-1])
            self.assertEqual(len(a.done_steps), 2)

        asyncio.run(go())

    def test_undo_reopen_tab(self):
        from v2_stream import Spec
        a = self._spec_agent()
        entry = {"spec": Spec("close_tab", query="lo-fi"),
                 "specs": [Spec("close_tab", query="lo-fi")],
                 "did": "closed the 'lo-fi' tab (lo-fi beats - YouTube)",
                 "did_list": ["closed the 'lo-fi' tab (lo-fi beats - YouTube)"],
                 "undos": [("reopen_tab", [])], "undo": None, "cancelled": True}
        a.done_steps.append(entry["did"])
        asyncio.run(a._undo_spec(entry))
        self.assertEqual(a.desk.actions, ["key ctrl+shift+t"])
        self.assertEqual(a.done_steps, [])
        self.assertTrue(any("reopened the tab closed" in line for line in a.logs))
        self.assertIn("changed their mind", a.session.notes[-1])

    def _spec_agent(self, title: str = "New Tab - Google Chrome"):
        from v2_stream import StreamAgent

        class Session:
            def __init__(self):
                self.notes = []

            async def send_client_content(self, turns=None, turn_complete=False):
                self.notes.append(turns["parts"][0]["text"])

        a = StreamAgent.__new__(StreamAgent)
        a.root = 4242
        a.allow_launch = False

        class Desk:
            execute = True
            background = True
            def __init__(self):
                self.actions = []
                self.on_run = None
            def run(self, actions):
                self.actions.extend(actions)
                if self.on_run is not None:
                    self.on_run(actions)
                return {"ok": True}
        a.desk = Desk()
        a.logs = []
        a.log = a.logs.append
        a.done_steps = []
        a.session = Session()
        a._early_note = ""
        a.acts = []

        async def handle_act(call, early=False):
            a.acts.append((call, early))
            return {"ok": True}, "acted"
        a.handle_act = handle_act
        return a

    def test_early_search_opens_new_tab_and_records_undo(self):
        from v2_stream import speculate
        a = self._spec_agent()
        spec = speculate("search YouTube for lofi beats and play the first one")
        entry = {"spec": spec, "did": "", "undo": None, "cancelled": False}
        with mock.patch("bg_input.is_chromium", return_value=True), \
             mock.patch("win32gui.GetWindowText", return_value="New Tab - Google Chrome"), \
             mock.patch("v2_stream.select_tab", return_value=None):
            asyncio.run(a._early_open(spec, entry))
        self.assertEqual(a.acts, [])                     # direct path, no act-loop overhead
        self.assertEqual(a.desk.actions, [
            "key ctrl+t",
            "type https://www.youtube.com/results?search_query=lofi+beats",
            "key enter"])
        self.assertEqual(entry["undo"], ("close_tab", ["lofi beats", "youtube"]))
        self.assertIn("opened youtube search for 'lofi beats' in a new tab", entry["did"])
        self.assertTrue(any("[spec]" in line and "while the user was still talking" in line for line in a.logs))
        self.assertIn("Already done while the user was talking", a.session.notes[0])
        self.assertEqual(a.done_steps, [entry["did"]])

    def test_cancel_undo_closes_the_new_tab_only_if_still_active(self):
        from v2_stream import speculate
        a = self._spec_agent()
        spec = speculate("search YouTube for lofi and play")
        entry = {"spec": spec, "did": "opened YouTube search for 'lofi' in a new tab",
                 "undo": ("close_tab", ["lofi", "youtube"]), "cancelled": True}
        a.done_steps.append(entry["did"])
        pressed = []
        with mock.patch("win32gui.IsWindow", return_value=True), \
             mock.patch("win32gui.GetWindowText", return_value="lofi - YouTube - Google Chrome"), \
             mock.patch("bg_input.enabled", return_value=True), \
             mock.patch("bg_input.press", side_effect=lambda root, vks: pressed.append(vks)):
            asyncio.run(a._undo_spec(entry))
        self.assertEqual(pressed, [[0x11, 0x57]])          # ctrl+w
        self.assertEqual(entry["did"], "")
        self.assertEqual(a.done_steps, [])
        self.assertTrue(any("[spec] undone" in line for line in a.logs))
        self.assertIn("changed their mind", a.session.notes[0])
        # if the user has moved to another tab, leave it alone
        a2 = self._spec_agent()
        entry2 = {"spec": spec, "did": "opened YouTube search for 'lofi' in a new tab",
                  "undo": ("close_tab", ["lofi", "youtube"]), "cancelled": True}
        pressed2 = []
        with mock.patch("win32gui.IsWindow", return_value=True), \
             mock.patch("win32gui.GetWindowText", return_value="Some other page - Google Chrome"), \
             mock.patch("bg_input.enabled", return_value=True), \
             mock.patch("bg_input.press", side_effect=lambda root, vks: pressed2.append(vks)):
            asyncio.run(a2._undo_spec(entry2))
        self.assertEqual(pressed2, [])
        self.assertTrue(any("undo skipped" in line for line in a2.logs))

    def test_partial_transcript_triggers_search_and_never_mind_undoes_it(self):
        from v2_stream import StreamAgent

        async def go():
            a = self._spec_agent()
            a.heard = []
            a._busy = False
            a._open_call = None
            a._spec_done = None
            a._early_for = None
            a._hold_since = None
            a._speaker_ref = None
            a._awaiting_speech = False
            a._mute_speech = False
            a._mute_on_turn_end = False
            a._spoke_since_user = ""
            a._task_words = ""
            a.goal = ""
            a._active = False
            a._last_activity = 0.0
            a._instant = lambda said, speaker=None: None
            a.overlay = None
            a._planner = None
            state = {"title": "New Tab - Google Chrome"}
            pressed = []
            a.desk.on_run = lambda actions: state.update(
                title="lofi - YouTube - Google Chrome") if "key enter" in actions else None

            with mock.patch("bg_input.is_chromium", return_value=True), \
                 mock.patch("bg_input.enabled", return_value=True), \
                 mock.patch("bg_input.press", side_effect=lambda root, vks: pressed.append(vks)), \
                 mock.patch("win32gui.IsWindow", return_value=True), \
                 mock.patch("win32gui.GetWindowText", side_effect=lambda h: state["title"]), \
                 mock.patch("v2_stream.select_tab", return_value=None):
                a._on_server_content({"input_transcription": {
                    "text": "search YouTube for lofi and play the first one"}}, None)
                await asyncio.sleep(0.2)
                self.assertIn("key ctrl+t", a.desk.actions)
                self.assertTrue(any(x.startswith("type https://www.youtube.com/results?search_query=lofi")
                                    for x in a.desk.actions))
                self.assertTrue(a.done_steps)
                a._on_server_content({"input_transcription": {"text": " never mind"}}, None)
                await asyncio.sleep(0.05)
                self.assertEqual(pressed, [[0x11, 0x57]])
                self.assertTrue(any("[spec] cancelled" in line for line in a.logs))
                self.assertTrue(any("[spec] undone" in line for line in a.logs))

        asyncio.run(go())

    def test_resume_after_interrupt_waits_for_user_speech(self):
        from v2_stream import StreamAgent

        class Session:
            def __init__(self):
                self.notes = []

            async def send_client_content(self, turns=None, turn_complete=False):
                self.notes.append(turns["parts"][0]["text"])

        def agent(heard):
            a = StreamAgent.__new__(StreamAgent)
            a.heard = list(heard)
            a._busy = False
            a._open_call = None
            a._mute_speech = False
            a._awaiting_speech = False
            a.logs = []
            a.log = a.logs.append
            a.session = Session()
            return a

        async def go():
            # The mic heard speech at the interruption: no transcript yet -> do not finish old sentence
            a = agent(["Hello, are you there?"])
            mark = (len(a.heard), len(a.heard[-1]))
            await a._maybe_resume("Since you requested to switch tasks, I can help you", mark, spoke=True)
            self.assertEqual(a.session.notes, [])
            # A backchannel at the interruption lets it carry on
            a2 = agent(["Hello, are you there?", "mm"])
            await a2._maybe_resume("Since you requested to switch tasks, I can help you",
                                   (1, len("Hello, are you there?")), spoke=True)
            self.assertEqual(len(a2.session.notes), 1)
            # The transcript lands after the interruption: real request -> no resume
            a3 = agent(["Hello, are you there?", "Yes, please do that."])
            await a3._maybe_resume("Since you requested to switch tasks, I can help you",
                                   (1, len("Hello, are you there?")), spoke=True)
            self.assertEqual(a3.session.notes, [])
            # No speech onset at all (server-side glitch/echo): finish the sentence
            a4 = agent(["Hello, are you there?"])
            await a4._maybe_resume("Since you requested to switch tasks, I can help you",
                                   (1, len("Hello, are you there?")), spoke=False)
            self.assertEqual(len(a4.session.notes), 1)

        asyncio.run(go())

    def test_user_spoke_since_task_end(self):
        from v2_stream import StreamAgent
        a = StreamAgent.__new__(StreamAgent)
        a._task_ended_at = 100.0
        a._last_onset_at = 50.0
        self.assertFalse(a._user_spoke_since_task_end())
        a._last_onset_at = 100.8
        self.assertTrue(a._user_spoke_since_task_end())

    def test_duplicate_model_call_is_skipped_after_head_start(self):
        from v2_stream import Spec, StreamAgent, speculate

        async def go():
            a = self._spec_agent()
            spec = speculate("search YouTube for lo-fi beats and play one")
            a._early_task = None
            a._spec_done = {"spec": spec, "did": "opened youtube search for 'lo-fi beats' in a new tab",
                            "undo": ("close_tab", ["lo-fi beats", "youtube"]), "cancelled": False}
            a.payload = None
            a.goal = "search YouTube for lo-fi beats and play one"
            a._anchor = lambda: {}
            a._viewport_text = lambda: []
            a.frames = []

            async def settle(long=False):
                pass

            async def send_frame(**kw):
                a.frames.append(kw)
            a._settle = settle
            a.send_frame = send_frame

            ctrl_t = {"name": "act", "args": {"steps": [{"op": "key", "keys": "ctrl+t"}]}}
            r1 = await a._spec_duplicate(ctrl_t)
            self.assertIsNotNone(r1)
            self.assertEqual(r1["status"], "already_done")
            self.assertIn("Already done while you were talking", r1["message"])
            self.assertEqual(len(a.frames), 1)

            nav = {"name": "act", "args": {"steps": [
                {"op": "type", "text": "youtube.com", "target_label": "Edit:Address and search bar"},
                {"op": "key", "keys": "enter"}]}}
            r2 = await a._spec_duplicate(nav)
            self.assertIsNotNone(r2)
            self.assertEqual(r2["status"], "already_done")

            click_video = {"name": "act", "args": {"steps": [
                {"op": "click", "target_label": "Link:lofi hip hop radio"}]}}
            self.assertIsNone(await a._spec_duplicate(click_video))
            self.assertTrue(any("skipped duplicate model call" in line for line in a.logs))

            # after closing the lo-fi tab early, a window-Close click must be skipped too
            close_spec = Spec("close_tab", query="lo-fi")
            a._spec_done = {"spec": close_spec, "specs": [close_spec],
                            "did": "closed the 'lo-fi' tab (lo-fi beats - YouTube)",
                            "did_list": ["closed the 'lo-fi' tab (lo-fi beats - YouTube)"],
                            "undos": [("reopen_tab", [])], "undo": None, "cancelled": False}
            r3 = await a._spec_duplicate({"name": "act", "args": {"steps": [
                {"op": "click", "target_label": "Btn:Close"}]}})
            self.assertIsNotNone(r3)
            self.assertEqual(r3["status"], "already_done")
            self.assertIn("do not click Close", r3["message"])

        asyncio.run(go())

    def test_duplicate_with_malformed_type_step_is_skipped(self):
        from v2_stream import StreamAgent, speculate
        from v2_live_adapter import normalize_step

        self.assertEqual(
            normalize_step({"type": "type", "target_label": "Edit:Address and search bar",
                            "text": "youtube.com"}).get("op"), "type")

        async def go():
            a = self._spec_agent()
            spec = speculate("You play Back in Black by AC/DC on YouTube.")
            a._early_task = None
            a._spec_done = {"spec": spec, "specs": [spec],
                            "did": "opened youtube search for 'Back in Black by AC/DC' in a new tab",
                            "undo": ("close_tab", ["Back in Black by AC/DC", "youtube"]),
                            "cancelled": False}
            a.payload = None
            a.goal = "You play Back in Black by AC/DC on YouTube."
            a._anchor = lambda: {}
            a._viewport_text = lambda: []
            a.frames = []

            async def settle(long=False):
                pass

            async def send_frame(**kw):
                a.frames.append(kw)
            a._settle = settle
            a.send_frame = send_frame

            call = {"name": "act", "args": {"steps": [
                {"keys": "ctrl+t", "op": "key"},
                {"op": "wait", "seconds": 2},
                {"type": "type", "target_label": "Edit:Address and search bar",
                 "text": "youtube.com"},
                {"op": "key", "keys": "enter"}]}}
            r = await a._spec_duplicate(call)
            self.assertIsNotNone(r)
            self.assertEqual(r["status"], "already_done")
            self.assertIn("Already done while you were talking", r["message"])
            self.assertTrue(any("skipped duplicate model call" in line for line in a.logs))

        asyncio.run(go())

    def test_muted_speech_is_not_played_or_logged(self):
        from v2_stream import StreamAgent

        class Speaker:
            ducked = False
            buffered = 0
            def __init__(self):
                self.played = []
            def play(self, pcm):
                self.played.append(pcm)
            def flush(self):
                pass
            def unduck(self):
                pass

        a = StreamAgent.__new__(StreamAgent)
        a.log = lambda s: None
        a.heard, a._busy, a._acting, a._spoke_since_user = [], False, False, ""
        a._mute_speech = True
        sp = Speaker()
        sc = {"output_transcription": {"text": "You have 24 followers on X."},
              "model_turn": {"parts": [{"inline_data": {"data": b"\x01\x02"}}]}}
        a._on_server_content(sc, sp)
        self.assertEqual(sp.played, [])
        self.assertEqual(a._spoke_since_user, "")
        a._mute_speech = False
        a._on_server_content(sc, sp)
        self.assertEqual(sp.played, [b"\x01\x02"])
        self.assertEqual(a._spoke_since_user, "You have 24 followers on X.")

    def test_narration_during_act_is_not_counted_as_spoken_answer(self):
        from v2_stream import StreamAgent
        a = StreamAgent.__new__(StreamAgent)
        a.log = lambda s: None
        a.heard, a._busy, a._acting, a._spoke_since_user = [], True, True, ""
        a._mute_speech = False
        sc = {"output_transcription": {"text": "I'll scroll down to check the prices."}}
        a._on_server_content(sc, None)
        self.assertEqual(a._spoke_since_user, "")

    def _agent(self, heard=None, spoken=""):
        from v2_stream import StreamAgent

        class Bus:
            last_source = "mouse"
            def __init__(self):
                self.intent = 5
            def stamp(self):
                return type("S", (), {"intent_id": self.intent})()

        a = StreamAgent.__new__(StreamAgent)
        a.bus, a._intent, a.overlay, a.desk = Bus(), 4, None, object()
        a.send_frame = lambda **kw: asyncio.sleep(0)
        a.log = lambda s: None
        a.tasks_done, a.heard = [], heard if heard is not None else ["open calendar"]
        a._open_call = None
        a._task_words = "open calendar"
        a._spoke_since_user = spoken
        a._reply_text = ""
        a._mute_speech = False
        a._mute_on_turn_end = False
        a._awaiting_speech = False
        return a

    def test_done_after_answer_mutes_the_closing_repeat(self):
        a = self._agent(spoken="You have 24 followers on X.")
        asyncio.run(a._next_task("done", ""))
        self.assertTrue(a._mute_speech)
        self.assertTrue(a._awaiting_speech)
        self.assertEqual(a._task_words, "")

    def test_done_with_only_filler_still_allows_the_answer(self):
        a = self._agent(spoken="On it.")
        asyncio.run(a._next_task("done", ""))
        self.assertFalse(a._mute_speech)

    def test_done_mid_sentence_lets_the_turn_finish_then_mutes(self):
        a = self._agent(spoken="You have 24 followers")
        a._reply_text = "You have 24 followers"
        asyncio.run(a._next_task("done", ""))
        self.assertFalse(a._mute_speech)
        self.assertTrue(a._mute_on_turn_end)
        a._on_server_content({"turn_complete": True}, None)
        self.assertTrue(a._mute_speech)
        self.assertFalse(a._mute_on_turn_end)

    def test_mouse_halt_mutes_and_waits_for_new_speech(self):
        a = self._agent()
        a.bus.last_source = "mouse"
        asyncio.run(a._next_task("halted", ""))
        self.assertTrue(a._mute_speech)
        self.assertTrue(a._awaiting_speech)
        self.assertEqual(a._task_words, "")

    def test_voice_halt_answers_the_new_request(self):
        a = self._agent()
        a._awaiting_speech = True
        a.bus.last_source = "voice"
        asyncio.run(a._next_task("halted", ""))
        self.assertFalse(a._mute_speech)
        self.assertFalse(a._awaiting_speech)


class VoiceSessionTests(unittest.TestCase):
    def test_interrupt_answers_the_open_call_and_rearms(self):
        from v2_stream import StreamAgent

        class Bus:
            last_source = "voice"
            intent = 5

            def stamp(self):
                return type("S", (), {"intent_id": self.intent})()
            ids = (0, 5)
        a = StreamAgent.__new__(StreamAgent)
        a.bus, a._intent, a.overlay, a.desk = Bus(), 4, None, object()
        a.send_frame = lambda **kw: asyncio.sleep(0)
        a.log = lambda s: None
        a.tasks_done, a.heard = [], ["add the cable"]
        sent = []

        async def respond(call, result):
            sent.append(result)
            a._open_call = None
        a._respond = respond
        a._open_call = {"id": "1", "name": "act"}
        status, intent, calls, failures = asyncio.run(a._next_task("halted", ""))
        self.assertEqual((status, intent, calls, failures), ("timeout", 5, 0, 0))
        self.assertEqual(sent[0]["status"], "halted")
        self.assertEqual(a._intent, 5)
        self.assertFalse(a._stopped())

    def test_stop_source_ends_the_session(self):
        from v2_stream import StreamAgent
        a = StreamAgent.__new__(StreamAgent)
        a.bus = type("B", (), {"last_source": "stop", "stamp": lambda self: type("S", (), {"intent_id": 9})()})()
        a._intent = 8
        self.assertTrue(a._stopped())


class NudgeTests(unittest.TestCase):
    def _agent(self):
        from v2_stream import StreamAgent

        class Session:
            def __init__(self):
                self.notes = []

            async def send_client_content(self, turns=None, turn_complete=False):
                self.notes.append((turns["parts"][0]["text"], turn_complete))

        a = StreamAgent.__new__(StreamAgent)
        a.log = lambda s: None
        a.session = Session()
        a._task_live = False
        a._busy = False
        a._open_call = None
        a._last_activity = 0.0
        a._heard_at = 0.0
        a._last_onset_at = 0.0
        a._last_said = "On it."
        a._said_since_act = "On it."
        a._speaker_ref = None
        a._nudges = 0
        a.goal = "Open YouTube and play Back in Black by AC/DC."
        a._spec_done = {"spec": None,
                        "did": "opened youtube search for 'Back in Black by AC/DC' in a new tab",
                        "cancelled": False}
        a._spec_turn_ended_at = 0.0
        return a

    def test_head_start_stall_is_nudged_even_before_any_tool_call(self):
        a = self._agent()
        asyncio.run(a._voice_nudge())
        self.assertEqual(len(a.session.notes), 1)
        self.assertIn("The task is not finished", a.session.notes[0][0])
        self.assertTrue(a._task_live)

    def test_cancelled_head_start_is_not_nudged(self):
        a = self._agent()
        a._spec_done["cancelled"] = True
        asyncio.run(a._voice_nudge())
        self.assertEqual(a.session.notes, [])

    def test_stalled_turn_after_spec_nudges_after_short_wait(self):
        import time
        a = self._agent()
        a._spec_turn_ended_at = time.perf_counter()
        a._last_activity = time.perf_counter()
        asyncio.run(a._voice_nudge())
        self.assertEqual(a.session.notes, [])
        a._last_activity = time.perf_counter() - 2.0
        a._heard_at = time.perf_counter() - 2.0
        asyncio.run(a._voice_nudge())
        self.assertEqual(len(a.session.notes), 1)
        self.assertTrue(a.session.notes[0][1])


class KeepTabTests(unittest.TestCase):
    def _act(self, *steps):
        from v2_live_adapter import ActionSpec
        return tuple(ActionSpec(**s) for s in steps)

    def test_address_bar_navigation_on_real_page_opens_new_tab(self):
        from v2_stream import keep_current_tab
        acts = self._act(
            {"op": "key", "keys": "ctrl+l"},
            {"op": "type", "text": "https://play2048.co"},
            {"op": "key", "keys": "delete"},
            {"op": "key", "keys": "enter"})
        out, changed = keep_current_tab(
            acts, goal="Can you skip the ad and then open the game 2048?",
            title="AC/DC - Back In Black (Official 4K Video) - YouTube - Google Chrome")
        self.assertTrue(changed)
        self.assertEqual([(a.op, a.keys or a.text) for a in out],
                         [("key", "ctrl+t"), ("type", "https://play2048.co"),
                          ("key", "delete"), ("key", "enter")])

    def test_new_tab_and_in_place_requests_keep_ctrl_l(self):
        from v2_stream import keep_current_tab
        acts = self._act({"op": "key", "keys": "ctrl+l"},
                         {"op": "type", "text": "example.com"},
                         {"op": "key", "keys": "enter"})
        out, changed = keep_current_tab(acts, goal="open example.com", title="New Tab - Google Chrome")
        self.assertFalse(changed)
        self.assertEqual(out, acts)
        out, changed = keep_current_tab(acts, goal="open example.com in this tab",
                                        title="Some page - Google Chrome")
        self.assertFalse(changed)
        self.assertEqual(out, acts)

    def test_any_site_or_search_query_is_protected_not_hardcoded(self):
        from v2_stream import keep_current_tab
        for text in ("https://example.org", "best pasta recipe", "open the game 2048"):
            acts = self._act({"op": "key", "keys": "ctrl+l"},
                             {"op": "type", "text": text},
                             {"op": "key", "keys": "enter"})
            out, changed = keep_current_tab(acts, goal=f"open {text}",
                                            title="Some video - YouTube - Google Chrome")
            self.assertTrue(changed, text)
            self.assertEqual(out[0].keys, "ctrl+t")

    def test_address_bar_click_label_and_caret_forms(self):
        from v2_stream import keep_current_tab
        acts = self._act({"op": "click", "target_label": "Edit:Address and search bar"},
                         {"op": "type", "text": "https://play2048.co"},
                         {"op": "key", "keys": "enter"})
        out, changed = keep_current_tab(acts, goal="open the game 2048",
                                        title="Song - YouTube - Google Chrome")
        self.assertTrue(changed)
        self.assertEqual(out[0].keys, "ctrl+t")
        self.assertNotIn("click", [a.op for a in out])
        acts = self._act({"op": "type", "text": "https://play2048.co",
                          "target_label": "Edit:Address and search bar"},
                         {"op": "key", "keys": "enter"})
        out, changed = keep_current_tab(acts, goal="open the game 2048",
                                        title="Song - YouTube - Google Chrome")
        self.assertTrue(changed)
        self.assertEqual(out[0].keys, "ctrl+t")
        self.assertIsNone(out[1].target_label)
        acts = self._act({"op": "type", "text": "https://play2048.co"},
                         {"op": "key", "keys": "enter"})
        out, changed = keep_current_tab(acts, goal="open the game 2048",
                                        title="Song - YouTube - Google Chrome",
                                        caret_field="Address and search bar")
        self.assertTrue(changed)
        self.assertEqual(out[0].keys, "ctrl+t")
        acts = self._act({"op": "type", "text": "query", "target_label": "Edit:Search"},
                         {"op": "key", "keys": "enter"})
        out, changed = keep_current_tab(acts, goal="search this site",
                                        title="Song - YouTube - Google Chrome",
                                        caret_field="Address and search bar")
        self.assertFalse(changed)
        self.assertEqual(out, acts)

    def test_existing_new_tab_action_is_left_alone(self):
        from v2_stream import keep_current_tab
        acts = self._act({"op": "key", "keys": "ctrl+t"},
                         {"op": "type", "text": "https://play2048.co"},
                         {"op": "key", "keys": "enter"})
        out, changed = keep_current_tab(acts, goal="open the game 2048",
                                        title="Song - YouTube - Google Chrome")
        self.assertFalse(changed)
        self.assertEqual(out, acts)


if __name__ == "__main__":
    unittest.main()


class SpotifyVoiceGuardTests(unittest.TestCase):
    def test_echo_canceller_records_loud_far_audio(self):
        import numpy as np
        from voice import EchoCanceller
        aec = EchoCanceller()
        self.assertEqual(aec.last_far_loud_at, 0.0)
        quiet = np.zeros(320, np.int16).tobytes()
        aec.far16(quiet)
        self.assertEqual(aec.last_far_loud_at, 0.0)
        loud = (np.ones(320, np.float32) * 2000).astype(np.int16).tobytes()
        aec.far16(loud)
        self.assertGreater(aec.last_far_loud_at, 0.0)

    def test_audio_transcript_without_mic_speech_is_dropped_when_audio_is_loud(self):
        import time as _t
        import v2_stream as V
        a = V.StreamAgent.__new__(V.StreamAgent)
        a.logs = []; a.log = a.logs.append
        a.heard = []; a._heard_at = 0; a._mute_speech = False; a._hold_claim = False; a._after_nudge = False
        a._target_quiet = lambda: False
        a._spec_done = None; a._opened_hosts = set(); a._new_tabs = 0; a._stale_task = False
        a._spec_turn_ended_at = 0.0; a._awaiting_speech = False; a._spoke_since_user = ""
        a._task_words = ""; a.goal = ""; a._active = False; a._last_activity = 0
        a._speaker_ref = None; a._mute_on_turn_end = False; a._reply_text = ""
        a._said_since_act = ""; a._last_said = ""; a._acting = False; a._hold_since = None
        a._instant = lambda *x, **k: None; a.overlay = None; a._said_recent = []
        a._last_onset_at = 0.0
        a._open_call = None
        a._spec_done = None
        a._stale_task = False
        a._busy = False
        a.desk = SimpleNamespace(execute=False)
        a._task_live = False
        a._early_for = None
        a._last_said = ""

        class AEC:
            last_far_loud_at = _t.monotonic()

        class Det:
            _speaking = False

        class Mic:
            aec = AEC(); detector = Det(); _utterance_end = -1e9; preroll_info = None

        a._mic = Mic()
        a._on_server_content({"input_transcription": {"text": "Switch to 'KryHits'."}}, None)
        self.assertEqual(a.heard, [])
        self.assertTrue(any("no mic speech" in x for x in a.logs))
        # Real speech (local onset just now) is accepted even while music is loud.
        a._last_onset_at = _t.perf_counter()
        a._on_server_content({"input_transcription": {"text": "play Thunderstruck"}}, None)
        self.assertEqual(a.heard, ["play Thunderstruck"])
