"""The patient school search against tests/fake_workday_school.html (a list that refreshes a moment after typing,
matches from the start of the name and loads more options when scrolled)."""
import copy
import unittest
from pathlib import Path
from unittest import mock

from autofill import engine, workday
from test_workday_experience_page import PROFILE
from test_workday_fake_page import run

FAKE = (Path(__file__).resolve().parent / "fake_workday_school.html").as_uri()
SCHOOL = "University of Michigan-Riverton"
ENTRIES = {"work_experience": [], "education": [{"school": SCHOOL, "degree": "", "field_of_study": "",
                                                 "start": "", "end": ""}]}


def school_run(mode, wait_answers=()):
    return run(FAKE + mode, wait_answers=wait_answers, entries=copy.deepcopy(ENTRIES), profile=PROFILE,
               read_js="[window.SAVED || {}, window.T]")


class SearchOrder(unittest.TestCase):
    def test_searches_in_the_order_you_asked(self):
        self.assertEqual(engine.school_searches(SCHOOL), [
            "University of Michigan Riverton", "University of Michigan - Riverton", "Michigan Riverton",
            "UM Riverton", "UM-Riverton", "University", "University of", "University of Michigan", "Riverton"])

    def test_only_the_riverton_campus(self):
        good = ["University of Michigan - Riverton", "Michigan, University of - Riverton", "UM-Riverton",
                "Riverton, University of Michigan", "University of Michigan Riverton Campus", "UM Riverton"]
        bad = ["University of Michigan", "University of Michigan - Ann Arbor", "University of Michigan - Flint",
               "Riverton High School", "Henry Ford College - Riverton, Michigan", "Michigan State University",
               "UM Health-Sparrow School of Nursing", "Riverton Heights Montessori", "UM-Flint"]
        for o in good:
            self.assertEqual(engine.school_pick(SCHOOL, [o]), o, o)
        for o in bad:
            self.assertIsNone(engine.school_pick(SCHOOL, [o]), o)
        self.assertEqual(engine.school_pick(SCHOOL, bad + ["UM-Riverton"]), "UM-Riverton")


class FakeSchoolList(unittest.TestCase):
    def check_found(self, mode, listed):
        answers, notes, review, T, pills, pauses, out, asked, (S, T2) = school_run(mode)
        self.assertTrue(review, notes)
        self.assertEqual(S["school"], listed)
        self.assertEqual(T2["picks"], 1)
        self.assertEqual(asked, [])
        return answers, notes, T2

    def test_found_while_typing_slowly(self):
        self.check_found("", "University of Michigan - Riverton")

    def test_found_when_listed_the_other_way_round(self):
        self.check_found("#inverted", "Michigan, University of - Riverton")

    def test_found_as_um_riverton(self):
        answers, notes, _ = self.check_found("#umd", "UM-Riverton")
        a = next(a for a in answers if "School" in a["label"])
        self.assertTrue(a["guess"])  # listed in the double-check box
        self.assertIn("key words", a["note"])

    def test_found_by_scrolling_a_little(self):
        with mock.patch.object(workday, "SCHOOL_REFRESH_MS", 300):
            self.check_found("#scroll", "University of Michigan - Riverton")

    def test_not_in_list_scrolls_at_most_8_times_then_leaves_it(self):
        with mock.patch.object(workday, "SCHOOL_REFRESH_MS", 300):
            answers, notes, review, T, pills, pauses, out, asked, (S, T2) = school_run("#missing", [False])
        self.assertFalse(review)
        self.assertEqual(T2["picks"], 0)  # never Ann Arbor, Flint, Riverton High School...
        self.assertLessEqual(T2["rendered"], 15 + 10 * workday.SCHOOL_MAX_SCROLLS)  # never the whole 1000
        self.assertEqual(S.get("typed", ""), "")  # the box was cleared
        a = next(a for a in answers if "School" in a["label"])
        self.assertTrue(a["ask"])
        self.assertIn("school not found in list", a["note"])
        self.assertIn("school not found in list", out)  # the reason, never a value


if __name__ == "__main__":
    unittest.main()
