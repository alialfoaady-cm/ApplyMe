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


if __name__ == "__main__":
    unittest.main()
