"""Click dropdowns that are hard to open (tests/fake_workday_dropdowns.html): one opens only from its click layer,
one only with Space/ArrowDown, one never opens. The list must really open before an option is picked, each way
of opening is logged (names only), and Enter stays refused outside dropdown search boxes."""
import json
import tempfile
import unittest
from pathlib import Path

from autofill.guard import GuardError, press_dropdown_key, search_enter
from test_workday_fake_page import run

FAKE = (Path(__file__).resolve().parent / "fake_workday_dropdowns.html").as_uri()


def run_with_log(hash_="", wait_answers=()):
    with tempfile.TemporaryDirectory() as d:
        log = Path(d) / "wd_debug_test.jsonl"
        res = run(FAKE + hash_, wait_answers=wait_answers, read_js="[window.SAVED || {}, window.T]", debug_path=log)
        rows = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
    return res, [r for r in rows if "open_dropdown" in r]


class HardDropdowns(unittest.TestCase):
    def test_each_dropdown_opens_its_own_way_and_gets_picked(self):
        (answers, notes, review, T, pills, pauses, out, asked, (S, T2)), rows = run_with_log()
        self.assertTrue(review, notes)
        self.assertEqual(S, {"degree": "Bachelor's Degree", "phoneType": "Mobile", "state": "Michigan",
                             "country": "United States of America"})
        self.assertTrue(set(T2["opens"]["degree"]) == {"layer"})  # only its click layer opens it
        self.assertTrue(set(T2["opens"]["phoneType"]) <= {" ", "ArrowDown"})  # only Space / ArrowDown opens it
        self.assertEqual(T2["header"], 0)  # the header's click layer is never used
        self.assertEqual(T2["enters"], 0)  # never Enter
        for aid in ("degree", "phoneType", "state", "country"):
            self.assertEqual(T2["picks"][aid], 1)
        # the debug file says which way worked, with the control's names (never values)
        worked = {r["field"]: r["worked"] for r in rows if r["worked"]}
        self.assertEqual(worked["formField-degree"], "click-layer")
        self.assertEqual(worked["formField-phoneType"], "space")
        self.assertEqual(worked["formField-state"], "click")
        ctl = next(r["control"] for r in rows if r["field"] == "formField-degree")
        self.assertEqual((ctl["tag"], ctl["haspopup"], ctl["layer"]), ("button", "listbox", True))
        keys = next(r for r in rows if r["field"] == "formField-phoneType")["tries"]
        self.assertEqual([t["way"] for t in keys], ["click", "mouse-centre", "space"])  # in order, stops when open
        self.assertEqual([t["result"] for t in keys], ["no list", "no list", "opened (listbox in the field)"])
        self.assertNotIn("Bachelor's Degree", json.dumps(rows))  # no values in the open log

    def test_outcome_after_opening_is_logged(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "wd_debug_test.jsonl"
            run(FAKE, debug_path=log)
            rows = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
        out = {r["field"]: r for r in rows if "dropdown_outcome" in r}
        deg = out["formField-degree"]
        self.assertEqual(deg["options_shown"], 6)
        self.assertEqual(deg["options"][0], "High School Diploma")  # Workday's own list: fine to log
        self.assertEqual((deg["matched"], deg["matched_entry"]), (True, "degree_accept: Bachelor's Degree"))
        self.assertEqual((deg["option_clicked"], deg["field_shows_choice"], deg["problem"]), (True, True, None))
        self.assertEqual(out["formField-country"]["matched_entry"], "United States option")
        self.assertEqual(out["formField-state"]["matched_entry"], "exact match")

    def outcome_run(self, hash_, wait_answers=()):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "wd_debug_test.jsonl"
            res = run(FAKE + hash_, wait_answers=wait_answers, read_js="[window.SAVED || {}, window.T]", debug_path=log)
            rows = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
        return res, {r["field"]: r for r in rows if "dropdown_outcome" in r}

    def test_chip_from_an_earlier_field_is_never_read_as_a_degree_option(self):
        (answers, notes, review, T, pills, pauses, out, asked, (S, T2)), out_rows = self.outcome_run("#chip")
        self.assertTrue(review, notes)
        self.assertEqual(S["degree"], "Bachelor's Degree")
        deg = out_rows["formField-degree"]
        self.assertEqual(deg["options_from"], "listbox via aria-controls")  # Degree's own linked list
        self.assertEqual((deg["chips_ignored"], deg["chips_ignored_count"]), (True, 1))
        self.assertEqual(deg["options_shown"], 6)
        self.assertNotIn("University of Michigan-Riverton", deg["options"])
        self.assertEqual(T2["chipClicks"], 0)
        self.assertEqual(out_rows["formField-state"]["options_from"], "listbox in the field")

    def test_list_that_loads_late_is_still_picked_up(self):
        (answers, notes, review, T, pills, pauses, out, asked, (S, T2)), out_rows = self.outcome_run("#chip-late")
        self.assertTrue(review, notes)
        self.assertEqual(S["degree"], "Bachelor's Degree")
        deg = out_rows["formField-degree"]
        self.assertEqual(deg["options_shown"], 6)  # the real options, not "Loading…"
        self.assertNotIn("Loading…", deg["options"])
        self.assertEqual(set(T2["opens"]["degree"]), {"layer"})  # opened by the first way, just slowly

    def test_chip_only_page_leaves_degree_for_you(self):
        (answers, notes, review, T, pills, pauses, out, asked, (S, T2)), out_rows = self.outcome_run("#chiponly", [False])
        self.assertFalse(review)
        self.assertEqual(S.get("degree", "Select One"), "Select One")
        self.assertEqual(T2["chipClicks"], 0)  # never chose from the chip
        deg = out_rows["formField-degree"]
        self.assertEqual((deg["options_shown"], deg["problem"]), (0, "the list didn't open"))
        self.assertEqual((deg["chips_ignored"], deg["chips_ignored_count"]), (True, 1))
        self.assertIn("left for you: 'Degree' (the list didn't open)", out)

    def test_which_dropdowns_may_log_option_labels(self):
        from autofill.workday import _may_log_options
        for label in ("Degree", "Field of Study", "State", "Country / Territory", "Phone Device Type",
                      "How Did You Hear About Us?", "Country Phone Code"):
            self.assertTrue(_may_log_options({"label": label}), label)
        for label in ("First Name", "Address Line 1", "Email Address", "Phone Number", "Start Date", "City",
                      "Postal Code", "Why do you want to work here?", "Emergency Contact Name"):
            self.assertFalse(_may_log_options({"label": label}), label)

    def test_list_that_never_opens_is_left_for_you(self):
        (answers, notes, review, T, pills, pauses, out, asked, (S, T2)), rows = run_with_log("#dead", [False])
        self.assertFalse(review)
        self.assertNotIn("country", T2["opens"])
        a = next(a for a in answers if a["label"] == "Country")
        self.assertTrue(a["ask"])
        self.assertIn("the list didn't open", a["note"])
        r = [r for r in rows if r["field"] == "formField-country"]
        self.assertTrue(r and all(x["worked"] is None for x in r))
        self.assertEqual([t["way"] for t in r[-1]["tries"]],
                         ["click", "mouse-centre", "space", "arrow-down", "forced-click"])
        self.assertEqual(T2["enters"], 0)
        # one clear line at the end of the page, with the reason
        self.assertEqual(out.count("left for you: 'Country' (the list didn't open)"), 1)


class KeyGuard(unittest.TestCase):
    HTML = """
    <div data-automation-id="formField-lastName"><input id="t" type="text"></div>
    <button id="dd" type="button" aria-haspopup="listbox">Select One</button>
    <button id="plain" type="button">Save and Continue</button>
    <form><button id="sub" aria-haspopup="listbox">Select One</button></form>
    <button id="submit" type="button" aria-haspopup="listbox">Submit</button>
    <script>window.K = []; document.addEventListener('keydown', e => K.push(e.key), true);</script>
    """

    def test_space_arrow_only_on_dropdown_buttons_and_enter_never(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            b = pw.chromium.launch(channel="chrome", headless=True)
            page = b.new_page()
            page.set_content(self.HTML)
            for sel, key in (("#t", "Space"), ("#t", "ArrowDown"),   # a normal text field
                             ("#plain", "Space"),                     # a button that isn't a dropdown
                             ("#sub", "Space"),                       # a dropdown that would submit a form
                             ("#submit", "ArrowDown"),                # anything that says Submit
                             ("#dd", "Enter")):                       # Enter, even on a dropdown
                page.focus(sel)
                with self.assertRaises(GuardError, msg=f"{sel} {key}"):
                    press_dropdown_key(page.locator(sel), key)
            page.focus("#t")
            with self.assertRaises(GuardError):  # Enter in a normal text field: still refused
                search_enter(page, page.locator("#t"))
            self.assertEqual(page.evaluate("K"), [])  # no key reached the page
            page.focus("#dd")
            press_dropdown_key(page.locator("#dd"), "ArrowDown")  # allowed: a focused dropdown button
            self.assertEqual(page.evaluate("K"), ["ArrowDown"])
            b.close()


if __name__ == "__main__":
    unittest.main()
