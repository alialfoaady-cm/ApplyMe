"""The Workday fill loop against tests/fake_workday.html (a fake page that behaves like Workday's My Information
page). Free: no Claude call (it's blocked), no real site, your real Credential Manager is never touched."""
import io
import sqlite3
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import yaml

import db
from autofill import engine, workday

HERE = Path(__file__).resolve().parent.parent
FAKE = (Path(__file__).resolve().parent / "fake_workday.html").as_uri()
P = yaml.safe_load(open(HERE / "profile.example.yaml", encoding="utf-8"))  # fake person, fake address
POSTING = {"id": 9, "company_id": 1, "company_name": "Fake Co", "fit_note": ""}


def run(url, wait_answers=(), entries=None, profile=None, read_js=None, before=None, debug_path=None, claude=None,
        auto=False, snap_root=None):
    """Run fill_pages on the fake page. Returns (answers, notes, review, T counters, pills, pauses, stdout, asked)
    plus, with read_js, what that script read from the page at the end."""
    P_ = profile or P
    entries = entries or {"work_experience": [], "education": []}
    from playwright.sync_api import sync_playwright
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.executescript(db.SCHEMA)
    asked, pauses, waits = [], [], list(wait_answers)
    out = io.StringIO()

    def claude_blocked(*a, **k):
        raise AssertionError("Claude must not be called for these fields")
    import tempfile
    from autofill import snapshots
    snap_tmp = None if snap_root else tempfile.TemporaryDirectory()  # snapshots never land in the real reports/
    root = Path(snap_root or snap_tmp.name)
    with sync_playwright() as pw, mock.patch("rank.load_profile", return_value=P_),             mock.patch.object(snapshots, "base", lambda here: (root / "reports" / "snapshots", root / "TASK_DRAFT.md")), \
            mock.patch.object(engine, "claude_answers", side_effect=claude or claude_blocked), redirect_stdout(out):
        b = pw.chromium.launch(channel="chrome", headless=True)
        page = b.new_page()
        page.goto(url)
        page.wait_for_timeout(300)
        notes = []
        if before:  # e.g. the Apply step on a fake job page
            before(page, notes)
        answers, cost, review = workday.fill_pages(
            con, {}, HERE, page, POSTING, P_, lambda q, t: asked.append(q["label"]),
            lambda m: pauses.append(m) or (waits.pop(0) if waits else False), HERE / "resume.pdf",
            entries, notes, debug_path=debug_path, auto_advance=auto)
        T = page.evaluate("window.T || null")
        pills = page.evaluate("[...document.querySelectorAll('[data-automation-id=selectedItem]')].map(e => e.textContent)")
        extra = page.evaluate(read_js) if read_js else None
        b.close()
    if snap_tmp:
        snap_tmp.cleanup()
    res = (answers, notes, review, T, pills, pauses, out.getvalue(), asked)
    return res + (extra,) if read_js else res


class FakeWorkdayPage(unittest.TestCase):
    def test_fills_once_and_reaches_review(self):
        answers, notes, review, T, _, pauses, out, asked = run(FAKE)
        self.assertTrue(review, notes)  # Save and Continue went through: every required field took
        self.assertEqual(pauses, [])
        self.assertEqual(asked, [])
        # never re-typed: one focus per typed field, even though postal code / phone are reformatted on blur
        # and the address block is redrawn when Country changes
        self.assertEqual(T["focus"].get("postalCode"), 1)
        self.assertEqual(T["focus"].get("phoneNumber"), 1)
        self.assertEqual(T["focus"].get("lastName"), 1)
        self.assertIsNone(T["focus"].get("firstName"))  # pre-filled: never touched...
        self.assertTrue(any("First Name" in n for n in notes))  # ...but listed for you to check
        self.assertIsNone(T["focus"].get("extension"))  # extension stays blank
        # nested "how did you hear": opened once, one pick per level, closest reasonable option, flagged
        self.assertEqual(T["open"]["source"], 1)
        self.assertEqual(T["picks"]["source"], 2)
        src = next(a for a in answers if a["label"].startswith("How Did You Hear"))
        self.assertEqual((src["value"], src["guess"]), ("Job Board > Indeed", True))
        # phone code: United States of America (+1), never Albania / American Samoa / Minor Outlying Islands
        code = next(a for a in answers if "Phone Code" in a["label"])
        self.assertEqual(code["value"], "United States of America (+1)")
        self.assertEqual(T["picks"]["countryPhoneCode"], 1)
        self.assertEqual(T["picks"]["country"], 1)
        self.assertEqual(T["picks"]["countryRegion"], 1)  # State appeared only after Country: picked up
        self.assertEqual(T["picks"]["phoneType"], 1)

    def test_stubborn_field_is_left_and_page_pauses_with_field_list(self):
        street = P["location"]["street_address"]
        answers, notes, review, T, pills, pauses, out, _ = run(FAKE + "#stubborn", wait_answers=[True])
        self.assertFalse(review)
        self.assertEqual(T["focus"]["addressLine1"], 2)  # 2 tries, then never touched again (all 3 passes)
        self.assertEqual(T["focus"].get("postalCode"), 1)  # other fields still typed only once
        self.assertEqual(len(pauses), 1)  # pass 3: one pause that lists the field to fix
        self.assertIn("Please fix these by hand", out)
        self.assertIn("Address Line 1", out)
        self.assertNotIn(street, out)  # values are never printed
        self.assertNotIn(P["phone"], out)
        a = next(a for a in answers if a["label"] == "Address Line 1")
        self.assertTrue(a["ask"])
        self.assertIn("United States of America (+1)", pills)


class SaveAndContinue(unittest.TestCase):
    def test_overlay_button_is_clicked_not_the_header(self):
        answers, notes, review, T, _, pauses, out, _ = run(FAKE + "#overlay")
        self.assertTrue(review, notes)
        self.assertEqual(T["header"], 0)  # the header's "Continue" is never touched
        self.assertEqual(T["saveClicks"], 1)  # one click, through the layer next to the form's own button

    def test_newer_footer_button_id(self):
        answers, notes, review, T, _, pauses, out, _ = run(FAKE + "#footer")
        self.assertTrue(review, notes)

    def test_button_that_never_responds_pauses_with_workday_message(self):
        answers, notes, review, T, _, pauses, out, _ = run(FAKE + "#frozen", wait_answers=[False])
        self.assertFalse(review)
        self.assertEqual(T["saveClicks"], workday.MAX_SAVE_CLICKS)  # 3 tries, each a different way, then stop
        self.assertEqual(len(pauses), 1)
        self.assertIn("Workday says: We could not save your information", out)
        self.assertNotIn(P["phone"], out)  # Workday's message is shown with your details blanked out
        self.assertNotIn("0100", out)


if __name__ == "__main__":
    unittest.main()
