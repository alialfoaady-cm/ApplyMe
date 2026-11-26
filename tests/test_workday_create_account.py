"""Create Account form (tests/fake_workday_create.html): the terms box (hidden input under a custom square, label
elsewhere) is ticked and verified BEFORE email/password; a marketing box stays unticked; a box that won't stay ticked
or a terms text with no box is left for Ali with a "left for you" line. Uses a fake keyring and an in-memory
database: Windows Credential Manager is never touched, and the password is never printed."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import keyring

from autofill import workday
from test_accounts import FakeKeyring, mem_db
from test_workday_fake_page import P

FAKE = (Path(__file__).resolve().parent / "fake_workday_create.html").as_uri()
POSTING = {"id": 9, "company_name": "Fake Co", "url": "https://fakeco.wd1.myworkdayjobs.com/x/job/1"}
HOST = "fakeco.wd1.myworkdayjobs.com"


def create(hash_="", answers=()):
    from playwright.sync_api import sync_playwright
    old = keyring.get_keyring()
    keyring.set_keyring(FakeKeyring())
    con, pauses, waits, out = mem_db(), [], list(answers), io.StringIO()
    try:
        with tempfile.TemporaryDirectory() as d, sync_playwright() as pw, redirect_stdout(out):
            log = Path(d) / "wd_debug_test.jsonl"
            b = pw.chromium.launch(channel="chrome", headless=True)
            page = b.new_page()
            page.goto(FAKE + hash_)
            page.set_default_timeout(workday.STEP_TIMEOUT_MS)
            ok, notes = workday._create_account(page, con, {}, POSTING, HOST, P,
                                                lambda m: pauses.append(m) or (waits.pop(0) if waits else False),
                                                str(log))
            T, S = page.evaluate("[window.T || null, window.SAVED || null]")
            b.close()
            rows = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
        pw_saved = keyring.get_password(*_service(con)) if con.execute("select 1 from site_accounts").fetchone() else None
    finally:
        keyring.set_keyring(old)
    return ok, notes, pauses, out.getvalue(), T, S, rows, pw_saved


def _service(con):
    from autofill import accounts
    r = con.execute("select * from site_accounts").fetchone()
    return accounts.label(r["company"], r["host"]), r["login_email"]


class CreateAccountBoxes(unittest.TestCase):
    def test_terms_ticked_marketing_left_then_account_created(self):
        ok, notes, pauses, out, T, S, rows, pw = create()
        self.assertTrue(ok, notes)
        self.assertEqual(pauses, [])  # nothing left for Ali
        # at the Create Account click: terms ticked, marketing not, email + both passwords filled
        self.assertEqual(S, {"terms": True, "marketing": False, "email": True, "pwMatch": True})
        self.assertEqual((T["create"], T["submit"], T["enters"], T["typed"]), (1, 0, 0, 0))
        self.assertNotIn(True, T["marketing"])
        terms = next(r for r in rows if r["action"] == "tick")
        self.assertTrue(terms["checked"])
        self.assertEqual(terms["rule"], "consent: terms and conditions / agreement for this application")
        mkt = next(r for r in rows if r["action"] == "leave unticked")
        self.assertEqual((mkt["rule"], mkt["checked"]), ("consent: marketing", False))
        self.assertNotIn("left for you", out)
        self.assertTrue(pw)  # the password went to the (fake) keyring...
        self.assertNotIn(pw, out)  # ...and was never printed
        self.assertFalse(any(pw in n for n in notes))
        self.assertTrue(any("ticked a consent box" in n for n in notes))

    def test_box_that_wont_stay_ticked_is_left_for_you(self):
        ok, notes, pauses, out, T, S, rows, pw = create("#stubborn", answers=[False])
        self.assertFalse(ok)
        self.assertEqual(len(pauses), 1)
        self.assertIn("left for you: 'Yes, I have read and consent to the Terms and Con", out)
        self.assertIn("(the box didn't stay checked)", out)
        self.assertEqual((T["create"], T["submit"], T["enters"], T["typed"]), (0, 0, 0, 0))
        self.assertNotIn(True, T["marketing"])  # marketing never ticked
        self.assertIsNone(pw)  # stopped before any account/password was made

    def test_aptiv_privacy_policy_ticked_certify_left_marketing_unticked(self):
        ok, notes, pauses, out, T, S, rows, pw = create("#aptiv", answers=[False])
        self.assertIn(True, T["terms"])  # "Yes, I have read the Applicant Privacy Policy": ticked (a consent)
        tick = next(r for r in rows if r["action"] == "tick")
        self.assertEqual((tick["rule"], tick["checked"]), ("consent: data/privacy/processing", True))
        self.assertEqual(T.get("cert", 0), 0)  # the "I certify" box is never touched...
        cert = [x for x in out.splitlines() if "left for you" in x]
        self.assertEqual(len(cert), 1, out)  # ...and is the only box left for Ali
        self.assertIn("left for you: 'I certify that the information provided is true", cert[0])
        self.assertIn("(it certifies a fact (yours to tick))", cert[0])
        self.assertNotIn(True, T["marketing"])  # marketing stays unticked
        self.assertEqual((T["create"], T["submit"], T["enters"]), (0, 0, 0))  # paused before Create Account
        self.assertIsNone(pw)

    def test_terms_text_without_a_box_is_left_for_you(self):
        ok, notes, pauses, out, T, S, rows, pw = create("#missing", answers=[False])
        self.assertFalse(ok)
        self.assertIn("left for you: 'terms and conditions' (the page asks you to accept terms but ApplyMe found "
                      "no box to tick)", out)
        self.assertEqual((T["create"], T["submit"]), (0, 0))
        self.assertNotIn(True, T["marketing"])


if __name__ == "__main__":
    unittest.main()
