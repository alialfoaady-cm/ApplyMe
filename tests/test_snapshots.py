"""Failure snapshots + TASK_DRAFT.md (autofill/snapshots.py): a stopped run saves reports/snapshots/<role>_<page>_<time>/
with screenshot.png, fields.json (labels and control types, never values), debug_tail.jsonl and left_for_you.txt;
a page showing a password is never photographed; TASK_DRAFT.md is written and TASK.md is never touched; old folders
are deleted after 14 days. Everything goes to a temporary folder here, never the real reports/."""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import budget
from autofill import snapshots
from test_workday_fake_page import P, run

FLOW = (Path(__file__).resolve().parent / "fake_workday_flow.html").as_uri()
NO_CLAUDE = dict(claude=lambda *a, **k: ({}, 0.0))
REAL_TASK = Path(__file__).resolve().parent.parent / "Task.md.txt"


class StoppedRun(unittest.TestCase):
    def test_failed_field_makes_a_snapshot_and_a_draft(self):
        real_before = REAL_TASK.stat().st_mtime if REAL_TASK.exists() else None
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "TASK.md").write_text("# TASK: my own task\n", encoding="utf-8")
            log = root / "wd_debug_test.jsonl"
            answers, notes, review, T, pills, pauses, out, asked = run(
                FLOW + "#missing", auto=True, wait_answers=[False], snap_root=root, debug_path=log, **NO_CLAUDE)
            self.assertFalse(review)
            folders = list((root / "reports" / "snapshots").iterdir())
            self.assertEqual(len(folders), 1, folders)  # one stop, one snapshot
            f = folders[0]
            self.assertTrue(f.name.startswith("9_current-step-1-of-6-My-Information_"), f.name)
            names = {x.name for x in f.iterdir()}
            self.assertEqual(names, {"screenshot.png", "fields.json", "debug_tail.jsonl", "left_for_you.txt"})
            self.assertGreater((f / "screenshot.png").stat().st_size, 1000)
            fields = json.loads((f / "fields.json").read_text(encoding="utf-8"))
            self.assertEqual({x["label"] for x in fields}, {"First Name", "Last Name", "Employee Badge Number"})
            self.assertTrue(all(set(x) == {"label", "field_id", "control", "required", "filled"} for x in fields))
            left = (f / "left_for_you.txt").read_text(encoding="utf-8")
            self.assertIn("stopped: 1 required field(s)", left)
            self.assertIn("left for you: 'Employee Badge Number'", left)
            tail = (f / "debug_tail.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertTrue(0 < len(tail) <= 30)
            self.assertEqual(json.loads(tail[0])["step"], "current step 1 of 6 My Information")
            # no value text anywhere in what was saved
            saved = "".join(x.read_text(encoding="utf-8") for x in f.iterdir() if x.suffix != ".png")
            draft = (root / "TASK_DRAFT.md").read_text(encoding="utf-8")
            for value in (P["name"]["first"], P["name"]["last"], P.get("email") or "@@", str(P.get("phone") or "@@")):
                self.assertNotIn(value, saved)
                self.assertNotIn(value, draft)
            # the draft: in Ali's TASK.md style, per failed field; TASK.md untouched
            self.assertIn("Diagnose first, change nothing", draft)
            self.assertIn("'Employee Badge Number' - control: text", draft)
            self.assertIn("probable cause: no rule or form_answers entry matches this wording", draft)
            self.assertIn("Don't edit autofill/guard.py", draft)
            self.assertIn(f"reports\\snapshots\\{f.name}", draft)
            self.assertEqual((root / "TASK.md").read_text(encoding="utf-8"), "# TASK: my own task\n")
            self.assertIn('"snapshot"', log.read_text(encoding="utf-8"))
        self.assertEqual(REAL_TASK.stat().st_mtime if REAL_TASK.exists() else None, real_before)
        self.assertIn("snapshot saved:", out)
        self.assertEqual(T["submit"], 0)

    def test_run_that_reaches_review_makes_no_snapshot(self):
        with tempfile.TemporaryDirectory() as d:
            answers, notes, review, T, pills, pauses, out, asked = run(FLOW, auto=True, snap_root=d, **NO_CLAUDE)
            self.assertTrue(review)
            self.assertFalse((Path(d) / "reports" / "snapshots").exists())
            self.assertFalse((Path(d) / "TASK_DRAFT.md").exists())


class NeverPhotographSecrets(unittest.TestCase):
    PAGES = {
        "a password is shown in plain text": '<label>Password <input type="text" name="password" value="Sh0wn-Pass-91"></label>',
        "a password box on the page has a value": '<input type="password" value="Hidden-Pass-91">',
        "the page shows a saved secret": '<p>Your app password is abcdwxyzefghijkl</p>',
    }

    def test_pages_with_passwords_are_skipped(self):
        from playwright.sync_api import sync_playwright
        with tempfile.TemporaryDirectory() as d, sync_playwright() as pw, \
                mock.patch.object(snapshots, "base", lambda here: (Path(d) / "snaps", Path(d) / "TASK_DRAFT.md")), \
                mock.patch.object(budget, "SECRETS", {"abcdwxyzefghijkl"}):
            b = pw.chromium.launch(channel="chrome", headless=True)
            page = b.new_page()
            log = Path(d) / "log.jsonl"
            for why, html in self.PAGES.items():
                page.set_content(html)
                f = snapshots.save(Path(d), 9, "Sign In", "test", page, [], [], [], str(log))
                self.assertFalse((f / "screenshot.png").exists(), why)
                self.assertEqual((f / "skipped.txt").read_text(encoding="utf-8").strip(), f"screenshot skipped: {why}")
            page.set_content('<input type="password" value=""><p>Sign in</p>')  # an EMPTY password box is fine
            f = snapshots.save(Path(d), 9, "Sign In", "test", page, [], [], [], str(log))
            self.assertTrue((f / "screenshot.png").exists())
            b.close()
            rows = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
            self.assertEqual([r["screenshot"] for r in rows], [False, False, False, True])
            self.assertTrue(all("Sh0wn" not in json.dumps(r) and "Hidden-Pass" not in json.dumps(r) for r in rows))


class Housekeeping(unittest.TestCase):
    def test_old_snapshots_are_deleted_after_14_days(self):
        with tempfile.TemporaryDirectory() as d:
            snaps = Path(d) / "snaps"
            old, new = snaps / "1_old", snaps / "2_new"
            old.mkdir(parents=True)
            new.mkdir()
            past = time.time() - 15 * 86400
            os.utime(old, (past, past))
            self.assertEqual(snapshots.cleanup(snaps), 1)
            self.assertEqual([x.name for x in snaps.iterdir()], ["2_new"])

    def test_guard_fix_is_flagged_for_ali_to_approve(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(snapshots, "base", lambda here: (Path(d) / "snaps", Path(d) / "TASK_DRAFT.md")):
            path = snapshots.write_draft(Path(d), {"id": 9, "company_name": "Fake Co"}, [
                {"page": "Application Questions", "folder": "9_x", "reason": "a field was left for you",
                 "fields": [{"label": "Restricted Party Screening", "kind": "checkbox", "expected": "consent",
                             "reason": "guard: refused to tick it"}]}])
            text = path.read_text(encoding="utf-8")
            self.assertEqual(path.name, "TASK_DRAFT.md")
            self.assertIn("can only be fixed by changing autofill/guard.py", text)
            self.assertIn("approve it there", text)

    def test_snapshots_are_git_ignored(self):
        import subprocess
        root = Path(__file__).resolve().parent.parent
        r = subprocess.run(["git", "check-ignore", "reports/snapshots/x/screenshot.png", "TASK_DRAFT.md"], cwd=root,
                           capture_output=True, text=True)
        self.assertEqual(r.stdout.split(), ["reports/snapshots/x/screenshot.png", "TASK_DRAFT.md"])


if __name__ == "__main__":
    unittest.main()
