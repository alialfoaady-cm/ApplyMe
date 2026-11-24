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
        self.assertEqual(engine.school_searches(SCHOOL),
                         ["University of Michigan Riverton", "Riverton", "Michigan", "UM Riverton"])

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
        self.assert_clean_searches(T2)
        return answers, notes, T2

    def assert_clean_searches(self, T2):
        """Every search ran with exactly one of the planned texts: never left-over text from an earlier search."""
        planned = engine.school_searches(SCHOOL)
        for s in T2["searched"]:
            self.assertIn(s, planned, "a search ran with left-over or mixed-up text in the box")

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

    def test_box_that_only_searches_on_enter(self):
        answers, notes, review, T, pills, pauses, out, asked, (S, T2) = school_run("#enter")
        self.assertTrue(review, notes)
        self.assertEqual(S["school"], "University of Michigan - Riverton")
        self.assertGreater(T2["enters"], 0)  # Enter ran the search; typing alone showed nothing
        self.assert_clean_searches(T2)

    def test_every_search_after_the_first_starts_from_an_empty_box(self):
        # listed only as "UM-Riverton": the first search finds nothing, so a second search runs after it
        with mock.patch.object(workday, "SCHOOL_REFRESH_MS", 300):
            answers, notes, review, T, pills, pauses, out, asked, (S, T2) = school_run("#enter-umd")
        self.assertTrue(review, notes)
        self.assertGreater(len(T2["searched"]), 1)
        self.assert_clean_searches(T2)

    def test_old_text_coming_back_is_caught_and_the_field_left(self):
        with mock.patch.object(workday, "SCHOOL_REFRESH_MS", 300):
            answers, notes, review, T, pills, pauses, out, asked, (S, T2) = school_run("#enter-umd-creep", [False])
        self.assert_clean_searches(T2)  # the mixed-up text was never searched
        self.assertEqual(T2["picks"], 0)
        self.assertEqual(S.get("typed", ""), "")  # and the box was cleared
        a = next(a for a in answers if "School" in a["label"])
        self.assertIn(workday.SCHOOL_BAD_TEXT, a["note"])

    def test_box_that_cannot_be_emptied_is_left(self):
        with mock.patch.object(workday, "SCHOOL_REFRESH_MS", 300):
            answers, notes, review, T, pills, pauses, out, asked, (S, T2) = school_run("#enter-umd-stuck", [False])
        self.assert_clean_searches(T2)
        self.assertEqual(T2["picks"], 0)
        a = next(a for a in answers if "School" in a["label"])
        self.assertIn(workday.SCHOOL_NOT_CLEARED, a["note"])
        self.assertIn(workday.SCHOOL_NOT_CLEARED, out)  # the reason is shown; the text never is

    def test_enter_only_box_with_only_wrong_campuses_is_left(self):
        with mock.patch.object(workday, "SCHOOL_REFRESH_MS", 300):
            answers, notes, review, T, pills, pauses, out, asked, (S, T2) = school_run("#enter-missing", [False])
        self.assertEqual(T2["picks"], 0)
        self.assertLessEqual(T2["rendered"], 15 + 10 * workday.SCHOOL_MAX_SCROLLS)
        a = next(a for a in answers if "School" in a["label"])
        self.assertIn("school not found in list", a["note"])


class EnterGuard(unittest.TestCase):
    """Enter is pressed only in a dropdown's search box; refused in a normal text field, on Submit, and in a search
    box that sits next to a Submit button or inside a form with a submit button."""
    HTML = """
    <div data-automation-id="formField-lastName"><label for="t">Last Name</label><input id="t" type="text"></div>
    <div data-automation-id="formField-school"><div data-automation-id="multiselectInputContainer">
      <input id="s" data-automation-id="searchBox"></div></div>
    <div data-automation-id="formField-x"><div data-automation-id="multiselectInputContainer">
      <input id="b" data-automation-id="searchBox"></div><button>Submit</button></div>
    <form onsubmit="window.SUBMITTED=1; return false"><input id="f" data-automation-id="searchBox">
      <button type="submit">Go</button></form>
    <button id="submit" onclick="window.SUBMITTED=1">Submit</button>
    <script>window.ENTERS = 0; document.addEventListener('keydown', e => { if (e.key === 'Enter') ENTERS++; }, true);</script>
    """

    def test_enter_only_in_a_dropdown_search_box(self):
        from playwright.sync_api import sync_playwright
        from autofill.guard import GuardError, search_enter
        with sync_playwright() as pw:
            b = pw.chromium.launch(channel="chrome", headless=True)
            page = b.new_page()
            page.set_content(self.HTML)
            refused = [("#t", "#t"),            # a normal text field
                       ("#submit", "#submit"),  # the page's Submit button
                       ("#s", "#t"),            # asked for the search box, but a text field has focus
                       ("#t", "#s"),            # the search box was asked for but isn't focused
                       ("#b", "#b"),            # search box with a Submit button in the same field
                       ("#f", "#f")]            # search box inside a form that has a submit button
            for target, focus in refused:
                page.focus(focus)
                with self.assertRaises(GuardError, msg=f"{target} / focus {focus}"):
                    search_enter(page, page.locator(target))
            self.assertEqual(page.evaluate("ENTERS"), 0)  # no Enter was pressed anywhere
            page.focus("#s")
            search_enter(page, page.locator("#s"))  # the dropdown search box: allowed
            self.assertEqual(page.evaluate("ENTERS"), 1)
            self.assertIsNone(page.evaluate("window.SUBMITTED"))
            b.close()


if __name__ == "__main__":
    unittest.main()
