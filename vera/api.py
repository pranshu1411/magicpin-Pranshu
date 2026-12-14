"""Versioned judge API with local or shared session state."""

from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import os
import re
import time
from typing import Literal
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, BaseModel, Field, TypeAdapter, ValidationError

from bot import Plan, make_plan, obj, suppression_note, trigger_kind, trigger_link
from vera.conversation import Conversation, Recipient, auto_reply, end, normalized, opt_out, respond
from vera.storage import ContextRecord, PostgresState, StorageUnavailable
from vera.wording import Wording

SCOPES = {"category": "slug", "merchant": "merchant_id", "customer": "customer_id", "trigger": "id"}
CONTEXT_BYTES = 500_000
TIMESTAMP = TypeAdapter(AwareDatetime)


class ContextPush(BaseModel):
    scope: str
    context_id: str = Field(min_length=1)
    version: int = Field(strict=True, ge=0)
    payload: dict
    delivered_at: AwareDatetime | None = None


class Tick(BaseModel):
    now: AwareDatetime
    available_triggers: list[str]


class Reply(BaseModel):
    conversation_id: str = Field(min_length=1)
    merchant_id: str | None = None
    customer_id: str | None = None
    from_role: Literal["merchant", "customer"]
    message: str = Field(min_length=1, max_length=32_768)
    received_at: AwareDatetime
    turn_number: int = Field(strict=True, ge=1)


@dataclass(frozen=True)
class Candidate:
    recipient: Recipient
    trigger: dict
    trigger_id: str
    category: dict
    plan: Plan
    key: str


class State:
    def __init__(self):
        self.revision = 0
        self.started = time.monotonic()
        self.wording = Wording()
        self.metadata = {
            "team_name": os.getenv("VERA_TEAM_NAME") or "Vera Challenge",
            "team_members": [v.strip() for v in os.getenv("VERA_TEAM_MEMBERS", "").split(",") if v.strip()],
            "model": self.wording.model if self.wording.enabled else "deterministic",
            "approach": "Grounded trigger rules with a deterministic composer and optional merchant CTA wording",
            "contact_email": os.getenv("VERA_CONTACT_EMAIL", ""),
            "version": "1.0.0",
            "submitted_at": os.getenv("VERA_SUBMITTED_AT") or utc_now(),
        }
        self.clear()

    def clear(self):
        self.revision += 1
        self.contexts = {scope: {} for scope in SCOPES}
        self.conversations = {}
        self.sent = set()
        self.opt_outs = set()
        self.backoffs = {}
        self.canned_responses = {}
        self.recipient_tick = {}
        self.completed_ticks = set()

    def get(self, scope, context_id):
        if not isinstance(context_id, str):
            return {}
        record = self.contexts[scope].get(context_id)
        return record.payload if record else {}

    def contexts_for(self, recipient, trigger_id):
        merchant_id, customer_id = recipient
        merchant = self.get("merchant", merchant_id)
        return (self.get("category", merchant.get("category_slug")), merchant,
                self.get("trigger", trigger_id), self.get("customer", customer_id))

    def eligible(self, candidate, now):
        recipient = candidate.recipient
        return (recipient not in self.opt_outs
                and (recipient, candidate.key) not in self.sent
                and (recipient not in self.backoffs or self.backoffs[recipient] <= now)
                and (recipient not in self.recipient_tick or self.recipient_tick[recipient] < now))

    def candidates(self, tick):
        records = self.contexts["trigger"]
        relevant = ((tid, records[tid]) for tid in set(tick.available_triggers) if tid in records)
        ordered = sorted(relevant, key=lambda pair: (-pair[1].payload.get("urgency", 1),
                                                     bool(obj(pair[1].payload.get("payload")).get("placeholder")),
                                                     pair[0]))
        results = []
        seen = set()
        for trigger_id, record in ordered:
            try:
                merchant_id = trigger_link(record.payload, "merchant_id")
                customer_id = trigger_link(record.payload, "customer_id")
            except ValueError:
                continue
            if not merchant_id or record.payload.get("scope") == "customer" and not customer_id:
                continue
            if not isinstance(merchant_id, str) or (customer_id is not None and not isinstance(customer_id, str)):
                continue
            recipient = merchant_id, customer_id
            if recipient in seen:
                continue
            category, merchant, trigger, customer = self.contexts_for(recipient, trigger_id)
            if not category or not merchant or (record.delivered_at and record.delivered_at > tick.now):
                continue
            plan, _ = make_plan(category, merchant, trigger, customer, tick.now)
            if not plan:
                continue
            candidate = Candidate(recipient, trigger, trigger_id, category, plan,
                                  trigger.get("suppression_key") or trigger_id)
            if self.eligible(candidate, tick.now):
                results.append(candidate)
                seen.add(recipient)
                if len(results) == 20:
                    break
        return results

    def start_conversation(self, candidate, plan, now):
        merchant_id, customer_id = candidate.recipient
        kind = re.sub(r"[^a-z0-9_]", "_", trigger_kind(candidate.trigger).lower())[:60]
        short_id = re.sub(r"[^a-zA-Z0-9_]", "_", merchant_id)[:28]
        conversation_id = f"conv_{short_id}_{uuid4().hex}"
        prefix = "merchant" if customer_id else "vera"
        self.sent.add((candidate.recipient, candidate.key))
        self.recipient_tick[candidate.recipient] = now
        self.conversations[conversation_id] = Conversation(
            candidate.recipient, candidate.trigger_id, plan, now, outbound={normalized(plan.body)}
        )
        # The simulated approved template is {{1}} {{2}} {{3}}.
        return {
            "conversation_id": conversation_id,
            "merchant_id": merchant_id,
            "customer_id": customer_id,
            "trigger_id": candidate.trigger_id,
            "send_as": "merchant_on_behalf" if customer_id else "vera",
            "template_name": f"{prefix}_{kind or 'update'}_v1",
            "template_params": [plan.greeting, plan.fact, plan.ask],
            "body": plan.body,
            "cta": plan.cta,
            "suppression_key": candidate.key,
            "rationale": plan.rationale,
        }


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def context_error(reason, details, status=400):
    return JSONResponse({"accepted": False, "reason": reason, "details": details}, status)


def payload_error(push):
    payload = push.payload
    if payload.get(SCOPES[push.scope]) != push.context_id:
        return "Payload identifier must match context_id."
    if push.scope == "merchant" and not isinstance(payload.get("category_slug"), str):
        return "Merchant category_slug must be a string."
    if push.scope == "customer" and not isinstance(payload.get("merchant_id"), str):
        return "Customer merchant_id must be a string."
    if push.scope == "trigger":
        if payload.get("scope") not in ("merchant", "customer") or not isinstance(payload.get("kind"), str):
            return "Trigger needs a valid scope and kind."
        if type(payload.get("urgency", 1)) is not int or not 1 <= payload.get("urgency", 1) <= 5:
            return "Trigger urgency must be an integer from 1 to 5."
        try:
            TIMESTAMP.validate_python(payload.get("expires_at"))
        except ValidationError:
            return "Trigger expires_at must be a timestamp with a timezone."
        if not isinstance(payload.get("suppression_key", ""), str):
            return "Trigger suppression_key must be a string."
        for field in ("merchant_id", "customer_id"):
            try:
                value = trigger_link(payload, field)
            except ValueError as error:
                return str(error)
            if value is not None and not isinstance(value, str):
                return f"Trigger {field} must be a string."
    return ""


def handle_reply(state, reply):
    conv = state.conversations.get(reply.conversation_id)
    if conv is None:
        if not reply.merchant_id or reply.customer_id or reply.from_role != "merchant":
            return end("The conversation or its participants could not be verified.")
        conv = Conversation((reply.merchant_id, None))
        state.conversations[reply.conversation_id] = conv
    merchant_id, customer_id = conv.recipient
    if (reply.merchant_id not in {None, merchant_id} or reply.customer_id not in {None, customer_id}
            or reply.from_role != ("customer" if customer_id else "merchant")):
        return end("Reply participant does not match the conversation.")

    text = normalized(reply.message)
    prior = conv.turns.get(reply.turn_number)
    if prior:
        return prior[1] if prior[0] == text and reply.received_at == prior[2] else (
            end("Turn number was already used for another reply."))
    if ((conv.turns and reply.turn_number < max(conv.turns))
            or (conv.sent_at and reply.received_at < conv.sent_at)
            or (conv.last_received_at and reply.received_at < conv.last_received_at)):
        return end("Reply predates the latest conversation turn.")
    conv.last_received_at = reply.received_at
    category, merchant, trigger, customer = state.contexts_for(conv.recipient, conv.trigger_id)
    # Explicit stops take effect even if a customer context changed after the outbound.
    if opt_out(text):
        result, block = end("Recipient opted out of future outreach."), True
    elif conv.closed or conv.recipient in state.opt_outs:
        result, block = end("This conversation is closed."), False
    elif customer_id and (not category or not merchant or not trigger or suppression_note(
            category, merchant, {**trigger, "expires_at": None}, customer, reply.received_at)):
        result, block = end("The current customer context does not permit a follow-up."), False
    else:
        if auto_reply(text):
            previous = state.canned_responses.get(conv.recipient)
            if previous and previous[0] == text and timedelta(0) <= reply.received_at - previous[1] <= timedelta(hours=4):
                conv.canned_streak = max(conv.canned_streak, 1)
            state.canned_responses[conv.recipient] = (text, reply.received_at)
        else:
            state.canned_responses.pop(conv.recipient, None)
        current_plan, _ = make_plan(category, merchant, trigger, customer) if trigger else (None, "")
        result, block = respond(conv, reply.message, current_plan)
    if block:
        state.opt_outs.add(conv.recipient)
    if result["action"] == "send":
        body_key = normalized(result["body"])
        if body_key in conv.outbound:
            result = end("The relevant response was already sent.")
        else:
            conv.outbound.add(body_key)
    if result["action"] == "wait":
        until = reply.received_at + timedelta(seconds=result["wait_seconds"])
        state.backoffs[conv.recipient] = max(until, state.backoffs.get(conv.recipient, until))
    elif result["action"] == "end":
        conv.closed = True
    elif not block:
        state.backoffs.pop(conv.recipient, None)
    conv.turns[reply.turn_number] = (text, result, reply.received_at)
    return result


def create_app():
    runtime = State()
    database_url = os.getenv("DATABASE_URL", "").strip()
    namespace = os.getenv("VERA_STATE_NAMESPACE", "").strip() or "challenge"
    database = PostgresState(database_url, namespace, runtime) if database_url else None

    async def access(operation, *, write=False):
        if database:
            return await database.access(operation, write=write)
        return operation(runtime)

    @asynccontextmanager
    async def lifespan(_app):
        try:
            yield
        finally:
            runtime.clear()

    app = FastAPI(title="Vera", lifespan=lifespan)

    @app.exception_handler(StorageUnavailable)
    async def storage_unavailable(_request, _error):
        return JSONResponse({"reason": "state_storage_unavailable"}, status_code=503)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request, error):
        details = ", ".join(".".join(map(str, field["loc"])) for field in error.errors())
        return JSONResponse({"reason": "invalid_request", "details": details}, status_code=400)

    @app.get("/v1/healthz")
    async def health():
        def health_status(state):
            return {"status": "ok", "uptime_seconds": int(time.monotonic() - state.started),
                    "contexts_loaded": {scope: len(records) for scope, records in state.contexts.items()}}
        return await access(health_status)

    @app.get("/v1/metadata")
    async def metadata():
        return runtime.metadata

    @app.post("/v1/context")
    async def context(request: Request):
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > CONTEXT_BYTES:
                return context_error("payload_too_large", "Context request exceeds 500 KB.", 413)
            body.extend(chunk)
        try:
            push = ContextPush.model_validate_json(body)
        except ValidationError:
            return context_error("invalid_payload", "Expected a valid context envelope.")
        if push.scope not in SCOPES:
            return context_error("invalid_scope", "Expected category, merchant, customer or trigger.")
        def store_context(state):
            old = state.contexts[push.scope].get(push.context_id)
            if old and push.version <= old.version:
                return JSONResponse({"accepted": False, "reason": "stale_version", "current_version": old.version}, 409)
            error = payload_error(push)
            if error:
                return context_error("invalid_payload", error)
            state.contexts[push.scope][push.context_id] = ContextRecord(push.version, push.payload, push.delivered_at)
            state.revision += 1
            return {"accepted": True, "ack_id": f"ack_{push.context_id}_v{push.version}", "stored_at": utc_now()}
        return await access(store_context, write=True)

    @app.post("/v1/tick")
    async def tick(body: Tick):
        tick_key = body.now, frozenset(body.available_triggers)
        def prepare(state):
            candidates = [] if tick_key in state.completed_ticks else state.candidates(body)
            return state.revision, candidates

        revision, candidates = await access(prepare)
        if not candidates:
            return {"actions": []}
        wording = None
        if runtime.wording.enabled and candidates[0].recipient[1] is None:
            first = candidates[0]
            wording = await runtime.wording.choose(first.plan, first.category["slug"],
                                                  obj(first.category.get("voice")).get("tone", ""))

        def commit(state):
            if tick_key in state.completed_ticks:
                return {"actions": []}
            items = state.candidates(body) if state.revision != revision else candidates
            reviewed_ask = wording if state.revision == revision else None
            actions = []
            for index, candidate in enumerate(items):
                if state.eligible(candidate, body.now):
                    plan = replace(candidate.plan, ask=reviewed_ask) if index == 0 and reviewed_ask else candidate.plan
                    actions.append(state.start_conversation(candidate, plan, body.now))
            if actions:
                state.completed_ticks.add(tick_key)
            return {"actions": actions}
        return await access(commit, write=True)

    @app.post("/v1/reply")
    async def reply(body: Reply):
        return await access(lambda state: handle_reply(state, body), write=True)

    @app.post("/v1/teardown")
    async def teardown():
        await access(State.clear, write=True)
        return {"status": "ok"}

    return app


app = create_app()
