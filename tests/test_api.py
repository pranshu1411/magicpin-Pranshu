import asyncio
from copy import deepcopy
from datetime import timedelta
import os
import random
import unittest
from unittest.mock import patch

import httpx

from bot import instant
from dataset import generate_dataset as generator
from fixtures import APRIL, NOVEMBER, seed
from vera.api import create_app
from vera.wording import Wording


class ApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.categories, self.merchants, self.customers, self.triggers = seed()
        with patch.dict(os.environ, {"VERA_LLM_MODEL": "", "OPENAI_API_KEY": "", "DATABASE_URL": ""}):
            app = create_app()
        self.app = app
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ))

    async def push(self, scope, payload, version=1, **extra):
        key = {"category": "slug", "merchant": "merchant_id", "trigger": "id", "customer": "customer_id"}[scope]
        return await self.client.post("/v1/context", json={
            "scope": scope, "context_id": payload[key], "version": version, "payload": payload, **extra
        })

    async def load(self, ordinal):
        trigger = self.triggers[ordinal - 1]
        merchant = next(m for m in self.merchants if m["merchant_id"] == trigger["merchant_id"])
        await self.push("category", self.categories[merchant["category_slug"]])
        await self.push("merchant", merchant)
        self.assertEqual((await self.push("trigger", trigger)).status_code, 200)
        if trigger["customer_id"]:
            customer = next(c for c in self.customers if c["customer_id"] == trigger["customer_id"])
            await self.push("customer", customer)
        return trigger

    async def tick(self, *triggers, now=APRIL):
        response = await self.client.post("/v1/tick", json={"now": now, "available_triggers": triggers})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["actions"]

    async def reply(self, conv, message, turn=2, now=APRIL, **extra):
        received = (instant(now) + timedelta(minutes=turn)).isoformat()
        response = await self.client.post("/v1/reply", json={
            "conversation_id": conv, "from_role": "merchant", "message": message,
            "received_at": received, "turn_number": turn, **extra
        })
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def test_full_warmup_metadata_and_teardown(self):
        rng = random.Random(generator.SEED)
        merchants = generator.expand_merchants(self.merchants, rng)
        customers = generator.expand_customers(self.customers, merchants, rng)
        self.assertEqual((await self.client.get("/v1/healthz")).json()["contexts_loaded"],
                         dict(category=0, merchant=0, customer=0, trigger=0))
        for scope, payloads in (("category", self.categories.values()), ("merchant", merchants), ("customer", customers)):
            for payload in payloads:
                self.assertEqual((await self.push(scope, payload)).status_code, 200)
        self.assertEqual((await self.client.get("/v1/healthz")).json()["contexts_loaded"],
                         dict(category=5, merchant=50, customer=200, trigger=0))
        metadata = (await self.client.get("/v1/metadata")).json()
        self.assertEqual(metadata["model"], "deterministic")
        self.assertEqual(set(metadata), {"team_name", "team_members", "model", "approach",
                                         "contact_email", "version", "submitted_at"})
        self.assertEqual((await self.client.post("/v1/teardown")).status_code, 200)
        self.assertEqual((await self.client.get("/v1/healthz")).json()["contexts_loaded"]["customer"], 0)

    async def test_context_version_validation_and_atomic_replacement(self):
        trigger = await self.load(1)
        category = self.categories["dentists"]
        same = await self.push("category", category)
        self.assertEqual((same.status_code, same.json()["current_version"]), (409, 1))
        amended = deepcopy(category)
        amended["digest"] = [{"id": trigger["payload"]["top_item_id"], "kind": "research",
                              "title": "A new study", "source": "Injected Journal 1"}]
        self.assertEqual((await self.push("category", amended, 2)).status_code, 200)
        self.assertEqual((await self.push("category", category, 1)).status_code, 409)
        action, = await self.tick(trigger["id"])
        self.assertIn("Injected Journal 1", action["body"])
        self.assertNotIn("2,100", action["body"])
        self.assertEqual(action["body"], " ".join(action["template_params"]))
        self.assertEqual(action["send_as"], "vera")
        bad = await self.client.post("/v1/context", json={
            "scope": "invalid", "context_id": "id", "payload": {}, "version": 1
        })
        self.assertEqual((bad.status_code, bad.json()["reason"]), (400, "invalid_scope"))
        huge = await self.client.post("/v1/context", content=b" " * 500_001)
        self.assertEqual(huge.status_code, 413)

    async def test_trigger_eligibility_expiry_and_suppression(self):
        trigger = await self.load(1)
        self.assertEqual(await self.tick(trigger["id"], now="2026-05-03T00:00:00Z"), [])
        action, = await self.tick("missing", trigger["id"], trigger["id"])
        self.assertEqual(await self.tick(trigger["id"]), [])
        equivalent = {**trigger, "id": "same_news_another_event"}
        await self.push("trigger", equivalent)
        self.assertEqual(await self.tick(equivalent["id"], now="2026-04-26T10:40:00Z"), [])
        self.assertEqual(action["suppression_key"], trigger["suppression_key"])

    async def test_customer_recall_choice_and_live_consent_revocation(self):
        trigger = await self.load(3)
        self.assertEqual(await self.tick(trigger["id"]), [])
        action, = await self.tick(trigger["id"], now=NOVEMBER)
        self.assertEqual(action["send_as"], "merchant_on_behalf")
        self.assertEqual(action["cta"], "multi_choice_slot")
        self.assertEqual(action["customer_id"], trigger["customer_id"])
        conv = action["conversation_id"]
        rejected = await self.reply(conv, "Yes", now=NOVEMBER, from_role="merchant")
        self.assertEqual(rejected["action"], "end")
        accepted = await self.reply(conv, "2", now=NOVEMBER, from_role="customer")
        self.assertIn("Fri 6 Nov", accepted["body"])
        customer = deepcopy(self.customers[0])
        customer["consent"]["scope"] = []
        await self.push("customer", customer, 2)
        result = await self.reply(conv, "Can you send details?", 3, NOVEMBER, from_role="customer")
        self.assertEqual(result["action"], "end")

    async def test_conversation_commitment_retry_and_opt_out(self):
        trigger = await self.load(1)
        other = await self.load(2)
        action, = await self.tick(trigger["id"])
        conv = action["conversation_id"]
        reply = await self.reply(conv, "Yes, please send the abstract")
        self.assertIn("Source: JIDA", reply["body"])
        self.assertEqual(await self.reply(conv, "Yes, please send the abstract"), reply)
        second = await self.reply(conv, "Stop messaging me", 3)
        self.assertEqual(second["action"], "end")
        self.assertEqual(await self.tick(other["id"], now="2026-04-26T11:05:00Z"), [])

    async def test_canned_reply_and_wait_backoff(self):
        trigger = await self.load(1)
        other = await self.load(2)
        action, = await self.tick(trigger["id"])
        conv = action["conversation_id"]
        text = "Thank you for contacting us. Our team will respond shortly."
        self.assertEqual((await self.reply(conv, text))["action"], "wait")
        self.assertEqual((await self.reply(conv, text, 3))["action"], "end")
        self.assertEqual(await self.tick(other["id"], now="2026-04-26T10:45:00Z"), [])
        self.assertEqual(len(await self.tick(other["id"], now="2026-04-26T15:00:00Z")), 1)

    async def test_repeated_canned_response_across_conversations(self):
        merchant_id = self.merchants[0]["merchant_id"]
        text = "Thank you for contacting us. Our team will respond shortly."
        first = await self.reply("first", text, merchant_id=merchant_id)
        again = await self.reply("second", text, turn=3, merchant_id=merchant_id)
        self.assertEqual(first["action"], "wait")
        self.assertEqual(again["action"], "end")

    async def test_live_action_cap_and_dedup_with_concurrent_ticks(self):
        template = await self.load(1)
        merchant = self.merchants[0]
        ids = []
        for index in range(25):
            with self.subTest(index=index):
                merchant_id = f"merchant_{index}"
                trigger = {**template, "id": f"trigger_{index}", "merchant_id": merchant_id}
                ids.append(trigger["id"])
                await self.push("merchant", {**merchant, "merchant_id": merchant_id})
                await self.push("trigger", trigger)
        a, b = await asyncio.gather(self.tick(*ids), self.tick(*ids))
        self.assertEqual(max(len(a), len(b)), 20)
        self.assertEqual(min(len(a), len(b)), 0)
        remaining = await self.tick(*ids, now="2026-04-26T10:40:00Z")
        sent = [action["merchant_id"] for action in a + b + remaining]
        self.assertEqual(len(sent), len(set(sent)))
        self.assertEqual(len(sent), 25)

    async def test_context_replaced_during_model_call(self):
        trigger = await self.load(1)
        category = deepcopy(self.categories["dentists"])
        category["digest"][0]["title"] = "Replacement knowledge"

        async def configured_call(*_args):
            await self.push("category", category, 2)
            return "Would a different CTA help?"

        with patch.object(Wording, "enabled", True), patch.object(Wording, "choose", configured_call):
            action, = await self.tick(trigger["id"])
        self.assertIn("Replacement knowledge", action["body"])
        self.assertNotIn("different CTA", action["body"])

    async def test_provider_failure_uses_baseline(self):
        trigger = await self.load(1)
        with patch.dict(os.environ, {"VERA_LLM_MODEL": "test-model", "OPENAI_API_KEY": "test-key",
                                     "VERA_LLM_PROVIDER": "openai", "DATABASE_URL": ""}):
            app = create_app()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as configured:
            original, self.client = self.client, configured
            try:
                await self.load(1)
                with patch("vera.wording.httpx.AsyncClient.post", side_effect=httpx.ConnectError("offline")) as post:
                    response = await self.client.request("POST", "/v1/tick",
                                                         json={"now": APRIL, "available_triggers": [trigger["id"]]})
                post.assert_awaited_once()
                action, = response.json()["actions"]
                self.assertIn("Want the key findings", action["body"])
            finally:
                self.client = original


if __name__ == "__main__":
    unittest.main()
