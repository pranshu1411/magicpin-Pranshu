"""Shared judge state for deployments with multiple process lifetimes."""

from copy import copy
from dataclasses import asdict, dataclass
from datetime import datetime
import json
from threading import Lock

from anyio import to_thread

from bot import Plan
from vera.conversation import Conversation


@dataclass(frozen=True)
class ContextRecord:
    version: int
    payload: dict
    delivered_at: datetime | None


def encode(state):
    return {
        "revision": state.revision,
        "contexts": {
            scope: {key: asdict(record) for key, record in records.items()}
            for scope, records in state.contexts.items()
        },
        "conversations": {key: asdict(conv) for key, conv in state.conversations.items()},
        "sent": list(state.sent),
        "opt_outs": list(state.opt_outs),
        "backoffs": list(state.backoffs.items()),
        "canned_responses": list(state.canned_responses.items()),
        "recipient_tick": list(state.recipient_tick.items()),
        "completed_ticks": list(state.completed_ticks),
    }


def json_default(value):
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (set, frozenset)):
        return list(value)
    raise TypeError(f"Unsupported persisted value: {type(value).__name__}")


def restore(runtime, snapshot):
    state = copy(runtime)
    state.clear()
    if not snapshot:
        return state

    def date(value):
        return datetime.fromisoformat(value) if value is not None else None

    state.revision = snapshot["revision"]
    for scope, records in snapshot["contexts"].items():
        state.contexts[scope] = {key: ContextRecord(row["version"], row["payload"], date(row["delivered_at"]))
                                 for key, row in records.items()}
    for key, row in snapshot["conversations"].items():
        raw_plan = row["plan"]
        plan = Plan(**{**raw_plan, "slots": tuple(raw_plan["slots"])}) if raw_plan else None
        state.conversations[key] = Conversation(
            **{**row, "plan": plan, "recipient": tuple(row["recipient"]),
               "sent_at": date(row["sent_at"]), "last_received_at": date(row["last_received_at"]),
               "outbound": set(row["outbound"]),
               "turns": {int(number): (text, result, date(received))
                         for number, (text, result, received) in row["turns"].items()}}
        )
    state.sent = {(tuple(recipient), suppression) for recipient, suppression in snapshot["sent"]}
    state.opt_outs = {tuple(recipient) for recipient in snapshot["opt_outs"]}
    state.backoffs = {tuple(recipient): date(until) for recipient, until in snapshot["backoffs"]}
    state.canned_responses = {tuple(recipient): (text, date(at))
                              for recipient, (text, at) in snapshot["canned_responses"]}
    state.recipient_tick = {tuple(recipient): date(at) for recipient, at in snapshot["recipient_tick"]}
    state.completed_ticks = {(date(at), frozenset(triggers)) for at, triggers in snapshot["completed_ticks"]}
    return state


class StorageUnavailable(RuntimeError):
    pass


class PostgresState:
    """Store one bounded challenge session per namespace behind a row lock."""

    def __init__(self, url, namespace, runtime):
        import psycopg
        from psycopg.types.json import Jsonb

        self.driver = psycopg
        self.jsonb = Jsonb
        self.url = url
        self.namespace = namespace
        self.runtime = runtime
        self.initialized = False
        self.init_lock = Lock()

    def connect(self):
        return self.driver.connect(self.url, connect_timeout=3, prepare_threshold=None)

    def initialize(self):
        with self.init_lock:
            if self.initialized:
                return
            with self.connect() as conn:
                conn.execute("SET LOCAL lock_timeout = '3s'")
                conn.execute("SET LOCAL statement_timeout = '4s'")
                conn.execute("SELECT pg_advisory_xact_lock(1972630571)")
                conn.execute("""CREATE TABLE IF NOT EXISTS vera_judge_state (
                    namespace text PRIMARY KEY,
                    snapshot jsonb NOT NULL DEFAULT '{}'::jsonb
                )""")
                conn.execute("INSERT INTO vera_judge_state (namespace) VALUES (%s) ON CONFLICT DO NOTHING",
                             (self.namespace,))
            self.initialized = True

    async def access(self, operation, *, write=False):
        return await to_thread.run_sync(self._access, operation, write)

    def _access(self, operation, write):
        try:
            self.initialize()
            with self.connect() as conn:
                conn.execute("SET LOCAL lock_timeout = '3s'")
                conn.execute("SET LOCAL statement_timeout = '4s'")
                query = "SELECT snapshot FROM vera_judge_state WHERE namespace = %s"
                if write:
                    query += " FOR UPDATE"
                row = conn.execute(query, (self.namespace,)).fetchone()
                if row is None:
                    # A database reset requires a subsequent reinitialization.
                    self.initialized = False
                    raise StorageUnavailable
                state = restore(self.runtime, row[0])
                result = operation(state)
                if write:
                    snapshot = self.jsonb(encode(state), dumps=lambda value: json.dumps(value, default=json_default))
                    conn.execute("UPDATE vera_judge_state SET snapshot = %s WHERE namespace = %s",
                                 (snapshot, self.namespace))
                return result
        except self.driver.Error:
            raise StorageUnavailable from None
