"""Workday My Experience against tests/fake_workday_experience.html: work dates word for word from the resume
(month/year boxes), education dates from profile.yaml (year-only boxes), Expected, the school matched on its key
words, GPA never entered, and a date box that never accepts typing can't hang the run (10 s limit)."""
import copy
import time
import unittest
from pathlib import Path

from autofill import engine, runner, workday
from test_workday_fake_page import P, run

FAKE = (Path(__file__).resolve().parent / "fake_workday_experience.html").as_uri()
PROFILE = copy.deepcopy(P)
PROFILE["education"].update(school="University of Michigan-Riverton", major="Computer Science",
                            start="September 2024", end="May 2028", end_status="Expected")
ENTRIES = {  # what resume_entries finds on a (fake) resume: copied word for word
    "work_experience": [{"job_title": "Example Technician", "company": "Example Shop", "location": "Detroit, MI",
                         "start": "09/2024", "end": "06/2025", "currently_work_here": False,
                         "description_lines": ["Fixed example things."]}],
    "education": [{"school": "University of Michigan-Riverton", "degree": "Bachelor of Science",
                   "field_of_study": "Computer Science", "start": "", "end": "May 2028"}]}


class FakeMyExperience(unittest.TestCase):
    def test_fills_dates_school_and_reaches_review(self):
        answers, notes, review, T, pills, pauses, out, asked, S = run(
            FAKE, entries=ENTRIES, profile=PROFILE, read_js="window.SAVED")
        self.assertTrue(review, notes)
        self.assertEqual(asked, [])  # you're never asked about education dates
        self.assertEqual(pauses, [])
        # work experience: month/year boxes, word for word from the resume
        self.assertEqual((S["startDate-Month"], S["startDate-Year"]), ("09", "2024"))
        self.assertEqual((S["endDate-Month"], S["endDate-Year"]), ("06", "2025"))
        self.assertEqual((S["jobTitle"], S["companyName"]), ("Example Technician", "Example Shop"))
        self.assertEqual(S["roleDescription"], "Fixed example things.")
        self.assertFalse(S["cwh"])
        # education: year-only boxes from profile.yaml, Expected, school by key words, GPA never entered
        self.assertEqual((S["firstYearAttended-Year"], S["lastYearAttended-Year"]), ("2024", "2028"))
        self.assertEqual(S["degreeStatus"], "Expected")
        self.assertEqual(S["schoolItem-pills"], "University of Michigan - Riverton")
        self.assertEqual(S["degree"], "Bachelor of Science")
        self.assertEqual(S["fieldOfStudy-pills"], "Computer Science")
        self.assertEqual(S["gradeAverage"], "")
        self.assertIsNone(T["focus"].get("gradeAverage"))
        self.assertEqual(T["focus"].get("jobTitle"), 1)  # typed once, never re-typed
        self.assertNotIn("Example Technician", out)  # values are never printed

    def test_education_boxes_that_need_a_month(self):
        answers, notes, review, T, pills, pauses, out, asked, S = run(
            FAKE + "#edumonth", entries=ENTRIES, profile=PROFILE, read_js="window.SAVED")
        self.assertTrue(review, notes)
        self.assertEqual(asked, [])
        self.assertEqual((S["firstYearAttended-Month"], S["firstYearAttended-Year"]), ("09", "2024"))
        self.assertEqual((S["lastYearAttended-Month"], S["lastYearAttended-Year"]), ("05", "2028"))

    def test_date_box_that_never_takes_typing_is_left_within_10_seconds(self):
        t0 = time.time()
        answers, notes, review, T, pills, pauses, out, asked = run(
            FAKE + "#hang", wait_answers=[False], entries=ENTRIES, profile=PROFILE)
        self.assertLess(time.time() - t0, 60)  # no hang: one 10 s limit, no retry, then it moves on
        self.assertFalse(review)
        a = next(a for a in answers if "To (Actual or Expected)" in a["label"])
        self.assertTrue(a["ask"])
        self.assertIn("timed out after 10 s", a["note"])  # listed in the double-check box
        self.assertIn("To (Actual or Expected)", out)
        self.assertEqual(len(pauses), 1)  # pass 3 pause that lists the field to fix


class SchoolMatch(unittest.TestCase):
    def test_key_words_any_order_never_another_campus(self):
        opts = ["University of Michigan", "University of Michigan - Flint", "University of Michigan - Riverton"]
        for value in ("University of Michigan-Riverton", "University of Michigan Riverton",
                      "Riverton, University of Michigan", "UNIVERSITY OF MICHIGAN – RIVERTON"):
            self.assertEqual(engine.school_pick(value, opts), "University of Michigan - Riverton", value)
        self.assertIsNone(engine.school_pick("University of Michigan-Riverton", opts[:2]))  # left for you
        self.assertIsNone(engine.school_pick("University of Michigan-Riverton", ["Riverton High School"]))
        q = {"label": "School or University", "kind": "combo"}
        self.assertEqual(workday._choose("University of Michigan-Riverton", opts, q)[0],
                         "University of Michigan - Riverton")
        self.assertIsNone(workday._choose("University of Michigan-Riverton", opts[:1], q)[0])

    def test_dates(self):
        self.assertEqual(workday.parse_date("September 2024"), (9, 2024))
        self.assertEqual(workday.parse_date("09/2024"), (9, 2024))
        self.assertEqual(workday.parse_date("2028"), (None, 2028))
        self.assertIsNone(workday.parse_date("13/2024") and workday.parse_date("13/2024")[0])


class TypedAnswers(unittest.TestCase):
    def ask(self, q, typed, topic="question"):
        from unittest import mock
        import io
        from contextlib import redirect_stdout
        with mock.patch("builtins.input", side_effect=list(typed)), redirect_stdout(io.StringIO()) as out:
            return runner.make_ask("t")(q, topic), out.getvalue()

    def test_bad_format_is_reasked_once_then_left(self):
        date_q = {"label": "Start Date", "kind": "date", "options": []}
        self.assertEqual(self.ask(date_q, ["soon", "09/2024"])[0], "09/2024")
        v, out = self.ask(date_q, ["soon", "later"])
        self.assertIsNone(v)
        self.assertIn("Left for you", out)
        self.assertNotIn("soon", out)  # what you typed is never echoed
        pick = {"label": "Degree", "kind": "select", "options": ["Associate", "Bachelor"]}
        self.assertEqual(self.ask(pick, ["7", "2"])[0], "Bachelor")
        self.assertIsNone(self.ask(pick, ["1,2", "x"])[0])  # one choice only
        multi = {"label": "Languages", "kind": "multi", "options": ["English", "Arabic", "Farsi"]}
        self.assertEqual(self.ask(multi, ["1, 3"])[0], ["English", "Farsi"])
        phone = {"label": "Alternate Phone Number", "kind": "text", "options": []}
        self.assertIsNone(self.ask(phone, ["12", "abc"])[0])
        self.assertEqual(self.ask(phone, ["313 555 0100"])[0], "313 555 0100")
        free = {"label": "Why do you want this job?", "kind": "textarea", "options": []}
        self.assertEqual(self.ask(free, ["Because."])[0], "Because.")
        self.assertIsNone(self.ask({"label": "GPA", "kind": "text", "options": []}, ["high", "x"], "GPA")[0])

    def test_wait_prompt_accepts_only_enter_or_s(self):
        from unittest import mock
        import io
        from contextlib import redirect_stdout
        with mock.patch("builtins.input", side_effect=["yes", ""]), redirect_stdout(io.StringIO()):
            self.assertTrue(runner.wait_for_ali("m"))
        with mock.patch("builtins.input", side_effect=["x", "y"]), redirect_stdout(io.StringIO()):
            self.assertFalse(runner.wait_for_ali("m"))


if __name__ == "__main__":
    unittest.main()
