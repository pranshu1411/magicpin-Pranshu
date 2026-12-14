"""Offline multi-turn interface for challenge brief §7.4."""

from vera.conversation import Conversation as ConversationState
from vera.conversation import end, normalized, respond as route_reply

__all__ = ["ConversationState", "respond"]


def respond(state: ConversationState, merchant_message: str) -> dict:
    """Advance a merchant conversation and return its next action.

    Reuse the same state between turns. Its optional plan, produced by
    bot.make_plan, supplies the action promised in the initial message.
    """
    if state.closed:
        return end("This conversation is closed.")

    result, _ = route_reply(state, merchant_message, state.plan)
    if result["action"] == "send":
        body = normalized(result["body"])
        if body in state.outbound:
            result = end("The relevant response was already sent.")
        else:
            state.outbound.add(body)
    if result["action"] == "end":
        state.closed = True
    return result
