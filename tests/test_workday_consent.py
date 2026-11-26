"""Consents on Workday (regression tests): terms / "I have read and agree" boxes are ticked, marketing stays No,
application updates = Yes, an "I certify" box is left for Ali. Plus the whole Voluntary Disclosures page (race,
gender, veteran, consents together: tests/fake_workday_disclosures.html) so one fix can't undo another."""
import copy
import json
import tempfile
import unittest
from pathlib import Path

from autofill import engine
from test_workday_fake_page import P, run
from test_workday_eeo import EEO

FAKE = (Path(__file__).resolve().parent / "fake_workday_disclosures.html").as_uri()
READ = "[window.SAVED || {}, window.T]"
PARA = ("Terms and Conditions: We collect information about race, gender, veteran and disability status to meet our "
        "legal reporting duties; it is never used for marketing and does not affect your eligibility for employment.")


def consent(label, kind="checkbox", options=(), box_label=None, description=""):
    q = {"key": "k", "label": label, "kind": kind, "options": list(options), "description": description}
    if box_label:
        q["box_label"] = box_label
    r = engine.consent_answer(q, P)
    return r and r[0]


class ConsentRules(unittest.TestCase):
    def test_terms_and_agreements_are_consented(self):
        for label in ("I agree to the Terms and Conditions", "I have read and agree to the terms of use",
                      "I acknowledge the privacy notice", "I consent to the terms & conditions",
                      "By checking this box I accept the terms of service"):
            self.assertEqual(consent(label), "Yes", label)
        # GM-like: a long paragraph that MENTIONS race/gender/veteran/disability/eligibility/marketing, then the box
        self.assertEqual(consent(PARA, box_label="Yes, I have read and consent to the terms and conditions",
                                 description=PARA), "Yes")
        self.assertEqual(consent("Do you agree to the terms and conditions?", "select", ["I Agree", "I Do Not Agree"]),
                         "I Agree")

    def test_read_the_policy_is_a_consent_everywhere(self):
        """Aptiv's exact wording, with or without "Yes,", as a box, a dropdown and a radio: the same classifier
        decides on the create-account page, application questions and voluntary disclosures."""
        for label in ("Yes, I have read the Applicant Privacy Policy", "I have read the Applicant Privacy Policy",
                      "I have read and agree to the Terms", "I acknowledge the Privacy Notice",
                      "Yes, I have read the Terms of Use", "I have read the Data Processing Notice"):
            self.assertEqual(consent(label), "Yes", label)
            self.assertEqual(consent(label, box_label=label), "Yes", label)
        self.assertEqual(consent("Have you read the Applicant Privacy Policy?", "select", ["Yes", "No"]), "Yes")
        self.assertEqual(consent("Yes, I have read the Applicant Privacy Policy", "radio", ["Yes", "No"]), "Yes")
        for label in ("I certify that the information provided is true and correct.",
                      "I have read and certify that my answers are accurate and complete",
                      "I have read the job description and meet the requirements"):  # facts, not consents
            self.assertIsNone(consent(label), label)
        self.assertEqual(consent("Yes, I have read the newsletter terms and want to receive marketing emails"), "No")

    def test_marketing_no_and_updates_yes(self):
        self.assertEqual(consent("Would you like to receive marketing communications from us?", "select", ["Yes", "No"]),
                         "No")
        self.assertEqual(consent("Yes, I would like to receive marketing emails and promotions"), "No")  # stays unticked
        self.assertEqual(consent("I agree to receive updates about my application by email"), "Yes")
        self.assertEqual(consent("May we contact you about the status of your application?", "radio", ["Yes", "No"]),
                         "Yes")

    def test_boxes_that_confirm_facts_are_left_for_you(self):
        for label in ("I certify that the information I have provided is true and accurate",
                      "I attest that I am legally authorized to work in the United States",
                      "I acknowledge that I have a disability", "I agree and confirm that I am eligible to work",
                      "Electronic signature: I agree"):
            self.assertIsNone(consent(label), label)
            q = {"key": "k", "label": label, "kind": "checkbox", "options": []}
            self.assertEqual(engine.ask_ali_topic(q), "legal attestation", label)


class VoluntaryDisclosuresTogether(unittest.TestCase):
    def test_race_gender_veteran_and_consents_on_one_page(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "wd_debug_test.jsonl"
            answers, notes, review, T, pills, pauses, out, asked, (S, T2) = run(
                FAKE, profile=copy.deepcopy(EEO), read_js=READ, debug_path=log, claude=lambda *a, **k: ({}, 0.0))
            rows = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
        self.assertTrue(review, notes)
        self.assertEqual((S["gender"], S["veteranStatus"]), ("Male", "I am not a protected veteran"))
        self.assertEqual(S["race"], ["I do not wish to answer. (United States of America)"])  # profile: decline
        self.assertEqual(S["marketing"], "No")
        self.assertEqual((S["terms"], S["upd"], S["cert"]), (True, True, False))
        self.assertEqual((T2["typed"], T2["enters"], T2["badSpace"], T2["submit"], T2["cert"]), (0, 0, 0, 0, 0))
        # logging: one decision line per consent / single box (key names only), one outcome line per ticked box
        dec = {r["consent_decision"]: r for r in rows if "consent_decision" in r}
        self.assertEqual(dec["formField-acceptTermsAndAgreements"]["action"], "tick")
        self.assertEqual(dec["formField-acceptTermsAndAgreements"]["rule"],
                         "consent: terms and conditions / agreement for this application")
        self.assertEqual(dec["formField-updates"]["rule"], "consent: updates about this application")
        self.assertEqual(dec["formField-marketing"]["rule"], "consent: marketing")
        self.assertEqual(dec["formField-certify"]["action"], "left for you")
        single = {r["field"]: r for r in rows if r.get("checkbox") == "single"}
        self.assertTrue(single["formField-acceptTermsAndAgreements"]["checked"])
        self.assertTrue(single["formField-updates"]["checked"])
        self.assertNotIn("formField-certify", single)  # never touched
        outs = {r["field"]: r for r in rows if "dropdown_outcome" in r}
        for f in ("formField-gender", "formField-veteranStatus", "formField-marketing"):
            self.assertTrue(outs[f]["matched"] and outs[f]["field_shows_choice"], f)
        left = [x for x in out.splitlines() if "left for you" in x]
        self.assertEqual(len(left), 1, out)
        self.assertIn("I certify", left[0])
        flagged = {a["label"] for a in answers if a.get("guess")}
        self.assertTrue({"What is your gender?", "What is your veteran status?"} <= flagged, flagged)


if __name__ == "__main__":
    unittest.main()
