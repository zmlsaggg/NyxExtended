"""When a page has answered (SLIP_FAST_WAIT)."""
import asyncio, os, sys, unittest
from pathlib import Path
from types import SimpleNamespace as NS
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "nyx"))
import v2_stream as v

BAR = 'Address and search bar = "a.test/one"'
OLD = [BAR, *(f"row {k}" for k in range(14))]


def run(pages, nothing=.3, same=1):
    """pages: [(seconds from the start, page text)]. -> (result, seconds, what it kept)"""
    async def go():
        t0 = asyncio.get_running_loop().time()
        me = NS(root=0, _overridden=lambda: False)
        me._viewport_text = lambda: [p for at, p in pages if v.time.perf_counter() - start >= at][-1]
        start = v.time.perf_counter()
        await v.StreamAgent._wait_words(me, OLD, nothing, same=same)
        return me._last_settle["result"], asyncio.get_running_loop().time() - t0, me._words_now
    real, v._spinner_shown = v._spinner_shown, lambda root: False
    try:
        return asyncio.run(go())
    finally:
        v._spinner_shown = real


class FastWait(unittest.TestCase):
    new = [BAR.replace("one", "two"), *(f"new {k}" for k in range(12))]

    def test_quick_page(self):
        how, s, kept = run([(0, OLD), (.05, self.new)])
        self.assertEqual((how, kept), ("settled", self.new))
        self.assertLess(s, .3)

    def test_nothing_happens(self):
        how, s, _ = run([(0, OLD)])
        self.assertEqual(how, "idle")
        self.assertTrue(.28 < s < .6)

    def test_waits_while_it_says_loading(self):
        self.assertEqual(run([(0, OLD), (.05, [self.new[0], "Loading..."]), (.7, self.new)])[2], self.new)

    def test_address_first_page_later(self):
        self.assertEqual(run([(0, OLD), (.05, [self.new[0], *OLD[1:]]), (.5, self.new)])[2], self.new)

    def test_empty_frame_first(self):
        self.assertEqual(run([(0, OLD), (.05, [self.new[0], "Shop", "Cart"]), (.35, self.new)])[2], self.new)

    def test_old_loading_word_does_not_hold(self):
        self.assertFalse(v.not_there_yet(["Loading dock", "Loading..."], ["Loading...", "Saved"], .1))

    def test_ticking_clock_ends(self):
        how, s, _ = run([(k * .02, [*self.new, f"time {k}"]) for k in range(150)])
        self.assertEqual(how, "ceiling")
        self.assertLess(s, 1.)


if __name__ == "__main__":
    unittest.main()
