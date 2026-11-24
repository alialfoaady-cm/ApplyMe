"""Phase 4b safety: passwords, the Claude-request check, password fields never read, word-for-word resume entries.
Uses an in-memory fake keyring and a throwaway database (your real Credential Manager is never touched)."""
import io
import sqlite3
import string
import unittest
from contextlib import redirect_stdout
from unittest import mock

import keyring
from keyring.backend import KeyringBackend

import budget
import db
from autofill import accounts, forms, guard, resume_entries, workday


class FakeKeyring(KeyringBackend):
    priority = 1

    def __init__(self):
        super().__init__()
        self.store = {}

    def get_password(self, service, username):
        return self.store.get((service, username))

    def set_password(self, service, username, password):
        self.store[(service, username)] = password

    def delete_password(self, service, username):
        self.store.pop((service, username), None)


def mem_db():
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.executescript(db.SCHEMA)
    return con


class Passwords(unittest.TestCase):
    def setUp(self):
        self.fake = FakeKeyring()
        self.old = keyring.get_keyring()
        keyring.set_keyring(self.fake)

    def tearDown(self):
        keyring.set_keyring(self.old)
        budget.SECRETS.clear()

    def test_strength(self):
        for _ in range(200):
            pw = accounts.new_password(20)
            self.assertEqual(len(pw), 20)
            self.assertTrue(pw[0].isalpha())
            for group in (string.ascii_lowercase, string.ascii_uppercase, string.digits, accounts.SYMBOLS):
                self.assertTrue(any(c in group for c in pw))

    def test_unique_and_stored_only_in_keyring(self):
        con = mem_db()
        out = io.StringIO()
        with redirect_stdout(out):
            a = accounts.create(con, "General Motors", "workday", "gm.wd5.myworkdayjobs.com", "me@example.com")
            b = accounts.create(con, "Aptiv", "workday", "aptiv.wd5.myworkdayjobs.com", "me@example.com")
            accounts.cmd_list(con)
        self.assertNotEqual(a, b)
        self.assertEqual(self.fake.get_password("ApplyMe - General Motors (gm.wd5.myworkdayjobs.com)",
                                                "me@example.com"), a)
        dump = "\n".join(con.iterdump())  # the whole database as text
        self.assertNotIn(a, dump)
        self.assertNotIn(b, dump)
        self.assertNotIn(a, out.getvalue())  # the list command never prints passwords
        cols = [r[1] for r in con.execute("PRAGMA table_info(site_accounts)")]
        self.assertFalse(any("pass" in c for c in cols))

    def test_password_never_sent_to_claude(self):
        con = mem_db()
        pw = accounts.create(con, "Valeo", "workday", "valeo.wd3.myworkdayjobs.com", "me@example.com")
        fake_real = mock.Mock()
        guarded = budget._Guarded(fake_real)
        with self.assertRaises(budget.SecretInRequest):
            guarded.messages.create(model="m", messages=[{"role": "user", "content": f"field value {pw}"}])
        fake_real.messages.create.assert_not_called()
        guarded.messages.create(model="m", messages=[{"role": "user", "content": "no secrets here"}])
        fake_real.messages.create.assert_called_once()

    def test_set_replaces_password_without_printing(self):
        con = mem_db()
        host, lab = "gm.wd5.myworkdayjobs.com", "ApplyMe - General Motors (gm.wd5.myworkdayjobs.com)"
        with redirect_stdout(io.StringIO()):
            old = accounts.create(con, "General Motors", "workday", host, "me@example.com")
        new = "MyOwn-Reset-Pass9!"
        out = io.StringIO()
        with mock.patch("getpass.getpass", side_effect=[new, new]), redirect_stdout(out):
            accounts.cmd_set(con, "general motors")
        self.assertEqual(self.fake.get_password(lab, "me@example.com"), new)
        self.assertNotIn(new, out.getvalue())
        self.assertNotIn(new, "\n".join(con.iterdump()))
        with mock.patch("getpass.getpass", side_effect=["a1", "b2"]), redirect_stdout(io.StringIO()):
            accounts.cmd_set(con, "general motors")  # mismatch: nothing changes
        self.assertEqual(self.fake.get_password(lab, "me@example.com"), new)
        self.assertNotEqual(old, new)

    def test_forget_removes_password(self):
        con = mem_db()
        accounts.create(con, "KLA", "workday", "kla.wd1.myworkdayjobs.com", "me@example.com")
        accounts.forget(con, "kla.wd1.myworkdayjobs.com")
        self.assertEqual(self.fake.store, {})
        self.assertIsNone(accounts.find(con, "kla.wd1.myworkdayjobs.com"))


class PasswordFieldsNeverRead(unittest.TestCase):
    HTML = """<form><div data-automation-id="formField-email"><label for=e>Email Address*</label><input id=e type=email></div>
      <div data-automation-id="formField-password"><label for=p>Password*</label><input id=p type=password></div>
      <div class="field-wrapper"><label for=f>First Name</label><input id=f type=text></div>
      <div class="field-wrapper"><label for=x>Password</label><input id=x type=text autocomplete="new-password"></div></form>"""

    def test_both_readers_skip_password_fields(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            b = p.chromium.launch(channel="chrome", headless=True)
            page = b.new_page()
            page.set_content(self.HTML)
            gh = page.evaluate(forms.EXTRACT_JS, forms.SITES["greenhouse"])
            wd = page.evaluate(workday.READ_JS)
            b.close()
        self.assertEqual([q["label"] for q in gh], ["Email Address", "First Name"])
        self.assertEqual([q["label"] for q in wd], ["Email Address"])


class GuardWorkday(unittest.TestCase):
    def test_allowed_and_refused(self):
        for t in ("Create Account", "Sign In", "Save and Continue", "Apply Manually", "Accept Cookies", "Add"):
            guard.check(t, "nav")
        for t in ("Submit", "Autofill with Resume", "Use My Last Application", "Delete", "Withdraw Application"):
            with self.assertRaises(guard.GuardError):
                guard.check(t, "nav")


class ResumeEntries(unittest.TestCase):
    RESUME = "Work Experience: ● Shift Lead - Example Store LLC Duration September 2024 to June 2025 ● Did a thing."

    def test_verbatim_only(self):
        e = {"work_experience": [{"job_title": "Shift Lead", "company": "Example Store LLC", "location": "",
                                  "start": "September 2024", "end": "June 2025",
                                  "description_lines": ["Did a thing.", "Led a team of 40"]}],
             "education": [{"school": "Example U", "degree": "", "field_of_study": "", "start": "", "end": ""}]}
        clean, problems = resume_entries.verify(e, self.RESUME)
        self.assertEqual(clean["work_experience"][0]["description_lines"], ["Did a thing."])  # invented line dropped
        self.assertEqual(clean["education"][0]["school"], "")
        self.assertEqual(len(problems), 2)
        self.assertEqual(resume_entries.mm_yyyy("September 2024"), "09/2024")

    def test_workday_mapping(self):
        entries = {"work_experience": [{"job_title": "Lead", "company": "Example Store LLC", "location": "",
                                        "start": "September 2024", "end": "June 2025", "currently_work_here": False,
                                        "description_lines": ["Line one.", "Line two."]}], "education": []}
        c = {}
        q = lambda label, kind="text": {"label": label, "kind": kind, "section": "workExperience"}  # noqa: E731
        self.assertEqual(workday.resume_answer(q("Job Title"), entries, c)["value"], "Lead")
        self.assertEqual(workday.resume_answer(q("Role Description", "textarea"), entries, c)["value"],
                         "Line one.\nLine two.")
        self.assertEqual(workday.resume_answer(q("From", "date"), entries, c)["value"], "September 2024")
        self.assertIsNone(workday.resume_answer({"label": "Overall Result (GPA)", "kind": "text",
                                                 "section": "education"}, {"education": [{"school": "x"}]}, {})["value"])
        self.assertIsNone(workday.resume_answer({"label": "Phone", "kind": "text", "section": ""}, entries, {}))


class WorkdaySignIn(unittest.TestCase):
    """A fake Workday sign-in page: a header 'Sign In' overlay (must NOT be clicked), the form's own click_filter
    overlay, a page change that only happens 1.5 s later, and a 'not verified' error on the first try."""
    HTML = """
    <div style="position:relative;width:80px"><button>Sign In</button>
      <div data-automation-id="click_filter" aria-label="Sign In" style="position:absolute;inset:0"
           onclick="window.header=1"></div></div>
    <div id=f><input data-automation-id="email" type=email><input data-automation-id="password" type=password>
      <div style="position:relative;width:80px"><button data-automation-id="signInSubmitButton">Sign In</button>
        <div data-automation-id="click_filter" aria-label="Sign In" style="position:absolute;inset:0"
             onclick="go()"></div></div></div>
    <script>
      window.clicks = 0;
      function go() {
        window.clicks++; window.pwlen = document.querySelector('[type=password]').value.length;
        if (window.clicks === 1) { document.getElementById('f').insertAdjacentHTML('beforeend',
          '<div data-automation-id="errorMessage">Your account has not been verified.</div>'); return; }
        document.getElementById('f').remove();
        setTimeout(() => document.body.insertAdjacentHTML('beforeend',
          '<div data-automation-id="progressBarActiveStep">My Information</div>' +
          '<button data-automation-id="bottom-navigation-next-button">Save and Continue</button>'), 1500);
      }
    </script>"""

    def test_sign_in_waits_checks_and_pauses_for_verification(self):
        from playwright.sync_api import sync_playwright
        fake, old = FakeKeyring(), keyring.get_keyring()
        keyring.set_keyring(fake)
        try:
            con = mem_db()
            host = "gm.wd5.myworkdayjobs.com"
            with redirect_stdout(io.StringIO()):
                pw = accounts.create(con, "General Motors", "workday", host, "me@example.com")
            pauses = []
            posting = {"id": 1, "company_name": "General Motors"}
            with sync_playwright() as p, redirect_stdout(io.StringIO()) as out:
                b = p.chromium.launch(channel="chrome", headless=True)
                page = b.new_page()
                page.set_content(self.HTML)
                self.assertEqual(workday.state(page), "signin")
                ok, notes = workday.sign_in(page, con, {}, None, posting, host, {"email": "me@example.com"},
                                            lambda m: pauses.append(m) or True, False)
                res = page.evaluate("[window.header, window.clicks, window.pwlen]")
                final = workday.state(page)
                b.close()
            self.assertTrue(ok)
            self.assertEqual(final, "form")
            self.assertEqual(res, [None, 2, len(pw)])  # header overlay untouched; whole password typed
            self.assertEqual(len(pauses), 1)
            self.assertIn("isn't verified", pauses[0])
            self.assertNotIn(pw, out.getvalue() + " ".join(notes) + " ".join(pauses))
            self.assertEqual(accounts.find(con, host)["email_verified"], 1)
        finally:
            keyring.set_keyring(old)
            budget.SECRETS.clear()


if __name__ == "__main__":
    unittest.main()
