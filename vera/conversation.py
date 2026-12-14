"""Deterministic reply routing and follow-through on the promised next step."""

from dataclasses import dataclass, field
from datetime import datetime
import re
import unicodedata

from bot import Plan, clean


Recipient = tuple[str, str | None]


@dataclass
class Conversation:
    recipient: Recipient
    trigger_id: str | None = None
    plan: Plan | None = None
    sent_at: datetime | None = None
    last_received_at: datetime | None = None
    turns: dict = field(default_factory=dict)
    outbound: set = field(default_factory=set)
    canned_streak: int = 0
    previous_inbound: str = ""
    repeat_streak: int = 0
    closed: bool = False
    fulfilled: bool = False


def normalized(message):
    message = unicodedata.normalize("NFKC", message).casefold()
    message = message.replace("’", "'").replace("'", "")
    return " ".join(re.findall(r"[\w\u0900-\u097f]+", message))


def send(body, rationale, cta="none"):
    return {"action": "send", "body": body, "cta": cta, "rationale": rationale}


def wait(seconds, rationale):
    return {"action": "wait", "wait_seconds": seconds, "rationale": rationale}


def end(rationale):
    return {"action": "end", "rationale": rationale}


def opt_out(message):
    return bool(re.search(r"\b(stop|unsubscribe|remove me|opt out|dont (?:message|contact|text)|"
                          r"no more messages|message mat (?:bhejo|karo)|band karo)\b", message)
                and (message in {"stop", "unsubscribe", "opt out", "band karo"}
                     or re.search(r"\b(stop (?:sending|messaging|contacting|texting|these|this)|unsubscribe|"
                                  r"remove me|opt out|dont (?:message|contact|text)|no more messages|"
                                  r"message mat (?:bhejo|karo)|band karo)\b", message)
                     or message.startswith("stop ")))


def auto_reply(message):
    return bool(re.search(r"\b(auto(?:mated|matic)? (?:reply|response|assistant|message)|out of office|"
                          r"our team will (?:respond|reply|get back)|we will (?:respond|reply|get back)|"
                          r"we are currently (?:closed|unavailable)|team tak pahucha|team tak pahuncha)\b", message)
                or message.startswith("thank you for contacting"))


def declined(message):
    return bool(re.search(r"^(?:no|nah|nope|nahi|nhi)(?: thanks| thank you)?$|\bnot interested\b|"
                          r"\bno thanks\b|\bdont need it\b|\brehne do\b", message))


def committed(message):
    return bool(re.search(
        r"^(yes|yep|sure|haan|han|ji haan|confirm|1|2)(?:\b|$)|\b(ok(?:ay)?|theek hai|thik hai)$|"
        r"\b(go ahead|lets do it|please (?:send|draft|share|proceed|book)|send (?:it|me|the)|"
        r"draft (?:it|the)|sounds good|kar do|kar dijiye|bhej do|bhej dijiye|"
        r"i want to join|magicpin (?:judna|judrna) hai|proceed|confirm it)\b", message
    ))


def artifact(plan, current_plan, message=""):
    detail = plan.detail
    # Later versions can update the facts behind the same promised action.
    if current_plan and current_plan.intent == plan.intent:
        detail = current_plan.detail or detail
    if plan.intent == "summary":
        return send(f"Here's the short brief: {detail}", "Delivered the requested sourced summary.")
    if plan.intent == "checklist":
        return send(f"Here's the review checklist. {detail.rstrip('.')}. Compare the notice with your current records "
                    "and assign an owner to follow up on any discrepancies.",
                    "Delivered the requested review steps using the supplied notice.")
    if plan.intent == "audit":
        return send(f"Here's a first-pass check for {detail.rstrip('.')}: compare hours and service details on your listing "
                    "with what customers can book, then check calls and directions against the previous reporting window.",
                    "Moved to an actionable listing review without assuming a cause.")
    if plan.intent == "renewal":
        return send(f"{detail} To proceed, open your Vera subscription settings and review the plan and price shown "
                    "there before confirming renewal.", "Advanced the renewal conversation with a concrete next step.")
    if plan.intent == "verification":
        hint = f" Your record lists {detail} as the verification path." if detail else ""
        return send(f"Open your Google Business Profile, select Get verified, and use the verification option "
                    f"shown for your listing.{hint}", "Provided verification steps for the unverified listing.")
    if plan.intent == "draft":
        if detail.startswith(("Office thali enquiry:", "Kids' yoga trial:")):
            body = detail
        elif "milestone" in detail:
            body = "Visited us recently? We'd love an honest review of your experience. Your feedback helps us improve."
        elif "delivery post" in detail:
            body = "Watching the match at home? Message us to check tonight's menu and delivery availability."
        elif "attendance challenge" in detail:
            body = "Pick a training day that works for you this week. Message the front desk for class times and make it a repeat."
        elif "customer update" in detail:
            body = "Planning a visit today? Message us first to check our hours and whether pickup is available."
        elif "campaign" in detail:
            festival = detail.removeprefix("A ").removesuffix(" campaign")
            body = f"Planning for {festival}? Message us to see what we can arrange and check availability."
        elif "reply about" in detail:
            theme = detail.split("reply about ", 1)[1]
            body = f"Thanks for flagging {theme}. If you're comfortable sharing the date of your visit or order, we can look into it."
        else:
            body = f"{detail.rstrip('.')}. Message us for the current details and availability."
        return send(f"Here's a draft you can edit:\n\n{body}", "Delivered the agreed draft in chat.")
    if plan.intent == "appointment":
        return send("Thanks for confirming here. If your plans change, please let us know in this chat.",
                    "Acknowledged confirmation without claiming an external booking update.")
    if plan.intent == "booking":
        first_word = message.split(maxsplit=1)[0] if message else ""
        choice = int(first_word) - 1 if first_word in {"1", "2"} else 0
        if plan.slots and choice < len(plan.slots) and (len(plan.slots) == 1 or first_word in {"1", "2"}):
            return send(f"Thanks. You've requested {plan.slots[choice]}. The team still needs to confirm the booking.",
                        "Recorded the selected slot without claiming a booking.")
        if len(plan.slots) > 1:
            return send(f"Which works for you: {plan.slots[0]} or {plan.slots[1]}?",
                        "Asked for the missing slot selection after an affirmative reply.", "multi_choice_slot")
        return send(f"Thanks for your interest in {detail}. The team needs to check availability to confirm.",
                    "Acknowledged interest and made the remaining availability dependency explicit.")
    return None


def respond(conversation, message, current_plan):
    """Return the next move and whether a recipient-wide block is needed."""
    text = normalized(message)
    if opt_out(text):
        return end("Recipient opted out of future outreach."), True
    if declined(text):
        return end("Recipient declined this conversation."), False
    if re.search(r"\b(useless spam|fuck off|leave me alone|shut up|this is spam)\b", text):
        return end("The recipient wants the conversation to end."), True
    if auto_reply(text):
        conversation.canned_streak += 1
        if conversation.canned_streak >= 2:
            return end("Repeated business auto-reply. Closing without another outbound message."), False
        return wait(14400, "Canned business response detected. Giving the owner time to reply."), False
    conversation.canned_streak = 0
    if text == conversation.previous_inbound:
        conversation.repeat_streak += 1
    else:
        conversation.repeat_streak = 1
    conversation.previous_inbound = text
    if conversation.repeat_streak >= 3:
        return end("Repeated inbound text without a new request."), False
    if re.search(r"\b(busy|later|not now|some other time|baad mein|kal baat)\b", text):
        hours = re.search(r"\b(\d{1,2})\s*(?:hours?|hrs?)\b", text)
        minutes = re.search(r"\b(\d{1,3})\s*(?:minutes?|mins?)\b", text)
        delay = int(hours[1]) * 3600 if hours else int(minutes[1]) * 60 if minutes else 1800
        return wait(min(86400, max(60, delay)), "Respected the recipient's request for time."), False

    plan = conversation.plan
    if re.search(r"\b(gst|tax filing|income tax|file my taxes|cricket score)\b", text):
        if plan and not conversation.fulfilled:
            return send(f"That falls outside my remit. Back to your business update: {plan.ask}",
                        "Redirected an unrelated question to the pending business task.", plan.cta), False
        return send("I can help with your business listing, offers and customer message drafts.",
                    "Set a clear boundary for an out-of-scope question."), False
    if re.search(r"\b(?:i want to join|join magicpin|magicpin (?:judna|judrna) hai)\b", text):
        conversation.fulfilled = True
        return send("Here's the next step: start merchant onboarding in magicpin and have your business name, "
                    "address and contact details ready. Use the onboarding screen to see the required documents.",
                    "Moved explicit onboarding intent to its next actionable step."), False
    if committed(text):
        if conversation.fulfilled:
            return end("The requested next step was already delivered."), False
        if plan:
            result = artifact(plan, current_plan, text)
            if result:
                conversation.fulfilled = result["cta"] == "none"
                return result, False
        if conversation.recipient[1]:
            return end("This conversation has no confirmed customer action to advance."), False
        return send("I can move this forward once the task is clear. Which listing edit or campaign draft did you want to proceed with?",
                    "The inbound commitment refers to a task this conversation has not established.", "open_ended"), False

    if plan and plan.intent == "curiosity" and not conversation.fulfilled and len(text) > 2 and "?" not in message:
        topic = clean(message)[:100]
        conversation.fulfilled = True
        return send(f'Here\'s a reply you can adapt for customers asking about "{topic}": '
                    "Thanks for checking with us. Let us know your preferred date and what you're looking for, "
                    "and we'll confirm availability and current pricing.",
                    "Turned the merchant's input into the promised reusable reply."), False
    if plan and re.search(r"\b(source|citation|where did|study|evidence|abstract|paper)\b", text) and plan.intent == "summary":
        conversation.fulfilled = True
        return artifact(plan, current_plan), False
    if plan and not conversation.fulfilled:
        fact = (current_plan or plan).fact
        return send(f"Here's what prompted this: {fact} {plan.ask}",
                    "Answered with the relevant context and kept the original next step.", plan.cta), False
    if plan or conversation.recipient[1] or not text:
        return end("No further grounded follow-up is pending."), False
    return send("What would you like help with on your business listing or campaign?",
                "Invited a specific on-topic request.", "open_ended"), False
