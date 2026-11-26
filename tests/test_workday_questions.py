"""GM-style Application Questions (tests/fake_workday_questions.html): five click-dropdown Yes/No questions in
newer Workday wrappers (and one with no wrapper at all), answered strictly from profile.yaml form_answers; an
unknown question and an "I certify" box are left for you. Free: Claude is stubbed to "can't answer"."""
import json
import re
import tempfile
import unittest
from pathlib import Path

from autofill import engine
from test_workday_fake_page import P, run

FAKE = (Path(__file__).resolve().parent / "fake_workday_questions.html").as_uri()


def no_claude(*a, **k):
    return {}, 0.0  # Claude couldn't answer: the unknown question must be left for you


class ApplicationQuestions(unittest.TestCase):
    def test_five_yes_no_dropdowns_answered_unknown_left(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "wd_debug_test.jsonl"
            answers, notes, review, T, pills, pauses, out, asked, (S, T2) = run(
                FAKE, wait_answers=[False], read_js="[window.SAVED || {}, window.T]", debug_path=log, claude=no_claude)
            text = log.read_text(encoding="utf-8")
        rows = [json.loads(x) for x in text.splitlines()]
        self.assertEqual(S, {"eligible": "Yes", "sponsor": "No", "govt": "No", "influence": "No", "sms": "Yes",
                             "cdl": "Select One"})
        for q in ("eligible", "sponsor", "govt", "influence", "sms"):
            self.assertEqual(T2["picks"][q], 1, q)
        self.assertNotIn("cdl", T2["picks"])  # the unknown question is never answered
        self.assertEqual((T2["enters"], T2["typed"], T2["cert"]), (0, 0, 0))  # never typed, no Enter, no "I certify"
        self.assertFalse(review)  # the unknown required question stops it on this page
        # every answer is listed as a guess to double-check
        mine = [a for a in answers if a.get("value") in ("Yes", "No")]
        self.assertEqual(len(mine), 5)
        self.assertTrue(all(a["guess"] for a in mine))
        # one clear line for the unknown question, with a short label and the reason
        lines = [x for x in out.splitlines() if "left for you:" in x and "question not recognized" in x]
        self.assertEqual(len(lines), 1, out)
        self.assertLessEqual(len(re.search(r"'(.*)'", lines[0]).group(1)), 50)
        # debug: outcome lines with Yes/No labels, matched / clicked / shown, no question text
        outs = [r for r in rows if "dropdown_outcome" in r]
        self.assertEqual(len(outs), 5)
        for r in outs:
            self.assertEqual(r["options"], ["Yes", "No"])
            self.assertEqual((r["matched"], r["option_clicked"], r["field_shows_choice"]), (True, True, True))
            self.assertEqual(r["matched_entry"], "clear Yes/No")
        for words in ("legally eligible", "government official", "ability to influence", "text message", "driver"):
            self.assertNotIn(words, text)  # never the question text beyond a short field id

    def test_strict_yes_no_rule(self):
        q = lambda label, opts=("Yes", "No"), kind="select": {"label": label, "options": list(opts), "kind": kind}
        rule = engine.yes_no_rule
        self.assertEqual(rule(q("Are you legally authorized to work in the U.S.?"), P)[0], "Yes")
        self.assertEqual(rule(q("Will you require visa sponsorship?", ["Yes, I will", "No, I will not"]), P)[0],
                         "No, I will not")
        self.assertEqual(rule(q("Have you served as a public official in the past 5 years?"), P)[0], "No")
        self.assertEqual(rule(q("Did you have the ability to influence decisions related to the company?"), P)[0], "No")
        self.assertEqual(rule(q("Will you require sponsorship?", ["Maybe", "Depends"]), P),
                         (None, "no clear Yes/No option"))
        self.assertEqual(rule(q("Will you require sponsorship?", ["Yes", "No", "No - not now"]), P),
                         (None, "no clear Yes/No option"))  # two "No" options: not clear, left for you
        self.assertEqual(rule(q("Will you require sponsorship?", []), P), (None, "the list didn't open"))
        self.assertIsNone(rule(q("Why are you interested in this position?", (), "textarea"), P))
        self.assertIsNone(rule(q("Are you interested in this position?"), P))  # "in this position" alone: not ours


if __name__ == "__main__":
    unittest.main()
