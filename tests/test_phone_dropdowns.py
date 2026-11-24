"""Phone rules, strict dropdown matching (no more 'closest' Albania), and the per-field retry cap."""
import sqlite3
import unittest
from pathlib import Path
from unittest import mock

import yaml

import db
from autofill import engine, workday

HERE = Path(__file__).resolve().parent.parent
P = yaml.safe_load(open(HERE / ("profile.yaml" if (HERE / "profile.yaml").exists() else "profile.example.yaml"),
                        encoding="utf-8"))
P.pop("emergency_contact", None)
COUNTRIES = ["Albania (+355)", "American Samoa (+1)", "Canada (+1)", "United States Minor Outlying Islands (+1)",
             "United States of America (+1)", "Virgin Islands, U.S. (+1)"]


def q(label, options=(), kind=None):
    return {"key": "k", "label": label, "options": list(options), "kind": kind or ("select" if options else "text"),
            "required": True}


class PhoneRules(unittest.TestCase):
    def test_country_code_is_only_ever_the_us(self):
        self.assertEqual(engine.phone_rule(q("Country / Territory Phone Code"), P)[1], "United States of America (+1)")
        self.assertEqual(engine.phone_rule(q("Country / Territory Phone Code", COUNTRIES), P)[1],
                         "United States of America (+1)")
        r = engine.phone_rule(q("Country Phone Code", ["Albania (+355)", "Canada (+1)"]), P)
        self.assertEqual((r[0], r[1]), ("ask", None))
        self.assertEqual(workday._choose("United States of America (+1)", COUNTRIES, q("Country Phone Code"))[0],
                         "United States of America (+1)")
        self.assertIsNone(workday._choose("(313) 555-0100", COUNTRIES, q("Country Phone Code"))[0])
        self.assertEqual(workday._choose("United States", COUNTRIES)[0], "United States of America (+1)")
        self.assertEqual(workday._choose("Canada", ["Canada (+1)", "United States of America (+1)"])[0], "Canada (+1)")

    def test_device_type_extension_and_extra_phones(self):
        self.assertEqual(engine.phone_rule(q("Phone Device Type", ["Home", "Mobile", "Work", "Fax"]), P)[1], "Mobile")
        self.assertEqual(engine.phone_rule(q("Phone Type", ["Cell", "Landline"]), P)[1], "Cell")
        self.assertEqual(engine.phone_rule(q("Phone Device Type", ["Home", "Work"]), P)[0], "ask")
        self.assertEqual(engine.phone_rule(q("Phone Extension"), P)[0], "blank")
        for label in ("Phone Number", "Alternate Phone Number", "Secondary Phone", "Emergency Contact Phone",
                      "Mobile Phone"):
            self.assertEqual(engine.phone_rule(q(label), P)[1], P["phone"], label)
        self.assertIsNone(engine.phone_rule(q("Do you have a mobile phone?", ["Yes", "No"]), P))

    def test_emergency_contact_only_from_profile(self):
        self.assertEqual(engine.phone_rule(q("Emergency Contact Name"), P)[0], "ask")
        self.assertEqual(engine.phone_rule(q("Emergency Contact Relationship"), P)[0], "ask")
        p2 = dict(P, emergency_contact={"name": "Sam Example", "relationship": "Parent"})
        self.assertEqual(engine.phone_rule(q("Emergency Contact Name"), p2)[1], "Sam Example")
        self.assertEqual(engine.phone_rule(q("Emergency Contact Relationship", ["Parent", "Sibling"]), p2)[1], "Parent")

    def test_plan_end_to_end(self):
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        con.executescript(db.SCHEMA)
        qs = [dict(q("Country / Territory Phone Code", kind="combo"), key="a"),
              dict(q("Phone Device Type", ["Home", "Mobile"]), key="b"),
              dict(q("Phone Number"), key="c"), dict(q("Phone Extension"), key="d"),
              dict(q("Emergency Contact Name"), key="e")]
        with mock.patch("rank.load_profile", return_value=P):
            out, cost = engine.plan(con, {}, HERE, qs, {"id": 1, "company_id": 1}, "", lambda *a: None,
                                    use_claude=False)
        got = {a["key"]: (a["value"], a["ask"]) for a in out}
        self.assertEqual(got["a"], ("United States of America (+1)", False))
        self.assertEqual(got["b"], ("Mobile", False))
        self.assertEqual(got["c"], (P["phone"], False))
        self.assertEqual(got["d"], (None, False))
        self.assertEqual(got["e"], (None, True))
        self.assertEqual(cost, 0.0)


class StrictDropdowns(unittest.TestCase):
    def test_no_loose_closest(self):
        self.assertEqual(engine.pick_option("(313) 555-0100", COUNTRIES), (None, False))
        self.assertEqual(engine.pick_option("United States", ["United States Minor Outlying Islands",
                                                              "United States of America"])[0], "United States of America")
        self.assertEqual(engine.pick_option("Online job board", ["Job Board", "Social Media"]), ("Job Board", False))
        self.assertEqual(engine.pick_option("Bachelor's", ["Associate", "Bachelor of Science"])[0], "Bachelor of Science")
        self.assertIsNone(engine.pick_option("Online job board", ["Career Fair", "Referral"])[0])

    def test_country_and_state(self):
        countries = ["Canada", "United States Minor Outlying Islands", "United States of America"]
        self.assertEqual(engine.profile_answer(q("Country / Territory", countries), P)[0], "United States of America")
        self.assertIsNone(engine.profile_answer(q("Country", ["Canada", "Mexico"]), P))
        self.assertEqual(engine.profile_answer(q("State", ["Michigan", "Minnesota"]), P)[0], "Michigan")
        self.assertEqual(engine.profile_answer(q("State", ["MI", "MN"]), P)[0], "MI")
        self.assertIsNone(engine.profile_answer(q("State", ["Ohio", "Indiana"]), P))


class FieldRetryCap(unittest.TestCase):
    def test_two_tries_then_hands_off(self):
        import io
        from contextlib import redirect_stdout
        calls, mem = [], {"tries": {}, "actions": {}, "gave_up": set(), "uploaded": set()}
        q, a = {"key": "formField-x#1", "label": "X", "kind": "text"}, {"value": "secret-ish value"}
        fake_box = mock.Mock()
        fake_box.count.return_value = 1
        out = io.StringIO()
        with mock.patch.object(workday, "fill", side_effect=lambda *x: calls.append(1)), \
                mock.patch.object(workday, "has_value", return_value=False), \
                mock.patch.object(workday, "box", return_value=fake_box), redirect_stdout(out):
            workday._try_field(mock.Mock(), q, a, mem, None, [])
            workday._try_field(mock.Mock(), q, a, mem, None, [])  # a later pass: never touched again
        self.assertEqual(len(calls), 2)
        self.assertIn(q["key"], mem["gave_up"])
        self.assertTrue(a["ask"])
        self.assertNotIn("secret-ish value", out.getvalue())  # terminal shows the label and reason only

    def test_same_action_three_times_stops(self):
        mem, q = {"actions": {}}, {"key": "formField-source#1"}
        for _ in range(workday.MAX_SAME_ACTION):
            workday._act(mem, q, "open")
        with self.assertRaises(workday.LoopGuard):
            workday._act(mem, q, "open")


if __name__ == "__main__":
    unittest.main()
