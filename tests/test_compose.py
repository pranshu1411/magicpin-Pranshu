from copy import deepcopy
import unittest

from bot import compose, instant, make_plan
from fixtures import APRIL, NOVEMBER, seed


class ComposerTests(unittest.TestCase):
    def setUp(self):
        self.categories, merchants, customers, self.triggers = seed()
        self.merchants = {m["merchant_id"]: m for m in merchants}
        self.customers = {c["customer_id"]: c for c in customers}

    def inputs(self, ordinal):
        trigger = self.triggers[ordinal - 1]
        merchant = self.merchants[trigger["merchant_id"]]
        return self.categories[merchant["category_slug"]], merchant, trigger, self.customers.get(trigger["customer_id"])

    def test_all_seed_families_have_grounded_copy(self):
        for ordinal, row in enumerate(self.triggers, 1):
            with self.subTest(kind=row["kind"], ordinal=ordinal):
                message = compose(*self.inputs(ordinal))
                self.assertTrue(message["body"], message["rationale"])
                self.assertEqual(message, compose(*deepcopy(self.inputs(ordinal))))
                self.assertNotIn("http", message["body"])

    def test_research_uses_latest_referenced_item(self):
        category, merchant, trigger, _ = self.inputs(1)
        original = compose(category, merchant, trigger)
        self.assertIn("2,100", original["body"])
        self.assertIn("124", original["body"])
        category["digest"][0] = {"id": trigger["payload"]["top_item_id"], "kind": "research",
                                 "title": "Peer review of recall scheduling", "source": "Injected digest, p.5"}
        updated = compose(category, merchant, trigger)
        self.assertIn("Injected digest, p.5", updated["body"])
        self.assertNotIn("2,100", updated["body"])

    def test_recall_respects_chronology_ownership_consent_and_iso_slot(self):
        category, merchant, trigger, customer = self.inputs(3)
        self.assertIsNone(make_plan(category, merchant, trigger, customer, instant(APRIL))[0])
        plan, _ = make_plan(category, merchant, trigger, customer, instant(NOVEMBER))
        self.assertIn("Thu 5 Nov", plan.body)
        self.assertIn("Fri 6 Nov", plan.body)
        self.assertNotIn("complimentary", plan.body)
        customer["merchant_id"] = "other_merchant"
        self.assertFalse(compose(category, merchant, trigger, customer)["body"])
        customer["merchant_id"] = merchant["merchant_id"]
        customer["consent"]["scope"] = ["promotional_offers"]
        self.assertIn("consent", compose(category, merchant, trigger, customer)["rationale"])

    def test_placeholder_performance_resolves_from_latest_snapshot(self):
        category, merchant, trigger, _ = self.inputs(4)
        trigger["payload"] = {"placeholder": True}
        self.assertIn("50%", compose(category, merchant, trigger)["body"])
        merchant["performance"]["delta_7d"] = {"calls_pct": -0.17}
        self.assertIn("17%", compose(category, merchant, trigger)["body"])

    def test_missing_digest_reference_is_not_substituted(self):
        category, merchant, trigger, _ = self.inputs(1)
        trigger["payload"]["top_item_id"] = "missing"
        self.assertFalse(compose(category, merchant, trigger)["body"])

    def test_non_applicable_or_unverified_facts_are_not_invented(self):
        self.assertNotIn("BOGO", compose(*self.inputs(10))["body"])
        self.assertNotIn("22", compose(*self.inputs(18))["body"])
        body = compose(*self.inputs(19))["body"]
        self.assertNotIn("1,420", body)
        self.assertNotIn("saved address", body)

    def test_documented_external_families_outside_the_seed_set(self):
        category, merchant, trigger, _ = self.inputs(10)
        for kind, payload, anchor in (
            ("weather_heatwave", {"city": "Delhi", "temp_c": 42}, "42°C"),
            ("local_news_event", {"city": "Delhi", "headline": "Local access road closes"}, "access road"),
            ("category_trend_movement", {"query": "weekday thali", "delta_yoy": 0.34}, "34%"),
        ):
            with self.subTest(kind=kind):
                trigger = {**trigger, "kind": kind, "payload": payload}
                self.assertIn(anchor, compose(category, merchant, trigger)["body"])

    def test_customer_appointment_reminder_uses_simulated_local_date(self):
        category, merchant, trigger, customer = self.inputs(3)
        trigger = {**trigger, "kind": "appointment_tomorrow",
                   "payload": {"appointment_at": "2026-11-05T18:00:00+05:30"}}
        plan, _ = make_plan(category, merchant, trigger, customer, instant(NOVEMBER))
        self.assertIn("Thu 5 Nov", plan.body)
        self.assertIsNone(make_plan(category, merchant, trigger, customer, instant(APRIL))[0])


if __name__ == "__main__":
    unittest.main()
