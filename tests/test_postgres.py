import asyncio
from datetime import datetime, timezone
import json
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx

from bot import Plan
from fixtures import APRIL, seed
from vera.api import State, create_app
from vera.conversation import Conversation
from vera.storage import encode, json_default, restore


class SnapshotTests(unittest.TestCase):
    def test_json_round_trip_preserves_runtime_state(self):
        state = State()
        now = datetime.now(timezone.utc)
        pair = ("merchant", None)
        plan = Plan("Hi", "Fact", "Want details?", "binary_yes_no", "Context", slots=("Friday",))
        state.conversations["conv"] = Conversation(
            pair, plan=plan, sent_at=now, turns={2: ("yes", {"action": "send"}, now)}, outbound={"first"},
        )
        state.backoffs[pair] = now
        state.canned_responses[pair] = ("canned", now)
        state.recipient_tick[pair] = now
        state.completed_ticks.add((now, frozenset({"trigger"})))
        state.sent.add((pair, "once"))
        state.opt_outs.add(pair)
        restored = restore(State(), json.loads(json.dumps(encode(state), default=json_default)))
        self.assertEqual(encode(restored), encode(state))


@unittest.skipUnless(os.getenv("VERA_TEST_DATABASE_URL"), "set VERA_TEST_DATABASE_URL to run PostgreSQL integration")
class PostgresTests(unittest.IsolatedAsyncioTestCase):
    async def test_two_instances_share_context_replies_and_dedup(self):
        url = os.environ["VERA_TEST_DATABASE_URL"]
        namespace = "test-" + uuid4().hex
        with patch.dict(os.environ, {"DATABASE_URL": url, "VERA_STATE_NAMESPACE": namespace,
                                     "VERA_LLM_MODEL": ""}):
            app_a, app_b = create_app(), create_app()
        a = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_a), base_url="http://first"))
        b = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_b), base_url="http://second"))
        self.addAsyncCleanup(self.delete_test_namespace, url, namespace)

        categories, merchants, _, triggers = seed()
        merchant, trigger = merchants[0], triggers[0]
        for scope, key, payload in (("category", merchant["category_slug"], categories[merchant["category_slug"]]),
                                    ("merchant", merchant["merchant_id"], merchant),
                                    ("trigger", trigger["id"], trigger)):
            push = {"scope": scope, "context_id": key, "version": 1, "payload": payload}
            self.assertEqual((await a.post("/v1/context", json=push)).status_code, 200)
            self.assertEqual((await b.post("/v1/context", json=push)).status_code, 409)

        self.assertEqual((await b.get("/v1/healthz")).json()["contexts_loaded"],
                         {"category": 1, "merchant": 1, "trigger": 1, "customer": 0})
        tick = {"now": APRIL, "available_triggers": [trigger["id"]]}
        results = await asyncio.gather(a.post("/v1/tick", json=tick), b.post("/v1/tick", json=tick))
        actions = [action for response in results for action in response.json()["actions"]]
        self.assertEqual(len(actions), 1)
        reply = {"conversation_id": actions[0]["conversation_id"], "from_role": "merchant",
                 "message": "Yes, please send the abstract", "turn_number": 2,
                 "received_at": "2026-04-26T10:40:00Z"}
        sent = (await b.post("/v1/reply", json=reply)).json()
        self.assertIn("Source: JIDA", sent["body"])
        self.assertEqual((await a.post("/v1/reply", json=reply)).json(), sent)
        self.assertEqual((await a.post("/v1/teardown")).status_code, 200)
        self.assertFalse(any((await b.get("/v1/healthz")).json()["contexts_loaded"].values()))

    async def delete_test_namespace(self, url, namespace):
        import psycopg
        with psycopg.connect(url, connect_timeout=3) as conn:
            conn.execute("DELETE FROM vera_judge_state WHERE namespace = %s", (namespace,))
