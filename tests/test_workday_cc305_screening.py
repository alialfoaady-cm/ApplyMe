"""Aptiv round 3:
- Restricted Party Screening (exact Aptiv wording) is a CONSENT: as a dropdown ("I acknowledge") and as a Yes/No
  dropdown it is consented; marketing stays No; an "I certify" box is left for Ali. As a CHECKBOX the decision is
  also "consent", but the guard (CERT_ONLY: "I confirm") refuses the tick, so it is left for Ali with that reason.
- The CC-305 disability form: Name and today's date filled, "No, I do not have a disability" ticked, "Yes" and
  "I do not want to answer" untouched, an "I certify" box left for Ali, Employee ID blank. Never logs the name.
- Auto-advance does not pause on the first page when nothing needs Ali."""
import copy
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path

from autofill import engine
from test_workday_fake_page import P, run

HERE = Path(__file__).resolve().parent
SCREEN = (HERE / "fake_workday_screening.html").as_uri()
CC305_PAGE = (HERE / "fake_workday_cc305.html").as_uri()
FLOW = (HERE / "fake_workday_flow.html").as_uri()
READ = "[window.SAVED || {}, window.T]"
RPS = ("Restricted Party Screening Aptiv/Windriver will be conducting restricted party screening as required by law "
       "and company policy for this position. I understand my application information will be checked against "
       "government watchlists and sanctions databases, and that this screening is mandatory for consideration. I "
       "confirm my application information is accurate and acknowledge that screening results may affect my "
       "employment eligibility.")
PROFILE = copy.deepcopy(P)
PROFILE["form_answers"] = [{"topic": "disability", "ask": ["disability status", "have a disability",
                                                          "check one of the boxes"],
                            "match": "eeo_disability", "answer": "No"}] + PROFILE.get("form_answers", [])
NO_CLAUDE = dict(claude=lambda *a, **k: ({}, 0.0))


def q(label, opts=(), kind="select", box=None):
    d = {"key": "k", "label": label, "options": list(opts), "kind": kind, "description": ""}
    if box:
        d["box_label"] = box
    return d


class ScreeningConsent(unittest.TestCase):
    def test_rule(self):
        c = lambda *a, **k: (engine.consent_answer(q(*a, **k), P) or [None])[0]  # noqa: E731
        self.assertEqual(c(RPS, ["I acknowledge", "I do not acknowledge"]), "I acknowledge")
        self.assertEqual(c(RPS, ["Yes", "No"]), "Yes")
        self.assertEqual(c(RPS, [], "checkbox", RPS), "Yes")  # the decision is consent (the guard is separate)
        self.assertEqual(c("I authorize a background check, which may include criminal records.", [], "checkbox"), "Yes")
        self.assertEqual(c("Do you consent to denied party screening and export control checks?", ["Yes", "No"]), "Yes")
        for label in ("I certify that the information provided is true and correct.",
                      "I certify that my answers are true and correct and consent to background screening.",
                      "I attest that I have a disability"):
            self.assertIsNone(c(label, [], "checkbox"), label)
        self.assertEqual(c("Would you like to receive marketing emails?", ["Yes", "No"]), "No")

    def test_fake_page_dropdowns(self):
        answers, notes, review, T, pills, pauses, out, asked, (S, T2) = run(
            SCREEN, read_js=READ, wait_answers=[True], **NO_CLAUDE)
        self.assertEqual((S["rpsAck"], S["rpsYesNo"], S["marketing"]), ("I acknowledge", "Yes", "No"))
        self.assertEqual((S["cert"], T2["cert"], T2["submit"], T2["enters"]), (False, 0, 0, 0))
        left = [x for x in out.splitlines() if "left for you" in x]
        self.assertEqual(len(left), 1, out)
        self.assertIn("I certify", left[0])  # the certification is still Ali's
        self.assertEqual(asked, ["I certify that the information provided is true and correct."])
        flagged = {a["label"][:30] for a in answers if a.get("guess")}
        self.assertIn(RPS[:30], flagged)  # a consent given in a dropdown is in the double-check box

    def test_fake_page_checkbox_needs_a_guard_change(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "wd_debug_test.jsonl"
            answers, notes, review, T, pills, pauses, out, asked, (S, T2) = run(
                SCREEN + "#box", read_js=READ, debug_path=log, wait_answers=[True], **NO_CLAUDE)
            rows = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
        dec = {r["consent_decision"]: r for r in rows if "consent_decision" in r}
        self.assertEqual(dec["formField-rpsBox"]["action"], "tick")  # ApplyMe's decision: consent
        self.assertEqual(T2["rpsBox"], 0)  # ...but the guard (CERT_ONLY "I confirm") refuses the tick: never ticked
        self.assertTrue(any("Restricted Party Screening" in x and "guard" in x
                            for x in out.splitlines() if "left for you" in x), out)
        self.assertEqual((T2["cert"], T2["submit"], T2["enters"]), (0, 0, 0))


class CC305(unittest.TestCase):
    def test_form_filled(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "wd_debug_test.jsonl"
            answers, notes, review, T, pills, pauses, out, asked, (S, T2) = run(
                CC305_PAGE, profile=PROFILE, read_js=READ, debug_path=log, wait_answers=[True], **NO_CLAUDE)
            text = log.read_text(encoding="utf-8")
        name = f"{P['name']['first']} {P['name']['last']}"
        self.assertTrue(review, (notes, out))
        self.assertEqual(S["name"], name)
        self.assertEqual(S["date"], date.today().strftime("%m/%d/%Y"))
        self.assertEqual(S["boxes"], [False, True, False])  # only "No, I do not have a disability"
        self.assertEqual((S["employeeId"], S["language"], S["cert"]), ("", "English", False))
        self.assertEqual((T2["cert"], T2["submit"], T2["enters"]), (0, 0, 0))
        left = [x for x in out.splitlines() if "left for you" in x]
        self.assertEqual(len(left), 1, out)
        self.assertIn("I certify", left[0])
        flagged = {a["label"] for a in answers if a.get("guess")}
        self.assertTrue({"Name", "Date", "Please check one of the boxes below:"} <= flagged, flagged)
        self.assertNotIn(P["name"]["last"], text)  # the name never reaches the debug log
        self.assertNotIn(P["name"]["last"], out)

    def test_disability_rule_is_strict(self):
        opts = ["Yes, I have a disability, or have had one in the past",
                "No, I do not have a disability and have not had one in the past", "I do not want to answer"]
        self.assertEqual(engine.disability_rule(q("Please check one of the boxes below:", opts, "multi"), PROFILE)[0],
                         [opts[1]])
        self.assertEqual(engine.disability_rule(q("Please check one of the boxes below:", ["Yes, I have one",
                                                  "I do not want to answer", "No disability"], "multi"), PROFILE)[1],
                         "no box clearly matches your disability answer")
        self.assertIsNone(engine.disability_rule(q("Please check one of the boxes below:", opts, "multi"), P))


class FirstPageNoPause(unittest.TestCase):
    def test_dropdowns_on_first_page(self):
        answers, notes, review, T, pills, pauses, out, asked = run(FLOW + "#dropdowns", auto=True, **NO_CLAUDE)
        self.assertTrue(review, (notes, out))
        self.assertEqual(pauses, [])  # nothing needed Ali: no pause on the first page or anywhere
        self.assertEqual(T["submit"], 0)

    def test_field_wiped_after_filling_is_retried_not_paused(self):
        answers, notes, review, T, pills, pauses, out, asked = run(FLOW + "#clears", auto=True, **NO_CLAUDE)
        self.assertTrue(review, (notes, out))
        self.assertEqual(pauses, [])
        self.assertEqual(T["submit"], 0)


if __name__ == "__main__":
    unittest.main()
