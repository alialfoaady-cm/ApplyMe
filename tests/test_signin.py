"""Workday sign-in with an account already in the vault (fake Workday site served at the company's address, fake
Gmail, fake keyring):
- an unverified account is verified from an email already in the inbox (24-hour look-back, this company only);
- a wrong-password / locked sign-in is tried ONCE, then Forgot Password runs (link found by meaning, the guard's
  one reset exception for the Submit button), the reset email is read from Gmail, a new password is saved to the
  vault, and ApplyMe signs in with it;
- an unverified account with no verification email also goes to Forgot Password;
- a link on another domain is never opened.
Passwords, the app password and the links never appear in any output or log."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import keyring

from autofill import accounts, gmail, workday
from test_accounts import FakeKeyring, mem_db
from test_gmail import APP_PW, BANK, FakeIMAP, mail

ADDR = "student@example.com"
HOST = "fakeco.wd1.myworkdayjobs.com"
LINK = f"https://{HOST}/fakeco/activate/tok777"
RESET_LINK = f"https://{HOST}/fakeco/resetpassword/tok999"
POSTING = {"id": 9, "company_name": "Fake Co", "url": f"https://{HOST}/fakeco/job/1"}
OLD_VERIFY = mail(6, "Fake Co <fakeco@myworkday.com>", "Please verify your account", 180,
                  f'<a href="{LINK}">Verify my account</a>')                           # 3 hours ago: still found
GM_VERIFY = mail(7, "General Motors <generalmotors@myworkday.com>", "Please verify your account", 120,
                 '<a href="https://generalmotors.wd5.myworkdayjobs.com/x/activate/gm">Verify</a>')  # never opened
EVIL_VERIFY = mail(8, "Fake Co <fakeco@myworkday.com>", "Please verify your account", 60,
                   '<a href="https://fakeco-login.evil.example/activate/x">Verify</a>')
RESET_MAIL = mail(9, "Fake Co <fakeco@myworkday.com>", "Reset your password", 0,
                  f'<a href="{RESET_LINK}">Reset password</a>')
EVIL_RESET = mail(10, "Fake Co <fakeco@myworkday.com>", "Reset your password", 0,
                  '<a href="https://fakeco-reset.evil.example/resetpassword/x">Reset password</a>')

SIGNIN = ('{msg}<label>Email <input type="email" data-automation-id="email" id="em"></label>'
          '<label>Password <input type="password" data-automation-id="password" id="pw"></label>'
          '<button data-automation-id="signInSubmitButton" '
          'onclick="location.href=\'/fakeco/attempt?pw=\'+encodeURIComponent(pw.value)">Sign In</button>'
          '<a href="/fakeco/forgot" id="forgot">{forgot}</a>')
FORGOT = ('<h2>Forgot Password</h2><label>Email Address <input type="email" data-automation-id="email" id="e"></label>'
          '<button onclick="location.href=\'/fakeco/forgot-sent\'">Submit</button>'
          '<a href="/fakeco/login">Back to Sign In</a>')
SETPW = ('<h2>Set New Password</h2><input type="password" id="p1"><input type="password" id="p2">'
         '<button id="save" onclick="if (p1.value && p1.value === p2.value) '
         'location.href=\'/fakeco/saved?pw=\'+encodeURIComponent(p1.value)">Submit</button>')
FORM = ('<div data-automation-id="progressBarActiveStep">current step 1 of 6 My Information</div>'
        '<button data-automation-id="pageFooterNextButton">Save and Continue</button>')


class FakeSite:
    """The company's Workday site. password: what Sign In accepts (None = the vault one, set by the test)."""

    def __init__(self, error=None, forgot="Forgot your password?", reset_mail=RESET_MAIL):
        self.verified, self.error, self.forgot, self.reset_mail = False, error, forgot, reset_mail
        self.password, self.attempts, self.resets, self.opened = None, 0, 0, []

    def page(self, msg=""):
        return SIGNIN.format(msg=msg, forgot=self.forgot)

    def serve(self, route):
        url = route.request.url
        path, q = urlsplit(url).path, parse_qs(urlsplit(url).query)
        self.opened.append(path)
        if "/activate/" in path:
            self.verified = True
            body = self.page("<p>Your account has been verified. You can now sign in.</p>")
        elif path.endswith("/forgot"):
            body = FORGOT
        elif path.endswith("/forgot-sent"):
            self.resets += 1
            FakeIMAP.mailbox.append(self.reset_mail)  # Workday "sends" the reset email
            body = "<p>If an account exists, we sent you an email.</p>"
        elif "/resetpassword/" in path:
            body = SETPW
        elif path.endswith("/saved"):
            self.password, self.verified, self.error = q["pw"][0], True, None
            body = self.page("<p>Your password has been changed.</p>")
        elif path.endswith("/attempt"):
            self.attempts += 1
            ok_pw = q.get("pw", [""])[0] == self.password
            err = (self.error or ("Invalid email or password." if not ok_pw else None) or
                   (None if self.verified else "Your account has not been verified yet."))
            body = self.page(f'<div data-automation-id="errorMessage">{err}</div>') if err else FORM
        else:
            body = self.page()
        route.fulfill(status=200, content_type="text/html", body=body)


def sign_in(site, mailbox, verified=False, answers=(), right_password=True):
    """answers: what Ali does at each pause: True/False, or a function(page) (e.g. clicking the save button)."""
    from playwright.sync_api import sync_playwright
    old = keyring.get_keyring()
    keyring.set_keyring(FakeKeyring())
    keyring.set_password(gmail.SERVICE, ADDR, APP_PW.replace(" ", ""))
    gmail._used_links.clear()
    FakeIMAP.calls, FakeIMAP.mailbox = [], list(mailbox)
    con, pauses, waits, out = mem_db(), [], list(answers), io.StringIO()
    old_pw = accounts.create(con, "Fake Co", "workday", HOST, ADDR)
    site.password = old_pw if right_password else "something-else-entirely"
    if verified:
        accounts.touch(con, HOST, verified=True)
    try:
        with tempfile.TemporaryDirectory() as d, sync_playwright() as play, redirect_stdout(out), \
                mock.patch.object(gmail.imaplib, "IMAP4_SSL", FakeIMAP), mock.patch.object(gmail, "WAIT_S", 0):
            log = Path(d) / "wd_debug_test.jsonl"
            b = play.chromium.launch(channel="chrome", headless=True)
            page = b.new_page()
            page.route(f"https://{HOST}/**", site.serve)
            page.route("https://**.evil.example/**", lambda r: site.opened.append(r.request.url) or r.abort())

            def ali(msg):
                pauses.append(msg)
                a = waits.pop(0) if waits else False
                if callable(a):
                    a(page)
                    return True
                return a
            page.goto(f"https://{HOST}/fakeco/login")
            ok, notes = workday.sign_in(page, con, {}, Path("."), POSTING, HOST, {"email": ADDR}, ali, False, str(log))
            b.close()
            text = log.read_text(encoding="utf-8") if log.exists() else ""
        row = accounts.find(con, HOST)
        vault_pw = keyring.get_password(accounts.label("Fake Co", HOST), ADDR)
    finally:
        keyring.set_keyring(old)
    rows = [json.loads(x) for x in text.splitlines()]
    return dict(ok=ok, notes=notes, pauses=pauses, out=out.getvalue(), rows=rows, log=text, old_pw=old_pw,
                vault_pw=vault_pw, verified=row["email_verified"])


def click_save(page):  # what Ali does on the new-password page
    page.click("#save")
    page.wait_for_timeout(500)


class SignInWithVaultAccount(unittest.TestCase):
    def private(self, r):
        everything = r["out"] + r["log"] + " ".join(r["notes"]) + " ".join(r["pauses"])
        for secret in (r["old_pw"], r["vault_pw"], APP_PW.replace(" ", ""), "tok777", "tok999"):
            self.assertNotIn(secret, everything)

    def bodies(self):
        return [c[1] for c in FakeIMAP.calls if c[0] == "fetch" and c[2] == "(BODY.PEEK[])"]

    def test_unverified_account_uses_email_already_in_inbox_then_signs_in(self):
        site = FakeSite()
        r = sign_in(site, [BANK, GM_VERIFY, OLD_VERIFY])
        self.assertTrue(r["ok"], (r["notes"], r["out"]))
        self.assertEqual(r["pauses"], [])
        self.assertEqual(site.attempts, 1)  # verified FIRST, so the one sign-in works
        self.assertEqual(r["verified"], 1)
        self.assertEqual(self.bodies(), [6])  # only this company's email: never GM's, never the bank's
        self.assertTrue(all('FROM "fakeco"' in c[1] for c in FakeIMAP.calls if c[0] == "search"))
        g = next(x for x in r["rows"] if "gmail" in x)
        self.assertEqual((g["found"], g["lookback_min"], g["company_only"]), (True, 1440, True))
        self.private(r)

    def test_wrong_password_one_attempt_then_forgot_password_and_new_password(self):
        site = FakeSite(forgot="Trouble signing in?")  # the link has different wording: found by meaning
        r = sign_in(site, [BANK], verified=True, right_password=False, answers=[click_save])
        self.assertTrue(r["ok"], (r["notes"], r["out"]))
        self.assertEqual(site.attempts, 2)  # ONE failed attempt, then one with the new password
        self.assertEqual(site.resets, 1)    # the reset page's Submit was clicked once (the guard's exception)
        self.assertNotEqual(r["vault_pw"], r["old_pw"])  # a new password...
        self.assertEqual(r["vault_pw"], site.password)   # ...saved in the vault, and it is what the site now has
        self.assertEqual(len(r["pauses"]), 1)            # only for the new-password page's button
        self.assertEqual(self.bodies(), [9])             # only the reset email was read
        steps = [(x["signin"], x.get("result")) for x in r["rows"] if "signin" in x]
        self.assertIn(("forgot password", "new password saved"), steps)
        self.assertEqual(next(x for x in r["rows"] if x.get("gmail") == "reset")["link_domain"], HOST)
        self.private(r)

    def test_locked_account_goes_to_reset(self):
        site = FakeSite(error="Your account is locked. Too many failed attempts.")
        r = sign_in(site, [], verified=True, answers=[click_save])
        self.assertTrue(r["ok"], (r["notes"], r["out"]))
        self.assertEqual((site.attempts, site.resets), (2, 1))
        self.assertEqual(r["rows"][0]["result"], "locked")
        self.private(r)

    def test_unverified_with_no_email_goes_to_reset(self):
        site = FakeSite()
        r = sign_in(site, [BANK], answers=[click_save])
        self.assertTrue(r["ok"], (r["notes"], r["out"]))
        self.assertEqual((site.attempts, site.resets), (2, 1))
        self.private(r)

    def test_verification_link_on_wrong_domain_is_never_opened(self):
        site = FakeSite(reset_mail=EVIL_RESET)
        r = sign_in(site, [EVIL_VERIFY], answers=[False])
        self.assertFalse(r["ok"])
        self.assertFalse([u for u in site.opened if "evil.example" in u])  # never loaded
        self.assertIn("not this company's Workday site: ApplyMe didn't click it", r["out"])
        self.assertEqual(r["verified"], 0)
        self.assertEqual(r["vault_pw"], r["old_pw"])  # the reset link was refused too: nothing changed
        self.assertLessEqual(site.attempts, 1)
        self.private(r)


if __name__ == "__main__":
    unittest.main()
