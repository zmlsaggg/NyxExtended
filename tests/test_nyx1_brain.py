import asyncio
import sys
import time
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "nyx"))
from nyx1_brain import Session, _won, check, counted, parse, parse_short, tile


def call(inner):
    return f"Next.\n<tool_call>\n{inner}\n</tool_call>"


class Parse(unittest.TestCase):
    def test_forms(self):
        want = ("act", {"steps": [{"op": "click", "target_label": "Btn:Save"}, {"op": "type", "text": "Ada"}]})
        self.assertEqual(parse(call('<function=act>\n<parameter=steps>\n[{"op":"click","target_label":"Btn:Save"},{"op":"type","text":"Ada"}]\n</parameter>\n</function>')), want)
        self.assertEqual(parse(call('<function=act>\n<parameter=steps>\n["click","Btn:Save","type","Ada"]\n</parameter>\n</function>')), want)
        self.assertEqual(parse(call('<function=click>\n<parameter=target_label>\nBtn:Save\n</parameter>\n</function>')),
                         ("act", {"steps": [{"op": "click", "target_label": "Btn:Save"}]}))
        self.assertEqual(parse('{"name":"done","arguments":{"summary":"3 left"}}'), ("done", {"summary": "3 left"}))

    def test_keys(self):
        steps = lambda raw: [x["keys"] for x in parse(call(f'<function=act>\n<parameter=steps>\n{raw}\n</parameter>\n</function>'))[1]["steps"]]
        self.assertEqual(steps('[{"op":"key","keys":"arrow_up"}]'), ["up"])
        self.assertEqual(steps('[{"op":"key","keys":"up, left ArrowDown"}]'), ["up", "left", "down"])
        self.assertEqual(steps('[{"op":"key","keys":"ctrl+shift+n"},{"op":"key","keys":"enter"}]'), ["ctrl+shift+n", "enter"])
        self.assertEqual(steps('["key","up","key","left"]'), ["up", "left"])

    def test_names_are_words(self):
        self.assertEqual(parse(call("<function=open_app>\n<parameter=name>\n2048\n</parameter>\n</function>")), ("open_app", {"name": "2048"}))
        self.assertEqual(parse(call('<function=act>\n<parameter=steps>\n[{"op":"open_app","name":"2048"}]\n</parameter>\n</function>')),
                         ("open_app", {"name": "2048"}))

    def test_not_a_call(self):
        for bad in ("I am done.", call("<function=format_disk>\n</function>"), call("<function=act>\n<parameter=steps>\n[]\n</parameter>\n</function>")):
            self.assertIsNone(parse(bad))


class Short(unittest.TestCase):
    C = ["Edit:Name", "Cmb:Country", "Btn:Save", "Link:Inbox", "Link:Spam"]

    def ops(self, text):
        got = parse_short(text, self.C)
        return got and [(s["op"], s.get("target_label") or s.get("text") or s.get("keys") or s.get("scroll_delta")) for s in got[1]["steps"]]

    def test_steps(self):
        self.assertEqual(self.ops('c1 "Ada"\nc2 "Portugal"\nc3'), [("click", "Edit:Name"), ("type", "Ada"), ("click", "Cmb:Country"),
                                                                  ("click", "Item:Portugal"), ("click", "Btn:Save")])
        self.assertEqual(self.ops("k up left up"), [("key", "up"), ("key", "left"), ("key", "up")])
        self.assertEqual(self.ops("c3 click control 3"), [("click", "Btn:Save")])

    def test_the_k_is_not_a_key(self):
        for text in ("k down k left", "key down; key left", "k down left"):
            self.assertEqual(self.ops(text), [("key", "down"), ("key", "left")])

    def test_stops_where_the_numbers_end(self):
        self.assertEqual(self.ops("c4\nc5"), [("click", "Link:Inbox")])
        self.assertIsNone(self.ops("c9"))
        self.assertIsNone(self.ops("I think it is done"))

    def test_done(self):
        self.assertEqual(parse_short('done "It costs $5"', self.C), ("done", {"summary": "It costs $5"}))
        self.assertEqual(self.ops('c3\ndone "saved"'), [("click", "Btn:Save")])       # he sees the result first


class Empty(unittest.TestCase):
    def test_empty_quotes_clear_the_field(self):
        steps = parse_short('c1 ""\nc2', ["Edit:Search", "Btn:Go"])[1]["steps"]
        self.assertEqual([x.get("keys") or x.get("target_label") for x in steps], ["Edit:Search", "ctrl+a", "backspace", "Btn:Go"])


class Circles(unittest.TestCase):
    def test_same_click_on_same_screen_is_a_circle_unless_he_learned_something(self):
        import nyx1_brain as b
        was, b.PLAN = b.PLAN, True
        try:
            s = Session("find it", lambda *_: None)
            step = [{"op": "click", "target_label": "Tab:Shop"}]
            pages = [['Address and search bar = "a"', "Forum"], ['Address and search bar = "b"', "Shop"]]
            s.screen = pages[0]
            self.assertFalse(s.failed(step))
            s.open = ("act", "click Tab:Shop")
            s.result("act", {"screen_text_now": pages[1], "text_changed": {"appeared": ["Shop"]}})
            s.open = ("act", "click Tab:Forum")
            s.result("act", {"screen_text_now": pages[0], "text_changed": {"appeared": ["Forum"]}})
            self.assertTrue(s.failed(step))
            down = [{"op": "scroll", "scroll_delta": -5}]
            self.assertFalse(s.failed(down))
            s.been[s.place("; ".join(map(b._step, down)))] = (1, s.gained())
            self.assertTrue(s.failed(down))
            s.thoughts.append("most replies: Kite, 18")
            self.assertFalse(s.failed(step))
        finally:
            b.PLAN = was


class NewTabs(unittest.TestCase):
    def test_he_is_told_about_a_new_tab_and_does_not_open_more(self):
        import nyx1_brain as b
        was, b.PLAN = b.PLAN, True
        try:
            s = Session("open a new tab with 2048", lambda *_: None)
            s.screen = ['Address and search bar = "x.com"', "Home"]
            s.open = ("act", "click Edit:Address and search bar; type 2048; key enter")
            s.result("act", {"ok": True, "steps": ["key(ctrl+t):advanced", "type('2048'):advanced"], "screen_text_now": ['Address and search bar = "play2048.co"', "SCORE"],
                             "text_changed": {"appeared": ["SCORE"]}})
            self.assertIn("worked in a new tab, now: SCORE", s.did[-1])
            new = [{"op": "click", "target_label": "Btn:New Tab"}]
            self.assertFalse(s.failed(new))
            s.open = ("act", "click Btn:New Tab")
            s.result("act", {"ok": True, "screen_text_now": ['Address and search bar = ""', "Ask Google"], "text_changed": {"appeared": ["Ask Google"]}})
            s.screen = ['Address and search bar = "play2048.co"', "SCORE", "an extension said something else"]
            self.assertTrue(s.failed(new))
        finally:
            b.PLAN = was


class Memory(unittest.TestCase):
    def test_what_was_asked_before(self):
        s = Session("start a new game and get to it")
        asyncio.run(s.send_realtime_input(text="rules\nVisible controls: Btn:A\nThis request follows earlier ones (last 5 s ago):\n- asked "
                                               "'get to a tile of 128'\nText cursor now: none"))
        self.assertIn("tile of 128", s.prompt()[-1]["content"])

    def test_a_closed_dialog_and_moves(self):
        s = Session("start over and win")
        s.open = ("act", "click Btn:Yes")
        s.result("act", {"ok": True, "text_changed": {"appeared": [], "disappeared": ["Really start over?"]}})
        self.assertIn("closed: Really start over?", s.did[-1])
        self.assertFalse(s.playing())
        s.open = ("act", "key down; key left")
        s.result("act", {"ok": False, "status": "no_evidence", "text_changed": "no visible text changed"})
        self.assertEqual(s.did[-1], "k down left -> worked, now: keys pressed, the picture shows the result")
        self.assertTrue(s.playing())

    def test_the_number_on_the_page_decides(self):
        self.assertTrue(counted("get to a score of 128", ["BEST | 90", "SCORE | 132"]))
        self.assertFalse(counted("get to a score of 128", ["SCORE | 104", "BEST | 1328"]))
        self.assertFalse(counted("a score over 132", ["SCORE | 132"]))
        self.assertTrue(counted("reach 500 points", ["Score: 1,020"]))
        self.assertIsNone(counted("get to a tile of 128", ["SCORE | 900"]))
        self.assertEqual((tile("get to a tile of 128"), tile("a 64 tile"), tile("a score of 128")), (128, 64, None))

    def test_stops_only_after_he_played(self):
        s = Session("get to a score of 128")
        s.did, s.screen = ["click Btn:A -> worked"], ["SCORE | 844"]          # an old game's score
        self.assertFalse(asyncio.run(s.reached()))
        s.open = ("act", "key down")
        s.result("act", {"ok": True, "screen_text_now": ["SCORE | 132"]})
        self.assertTrue(asyncio.run(s.reached()))

    def test_his_own_answer(self):
        s = Session("play this game with rare answers", lambda *_: None)
        s.screen = ["PROMPT 1 OF 7", "whales dive this deep", "Name a river", "rarer answers sink deeper"]
        s.post = lambda body: "OBVIOUS: Nile, Amazon\nRARE: Nile, Okavango, Lena"
        got = ("act", {"steps": [{"op": "click", "target_label": "Edit:Your answer"}, {"op": "type", "text": "whales dive this deep"}]})
        self.assertEqual(s.own_answer(got)["text"], "whales dive this deep")
        self.assertEqual(s.think_up(), "Okavango")
        s.tried.add("okavango")
        self.assertEqual(s.think_up(), "Lena")
        s.goal = "send my address to Tom"
        self.assertIsNone(s.own_answer(got))                                 # a form keeps what the pages say

    def test_a_refused_text_is_not_sent_again(self):
        s = Session("play")
        s.screen = ['"the sun sets here": no echo. try again']
        self.assertTrue(s.failed([{"op": "type", "text": "the sun sets here"}]))
        self.assertFalse(s.failed([{"op": "type", "text": "Okavango"}]))

    def test_words_never_press_a_button(self):
        s = Session("play this game", lambda *_: None)
        s.listed = ["Btn:Open menu", "Btn:Next"]
        said = iter(['c1 "Okavango"', "c2"])
        s.ask = lambda heat: next(said)
        self.assertEqual(s.decide(0.)[1], ("act", {"steps": [{"op": "click", "target_label": "Btn:Next"}]}))
        s.ask = lambda heat: 'c1 "Okavango"'                                 # he insists: wait, press nothing
        self.assertEqual(s.decide(0.)[1][0], "wait")
        s.listed = ["Btn:Open menu", "Edit:Address and search bar", "Edit:Your answer"]
        self.assertEqual(s.decide(0.)[1][1]["steps"][0]["target_label"], "Edit:Your answer")

    def test_a_button_that_leaves_the_site_is_an_ad(self):
        s = Session("play this game", lambda *_: None)
        s.controls = ["Btn:cbb", "Btn:Why this Ad? x", "Edit:Your answer"]
        s.screen = ['Address and search bar = "game.test"', "Name a river"]
        s.open = ("act", "click Btn:cbb")
        s.result("act", {"ok": True, "screen_text_now": ['Address and search bar = "shop.test/x"', "Buy"], "visible_controls": s.controls})
        self.assertIn("Btn:cbb", s.away)

    def test_in_a_game_only_its_own_buttons(self):
        s = Session("play this game", lambda *_: None)
        s.controls = ["Btn:Back", "Edit:Address and search bar", "Btn:Open menu", "Btn:Close menu", "Btn:Next", "Tab:Game"]
        here = 'Address and search bar = "game.test"'
        s.screen = [here, "Ready?"]
        s.prompt()
        self.assertEqual(s.listed[0], "Btn:Close menu")
        self.assertEqual(len(s.listed), 6)                                   # not in the game yet: everything, its own first
        s.open = ("act", "click Btn:Start")
        s.result("act", {"ok": True, "screen_text_now": [here, "Round 1"], "visible_controls": s.controls})
        s.prompt()
        self.assertEqual(s.listed, ["Btn:Close menu", "Btn:Next"])
        s.screen = ['Address and search bar = "shop.test"']                  # thrown out: the way back is there again
        s.prompt()
        self.assertIn("Tab:Game", s.listed)
        s.screen, s.controls, s.fields = [here, "3"], ["Btn:Back", "Btn:Open menu"], True
        self.assertEqual(s.decide(0.)[1][0], "wait")

    def test_goes_on_with_the_same_game(self):
        import tempfile
        from unittest import mock
        import nyx1_brain
        here = ['Address and search bar = "game.test"', "Name a river"]
        with tempfile.TemporaryDirectory() as d, mock.patch.object(nyx1_brain, "LAST_GAME", Path(d) / "g.json"):
            a = Session("open game.test and play with rare answers", lambda *_: None)
            a.home, a.fields, a.tried, a.screen = "game.test", True, {"okavango"}, here
            a.remember()
            b = Session("click next and continue", lambda *_: None)
            b.first_screen(here)
            self.assertTrue(b.quiz and b.home == "game.test" and "okavango" in b.tried and "rare answers" in b.goal)
            c = Session("turn the sound off", lambda *_: None)               # same page, another wish
            c.first_screen(here)
            self.assertFalse(c.quiz or c.home)
            b.controls = ["Btn:Next"]
            self.assertEqual(b.decide(0.)[1][1]["steps"][0]["target_label"], "Btn:Next")
            b.controls, b.post = ["Edit:Your answer", "Btn:Next"], lambda body: "OBVIOUS: Nile\nRARE: Okavango, Lena"
            got = b.decide(0.)[1]
            self.assertEqual([x["op"] for x in got[1]["steps"]], ["click", "type"])
            self.assertEqual(b.think_up(), "Lena")
            b.screen, b.controls = ['Address and search bar = "shop.test"', "Buy"], ["Edit:Address and search bar", "Tab:Game"]
            b.ask = lambda heat: "c2"                                        # thrown onto a shop: no answers there, go back
            self.assertEqual(b.decide(0.)[0], "c2")

    def test_a_password_keeps_its_period(self):
        from nyx1_brain import as_written
        self.assertEqual(as_written("Tree42$", "log in with ada and Tree42$."), "Tree42$.")
        self.assertEqual(as_written("Tree42$", "the password is Tree42$. you forgot the end"), "Tree42$.")
        self.assertEqual(as_written("Tree42$", "use Tree42$, then log in"), "Tree42$")
        self.assertEqual(as_written("Tree42$", "use Tree42$ to log in"), "Tree42$")
        s = Session("log in with ada and Tree42$.", lambda *_: None)
        s.listed = ["Edit:User", "Edit:Password"]
        s.ask = lambda heat: 'c1 "ada"\nc2 Tree42$\nk enter'
        self.assertEqual([x.get("text") for x in s.decide(0.)[1][1]["steps"] if x["op"] == "type"], ["ada", "Tree42$."])

    def test_a_sentence_is_an_answer(self):
        s = Session("tell me what that notification is", lambda *_: None)
        s.did, s.screen, s.listed = ["click Link:Notifications -> worked"], ['Address and search bar = "x.test/n"'], ["Btn:Dark"]
        s.ask = lambda heat: "The notification is not visible in the provided text."
        self.assertEqual(s.decide(0.)[1][0], "wait")                         # perhaps still loading: once
        s.ask, s.tell = lambda heat: "The notification is about a new post by Mia.", lambda: "New posts by Ada and Mia."
        self.assertEqual(s.decide(0.)[1], ("done", {"summary": "New posts by Ada and Mia."}))
        s.goal = "turn the light on"                                         # a job is not done by talking about it
        self.assertIsNone(s.decide(0.)[1])

    def test_bookmarks_and_extensions_stay_out(self):
        from nyx1_brain import without_browser
        c = ["Btn:Back", "Edit:Address and search bar", "Link:Home", "Tab:All", "Tab:X", "Btn:Dark Docs", "Btn:AP Chem", "Btn:New Tab"]
        self.assertEqual(without_browser(c, "tell me the news"), c[:5] + c[7:])
        self.assertIn("Btn:AP Chem", without_browser(c, "open my chem bookmark"))

    def test_a_post_goes_into_the_post_and_out_with_its_button(self):
        from nyx1_brain import into_the_right_field as fix
        goal, words = 'make a new post saying "The new model is posting this right now!"', "The new model is posting this right now!"
        on = ["Edit:Post text", "Btn:Post", "Btn:Schedule post", "Edit:Address and search bar"]
        c = lambda n: {"op": "click", "target_label": n}
        t, enter = lambda w: {"op": "type", "text": w}, {"op": "key", "keys": "enter"}
        good = [c("Edit:Post text"), t(words), c("Btn:Post")]
        self.assertEqual(fix([c("Edit:Post text"), t("Everyone"), c("Edit:Address and search bar"), t(words), enter], on, goal), good)
        self.assertEqual(fix([c("Edit:Post text"), t(words), enter], on, goal), good)
        self.assertEqual(fix([enter], on, goal), [c("Btn:Post")])
        self.assertEqual(fix([c("Edit:Post text"), t(words), enter], on, goal + " as a draft")[-1], enter)     # not to be sent
        site = [c("Edit:Address and search bar"), t("x.com"), enter]
        self.assertEqual(fix(site, on, "open x.com and post hello"), site)

    def test_one_line_off(self):
        from nyx1_brain import one_off
        on, go = ["Btn:Chat", "Btn:More menu items", "Link:Post", "Btn:Account menu"], lambda n: [{"op": "click", "target_label": n}]
        self.assertEqual(one_off(go("Btn:More menu items"), on, "make a new post", []), go("Link:Post"))
        self.assertEqual(one_off(go("Btn:More menu items"), on, "make a new post", ["click Link:Post -> worked"]), go("Btn:More menu items"))
        self.assertEqual(one_off(go("Btn:Account menu"), on, "open my account and post", []), go("Btn:Account menu"))

    def test_the_last_check_agrees(self):
        _won["g"] = time.monotonic()
        self.assertTrue(asyncio.run(check("g", None, ""))["done"])

    def test_controls_and_pages(self):
        s = Session("order it")
        asyncio.run(s.send_realtime_input(text="rules\nVisible controls: Btn:A, Link:Cart (0)\nText cursor now: none"))
        self.assertEqual(s.controls, ["Btn:A", "Link:Cart (0)"])
        s.open = ("act", "click Btn:A")
        asyncio.run(s.send_tool_response(function_responses=[{"name": "act", "response": {
            "ok": True, "visible_controls": {"same_as_before_except": {"new": ["Link:Cart (1)"], "gone": ["Link:Cart (0)"]}},
            "screen_text_now": ['Address and search bar = "mail"', "Send to Porto"], "text_changed": {"appeared": ["Added"]}}}]))
        self.assertEqual(s.controls, ["Link:Cart (1)", "Btn:A"])
        s.result("act", {"screen_text_now": ['Address and search bar = "shop"', "Welcome"]})
        text = s.prompt()[-1]["content"]
        self.assertIn("[mail] Send to Porto", text)
        self.assertIn("click Btn:A -> worked, now: Link:Cart (1); Added", text)
        self.assertIn("Welcome", text)


if __name__ == "__main__":
    unittest.main()
