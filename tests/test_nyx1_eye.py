"""nyx-1 as Nyx's second pair of eyes: it must never get in the way when it is off, not running, or unsure."""
import sys as _sys, pathlib as _pl
_sys.path[:0] = [str(_pl.Path(__file__).resolve().parents[1] / _d) for _d in ("nyx", "bench", "tests")]

import json
import os
import socket
import threading
import time
import types
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

import nyx1_eye
import v2_agent


class FakeModel(BaseHTTPRequestHandler):
    answer, seen = {}, []

    def do_POST(self):
        FakeModel.seen.append((self.path, len(self.rfile.read(int(self.headers["Content-Length"])))))
        raw = json.dumps(self.answer).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *a):
        pass


class Grab:
    monitors = [{"left": -100, "top": 0, "width": 3000, "height": 2000}]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def grab(self, box):
        w, h = box["width"], box["height"]
        return types.SimpleNamespace(bgra=bytes(w * h * 4), width=w, height=h)


class EyeTests(unittest.TestCase):
    def setUp(self):
        self.server = HTTPServer(("127.0.0.1", 0), FakeModel)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        FakeModel.seen.clear()
        nyx1_eye._away_until = 0.0
        for p in (mock.patch.object(nyx1_eye, "URL", f"http://127.0.0.1:{self.server.server_port}"),
                  mock.patch.dict(os.environ, {"SLIP_NYX1": "1"}), mock.patch("mss.mss", Grab),
                  mock.patch("win32gui.GetWindowRect", lambda h: (500, 300, 900, 700))):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def test_a_sure_answer_is_a_screen_point(self):
        FakeModel.answer = dict(x=40.4, y=60.6, sure=.9, ms=1)
        self.assertEqual(nyx1_eye.point(1, "the  spray can"), (540, 361))
        self.assertIn("say=the+spray+can", FakeModel.seen[0][0])
        self.assertEqual(FakeModel.seen[0][1], 400 * 400 * 4)

    def test_an_unsure_answer_is_not_used(self):
        FakeModel.answer = dict(x=40, y=60, sure=.3, ms=1)
        self.assertIsNone(nyx1_eye.point(1, "the spray can"))

    def test_a_long_jump_from_geminis_point_needs_more_certainty(self):
        FakeModel.answer = dict(x=40, y=60, sure=.75, ms=1)
        self.assertEqual(nyx1_eye.point(1, "the spray can", (600, 400)), (540, 360))
        self.assertEqual(nyx1_eye.point(1, "the spray can", (545, 356)), (545, 356))
        self.assertIsNone(nyx1_eye.point(1, "the spray can", (850, 400)))
        FakeModel.answer["sure"] = .95
        self.assertEqual(nyx1_eye.point(1, "the spray can", (850, 400)), (540, 360))

    def test_off_asks_nothing(self):
        with mock.patch.dict(os.environ, {"SLIP_NYX1": "0"}):
            self.assertIsNone(nyx1_eye.point(1, "the spray can"))
        self.assertEqual(FakeModel.seen, [])

    def test_not_running_is_quick_and_not_asked_again(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            free = s.getsockname()[1]
        with mock.patch.object(nyx1_eye, "URL", f"http://127.0.0.1:{free}"), \
                mock.patch.object(nyx1_eye, "running", wraps=nyx1_eye.running) as asked:
            start = time.perf_counter()
            self.assertIsNone(nyx1_eye.point(1, "the spray can"))
            self.assertIsNone(nyx1_eye.point(1, "the spray can"))
            self.assertLess(time.perf_counter() - start, 1.0)
            self.assertEqual(asked.call_count, 1)

    def test_a_small_named_box_is_a_button(self):
        self.assertTrue(v2_agent._button_sized((5, 130, 43, 170)))
        self.assertFalse(v2_agent._button_sized((0, 100, 1600, 1200)))

    def test_web_markup_is_not_part_of_a_name(self):
        from v2_contract import plain_name
        self.assertEqual(plain_name("<div class='tooltip-container'>\n  <div>Eraser tool <span class='k'>(E)</span></div>"), "Eraser tool (E)")
        for same in ("a < b and c > d", "x <3", "Save"):
            self.assertEqual(plain_name(same), same)


if __name__ == "__main__":
    unittest.main()
