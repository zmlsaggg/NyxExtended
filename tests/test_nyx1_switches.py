"""nyx-1's own settings hold only while he is the brain."""
import json, os, sys, tempfile, unittest
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "nyx"))
import nyx1_eye


class Switches(unittest.TestCase):
    def test_on_for_him_off_for_others_and_the_environment_wins(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"SLIP_FAST_WAIT": "0"}), mock.patch.object(nyx1_eye, "HOW", Path(d) / "nyx1.json"):
            os.environ.pop("SLIP_NYX1_PLAN", None)
            nyx1_eye.HOW.write_text(json.dumps({"command": [], "env": {"SLIP_NYX1_PLAN": "1", "SLIP_FAST_WAIT": "1"}}))
            nyx1_eye.switches(True)
            self.assertEqual((os.environ["SLIP_NYX1_PLAN"], os.environ["SLIP_FAST_WAIT"]), ("1", "0"))
            nyx1_eye.switches(False)
            self.assertNotIn("SLIP_NYX1_PLAN", os.environ)
            self.assertEqual(os.environ["SLIP_FAST_WAIT"], "0")

    def test_no_file_no_change(self):
        with mock.patch.object(nyx1_eye, "HOW", Path("does-not-exist.json")):
            before = dict(os.environ)
            nyx1_eye.switches(True)
            self.assertEqual(before, dict(os.environ))


if __name__ == "__main__":
    unittest.main()
