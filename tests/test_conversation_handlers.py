import unittest

from bot import make_plan
from conversation_handlers import ConversationState, respond
from fixtures import seed


class OfflineConversationTests(unittest.TestCase):
    def test_commitment_then_opt_out(self):
        categories, merchants, _, triggers = seed()
        merchant = merchants[0]
        plan, _ = make_plan(categories[merchant["category_slug"]], merchant, triggers[0])
        state = ConversationState((merchant["merchant_id"], None), plan=plan)
        self.assertIn("JIDA", respond(state, "Yes, send me the abstract")["body"])
        self.assertEqual(respond(state, "Please stop messaging me")["action"], "end")
        self.assertEqual(respond(state, "Tell me more")["action"], "end")

    def test_repeated_canned_response(self):
        state = ConversationState(("merchant", None))
        message = "Thank you for contacting us. Our team will respond shortly."
        self.assertEqual(respond(state, message)["action"], "wait")
        self.assertEqual(respond(state, message)["action"], "end")
