"""GM-style Application Questions 2 (tests/fake_workday_questions2.html): the sponsorship hard rule (checked before
"eligible to work"), class status, coding assessment, graduation-date ranges, and skills checkbox groups."""
import copy
import json
import tempfile
import unittest
from pathlib import Path

from autofill import engine
from test_workday_fake_page import P, run

FAKE = (Path(__file__).resolve().parent / "fake_workday_questions2.html").as_uri()
SKILLED = copy.deepcopy(P)
SKILLED["skills"] = {"confirmed": {"languages": ["Python", "C++", "JavaScript"]}}
PRESENT = ("Do you presently require immigration sponsorship (for example H-1B, TN, OPT/CPT or STEM OPT extension) "
           "from an employer to obtain or maintain work authorization in the United States, or are you only eligible "
           "to work in the United States with employer sponsorship?")
FUTURE = ("Will you in the future require immigration sponsorship (for example H-1B, TN, OPT/CPT or STEM OPT "
          "extension) from an employer to obtain or maintain work authorization in the United States, or to remain "
          "eligible to work?")


def no_claude(*a, **k):
    return {}, 0.0


def q(label, opts=("Yes", "No"), kind="select"):
    return {"label": label, "options": list(opts), "kind": kind}


class SponsorshipBeforeEligibility(unittest.TestCase):
    def test_the_two_long_sponsorship_wordings_and_plain_eligibility(self):
        self.assertEqual(engine.yes_no_rule(q(PRESENT), P)[0], "No")
        self.assertEqual(engine.yes_no_rule(q(FUTURE), P)[0], "No")
        self.assertEqual(engine.yes_no_rule(q("Are you legally eligible to work in the U.S.?"), P)[0], "Yes")
        # every sponsorship word, and "opt in" consent is never caught by "OPT"
        for label in ("Do you need a visa to work here?", "Will you need H1B support?", "Are you on OPT?",
                      "Do you need CPT?", "Do you require TN status?", "Do you hold a J-1?",
                      "Will you need an employer of record?", "Do you need immigration support?"):
            self.assertEqual(engine.yes_no_rule(q(label), P)[0], "No", label)
        self.assertIsNone(engine.yes_no_rule(q("Would you like to opt in to job alerts?"), P))

    def test_class_status_and_graduation_range(self):
        status = q("What is your current enrollment class status?",
                   ["Undergraduate - Freshman", "Undergraduate - Sophomore", "Graduate - Masters"])
        self.assertEqual(engine.yes_no_rule(status, P)[0], "Undergraduate - Sophomore")
        self.assertEqual(engine.yes_no_rule(dict(status, options=["Freshman", "Sophomore"]), P)[1],
                         "no option clearly matches (enrollment status)")
        when = q("When do you expect to complete your current degree program?",
                 ["January-March 2028", "April-June 2028", "July-September 2028", "2030 or later"])
        self.assertEqual(engine.yes_no_rule(when, P)[0], "April-June 2028")  # contains May 2028 from the profile
        other = dict(when, options=["Spring 2028", "Fall 2028", "Spring 2030"])  # worded differently: still found
        self.assertEqual(engine.yes_no_rule(other, P)[0], "Spring 2028")
        moved = copy.deepcopy(P)
        moved["education"]["end"] = "December 2028"  # comes from the profile end date, never a fixed label
        self.assertEqual(engine.yes_no_rule(when | {"options": when["options"] + ["October-December 2028"]}, moved)[0],
                         "October-December 2028")
        self.assertEqual(engine.yes_no_rule(dict(when, options=["2027", "2030"]), P)[1],
                         "no option clearly contains your graduation date")
        self.assertEqual(engine.yes_no_rule(q("If selected, are you willing to take a virtual coding assessment?"),
                                            P)[0], "Yes")


class SkillsGroups(unittest.TestCase):
    def test_grouped_labels_and_none_of_the_above(self):
        g = q("Which of the following programming languages do you have experience with?",
              ["Python", "C, C#, C++", "Java/JavaScript", "Go", "SQL", "None of the above"], "multi")
        self.assertEqual(engine.skills_rule(g, SKILLED)[0], ["Python", "C, C#, C++", "Java/JavaScript"])
        tools = q("Which of these tools have you used?", ["Docker", "Kubernetes", "None of the above"], "multi")
        self.assertEqual(engine.skills_rule(tools, SKILLED)[0], ["None of the above"])  # nothing else matches
        self.assertEqual(engine.skills_rule(dict(tools, options=["Docker", "Kubernetes"]), SKILLED),
                         (None, "no box matches your skills list"))
        self.assertEqual(engine.skills_rule(g, P)[1], "no skills list in profile.yaml yet")
        self.assertIsNone(engine.skills_rule(q("Which shifts can you work?", ["Morning", "Night"], "multi"), SKILLED))


class FakePage2(unittest.TestCase):
    def test_all_answers_and_checkbox_groups(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "wd_debug_test.jsonl"
            answers, notes, review, T, pills, pauses, out, asked, (S, T2) = run(
                FAKE, profile=SKILLED, read_js="[window.SAVED || {}, window.T]", debug_path=log, claude=no_claude)
            text = log.read_text(encoding="utf-8")
        self.assertTrue(review, notes)
        self.assertEqual({k: S[k] for k in ("eligible", "presentSponsor", "futureSponsor", "enrollment", "assessment",
                                            "completion")},
                         {"eligible": "Yes", "presentSponsor": "No", "futureSponsor": "No",
                          "enrollment": "Undergraduate - Sophomore", "assessment": "Yes", "completion": "April-June 2028"})
        self.assertEqual(S["languages"], ["Python", "C, C#, C++", "Java/JavaScript"])
        self.assertEqual(S["tools"], ["None of the above"])
        self.assertEqual((T2["other"], T2["cert"], T2["typed"], T2["enters"]), (0, 0, 0, 0))
        for k in ("eligible", "presentSponsor", "futureSponsor", "enrollment", "assessment", "completion"):
            self.assertEqual(T2["picks"][k], 1, k)
        # sponsorship, eligibility and enrollment are listed as guesses to double-check
        flagged = {a["value"] for a in answers if a.get("guess") and isinstance(a["value"], str)}
        self.assertTrue({"Yes", "No", "Undergraduate - Sophomore", "April-June 2028"} <= flagged, flagged)
        rows = [json.loads(x) for x in text.splitlines()]
        groups = [r for r in rows if "checkbox_group" in r]
        self.assertEqual(len(groups), 2)
        self.assertTrue(all(r["verified"] and r["problem"] is None for r in groups))
        for words in ("immigration sponsorship", "enrollment class", "coding assessment", "programming languages"):
            self.assertNotIn(words, text)  # never the question text in the log

    def test_no_skills_list_leaves_the_groups_for_you(self):
        answers, notes, review, T, pills, pauses, out, asked, (S, T2) = run(
            FAKE, wait_answers=[False], read_js="[window.SAVED || {}, window.T]", claude=no_claude)
        self.assertFalse(review)
        self.assertEqual(T2["boxes"], {})  # no box touched
        self.assertEqual(out.count("(no skills list in profile.yaml yet)"), 2)


if __name__ == "__main__":
    unittest.main()
