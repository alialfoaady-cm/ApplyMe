"""Awkward "select all that apply" checkboxes (tests/fake_workday_checkboxes.html): a tiny square over a hidden input,
a label-only target, a box under an invisible overlay, a box the page unticks after 0.5 s, a combined "C, C#, C++"
label and "None of the above". Plus the skills list from profile.yaml (tiers, aliases, text answers)."""
import copy
import json
import tempfile
import unittest
from pathlib import Path

from autofill import engine, skills
from test_workday_fake_page import P, run

FAKE = (Path(__file__).resolve().parent / "fake_workday_checkboxes.html").as_uri()
SK = copy.deepcopy(P)
SK["skills"] = {"confirmed": {"languages": ["Python", "C++", "JavaScript", "HTML"],
                              "spoken_languages": ["English (fluent)", "Arabic (fluent)"]},
                "built": {"languages": ["SQL"], "tools": ["SQLite", "Not A Real Tool"]},
                "in_progress": {"tools": ["Discord bot development"]}}
READ = "[window.SAVED || {}, window.T]"


def no_claude(*a, **k):
    return {}, 0.0


def q(label, opts, kind="multi"):
    return {"label": label, "options": list(opts), "kind": kind}


class SkillsList(unittest.TestCase):
    def test_tiers_aliases_and_what_is_never_claimed(self):
        langs = q("Which of the following programming languages do you have experience with?",
                  ["Python", "C, C#, C++", "Java/JavaScript", "HQL/SQL", "JS", "R", "Postgres", "PostgreSQL", "MariaDB",
                   "Oracle", "Spark", "Scala", "Kotlin", "SpringBoot", "Node", "Node.js", "C", "None of the above"])
        picked, note = engine.skills_rule(langs, SK)
        self.assertEqual(picked, ["Python", "C, C#, C++", "Java/JavaScript", "HQL/SQL", "JS"])
        self.assertNotIn("IN-PROGRESS", note)
        # in-progress: only when a box names it, and flagged for double-check
        tools = q("Which of these tools have you used?", ["Docker", "Discord bot development", "Discord", "SQLite"])
        picked, note = engine.skills_rule(tools, SK)
        self.assertEqual(picked, ["Discord bot development", "SQLite"])
        self.assertIn("IN-PROGRESS skill claimed (not finished, double-check): Discord bot development", note)
        # a built skill this repo doesn't show is dropped
        self.assertEqual(skills.dropped(SK), ["Not A Real Tool"])
        self.assertIsNone(skills.match("Not A Real Tool", skills.my_keys(SK)))
        fw = q("Which frameworks have you used?", ["Django", "Spring Boot", "None of the above"])
        self.assertEqual(engine.skills_rule(fw, SK)[0], ["None of the above"])
        self.assertEqual(engine.skills_rule(fw, P)[1], "no skills list in profile.yaml yet")

    def test_text_questions_list_confirmed_and_built_only(self):
        t = lambda label: engine.skills_rule(q(label, [], "textarea"), SK)
        self.assertEqual(t("Please list the programming languages you know.")[0], "Python, C++, JavaScript, HTML, SQL")
        self.assertEqual(t("Which languages do you speak?")[0], "English (fluent), Arabic (fluent)")
        self.assertEqual(t("Do you speak any languages other than English? Please list them.")[0], "Arabic (fluent)")
        self.assertEqual(t("Which tools have you used?")[0], "SQLite")  # never the in-progress one in text
        for other in ("How many years of Python experience do you have?", "What tools do you use to find jobs?",
                      "Describe a project where you used programming languages"):
            self.assertIsNone(t(other), other)

    def test_profile_example_and_real_profile_layout(self):
        real = Path(__file__).resolve().parent.parent / "profile.yaml"
        if real.exists():  # Ali's list: every built skill is used in this repo
            import yaml
            self.assertEqual(skills.dropped(yaml.safe_load(real.read_text(encoding="utf-8"))), [])


class AwkwardCheckboxes(unittest.TestCase):
    def test_every_kind_of_box_is_ticked_and_verified(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "wd_debug_test.jsonl"
            answers, notes, review, T, pills, pauses, out, asked, (S, T2) = run(
                FAKE, profile=SK, read_js=READ, debug_path=log, claude=no_claude)
            rows = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
        self.assertTrue(review, notes)
        self.assertEqual(S["lang"], ["Python", "C, C#, C++", "Java/JavaScript", "HQL/SQL", "HTML"])
        self.assertEqual(S["tools"], ["Discord bot development"])
        self.assertEqual(S["fw"], ["None of the above"])
        self.assertEqual(S["progLangs"], "Python, C++, JavaScript, HTML, SQL")
        self.assertEqual(S["spoken"], "English (fluent), Arabic (fluent)")
        # nothing else touched: no Clear button, no Submit, no Enter, no typing or Space outside the right places
        self.assertEqual({k: T2[k] for k in ("other", "submit", "enters", "typed", "badSpace", "cert")},
                         {"other": 0, "submit": 0, "enters": 0, "typed": 0, "badSpace": 0, "cert": 0})
        boxes = {r["checkbox"]: r for r in rows if "checkbox" in r}
        self.assertEqual(boxes["Python"]["way"], "square")
        self.assertEqual(boxes["C, C#, C++"]["way"], "label")
        self.assertEqual(boxes["Java/JavaScript"]["way"], "label")
        self.assertEqual(boxes["HQL/SQL"]["way"], "space")
        self.assertEqual((boxes["HTML"]["way"], boxes["HTML"]["tries"], boxes["HTML"]["page_unticked_it"]),
                         ("label", 2, True))
        self.assertTrue(all(r["checked"] for r in boxes.values()))
        groups = [r for r in rows if "checkbox_group" in r]
        self.assertTrue(groups and all(r["verified"] for r in groups))
        # the in-progress skill is in the double-check box
        tools = next(a for a in answers if a["label"].startswith("Which of these tools"))
        self.assertTrue(tools["guess"])
        self.assertIn("IN-PROGRESS", tools["note"])
        left = [x for x in out.splitlines() if "left for you" in x]
        self.assertEqual(len(left), 1, out)
        self.assertIn("I certify", left[0])  # the certification box is never ticked: it stays yours

    def test_box_the_page_keeps_unticking_is_left_for_you(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "wd_debug_test.jsonl"
            answers, notes, review, T, pills, pauses, out, asked, (S, T2) = run(
                FAKE + "#stubborn", profile=SK, read_js=READ, debug_path=log, claude=no_claude, wait_answers=[False])
            rows = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
        html = next(r for r in rows if r.get("checkbox") == "HTML")
        self.assertEqual((html["checked"], html["tries"], html["page_unticked_it"]), (False, 2, True))
        lines = [x for x in out.splitlines() if "left for you" in x and "programming languages" in x]
        self.assertEqual(len(lines), 1, out)  # one line per unverified box, no second line for the group
        self.assertIn("box 'HTML' didn't stay checked: the page unticked it again", lines[0])
        self.assertTrue(all(r["checked"] for r in rows if r.get("checkbox") in ("Python", "HQL/SQL", "C, C#, C++")))
        self.assertEqual((T2["submit"], T2["enters"], T2["badSpace"], T2["cert"]), (0, 0, 0, 0))


if __name__ == "__main__":
    unittest.main()
