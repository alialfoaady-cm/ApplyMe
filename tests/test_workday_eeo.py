"""Voluntary Disclosures (tests/fake_workday_eeo.html): Gender and Veteran Status are click dropdowns answered only
from profile.yaml form_answers (match: eeo_gender / eeo_veteran), strictly; the option text arrives late like on GM."""
import copy
import json
import tempfile
import unittest
from pathlib import Path

from autofill import engine
from test_workday_fake_page import P, run

FAKE = (Path(__file__).resolve().parent / "fake_workday_eeo.html").as_uri()
EEO = copy.deepcopy(P)
EEO["form_answers"] = [{"topic": "gender", "ask": ["what is your gender", "your gender", "gender"],
                        "match": "eeo_gender", "answer": "Male"},
                       {"topic": "protected veteran status", "ask": ["veteran status", "protected veteran", "veteran"],
                        "match": "eeo_veteran", "answer": "not a veteran"}] + EEO.get("form_answers", [])
READ = "[window.SAVED || {}, window.T]"
NOT_VET = "I am not a protected veteran"
IS_VET = "I identify as one or more of the classifications of protected veteran"


def q(label, opts):
    return {"label": label, "options": list(opts), "kind": "select"}


class EeoRule(unittest.TestCase):
    def test_strict_gender_and_veteran(self):
        g = lambda opts: engine.yes_no_rule(q("What is your gender?", opts), EEO)[0]  # noqa: E731
        v = lambda opts: engine.yes_no_rule(q("What is your veteran status?", opts), EEO)[0]  # noqa: E731
        self.assertEqual(g(["Male", "Female", "Non-binary", "I don't wish to answer"]), "Male")
        self.assertEqual(g(["Woman", "Man", "Decline to self-identify"]), "Man")
        self.assertEqual(g(["Female (Gender identity)", "Male (Gender identity)"]), "Male (Gender identity)")
        self.assertIsNone(g(["Category 1", "Category 2", "I don't wish to answer"]))  # never "don't wish to answer"
        self.assertEqual(v([NOT_VET, IS_VET, "I don't wish to answer"]), NOT_VET)
        self.assertEqual(v(["I am not a veteran", "I am a veteran, but not a protected veteran", "I am a protected veteran"]),
                         "I am not a veteran")
        self.assertIsNone(v([IS_VET, "I am a veteran, but not a protected veteran", "I don't wish to answer"]))
        self.assertEqual(engine.yes_no_rule(q("What is your gender?", ["A", "B"]), EEO)[1],
                         "no option clearly matches your answer (gender)")
        for other in ("Are you transgender?", "What is your sexual orientation?", "Please select your race"):
            self.assertIsNone(engine.yes_no_rule(q(other, ["Yes", "No"]), EEO), other)


class FakeVoluntaryDisclosures(unittest.TestCase):
    def test_gender_and_veteran_picked_and_flagged(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "wd_debug_test.jsonl"
            answers, notes, review, T, pills, pauses, out, asked, (S, T2) = run(
                FAKE, profile=EEO, read_js=READ, debug_path=log, claude=lambda *a, **k: ({}, 0.0))
            rows = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
        self.assertTrue(review, notes)
        self.assertEqual((S["gender"], S["veteranStatus"], S["race"]), ("Male", NOT_VET, "White"))
        self.assertEqual((T2["picks"].get("gender"), T2["picks"].get("veteranStatus")), (1, 1))
        self.assertEqual((T2["typed"], T2["enters"], T2["submit"], T2["race"]), (0, 0, 0, 0))  # race untouched
        flagged = {a["label"]: a for a in answers if a.get("guess")}
        self.assertIn("What is your gender?", flagged)  # both in the double-check box
        self.assertIn("What is your veteran status?", flagged)
        outs = {r["field"]: r for r in rows if "dropdown_outcome" in r}
        for f in ("formField-gender", "formField-veteranStatus"):
            self.assertTrue(outs[f]["matched"] and outs[f]["field_shows_choice"], outs[f])
            self.assertTrue(outs[f]["matched_entry"].startswith("form_answers eeo_"))
        self.assertNotIn("left for you", out)

    def test_unknown_options_are_left_for_you(self):
        answers, notes, review, T, pills, pauses, out, asked, (S, T2) = run(
            FAKE + "#unknown", profile=EEO, read_js=READ, wait_answers=[False], claude=lambda *a, **k: ({}, 0.0))
        self.assertEqual((S.get("gender", "Select One"), S.get("veteranStatus", "Select One")),
                         ("Select One", "Select One"))
        self.assertEqual(T2["picks"], {})
        self.assertIn("left for you: 'What is your gender?' (no option clearly matches your answer (gender))", out)
        self.assertIn("left for you: 'What is your veteran status?' "
                      "(no option clearly matches your answer (protected veteran status))", out)
        self.assertEqual((T2["typed"], T2["enters"], T2["submit"]), (0, 0, 0))


if __name__ == "__main__":
    unittest.main()
