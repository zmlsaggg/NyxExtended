"""Date, time, number and slider boxes on web pages."""
import sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "nyx"))
import date_field as d


class DateField(unittest.TestCase):
    def test_reads_the_ways_a_date_is_written(self):
        want = dict(year=2027, month=1, day=3)
        for t in ("2027-01-03", "3 January 2027", "January 3, 2027", "Jan 3 2027", "01/03/2027", "2027/1/3"):
            self.assertEqual(d.read(t), want, t)
        self.assertEqual(d.read("03/01/2027", day_first=True), want)
        self.assertEqual(d.read("23/11/2027"), dict(year=2027, month=11, day=23))

    def test_reads_times(self):
        for t, h, m in (("14:30", 14, 30), ("2:30 pm", 14, 30), ("8 am", 8, 0), ("12:05 am", 0, 5), ("12 pm", 12, 0)):
            got = d.read(t)
            self.assertEqual((got["hours"], got["minutes"]), (h, m), t)
        self.assertEqual(d.read("2027-11-23T09:05"), dict(year=2027, month=11, day=23, hours=9, minutes=5, seconds=0))

    def test_reads_months_and_nonsense(self):
        self.assertEqual(d.read("2027-04"), dict(year=2027, month=4))
        self.assertEqual(d.read("tomorrow"), {})

    def test_what_a_filled_box_holds(self):
        self.assertEqual(d.together(dict(Month="1", Day="3", Year="2027")), "2027-01-03")
        self.assertEqual(d.together(dict(Month="1", Day="0", Year="2027")), "")
        self.assertEqual(d.together({"Hours": "2", "Minutes": "30", "AM/PM": "PM"}), "14:30")
        self.assertEqual(d.together({"Hours": "0", "Minutes": "0", "AM/PM": "0"}), "")

    def test_list_names_the_box_and_not_its_pieces(self):
        self.assertIsNone(d.listed(50016, "Month Date", "spin button"))
        self.assertEqual(d.listed(50016, "Quantity", "spin button"), 50004)
        self.assertEqual(d.listed(50026, "Start", "time picker"), 50004)
        self.assertEqual(d.listed(50026, "Toolbar", "group"), 50026)
        self.assertIsNone(d.listed(50000, "Show date picker Date", "button"))
        self.assertEqual(d.listed(50000, "Save", "button"), 50000)

    def test_page_text_shows_the_date(self):
        rows = [(0, 0, 9, 9, 'Date = ""', 50004), (0, 9, 9, 9, "/", 50020), (0, 9, 9, 9, 'Name = ""', 50004)]
        got = [r[4] for r in d.written(rows, {"Date": dict(Month="1", Day="3", Year="2027")})]
        self.assertEqual(got, ['Date = "2027-01-03"', 'Name = ""'])


if __name__ == "__main__":
    unittest.main()
