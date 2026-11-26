"""Run: python -m unittest discover tests"""
import unittest

from autofill.guard import GuardError, check


class GuardTests(unittest.TestCase):
    def test_refuses_submit_like_buttons(self):
        for text in ("Submit application", "Submit Application", "SUBMIT", "Send application", "Finish",
                     "Complete", "Confirm", "Review and Submit", "Done", "submit"):
            for purpose, chosen in (("nav", None), ("option", text)):
                with self.assertRaises(GuardError, msg=f"{text} / {purpose}"):
                    check(text, purpose, chosen)

    def test_allows_navigation(self):
        for text in ("Next", "Continue", "Save and Continue", "Apply Manually", "Continue with Google",
                     "Sign in with Google", "Add Another", "Apply"):
            check(text, "nav")

    def test_save_and_continue_allowed_submit_refused_every_way(self):
        from unittest import mock
        from autofill.guard import safe_click
        for text in ("Save and Continue", "Save & Continue", "SAVE AND CONTINUE"):
            check(text, "nav")
        for text in ("Submit", "Save and Submit", "Review and Submit"):
            for how in ("click", "force", "js"):
                loc = mock.Mock()
                loc.inner_text.return_value = text
                with self.assertRaises(GuardError):
                    safe_click(loc, "nav", how=how)
                loc.click.assert_not_called()
                loc.evaluate.assert_not_called()

    def test_apply_step_buttons(self):
        for text in ("Start Your Application", "Continue Your Application", "Continue Application",
                     "Resume Application", "Apply Manually"):
            check(text, "nav")
        for text in ("Autofill with Resume", "Use My Last Application", "Submit Application"):
            with self.assertRaises(GuardError):
                check(text, "nav")

    def test_nav_must_be_on_list(self):
        for text in ("Delete", "Withdraw", "Autofill with Resume", "Yes", ""):
            with self.assertRaises(GuardError):
                check(text, "nav")

    def test_option_must_match_choice(self):
        check("Yes", "option", "Yes")
        check(" No ", "option", "no")
        with self.assertRaises(GuardError):
            check("Yes", "option", "No")
        with self.assertRaises(GuardError):
            check("Yes", "option", None)

    def test_space_only_on_a_focused_checkbox_in_a_select_all_group(self):
        from playwright.sync_api import sync_playwright
        from autofill.guard import click_checkbox_part, press_checkbox_space
        html = """<form><div data-automation-id="formField-langs"><fieldset><legend>Select all that apply</legend>
          <input type=checkbox id=a><label for=a>Python</label><input type=checkbox id=b><label for=b>SQL</label>
          <button type=button id=clr>Clear selections</button></fieldset></div>
          <div data-automation-id="formField-name"><input type=text id=t></div>
          <div data-automation-id="formField-cert"><input type=checkbox id=c><label for=c>I certify</label></div>
          <button type=submit id=s>Submit</button></form>
          <script>window.K = {}; document.addEventListener('keydown', e => K[e.target.id] = (K[e.target.id] || 0) + 1, true);
                  document.querySelector('form').onsubmit = e => { e.preventDefault(); K.submitted = 1; };</script>"""
        with sync_playwright() as pw:
            b = pw.chromium.launch(channel="chrome", headless=True)
            page = b.new_page()
            page.set_content(html)
            for sel, label in (("#s", "Submit"), ("#t", "Python"), ("#c", "I certify"), ("#clr", "Clear selections")):
                page.locator(sel).focus()
                with self.assertRaises(GuardError, msg=sel):
                    press_checkbox_space(page, page.locator(sel), label)
            page.locator("#a").focus()
            with self.assertRaises(GuardError):  # focus is on Python, not on SQL
                press_checkbox_space(page, page.locator("#b"), "SQL")
            with self.assertRaises(GuardError):  # a Submit-like label is refused even on a real group box
                press_checkbox_space(page, page.locator("#a"), "Submit")
            press_checkbox_space(page, page.locator("#a"), "Python")  # allowed: focused box in a select-all group
            self.assertTrue(page.locator("#a").is_checked())
            for sel, label in (("#clr", "Python"), ("#s", "Python"), ("#t", "Python"), ("#c", "I certify")):
                with self.assertRaises(GuardError, msg=sel):  # clicks only on a box's own parts, never these
                    click_checkbox_part(page.locator(sel), label)
            self.assertEqual(page.evaluate("[K.s || 0, K.t || 0, K.c || 0, K.clr || 0, K.submitted || 0]"), [0] * 5)
            b.close()

    def test_single_consent_box_space_and_click(self):
        from playwright.sync_api import sync_playwright
        from autofill.guard import check_checkbox_label, click_checkbox_part, press_checkbox_space
        check_checkbox_label("Yes, I have read and consent to the terms and conditions", consent=True)
        for label in ("I certify that the information is true and accurate", "Electronic signature",
                      "I attest that I am a protected veteran"):
            with self.assertRaises(GuardError, msg=label):
                check_checkbox_label(label, consent=True)
        html = """<form><div data-automation-id="formField-acceptTerms"><input type=checkbox id=terms>
          <label for=terms>I have read and agree to the terms and conditions</label></div>
          <div data-automation-id="formField-certify"><input type=checkbox id=c><label for=c>I certify this is true</label></div>
          <div data-automation-id="formField-name"><input type=text id=t></div><button type=submit id=s>Submit</button></form>
          <script>document.querySelector('form').onsubmit = e => { e.preventDefault(); window.SUB = 1; };</script>"""
        with sync_playwright() as pw:
            b = pw.chromium.launch(channel="chrome", headless=True)
            page = b.new_page()
            page.set_content(html)
            label = "I have read and agree to the terms and conditions"
            with self.assertRaises(GuardError):  # a lone box is not a select-all group: refused unless consent mode
                page.locator("#terms").focus()
                press_checkbox_space(page, page.locator("#terms"), label)
            for sel, lab in (("#s", "Submit"), ("#t", label), ("#c", "I certify this is true")):
                page.locator(sel).focus()
                with self.assertRaises(GuardError, msg=sel):
                    press_checkbox_space(page, page.locator(sel), lab, consent=True)
                with self.assertRaises(GuardError, msg=sel):
                    click_checkbox_part(page.locator(sel), lab, consent=True)
            page.locator("#terms").focus()
            press_checkbox_space(page, page.locator("#terms"), label, consent=True)  # allowed: the focused consent box
            self.assertTrue(page.locator("#terms").is_checked())
            self.assertFalse(page.locator("#c").is_checked())
            self.assertIsNone(page.evaluate("window.SUB"))
            b.close()

    def test_password_reset_exception_is_narrow(self):
        """The ONE exception: the reset page's single Submit/Send button, only when every page check passes."""
        from playwright.sync_api import sync_playwright
        from unittest import mock
        from autofill.guard import click_forgot_password, click_reset_submit, safe_click
        good = ('<h2>Forgot Password</h2><input type="email" data-automation-id="email">'
                '<button id="go">Submit</button><a href="#">Back to Sign In</a>')
        bad = {
            "application page": '<div data-automation-id="progressBarActiveStep">current step 6 of 6 Review</div>' + good,
            "Review page": '<h2>Review</h2><input type="email"><button id="go">Submit</button>',
            "two inputs": '<h2>Forgot Password</h2><input type="email"><input type="text"><button id="go">Submit</button>',
            "not an email field": '<h2>Forgot Password</h2><input type="text" name="user"><button id="go">Submit</button>',
            "two submit-style buttons": good + '<button>Continue</button>',
            "no reset heading": '<h2>Contact us</h2><input type="email"><button id="go">Submit</button>',
            "job page": good + '<button>Apply</button>',
            "a form field": good + '<div data-automation-id="formField-name"></div>',
        }
        with sync_playwright() as pw:
            b = pw.chromium.launch(channel="chrome", headless=True)
            page = b.new_page()
            page.set_content(good + '<script>window.C = 0; go.onclick = () => C++;</script>')
            click_reset_submit(page.locator("#go"))  # allowed: every check passes
            self.assertEqual(page.evaluate("C"), 1)
            for name, html in bad.items():
                page.set_content(html + '<script>window.C = 0; go.onclick = () => C++;</script>')
                with self.assertRaises(GuardError, msg=name):
                    click_reset_submit(page.locator("#go"))
                self.assertEqual(page.evaluate("C"), 0, name)
            page.set_content('<h2>Forgot Password</h2><input type="email"><button id="go">Finish</button>')
            with self.assertRaises(GuardError):  # only reset wording (Submit, Send, Reset...), never Finish/Confirm
                click_reset_submit(page.locator("#go"))
            # the forgot link: by meaning, on a Workday sign-in page that ALSO shows the job (title, header, Apply)
            job = ('<div data-automation-id="jobPostingHeader">Software Development Intern</div>'
                   '<div data-automation-id="progressBarActiveStep">Sign In</div><button>Apply</button>')
            signin = ('<input type="email" data-automation-id="email"><input type="password">'
                      '<button data-automation-id="signInSubmitButton">Sign In</button><a href="#" id="f">{t}</a>')
            for t in ("Forgot your password?", "Trouble signing in?", "Reset your password", "Can't sign in?"):
                page.set_content(job + signin.format(t=t) + '<script>f.onclick = () => window.F = 1;</script>')
                click_forgot_password(page.locator("#f"))  # allowed despite the job content
                self.assertEqual(page.evaluate("window.F"), 1, t)
            page.set_content(job + signin.format(t="") + '<a href="#" id="f" aria-label="Forgot your password?">?</a>')
            click_forgot_password(page.locator("#f").last)  # accessible name counts
            for t in ("Submit", "Sign In", "Create Account", "Forgot your username?", "Send", "Finish", "Confirm"):
                page.set_content(job + signin.format(t=t))
                with self.assertRaises(GuardError, msg=t):
                    click_forgot_password(page.locator("#f"))
            refused = {
                "no password field": '<input type="email"><button>Sign In</button><a href="#" id="f">Forgot your password?</a>',
                "no email field": '<input type="password"><button>Sign In</button><a href="#" id="f">Forgot your password?</a>',
                "no Sign In control": '<input type="email"><input type="password"><a href="#" id="f">Forgot your password?</a>',
                "two forgot links": signin.format(t="Forgot your password?") + '<a href="#">Reset your password</a>',
                "not a sign-in page": '<a href="#" id="f">Forgot your password?</a>',
            }
            for name, html in refused.items():
                page.set_content(job + html)
                with self.assertRaises(GuardError, msg=name):
                    click_forgot_password(page.locator("#f"))
            b.close()
        for text in ("Submit", "Send", "Finish", "Confirm"):  # everywhere else: refused exactly as before
            loc = mock.Mock()
            loc.inner_text.return_value = text
            with self.assertRaises(GuardError):
                safe_click(loc, "nav")
            loc.click.assert_not_called()


if __name__ == "__main__":
    unittest.main()
