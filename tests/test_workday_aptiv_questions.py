"""Aptiv's exact wording (tests/fake_workday_aptiv.html): the other-job-opportunities consent = Yes, the automated
assessment tool = human-only review (never the tool), marketing = No, an "I certify" box left for Ali, and the
current-employer question as a plain text box and as an autocomplete box (stored answer; resume fallback = guess).
The employer here is a made-up name: the real one lives only in profile.yaml."""
import copy
import unittest
from pathlib import Path

from autofill import engine
from test_workday_fake_page import P, run

FAKE = (Path(__file__).resolve().parent / "fake_workday_aptiv.html").as_uri()
EMPLOYER = "Example Employer LLC"
PROFILE = copy.deepcopy(P)
PROFILE["form_answers"] = [{"employer": "current", "ask": ["current employer", "most recent employer"],
                            "answer": EMPLOYER}] + PROFILE.get("form_answers", [])
READ = "[window.SAVED || {}, window.T]"
HUMAN = "I request the application to be reviewed by recruiter only."
AEDT = ("An automated assessment tool (for NYC only use: Automated Employment Decision Tool) is used to assist in the "
        "evaluation of candidates for this position. You have the right to have your application reviewed by a recruiter "
        "only. Your decision regarding this tool will not affect your candidacy in any way. Please, select one of the "
        "options:")


def q(label, opts=(), kind="select"):
    return {"key": "k", "label": label, "options": list(opts), "kind": kind, "description": ""}


class Rules(unittest.TestCase):
    def test_automated_tool_always_human_only(self):
        opts = ["I consent to the automated tool",
                "I request the application to be reviewed by recruiter and automated assessment tool.", HUMAN]
        self.assertEqual(engine.automated_review_rule(q(AEDT, opts))[0], HUMAN)
        self.assertEqual(engine.automated_review_rule(q("Do you consent to the use of an automated decision tool?",
                                                        ["Yes", "No"]))[0], "No")
        self.assertEqual(engine.automated_review_rule(q("Would you like your application reviewed by a human only "
                                                        "instead of AI screening?", ["Yes", "No"]))[0], "Yes")
        self.assertEqual(engine.automated_review_rule(q(AEDT, ["Option 1", "Option 2"]))[1],
                         "no option clearly means human-only review")  # unclear: left for Ali
        self.assertIsNone(engine.automated_review_rule(q("Are you legally eligible to work in the U.S.?", ["Yes", "No"])))

    def test_other_opportunities_consent_yes_marketing_no(self):
        c = lambda label: engine.consent_answer(q(label, ["Yes", "No"]), P)[0]  # noqa: E731
        self.assertEqual(c("Do you consent for your data to be further processed for other job opportunities at Aptiv?"),
                         "Yes")
        self.assertEqual(c("May we keep your profile for future roles at Example Co?"), "Yes")
        self.assertEqual(c("Would you like to join our talent community?"), "Yes")
        self.assertEqual(c("May we contact you about other positions that match your skills?"), "Yes")
        self.assertEqual(c("Would you like to receive marketing emails about other events and promotions?"), "No")
        self.assertEqual(c("Join our talent community newsletter"), "No")  # a newsletter is marketing
        self.assertIsNone(engine.consent_answer(q("I certify that the information provided is true and correct.", [],
                                                  "checkbox"), P))

    def test_employer_stored_answer_and_resume_fallback(self):
        label = "Who is your current or most recent employer? (Enter the legal company name)"
        for kind in ("text", "textarea", "combo"):
            self.assertEqual(engine.employer_rule(q(label, [], kind), PROFILE)[:2], (EMPLOYER, True))
        jobs = {"work_experience": [{"company": "Newest Job Co", "end": "Present"}, {"company": "Old Co", "end": "2023"}]}
        self.assertEqual(engine.employer_rule(q(label, [], "text"), P, jobs)[:2], ("Newest Job Co", False))  # a guess
        for other in ("May we contact your current employer?", "Employer address", "Who referred you?"):
            self.assertIsNone(engine.employer_rule(q(other, [], "text"), PROFILE), other)
        self.assertIsNone(engine.employer_rule(q("Is your current employer Aptiv?", ["Yes", "No"]), PROFILE))


class FakeAptivPage(unittest.TestCase):
    def check(self, url):
        answers, notes, review, T, pills, pauses, out, asked, (S, T2) = run(
            url, profile=PROFILE, read_js=READ, wait_answers=[True], claude=lambda *a, **k: ({}, 0.0))
        self.assertTrue(review, (notes, out))
        # only the certification is put to Ali; the two questions he used to be asked are answered by rule
        self.assertEqual(asked, ["I certify that the information provided is true and correct."])
        self.assertEqual((S["otherJobs"], S["aedt"], S["marketing"]), ("Yes", HUMAN, "No"))
        self.assertNotEqual(T2["picks"].get("aedt"), "I consent to the automated tool")
        self.assertEqual(S["employer"], EMPLOYER)  # typed, and it stayed
        self.assertFalse(S["cert"])
        self.assertEqual((T2["cert"], T2["submit"], T2["enters"]), (0, 0, 0))
        left = [x for x in out.splitlines() if "left for you" in x]
        self.assertEqual(len(left), 1, out)
        self.assertIn("I certify", left[0])
        flagged = {a["label"][:40] for a in answers if a.get("guess")}
        self.assertTrue(any(x.startswith("An automated assessment tool") for x in flagged), flagged)
        self.assertNotIn(EMPLOYER, out)  # values are never printed
        return T2

    def test_plain_text_box(self):
        self.check(FAKE)

    def test_autocomplete_box(self):
        T2 = self.check(FAKE + "#auto")
        self.assertGreater(T2["suggestions"], 0)  # suggestions appeared, none matched: the typed text was kept


if __name__ == "__main__":
    unittest.main()
