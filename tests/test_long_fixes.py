"""Fixes that came out of the long tasks (bench/longtasks.py)."""
import os, sys, unittest
from pathlib import Path
from types import SimpleNamespace as N
from unittest import mock
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str((HERE if (HERE/"nyx").exists() else HERE.parent)/"nyx"))
import pick
from v2_agent import ClosedLoopAgent
from answer_check import gap_missing
from page_notes import Forms, Pages, SaveWatch, form_sent, parts_sent
from v2_stream import counts_changed, dedupe_nested, sent_fields

CELL, BTN, LINK, CHK, TEXT = "50029", "50000", "50005", "50002", "50020"


def ctl(name, box, kind):
    return N(label=name, bounds=box, enabled=True, control_type=kind, center=((box[0]+box[2])//2, (box[1]+box[3])//2))


def find(label, items, at=None):
    return ClosedLoopAgent._resolve_unique_candidate(label, items, at)[0]


class CellTests(unittest.TestCase):
    cell, btn = ctl("Remove Lamp", (990, 248, 1276, 301), CELL), ctl("Remove Lamp", (1000, 257, 1075, 291), BTN)

    def test_the_button_in_a_cell_wins_however_it_is_asked_for(self):
        for label in ("Remove Lamp", "Btn:Remove Lamp", "Cell:Remove Lamp"):
            for at in (None, (1200, 270)):
                self.assertIs(find(label, [self.cell, self.btn], at), self.btn)

    def test_a_cell_with_nothing_in_it_is_still_clicked(self):
        self.assertIs(find("Remove Lamp", [self.cell]), self.cell)

    def test_the_same_name_elsewhere_is_left_as_it_was(self):
        far = ctl("Remove Lamp", (10, 10, 60, 30), LINK)
        self.assertIs(find("Remove Lamp", [self.cell, far]), self.cell)
        self.assertIs(find("Cell:Remove Lamp", [self.cell, far]), self.cell)

    def test_two_real_controls_are_not_merged(self):
        big, small = ctl("Lamp", (0, 0, 400, 300), LINK), ctl("Lamp", (10, 10, 60, 30), BTN)
        self.assertIs(find("Lamp", [big, small]), big)

    def test_the_list_keeps_the_button_and_drops_its_cell(self):
        item, text = ctl("Folder", (0, 0, 200, 30), "50011"), ctl("Folder", (20, 5, 80, 25), TEXT)
        self.assertEqual(dedupe_nested((self.cell, self.btn, item, text)), (self.btn, item))

    def test_switch(self):
        with mock.patch.dict(os.environ, {"SLIP_INNER_CONTROL": "0"}):
            self.assertIs(find("Remove Lamp", [self.cell, self.btn]), self.cell)


class RedrawTests(unittest.TestCase):
    """The page redraws when a choice is made: the old box is dead, the new one shows the choice."""
    def run_with(self, shown, first=(False, "")):
        box = N(CurrentName="Sort by", GetCurrentPropertyValue=lambda p: shown)
        found = N(Length=1, GetElement=lambda i: box)
        auto = N(ElementFromHandle=lambda h: N(FindAll=lambda s, c: found), CreatePropertyCondition=lambda *a: None)
        with mock.patch.object(pick, "_select_option", return_value=first), mock.patch.object(pick, "_auto", return_value=(None, auto)), \
                mock.patch.object(pick.time, "sleep"):
            return pick.select_option(1, "Sort by", "Most reviews")

    def test_the_new_box_shows_the_choice(self):
        self.assertEqual(self.run_with("Most reviews"), (True, "Most reviews"))

    def test_the_new_box_shows_something_else(self):
        self.assertFalse(self.run_with("Featured")[0])

    def test_a_pick_that_worked_is_not_looked_at_again(self):
        self.assertEqual(self.run_with("Featured", (True, "Most reviews")), (True, "Most reviews"))


class SentTests(unittest.TestCase):
    def test_only_fields_typed_and_then_sent(self):
        a = lambda op, label=None, text=None, keys=None: N(op=op, target_label=label, text=text, keys=keys)
        self.assertEqual(sent_fields([a("click", "Edit:Reply"), a("type", text="hi"), a("click", "Btn:Send reply")]), {"reply"})
        self.assertEqual(sent_fields([a("click", "Edit:Search"), a("type", text="x"), a("key", keys="enter")]), {"search"})
        self.assertEqual(sent_fields([a("click", "Edit:Title"), a("type", text="x")]), set())
        self.assertEqual(sent_fields([a("click", "Cmb:Country"), a("click", "Btn:Save")]), set())
        held = {}
        self.assertEqual(sent_fields([a("click", "Edit:Name")], held), set())
        self.assertEqual(sent_fields([a("type", text="Ada")], held), set())
        self.assertEqual(sent_fields([a("click", "Btn:Add")], held), {"name"})
        self.assertEqual(sent_fields([a("click", "Btn:Add")], held), set())


def act(op, label=None, text=None, keys=None):
    return N(op=op, target_label=label, text=text, keys=keys)


class SaveTests(unittest.TestCase):
    page = "Visible controls: Btn:Weekly summary, Link:Privacy, Cmb:Time zone, Btn:Save changes"
    goal = "set the time zone to Lisbon"

    def test_reminded_once_then_told_when_leaving(self):
        w = SaveWatch()
        self.assertIn("needs_saving", w.after(self.goal, (), 'Time zone = "Lisbon"', (), ['Time zone = "Lisbon"'], self.page))
        self.assertEqual(w.after(self.goal, (), 'Language = "English"', (), ['Time zone = "Lisbon"'], self.page), {})
        left = w.after(self.goal, [act("click", "Link:Privacy")], "", ['Time zone = "Lisbon"'], ["Share usage data (on)"], self.page)
        self.assertIn("Time zone, Language", left["left_without_saving"])
        self.assertEqual(w.at_done(), "")

    def test_a_switch_counts_as_a_change_and_saving_clears_it(self):
        w = SaveWatch()
        w.after(self.goal, [act("click", "Btn:Weekly summary")], "", ["Weekly summary (on)"], ["Weekly summary"], self.page)
        self.assertEqual(w.changed, ["Weekly summary"])
        w.after(self.goal, [act("click", "Btn:Save changes")], "", [], [], self.page)
        self.assertEqual(w.at_done(), "")

    def test_a_switch_and_the_next_section_in_one_act(self):
        w = SaveWatch()
        w.after(self.goal, [act("click", "Link:Privacy")], "", [], ["Share usage data (on)"], self.page)
        left = w.after(self.goal, [act("click", "Btn:Share usage data"), act("click", "Link:Display")], "",
                       ["Share usage data (on)"], ['Theme = "Light"'], self.page)
        self.assertIn("Share usage data", left["left_without_saving"])

    def test_done_is_held_once(self):
        w = SaveWatch()
        w.after(self.goal, (), 'Time zone = "Lisbon"', (), [], self.page)
        self.assertIn("Save changes", w.at_done())
        self.assertEqual(w.at_done(), "")

    def test_quiet_without_a_save_button_or_when_told_not_to_save(self):
        w = SaveWatch()
        self.assertEqual(w.after(self.goal, (), 'Sort by = "Price"', (), [], "Btn:Search, Btn:Save for later"), {})
        self.assertEqual(w.after("fill it in but don't save it", (), 'Time zone = "Lisbon"', (), [], self.page), {})
        self.assertEqual(w.at_done(), "")

    def test_a_form_that_emptied_itself_was_sent(self):
        acts = [act("click", "Edit:Name"), act("type", text="Ada"), act("click", "Btn:Add customer")]
        self.assertIn("Add customer", form_sent(acts, {"name"}, ['Name = ""', "Customer added"]))
        self.assertEqual(form_sent(acts, {"name"}, ['Name = "Ada"', "Email is missing"]), "")

    def test_the_same_form_is_not_sent_twice(self):
        fill = lambda who: [act("click", "Edit:Name"), act("type", text=who)]
        send = [act("click", "Btn:Add customer")]
        f = Forms()
        self.assertEqual(f.refuse(self.goal, fill("Ada")+send), "")
        f.ran(fill("Ada")+send, True, ["Customer added"])
        self.assertIn("already went out", f.refuse(self.goal, fill(" ada")+send))
        self.assertEqual(f.refuse(self.goal, fill("Bo")+send), "")
        self.assertEqual(f.refuse("add Ada twice", fill("Ada")+send), "")
        self.assertTrue(f.refuse("add the three people from the article", fill("Ada")+send))
        f.ran(fill("Ada"), False, [])                               # filled in one act, the button in the next
        self.assertIn("already went out", f.refuse(self.goal, send))
        f = Forms()
        f.ran(fill("Cy")+send, True, ["Error: try again"])
        self.assertEqual(f.refuse(self.goal, fill("Cy")+send), "")

    def test_a_choice_nobody_made_is_held_when_what_was_read_speaks_against_it(self):
        now = ['Country = "Brazil" (dropdown: click it to see its choices)', "Standard (free) (selected)"]
        page = "Visible controls: Cmb:Country, Rad:Standard (free), Rad:Express ($12), Rad:Pickup point, Btn:Place order"
        read = "send it to porto, portugal. express please, we need it this week. " + " ".join(now).lower()
        fill = [act("click", "Edit:Name"), act("type", text="Ada"), act("click", "Edit:Email"), act("type", text="a@b.c")]
        send = [act("click", "Btn:Place order")]
        f = Forms()
        why = f.untouched(fill+send, now, page, read, "order it with the delivery they asked for")
        self.assertIn('Country is still "Brazil"', why)
        self.assertIn("points to 'Express ($12)'", why)
        self.assertNotIn("Pickup", why)
        self.assertEqual(f.untouched(fill+send, now, page, read), "")               # said once
        self.assertEqual(Forms().untouched(fill+send, now[1:], page, "nothing about delivery"), "")
        self.assertEqual(Forms().untouched(fill+send, now[:1], page, "she lives in brazil"), "")
        f = Forms()
        f.ran(fill, False, [])
        f.note_pick('Country = "Spain"')
        self.assertNotIn("Country", f.untouched(send, now, page, read))
        self.assertEqual(Forms().untouched([act("click", "Edit:Search"), act("type", text="x"), act("click", "Btn:Search")], now, page, read), "")
        self.assertEqual(Forms().untouched(fill, now, page, read), "")

    def test_the_choice_is_checked_against_what_was_read_about_this_one(self):
        now = ['Country = "Brazil" (dropdown: click it to see its choices)']
        read = "azul foods brazil active " * 20 + "new contacts: helena prado, ceramics, portugal, helena@prado.test. " + " ".join(now).lower()
        acts = [act("click", "Edit:Name"), act("type", text="Helena Prado"), act("click", "Edit:Email"), act("type", text="helena@prado.test"),
                act("click", "Btn:Add customer")]
        self.assertIn("portugal", Forms().untouched(acts, now, "", read))
        self.assertEqual(Forms().untouched(acts, now, "", read.replace("portugal", "brazil")), "")

    def test_stops_before_leaving_a_page_that_is_not_saved(self):
        w = SaveWatch()
        acts = [act("click", "Btn:Share usage data"), act("click", "Link:Display")]
        n, why = w.stop_at(self.goal, acts, self.page)
        self.assertEqual(n, 1)
        self.assertIn("Save changes", why)
        self.assertEqual(w.stop_at(self.goal, acts, self.page), (2, ""))            # it insists
        keys = [act("click", "Cmb:Time zone"), act("key", keys="l"), act("key", keys="enter"), act("click", "Link:Privacy")]
        self.assertEqual(SaveWatch().stop_at(self.goal, keys, self.page)[0], 3)
        saved = [acts[0], act("click", "Btn:Save changes"), acts[1]]
        self.assertEqual(SaveWatch().stop_at(self.goal, saved, self.page), (3, ""))
        self.assertEqual(SaveWatch().stop_at(self.goal, acts, "Btn:Share usage data, Link:Display"), (2, ""))
        self.assertEqual(SaveWatch().stop_at(self.goal, acts[1:], self.page), (1, ""))

    def test_a_field_that_was_opened_and_left_empty(self):
        f = Forms()
        f.ran([act("click", "Edit:Title"), act("type", text="Project review")], False, [])
        f.ran([act("click", "Edit:Location")], False, [])
        now = ['Title = "Project review"', 'Location = ""']
        self.assertIn("Location", f.untouched([act("click", "Btn:Save")], now))
        self.assertEqual(f.untouched([act("click", "Btn:Save")], now), "")
        self.assertEqual(f.untouched([act("click", "Edit:Location"), act("type", text="Borealis"), act("click", "Btn:Save")], now), "")

    def test_a_count_that_moved_is_a_change(self):
        self.assertTrue(counts_changed("Link:Cart (1), Btn:Add to cart", "Link:Cart (2), Btn:Add to cart"))
        self.assertFalse(counts_changed("Link:Cart (1), Btn:Add", "Link:Cart (1), Btn:Add"))
        self.assertFalse(counts_changed("Link:Inbox (3)", "Link:Cart (1)"))

    def test_a_dropdown_choice_counts_as_unsaved(self):
        n, why = SaveWatch().stop_at(self.goal, [act("click", "Link:Notifications")], self.page, 'Time zone = "Lisbon"')
        self.assertEqual(n, 0)
        self.assertIn("Time zone", why)

    def test_the_browsers_own_save_popup_is_not_the_page(self):
        w = SaveWatch()
        order = [act("click", "Btn:Place order")]
        self.assertEqual(w.after(self.goal, order, 'Country = "Portugal"', (), [], "Btn:Save, Btn:No thanks", "Btn:Place order"), {})
        self.assertEqual(w.after(self.goal, (), 'Country = "Portugal"', (), [], "Btn:Save, Btn:No thanks", "Btn:Place order"), {})
        self.assertEqual(w.at_done(), "")

    def test_parts_of_the_plan_are_ticked_when_their_form_went_out(self):
        plan = [dict(part="Add Marta Rios", state="todo"), dict(part="Add Jonas Weil", state="todo")]
        self.assertEqual(parts_sent(plan, ["marta rios", "marta@rios.test"]), plan[:1])

    def test_the_rest_of_a_list(self):
        p = Pages()
        p.look(["17 customers", "Page 1 of 2"])
        self.assertIn("page 2", p.missing("put every customer on hold"))
        self.assertEqual(p.missing("put every customer on hold"), "")
        p = Pages()
        p.look(["Page 1 of 2"])
        self.assertEqual(p.missing("open the first one"), "")
        p.look(["Page 2 of 2"])
        self.assertEqual(p.missing("count all of them"), "")


class GapTests(unittest.TestCase):
    goal = "Which lake is the deepest, and how much deeper is it than Lake Orrin?"

    def test_one_amount_is_not_the_difference(self):
        self.assertIn("difference", gap_missing(self.goal, "Lake Vessa is the deepest at 341 meters."))
        self.assertIsNone(gap_missing(self.goal, "Lake Vessa, 154 m deeper than Orrin."))
        self.assertIsNone(gap_missing(self.goal, "Vessa is 341 m, Orrin 187 m, a difference of 154 m."))
        self.assertIsNone(gap_missing("How much water is in it?", "341 litres."))


if __name__ == "__main__":
    unittest.main()
