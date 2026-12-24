"""Equal buttons get the name of their row or card."""
import sys, unittest
from pathlib import Path
from types import SimpleNamespace as NS
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "nyx"))
import row_names
from v2_live_adapter import ControlCandidate, elide_label, format_uia_control_list


def table(names, top=100, high=40):
    c, t = [("Btn:Search", (900, 20, 960, 40))], [("Name", (100, 60, 200, 80)), ("House rules", (5, 100, 80, 120))]
    for k, n in enumerate(names):
        y = top + k * high
        t += [(n, (100, y, 300, y + 20)), ("$10.00", (400, y, 460, y + 20))]
        c.append(("Btn:Reserve", (600, y, 680, y + 20)))
    return c, t


class RowNames(unittest.TestCase):
    def test_rows(self):
        c, t = table(["Balcony", "Upper", "Pit"])
        self.assertEqual(row_names.tell_apart(c, t), ["Btn:Search", "Btn:Reserve (Balcony)", "Btn:Reserve (Upper)", "Btn:Reserve (Pit)"])

    def test_words_they_share_are_skipped(self):
        c, t = table(["Ada", "Ada"])
        t += [("Lisbon", (320, 100, 390, 120)), ("Porto", (320, 140, 390, 160))]
        self.assertEqual(row_names.tell_apart(c, t)[1:], ["Btn:Reserve (Lisbon)", "Btn:Reserve (Porto)"])

    def test_cards(self):
        c = [("Btn:Add to cart", (100 + 300 * k, 300, 250 + 300 * k, 330)) for k in range(3)]
        t = [x for k, n in enumerate(("Otter Mouse", "Hare Mouse", "Vole Mouse")) for x in ((n, (100 + 300 * k, 200, 260 + 300 * k, 220)), ("$9.00", (100 + 300 * k, 240, 160 + 300 * k, 260)))]
        self.assertEqual(row_names.tell_apart(c, t), ["Btn:Add to cart (Otter Mouse)", "Btn:Add to cart (Hare Mouse)", "Btn:Add to cart (Vole Mouse)"])

    def test_a_title_twice_is_not_named_after_its_neighbour(self):
        c = [("Link:Receptionist Cleaning", (100, 100, 300, 120)), ("Link:Warehouse Hand", (100, 140, 300, 160)), ("Link:Receptionist Cleaning", (100, 180, 300, 200))]
        t = [(n.split(":")[1], b) for n, b in c] + [("Mossgate", (400, 100, 500, 120)), ("Fernway", (400, 140, 500, 160)), ("Birchdale", (400, 180, 500, 200))]
        self.assertEqual(row_names.tell_apart(c, t)[::2], ["Link:Receptionist Cleaning (Mossgate)", "Link:Receptionist Cleaning (Birchdale)"])

    def test_single_names_stay(self):
        self.assertEqual(row_names.tell_apart([("Btn:Save", (0, 0, 9, 9))], []), ["Btn:Save"])

    def test_nothing_to_tell_them_apart(self):
        self.assertEqual(row_names.tell_apart([("Btn:More", (0, 0, 20, 20)), ("Btn:More", (0, 90, 20, 110))], []), ["Btn:More (no. 1)", "Btn:More (no. 2)"])

    def test_window_list_keeps_the_row(self):
        make = lambda n, b, k: ControlCandidate(label=n, bounds=b, source="uia", control_type=k, enabled=True)
        c, t = table(["Oak table, large", "Pine table, small"])
        out = row_names.for_window(tuple([make(n.split(":")[1], b, "50000") for n, b in c] + [make(n, b, "50020") for n, b in t]))
        self.assertIn("Reserve (Oak table large)", [x.label for x in out])
        self.assertIn("Btn:Reserve (Oak table large)", format_uia_control_list(out))
        long = "A very long button name that goes on and on (Oak table large)"
        row_names.MADE.add(long)
        self.assertTrue(elide_label(long).endswith("(Oak table large)"))


class WindowButtons(unittest.TestCase):
    def names(self, *extra):
        import dataclasses
        import row_names

        @dataclasses.dataclass(frozen=True)
        class C:
            label: str
            bounds: tuple
            control_type: str = "50000"
            enabled: bool = True
        cands = (C("Close", (1870, 100, 1916, 130)), C("Minimize", (1780, 100, 1826, 130)), *(C(*e) for e in extra))
        return [c.label for c in row_names.for_window(cands, 100)]

    def test_the_windows_own_close_is_never_renamed(self):
        self.assertEqual(self.names(("Close", (900, 400, 960, 430))), ["Close", "Minimize", "Close (page)"])

    def test_two_on_the_page(self):
        got = self.names(("Close", (900, 400, 960, 430)), ("Close", (900, 700, 960, 730)))
        self.assertEqual(got[0], "Close")
        self.assertEqual(len(set(got)), 4)

    def test_alone(self):
        self.assertEqual(self.names(("Save", (900, 400, 960, 430))), ["Close", "Minimize", "Save"])


if __name__ == "__main__":
    unittest.main()
