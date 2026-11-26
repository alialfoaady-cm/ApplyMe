"""--auto-advance on a fake multi-page Workday application (tests/fake_workday_flow.html): goes through every page
without pausing and stops at Review; stops (and waits) for a required field left for Ali, an unknown page, and the
disability signature; never clicks Submit."""
import unittest
from pathlib import Path

from test_workday_fake_page import run

FAKE = (Path(__file__).resolve().parent / "fake_workday_flow.html").as_uri()
ALL = ["My Information", "My Experience", "Application Questions", "Voluntary Disclosures", "Self Identify", "Review"]


def no_claude(*a, **k):
    return {}, 0.0


class AutoAdvance(unittest.TestCase):
    def test_every_page_without_pausing_then_stops_at_review(self):
        answers, notes, review, T, pills, pauses, out, asked = run(FAKE, auto=True, claude=no_claude)
        self.assertTrue(review, notes)
        self.assertEqual(pauses, [])  # never paused
        self.assertEqual(T["shown"], ALL)
        self.assertEqual((T["next"], T["submit"], T["enters"]), (5, 0, 0))  # Save and Continue x5, never Submit
        self.assertIn("auto-advance stopped: reached the Review page (final stop)", out)
        self.assertIn("Summary of all pages:", out)
        self.assertIn("page 'current step 1 of 6 My Information': filled 2", out)
        self.assertIn("- 'current step 5 of 6 Self Identify': filled 1", out)

    def test_required_field_left_for_you_stops_on_that_page(self):
        answers, notes, review, T, pills, pauses, out, asked = run(FAKE + "#missing", auto=True, wait_answers=[False],
                                                                   claude=no_claude)
        self.assertFalse(review)
        self.assertEqual(len(pauses), 1)
        self.assertIn("AUTO-ADVANCE PAUSED: 1 required field(s) on 'current step 1 of 6 My Information' are left for you",
                      out)
        self.assertIn("left for you (required): 'Employee Badge Number'", out)
        self.assertEqual((T["shown"], T["next"], T["submit"]), (["My Information"], 0, 0))  # never continued past it
        self.assertIn("Summary of all pages:", out)

    def test_unknown_page_stops(self):
        answers, notes, review, T, pills, pauses, out, asked = run(FAKE + "#unknown", auto=True, wait_answers=[False],
                                                                   claude=no_claude)
        self.assertFalse(review)
        self.assertEqual(T["shown"], ["My Information", "My Experience", "Take an Assessment"])
        self.assertIn("unfamiliar page 'current step 3 of 7 Take an Assessment'", out)
        self.assertEqual((T["next"], T["submit"]), (2, 0))

    def test_disability_signature_stops(self):
        answers, notes, review, T, pills, pauses, out, asked = run(FAKE + "#sign", auto=True, wait_answers=[False],
                                                                   claude=no_claude)
        self.assertFalse(review)
        self.assertEqual(T["shown"][-1], "Self Identify")
        self.assertIn("AUTO-ADVANCE PAUSED", out)
        self.assertIn("left for you (required): 'Name' (signature", out)
        self.assertEqual(T["submit"], 0)

    def test_default_mode_unchanged(self):
        answers, notes, review, T, pills, pauses, out, asked = run(FAKE, claude=no_claude)
        self.assertTrue(review, notes)
        self.assertNotIn("Summary of all pages", out)  # the summary is an auto-advance feature
        self.assertEqual(T["submit"], 0)


if __name__ == "__main__":
    unittest.main()
