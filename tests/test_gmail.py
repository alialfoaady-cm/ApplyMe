"""Gmail (autofill/gmail.py) against a FAKE IMAP server: the verification link is found and opened, unrelated and
old emails are never fetched or logged, a link on the wrong domain is refused, nothing is ever changed in the inbox,
and the app password never appears in any output. The app password lives in a fake keyring."""
import io
import json
import shlex
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from unittest import mock

import keyring

from autofill import gmail, workday
from test_accounts import FakeKeyring

ADDR = "student@example.com"
APP_PW = "abcd efgh ijkl mnop"
HOST = "fakeco.wd1.myworkdayjobs.com"
LINK = f"https://{HOST}/fakeco/activate/tok123?lang=en"
NOW = datetime.now(timezone.utc)


def mail(uid, sender, subject, minutes_ago, body):
    m = EmailMessage()
    m["From"], m["Subject"] = sender, subject
    m.set_content(body, subtype="html")
    return {"uid": uid, "from": sender, "subject": subject, "date": NOW - timedelta(minutes=minutes_ago),
            "raw": m.as_bytes()}


BANK = mail(1, "Alerts <alerts@mybank.com>", "Your monthly statement", 3, "<p>Balance: secret stuff</p>")
VERIFY = mail(2, "Fake Co <noreply@myworkday.com>", "Verify your account", 2,
              f'<p>Please verify: <a href="{LINK.replace("&", "&amp;")}">Verify</a></p>')
OLD = mail(3, "Fake Co <noreply@myworkday.com>", "Verify your account", 40,
           f'<a href="https://{HOST}/fakeco/activate/oldtoken">old</a>')
SHOP = mail(4, "Shop <news@shop.com>", "Weekly deals just for you", 1, "<p>50% off</p>")
EVIL = mail(5, "Fake Co <noreply@myworkday.com>", "Verify your account", 1,
            '<a href="https://fakeco-verify.evil.example/activate/x">Verify</a>')


class FakeIMAP:
    """Evaluates the SEARCH itself (like Gmail does) and records every command it is sent."""
    mailbox, calls = [], []

    def __init__(self, host):
        FakeIMAP.calls.append(("connect", host))

    def login(self, user, pw):
        FakeIMAP.calls.append(("login", user, pw == APP_PW.replace(" ", "")))
        if pw != APP_PW.replace(" ", ""):
            raise Exception("[AUTHENTICATIONFAILED] Invalid credentials")
        return "OK", [b"ok"]

    def select(self, box, readonly=False):
        FakeIMAP.calls.append(("select", box, readonly))
        return "OK", [str(len(self.mailbox)).encode()]

    def _match(self, toks, m):
        def expr():
            t = toks.pop(0)
            if t == "OR":
                a, b = expr(), expr()
                return a or b
            v = toks.pop(0)
            if t == "FROM":
                return v.lower() in m["from"].lower()
            if t == "SUBJECT":
                return v.lower() in m["subject"].lower()
            if t == "SINCE":
                return m["date"].date() >= datetime.strptime(v, "%d-%b-%Y").date()
            raise AssertionError(f"unexpected search key {t}")
        ok = True
        while toks:
            ok = expr() and ok
        return ok

    def uid(self, cmd, *args):
        if cmd == "SEARCH":
            crit = args[-1]
            FakeIMAP.calls.append(("search", crit))
            hits = [str(m["uid"]).encode() for m in self.mailbox if self._match(shlex.split(crit), m)]
            return "OK", [b" ".join(hits)]
        if cmd == "FETCH":
            uid, what = args
            FakeIMAP.calls.append(("fetch", int(uid), what))
            m = next(x for x in self.mailbox if str(x["uid"]).encode() == uid)
            if what == "(INTERNALDATE)":
                d = m["date"].strftime("%d-%b-%Y %H:%M:%S +0000")
                return "OK", [f'1 (UID {m["uid"]} INTERNALDATE "{d}")'.encode()]
            assert what == "(BODY.PEEK[])", what  # never a plain BODY[] (that would mark it read)
            return "OK", [(f'1 (UID {m["uid"]} BODY[] {{{len(m["raw"])}}}'.encode(), m["raw"]), b")"]
        FakeIMAP.calls.append(("FORBIDDEN uid", cmd))
        raise AssertionError(f"forbidden IMAP command {cmd}")

    def logout(self):
        FakeIMAP.calls.append(("logout",))

    def __getattr__(self, name):  # store, copy, move, expunge, append, delete...: never allowed
        FakeIMAP.calls.append(("FORBIDDEN", name))
        raise AssertionError(f"forbidden IMAP command {name}")


class GmailTests(unittest.TestCase):
    def setUp(self):
        self.old = keyring.get_keyring()
        keyring.set_keyring(FakeKeyring())
        keyring.set_password(gmail.SERVICE, ADDR, APP_PW.replace(" ", ""))
        gmail._used_links.clear()
        FakeIMAP.calls = []

    def tearDown(self):
        keyring.set_keyring(self.old)

    def run_wait(self, mailbox, **kw):
        FakeIMAP.mailbox = mailbox
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as d, redirect_stdout(out):
            log = Path(d) / "wd_debug_test.jsonl"
            link, why = gmail.wait_for_link(ADDR, HOST, "verify", factory=FakeIMAP, debug_path=str(log), **kw)
            text = log.read_text(encoding="utf-8")
        return link, why, out.getvalue(), text

    def assert_private(self, *texts, address_ok=False):
        for t in texts:
            self.assertNotIn(APP_PW.replace(" ", ""), t)
            self.assertNotIn(APP_PW, t)
            for words in ("statement", "Balance", "Weekly deals", "50% off", "mybank", "shop.com", "tok123") +                     (() if address_ok else (ADDR,)):
                self.assertNotIn(words, t)

    def test_verification_link_found_and_only_matching_recent_email_read(self):
        link, why, out, log = self.run_wait([BANK, VERIFY, OLD, SHOP])
        self.assertEqual(link, LINK)  # &amp; in the HTML undone
        bodies = [c[1] for c in FakeIMAP.calls if c[0] == "fetch" and c[2] == "(BODY.PEEK[])"]
        self.assertEqual(bodies, [2])  # only the recent Workday email was opened
        touched = {c[1] for c in FakeIMAP.calls if c[0] == "fetch"}
        self.assertTrue(touched <= {2, 3})  # the bank and shop emails were never even looked at
        self.assertIn(("select", "INBOX", True), FakeIMAP.calls)  # read-only
        self.assertFalse([c for c in FakeIMAP.calls if c[0].startswith("FORBIDDEN")])
        row = json.loads(log)
        self.assertEqual((row["found"], row["sender_domain"], row["link_domain"]), (True, "myworkday.com", HOST))
        self.assert_private(out, log)

    def test_link_on_wrong_domain_is_refused(self):
        link, why, out, log = self.run_wait([EVIL, SHOP])
        self.assertIsNone(link)
        self.assertIn("not this company's Workday site: ApplyMe didn't click it", why)
        self.assertEqual(json.loads(log)["link_domain"], "fakeco-verify.evil.example")
        self.assertFalse(gmail.link_ok("https://fakeco.evil.example/activate", HOST))
        self.assertFalse(gmail.link_ok(f"http://{HOST}/activate", HOST))  # not https
        self.assertFalse(gmail.link_ok("https://otherco.wd1.myworkdayjobs.com/activate", HOST))  # other company
        self.assertTrue(gmail.link_ok("https://fakeco.wd5.myworkday.com/activate", HOST))
        self.assert_private(out, log)

    def test_no_email_in_time_stops_and_unrelated_never_read(self):
        link, why, out, log = self.run_wait([BANK, SHOP, OLD], wait_s=0)
        self.assertIsNone(link)
        self.assertTrue(why.startswith("no verify email arrived"), why)
        self.assertFalse([c for c in FakeIMAP.calls if c[0] == "fetch" and c[2] == "(BODY.PEEK[])"])
        self.assertFalse(json.loads(log)["found"])
        self.assert_private(out, log)

    def test_wrong_app_password_message_never_shows_it(self):
        keyring.set_password(gmail.SERVICE, ADDR, "wrongpassword123")
        link, why, out, log = self.run_wait([VERIFY])
        self.assertIsNone(link)
        self.assertIn("could not sign in to Gmail", why)
        self.assertNotIn("wrongpassword123", why + out + log)

    def test_gmail_set_saves_hidden_and_never_prints(self):
        keyring.get_keyring().delete_password(gmail.SERVICE, ADDR)
        out = io.StringIO()
        with redirect_stdout(out):
            ok = gmail.cmd_set(ADDR, factory=FakeIMAP, getpass_fn=lambda _: APP_PW)
        self.assertTrue(ok)
        self.assertEqual(keyring.get_password(gmail.SERVICE, ADDR), APP_PW.replace(" ", ""))
        self.assertIn('Saved in Windows Credential Manager as "applyme-gmail"', out.getvalue())
        self.assertIn("signed in OK (read-only; no email was read)", out.getvalue())
        self.assertFalse([c for c in FakeIMAP.calls if c[0] in ("search", "fetch")])  # status reads nothing
        self.assert_private(out.getvalue(), address_ok=True)  # the prompt names your own Gmail address


class VerifyInBrowser(unittest.TestCase):
    """The whole step on fake Workday pages served at the company's Workday address."""

    def setUp(self):
        self.old = keyring.get_keyring()
        keyring.set_keyring(FakeKeyring())
        keyring.set_password(gmail.SERVICE, ADDR, APP_PW.replace(" ", ""))
        gmail._used_links.clear()
        FakeIMAP.calls = []

    def tearDown(self):
        keyring.set_keyring(self.old)

    def verify(self, mailbox, page_html):
        from playwright.sync_api import sync_playwright
        FakeIMAP.mailbox = mailbox
        hits, out = [], io.StringIO()
        posting = {"id": 9, "company_name": "Fake Co", "url": f"https://{HOST}/fakeco/job/1"}
        with sync_playwright() as pw, mock.patch.object(gmail.imaplib, "IMAP4_SSL", FakeIMAP), \
                mock.patch.object(gmail, "WAIT_S", 0), redirect_stdout(out):
            b = pw.chromium.launch(channel="chrome", headless=True)
            page = b.new_page()

            def serve(route):
                hits.append(route.request.url)
                route.fulfill(status=200, content_type="text/html", body=page_html)
            page.route(f"https://{HOST}/**", serve)
            page.route("https://fakeco-verify.evil.example/**", lambda r: hits.append(r.request.url) or r.abort())
            page.set_content("<p>Please verify your email: check your inbox.</p>")
            ok, why = workday._verify_by_gmail(page, posting, HOST, {"email": ADDR})
            url = page.url
            b.close()
        return ok, why, hits, url, out.getvalue()

    SIGNIN = ('<p>Your account has been verified.</p><input type="email" data-automation-id="email">'
              '<input type="password" data-automation-id="password">'
              '<button data-automation-id="signInSubmitButton">Sign In</button>')

    def test_link_opened_and_confirmed(self):
        ok, why, hits, url, out = self.verify([BANK, VERIFY], self.SIGNIN)
        self.assertTrue(ok, why)
        self.assertEqual(hits, [LINK])  # opened exactly once, nothing else loaded
        self.assertEqual(url, LINK)
        self.assertNotIn(APP_PW.replace(" ", ""), out)
        self.assertNotIn("tok123", out)

    def test_wrong_domain_never_opened(self):
        ok, why, hits, url, out = self.verify([EVIL], self.SIGNIN)
        self.assertFalse(ok)
        self.assertEqual(hits, [])  # the evil link was never loaded
        self.assertIn("didn't click it", why)

    def test_expired_link_is_not_confirmed(self):
        ok, why, hits, url, out = self.verify([VERIFY], "<p>This link has expired.</p>")
        self.assertFalse(ok)
        self.assertEqual(why, "the verification page didn't confirm the account")


if __name__ == "__main__":
    unittest.main()
