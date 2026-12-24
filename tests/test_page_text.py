import sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent/"nyx"))
from page_text import read

T, D = 50020, 50029


def at(top, left, words, kind=T, w=120, h=20):
    return (top, left, top+h, left+w, words, kind)


class ReadTests(unittest.TestCase):
    def shop(self, last=3):
        items = [at(0, 24, "12 results")]
        k = 0
        for r in range(2):
            for c in range(3 if r == 0 else last):
                k += 1
                x, y = 40+400*c, 60+r*170
                items += [at(y, x, f"Laptop {k}"), at(y+28, x, f"${k}00.00"), at(y+56, x, f"4.{k} stars"), at(y+80, x, "In stock" if k != 1 else "Out of stock")]
        return items + [at(500, 24, "Page 1 of 2")]

    def test_cards_are_read_one_at_a_time_in_order(self):
        got = read(self.shop())
        self.assertEqual(got[0], "12 results")
        self.assertEqual(got[1], "Laptop 1 | $100.00 | 4.1 stars | Out of stock")
        self.assertEqual([g.split(" | ")[0] for g in got[1:7]], [f"Laptop {i}" for i in range(1, 7)])
        self.assertEqual(got[-1], "Page 1 of 2")

    def test_a_title_that_is_a_link_joins_its_card_and_other_links_stay_out(self):
        items, links = [], [at(70, 5, "Laptops", 50005), at(560, 24, "Help", 50005)]
        for i in range(6):
            x, y = 40+400*(i % 3), 60+(i//3)*170
            links.append(at(y-28, x, f"Book {i}", 50005))
            items += [at(y, x, f"${i}.00"), at(y+28, x, f"4.{i} stars")]
        self.assertEqual(read(items, links), [f"Book {i} | ${i}.00 | 4.{i} stars" for i in range(6)])

    def test_a_short_last_row_of_cards(self):
        got = read(self.shop(last=1))
        self.assertEqual(got[4], "Laptop 4 | $400.00 | 4.4 stars | In stock")
        self.assertEqual(len(got), 6)

    def test_a_table_is_read_by_rows_without_doubles(self):
        items = []
        for r, (n, c, b) in enumerate((("Azul", "Spain", "$5.00"), ("Boreal", "Brazil", "$7.00"))):
            for j, w in enumerate((n, c, b)):
                items += [at(r*40, 100*j, w, D, 100, 36), at(r*40+6, 100*j+10, w, T, 60)]
        self.assertEqual(read(items), ["Azul | Spain | $5.00", "Boreal | Brazil | $7.00"])

    def test_a_list_of_rows_without_cells_is_not_turned_into_columns(self):
        items = []
        for r, (n, d, p) in enumerate((("Hotel", "4 Jan", "$212.00"), ("Taxi", "5 Jan", "$23.00"), ("Lunch", "7 Jan", "$87.40"))):
            items += [at(r*30, 0, n), at(r*30, 300, d), at(r*30, 600, p)]
        self.assertEqual(read(items)[:3], ["Hotel", "4 Jan", "$212.00"])

    def test_plain_text_keeps_its_order(self):
        items = [at(i*30, 24, f"line {i}") for i in range(5)]
        self.assertEqual(read(items), [f"line {i}" for i in range(5)])


class Titles(unittest.TestCase):
    def test_words_behind_a_link_keep_its_name(self):
        links = [(100, 40, 120, 130, "Salt Roads", 50005), (140, 40, 160, 160, "Quiet Atlas", 50005)]
        rows = [(100, 134, 120, 400, "\u2014 P. Novak, $16.50", 50020), (140, 164, 160, 400, "\u2014 A. Lind, $9.00", 50020)]
        self.assertEqual(read(rows, links), ["Salt Roads \u2014 P. Novak, $16.50", "Quiet Atlas \u2014 A. Lind, $9.00"])

    def test_bars_and_far_words_stay(self):
        links = [(10, 40, 30, 80, "Home", 50005), (10, 100, 30, 150, "Orders", 50005)]
        rows = [(10, 84, 30, 96, "|", 50020), (10, 400, 30, 500, "Hello Ada", 50020)]
        self.assertEqual(read(rows, links), ["|", "Hello Ada"])


if __name__ == "__main__":
    unittest.main()
