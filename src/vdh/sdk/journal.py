"""Money-action journal and approval ledger (plan G.4, G.8). Every world write goes through here.

Rules it enforces (each has a test in tests/unit/test_journal.py):

1. Intent first. A row is committed as `planned` before the world call and as `sent` just before the
   network write. A crash at any point leaves a row that says what may have happened.
2. Stable keys. The idempotency key is derived from (product, business id, action) only, never from
   time or randomness, so a repeated delivery, a repeated approval event or a restart reuses it.
3. At most once. A `confirmed` row is answered from the journal; the world is not called again.
4. No blind retry. An ambiguous outcome (sent, no answer) becomes `unknown`. An `unknown` or leftover
   `sent` row is never re-sent until `reconcile()` has settled it. Reconciliation re-sends with the
   same key only when the world's key memory is verified (D13); otherwise it asks a caller-supplied
   probe, and if that cannot tell, the row stays `unknown` and the caller hands the case to a person.
5. Money cap. A money action is refused if, with everything already journalled for the same cap
   scope (e.g. an order line), it would exceed the caller's cap (brief R6: never more than was paid,
   less anything already refunded).
6. Approval events are deduplicated by `event_id`; an approval's frozen actions run once, with the
   keys fixed when the approval was requested.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from typing import Any, Awaitable, Callable, Protocol

from vdh.store.db import transaction, utcnow
from vdh.world.client import AmbiguousOutcome, CallResult, Outcome, WorldUnavailable

# Amount-carrying states: money that may have moved or will move.
_COUNTED = ("planned", "sent", "confirmed", "unknown")


class World(Protocol):
    async def call(self, tool: str, args: dict[str, Any] | None = None, *,
                   idempotency_key: str | None = None, deadline_s: float | None = None) -> CallResult: ...


class JournalError(Exception):
    pass


class CapExceeded(JournalError):
    pass


class NeedsReconciliation(JournalError):
    """An earlier attempt with this key may have taken effect; nothing was sent this time."""

    def __init__(self, idem_key: str, state: str) -> None:
        super().__init__(f"{idem_key} is {state}; reconcile before any retry")
        self.idem_key = idem_key
        self.state = state


class ActionFailed(JournalError):
    """The world refused the action (a tool error). Final: the same key is not tried again."""

    def __init__(self, idem_key: str, detail: str) -> None:
        super().__init__(f"{idem_key}: world refused: {detail}")
        self.idem_key = idem_key
        self.detail = detail


class Probe(Enum):
    APPLIED = "applied"
    NOT_APPLIED = "not_applied"
    UNKNOWN = "unknown"


ProbeFn = Callable[[dict[str, Any]], Awaitable[Probe]]


def idem_key(product_id: str, business_id: str, action: str) -> str:
    """Deterministic: the same business action always gets the same key."""
    h = hashlib.sha256(f"{product_id}\x1f{business_id}\x1f{action}".encode()).hexdigest()
    return f"vdh-{h[:40]}"


def money(v: Any) -> Decimal:
    if isinstance(v, float):
        raise TypeError("money must not be a float")
    return Decimal(str(v))


@dataclass(frozen=True)
class Done:
    idem_key: str
    response: Any
    replayed: bool  # True: answered from the journal, the world was not called


class Journal:
    def __init__(self, conn: sqlite3.Connection, product_id: str, *, world_idempotency_verified: bool = False) -> None:
        self.conn = conn
        self.product_id = product_id
        self.world_idempotency_verified = world_idempotency_verified
        self._lock = threading.RLock()

    def key(self, business_id: str, action: str) -> str:
        return idem_key(self.product_id, business_id, action)

    # --- reads -------------------------------------------------------------------------------------

    def get(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute("SELECT * FROM action_journal WHERE idem_key=?", (key,)).fetchone()
        return dict(row) if row else None

    def committed_amount(self, cap_scope: str) -> Decimal:
        with self._lock:
            return self._committed_locked(cap_scope)

    def open_rows(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self.conn.execute(
                "SELECT * FROM action_journal WHERE state IN ('sent','unknown') ORDER BY updated_at")]

    # --- the one way to change the world -----------------------------------------------------------

    async def execute(self, world: World, tool: str, args: dict[str, Any], *, business_id: str, action: str,
                      amount: Decimal | None = None, cap_scope: str | None = None, cap: Decimal | None = None,
                      deadline_s: float | None = None) -> Done:
        """Run one world write at most once. `amount`+`cap_scope`+`cap` enable the money cap."""
        key = self.key(business_id, action)
        if amount is not None:
            amount = money(amount)
            if amount <= 0:
                raise JournalError(f"{key}: money amount must be positive, got {amount}")
        args_json = json.dumps(args, sort_keys=True, default=str)
        with self._lock, transaction(self.conn):
            row = self.conn.execute("SELECT * FROM action_journal WHERE idem_key=?", (key,)).fetchone()
            if row is not None:
                if row["args_json"] != args_json or row["tool"] != tool:
                    raise JournalError(f"{key}: same business action, different arguments; refusing")
                if row["state"] == "confirmed":
                    return Done(key, json.loads(row["response_json"] or "null"), True)
                if row["state"] == "failed_final":
                    raise ActionFailed(key, row["response_json"] or "")
                if row["state"] in ("sent", "unknown"):
                    raise NeedsReconciliation(key, row["state"])
                # 'planned': never sent (a crash before the send, or a refused send). Safe to send.
            else:
                if amount is not None and cap is not None:
                    already = self._committed_locked(cap_scope or key)
                    if already + amount > money(cap):
                        raise CapExceeded(f"{key}: {amount} + already {already} exceeds cap {cap}")
                self.conn.execute(
                    "INSERT INTO action_journal(idem_key,business_id,tool,args_json,amount,state,cap_scope,"
                    "updated_at) VALUES (?,?,?,?,?,'planned',?,?)",
                    (key, business_id, tool, args_json, None if amount is None else str(amount),
                     cap_scope or key, utcnow()))
            self.conn.execute("UPDATE action_journal SET state='sent', attempts=attempts+1, updated_at=? "
                              "WHERE idem_key=?", (utcnow(), key))
        return await self._send(world, key, tool, args, deadline_s)

    def _committed_locked(self, cap_scope: str) -> Decimal:
        rows = self.conn.execute(
            f"SELECT amount FROM action_journal WHERE cap_scope=? AND amount IS NOT NULL "
            f"AND state IN ({','.join('?' * len(_COUNTED))})", (cap_scope, *_COUNTED)).fetchall()
        return sum((Decimal(r["amount"]) for r in rows), Decimal("0"))

    async def _send(self, world: World, key: str, tool: str, args: dict[str, Any], deadline_s: float | None) -> Done:
        try:
            res = await world.call(tool, args, idempotency_key=key, deadline_s=deadline_s)
        except AmbiguousOutcome as e:
            self._set(key, "unknown", {"ambiguous": str(e)})
            raise NeedsReconciliation(key, "unknown") from e
        except WorldUnavailable as e:
            # The client only gives up this way when no attempt can have reached the service
            # (not sent, or refused with 429/503 before processing). Back to planned: safe to resend.
            self._set(key, "planned", {"unavailable": str(e)})
            raise
        except BaseException:
            # Anything else after 'sent' (cancellation, a bug): we cannot say it did not happen.
            self._set(key, "unknown", {"error": "interrupted after send"})
            raise
        if res.outcome is Outcome.TOOL_ERROR:
            self._set(key, "failed_final", res.text or str(res.data))
            raise ActionFailed(key, res.text or str(res.data))
        self._set(key, "confirmed", res.data)
        return Done(key, res.data, False)

    def _set(self, key: str, state: str, response: Any) -> None:
        with self._lock, transaction(self.conn):
            self.conn.execute("UPDATE action_journal SET state=?, response_json=?, updated_at=? WHERE idem_key=?",
                              (state, json.dumps(response, default=str), utcnow(), key))

    # --- reconciliation ----------------------------------------------------------------------------

    async def reconcile(self, world: World, key: str, probe: ProbeFn | None = None) -> str:
        """Settle a `sent`/`unknown` row. Returns the new state; never creates a second key."""
        row = self.get(key)
        if row is None or row["state"] not in ("sent", "unknown"):
            return row["state"] if row else "missing"
        args = json.loads(row["args_json"])
        if self.world_idempotency_verified:
            # The world remembers keys (verified on the practice copy): re-sending the SAME key
            # returns the first result and moves no money twice.
            with self._lock, transaction(self.conn):
                self.conn.execute("UPDATE action_journal SET attempts=attempts+1 WHERE idem_key=?", (key,))
            try:
                await self._send(world, key, row["tool"], args, None)
            except (NeedsReconciliation, ActionFailed, WorldUnavailable):
                pass
            return self.get(key)["state"]  # type: ignore[index]
        verdict = await probe(row) if probe is not None else Probe.UNKNOWN
        if verdict is Probe.APPLIED:
            self._set(key, "confirmed", {"reconciled": "applied per probe"})
        elif verdict is Probe.NOT_APPLIED:
            self._set(key, "planned", {"reconciled": "not applied per probe"})
        else:
            self._set(key, "unknown", {"reconciled": "still unknown"})
        return self.get(key)["state"]  # type: ignore[index]

    # --- approvals ---------------------------------------------------------------------------------

    def record_approval(self, approval_key: str, business_id: str, amount: Decimal,
                        frozen_actions: list[dict[str, Any]], *, requested_vt: str | None) -> bool:
        """Store what will run once approved. False if it was already recorded (a repeat)."""
        with self._lock, transaction(self.conn):
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO approvals(approval_key,business_id,frozen_actions_json,amount,state,"
                "requested_vt,updated_at) VALUES (?,?,?,?,'requested',?,?)",
                (approval_key, business_id, json.dumps(frozen_actions, sort_keys=True, default=str),
                 str(money(amount)), requested_vt, utcnow()))
            return cur.rowcount == 1

    def set_world_approval_id(self, approval_key: str, world_approval_id: str) -> None:
        with self._lock, transaction(self.conn):
            self.conn.execute("UPDATE approvals SET world_approval_id=?, updated_at=? WHERE approval_key=?",
                              (world_approval_id, utcnow(), approval_key))

    def first_sight(self, event_id: str, kind: str) -> bool:
        """True exactly once per event_id, durably (a repeated approval.decided returns False)."""
        with self._lock, transaction(self.conn):
            cur = self.conn.execute("INSERT OR IGNORE INTO events_seen(event_id,kind,received_at) VALUES (?,?,?)",
                                    (event_id, kind, utcnow()))
            return cur.rowcount == 1

    def approval_by_world_id(self, world_approval_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute("SELECT * FROM approvals WHERE world_approval_id=?",
                                    (world_approval_id,)).fetchone()
        return dict(row) if row else None

    def decide_approval(self, approval_key: str, approved: bool, event_id: str) -> str:
        """requested -> approved|rejected, once. A conflicting second decision is recorded, not applied."""
        with self._lock, transaction(self.conn):
            row = self.conn.execute("SELECT state FROM approvals WHERE approval_key=?", (approval_key,)).fetchone()
            if row is None:
                raise JournalError(f"unknown approval {approval_key}")
            new = "approved" if approved else "rejected"
            if row["state"] == "requested":
                self.conn.execute("UPDATE approvals SET state=?, decided_event_id=?, updated_at=? "
                                  "WHERE approval_key=?", (new, event_id, utcnow(), approval_key))
                return new
            if (row["state"] in ("approved", "executed")) != approved:
                self.conn.execute("UPDATE approvals SET state='conflict', updated_at=? WHERE approval_key=?",
                                  (utcnow(), approval_key))
                return "conflict"
            return row["state"]

    # --- payment after approval: pending until paid, or escalated ---------------------------------------

    def approval(self, approval_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute("SELECT * FROM approvals WHERE approval_key=?", (approval_key,)).fetchone()
        return dict(row) if row else None

    def payment_failed(self, approval_key: str, error: str) -> int:
        """Record one failed payment round (nothing paid in it); returns the number of failed rounds."""
        with self._lock, transaction(self.conn):
            self.conn.execute(
                "INSERT INTO approval_payments(approval_key, failed_rounds, last_error, updated_at) VALUES (?,1,?,?) "
                "ON CONFLICT(approval_key) DO UPDATE SET failed_rounds=failed_rounds+1, last_error=excluded.last_error, "
                "updated_at=excluded.updated_at", (approval_key, error[:500], utcnow()))
            return int(self.conn.execute("SELECT failed_rounds FROM approval_payments WHERE approval_key=?",
                                         (approval_key,)).fetchone()[0])

    def payment_escalate(self, approval_key: str, error: str) -> None:
        with self._lock, transaction(self.conn):
            self.conn.execute(
                "INSERT INTO approval_payments(approval_key, last_error, escalated_at, updated_at) VALUES (?,?,?,?) "
                "ON CONFLICT(approval_key) DO UPDATE SET last_error=excluded.last_error, "
                "escalated_at=COALESCE(approval_payments.escalated_at, excluded.escalated_at), "
                "updated_at=excluded.updated_at", (approval_key, error[:500], utcnow(), utcnow()))

    def payment_claim(self, approval_key: str, owner: str, lease_s: float) -> bool:
        """Take the one-worker lease on an approved payment. False while another worker's lease is live.
        One SQL statement, so two workers (threads, apps or processes on one database) cannot both win."""
        from datetime import datetime, timedelta, timezone
        now = utcnow()
        until = (datetime.now(timezone.utc) + timedelta(seconds=lease_s)).isoformat(timespec="microseconds")
        with self._lock, transaction(self.conn):
            cur = self.conn.execute(
                "INSERT INTO approval_payments(approval_key, claimed_by, claim_until, updated_at) VALUES (?,?,?,?) "
                "ON CONFLICT(approval_key) DO UPDATE SET claimed_by=excluded.claimed_by, "
                "claim_until=excluded.claim_until, updated_at=excluded.updated_at "
                "WHERE approval_payments.claimed_by IS NULL OR approval_payments.claimed_by=excluded.claimed_by "
                "OR approval_payments.claim_until < ?", (approval_key, owner, until, now, now))
            return cur.rowcount == 1

    def payment_release(self, approval_key: str, owner: str) -> None:
        with self._lock, transaction(self.conn):
            self.conn.execute("UPDATE approval_payments SET claimed_by=NULL, claim_until=NULL WHERE approval_key=? "
                              "AND claimed_by=?", (approval_key, owner))

    def payment_escalated(self, approval_key: str) -> bool:
        with self._lock:
            row = self.conn.execute("SELECT escalated_at FROM approval_payments WHERE approval_key=?",
                                    (approval_key,)).fetchone()
        return bool(row and row[0])

    def approvals_pending_payment(self) -> list[dict[str, Any]]:
        """Approved, not paid, not handed to a person: what a restarted app must finish."""
        with self._lock:
            return [dict(r) for r in self.conn.execute(
                "SELECT a.* FROM approvals a LEFT JOIN approval_payments p ON p.approval_key=a.approval_key "
                "WHERE a.state='approved' AND p.escalated_at IS NULL ORDER BY a.updated_at")]

    def mark_executed(self, approval_key: str) -> None:
        with self._lock, transaction(self.conn):
            self.conn.execute("UPDATE approvals SET state='executed', updated_at=? WHERE approval_key=? "
                              "AND state='approved'", (utcnow(), approval_key))
