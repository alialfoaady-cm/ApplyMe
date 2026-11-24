"""The Apply step on tests/fake_workday_job.html: "Continue Your Application" (a draft), "Start Your Application"
(then Apply Manually, never Autofill with Resume / Use My Last Application), the header's Apply never clicked,
and a resumed draft continues from the page it's on without redoing earlier pages."""
import unittest
from pathlib import Path

from autofill import workday
from test_workday_experience_page import ENTRIES, PROFILE
from test_workday_fake_page import run

JOB = (Path(__file__).resolve().parent / "fake_workday_job.html").as_uri()


def apply_step(log):
    def before(page, notes):
        page.on("framenavigated", lambda f: log["urls"].append(f.url) if f == page.main_frame else None)
        ok, n, resumed = workday.open_application(page)
        log.update(ok=ok, resumed=resumed)
        notes.extend(n)
    return before


class ApplyStep(unittest.TestCase):
    def test_continue_your_application_resumes_the_draft_where_it_is(self):
        log = {"urls": []}
        answers, notes, review, T, pills, pauses, out, asked = run(
            JOB, entries=ENTRIES, profile=PROFILE, before=apply_step(log))
        self.assertTrue(log["ok"] and log["resumed"], notes)
        self.assertTrue(review, notes)  # finished from step 2 up to the Review page
        self.assertTrue(all("fake_workday_experience.html?via=continue" in u for u in log["urls"]), log["urls"])
        self.assertFalse(any("fake_workday.html" in u for u in log["urls"]))  # step 1 was never reopened
        self.assertTrue(any("Continue Your Application" in n for n in notes))
        self.assertTrue(any("continued your draft from 'current step 2 of 6 My Experience'" in n for n in notes))
        self.assertEqual(asked, [])

    def test_start_your_application_then_apply_manually(self):
        log = {"urls": []}
        answers, notes, review, *_ = run(JOB + "#start", entries=ENTRIES, profile=PROFILE, before=apply_step(log))
        self.assertTrue(log["ok"], notes)
        self.assertFalse(log["resumed"])
        self.assertTrue(review, notes)
        self.assertTrue(any("via=manual" in u for u in log["urls"]), log["urls"])  # Apply Manually, nothing else
        self.assertFalse(any(v in u for u in log["urls"] for v in ("via=autofill", "via=last", "via=header")))
        self.assertFalse(any("continued your draft" in n for n in notes))  # a new application starts at step 1

    def test_draft_wins_when_both_buttons_show(self):
        log = {"urls": []}
        run(JOB + "#both", entries=ENTRIES, profile=PROFILE, before=apply_step(log))
        self.assertTrue(log["resumed"])
        self.assertTrue(any("via=continue" in u for u in log["urls"]), log["urls"])


if __name__ == "__main__":
    unittest.main()
