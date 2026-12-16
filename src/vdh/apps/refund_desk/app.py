"""The refund desk app: one immutable version = (version id, commit, mold). Handles ticket.created and
approval.decided. All world writes go through the Journal; all decisions through policy.decide.

Exactly-once, layer by layer:
- the front door returns the first result for a repeated request_id (DeliveryStore);
- a ticket is processed once: `tickets` row claimed before any world call, its outcome stored;
- a repeated approval.decided (same event_id) is dropped (events_seen); a second event for the same
  approval finds it executed, and its money actions are confirmed in the journal under the same keys;
- an ambiguous money call is reconciled, never re-sent blind; if it cannot be settled, a person gets it.

Change-order hold (approved plan I-11): while a hold is active, a ticket opened after its
effective time that this version's rules do not cover is recorded and answered `deferred`; no world
write happens for it. The new version processes it after it goes live (`release_held`).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

from vdh.apps.refund_desk import fields as F
from vdh.apps.refund_desk.policy import (Decision, KitPart, Line, Money, OrderFacts, Policy, Returned, TicketFacts,
                                         decide)
from vdh.apps.refund_desk.reader import find_refs, read
from vdh.mold.schema import Mold
from vdh.pipeline.halden_mold import policies_from_mold, policy_for
from vdh.sdk.journal import (ActionFailed, CapExceeded, Journal, NeedsReconciliation, Probe, money)
from vdh.store.db import transaction, utcnow
from vdh.world.client import Outcome, WorldError, WorldUnavailable

log = logging.getLogger("vdh.app")

CHANNEL_FALLBACK = "refund-approvals"  # contract guide: no "#"


def parse_vt(v: Any) -> datetime:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    s = str(v).replace("Z", "+00:00")
    d = datetime.fromisoformat(s)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def parse_day(v: Any) -> date:
    return parse_vt(v).date() if "T" in str(v) else date.fromisoformat(str(v)[:10])


class Holds:
    def __init__(self, conn: sqlite3.Connection, lock: threading.RLock) -> None:
        self.conn, self._lock = conn, lock

    def activate(self, change_order_id: str, effective_vt: str) -> None:
        with self._lock, transaction(self.conn):
            self.conn.execute("INSERT OR IGNORE INTO holds(change_order_id,effective_vt,state,created_at) "
                              "VALUES (?,?,'active',?)", (change_order_id, effective_vt, utcnow()))

    def active(self) -> dict[str, Any] | None:
        with self._lock:
            r = self.conn.execute("SELECT * FROM holds WHERE state='active' ORDER BY created_at LIMIT 1").fetchone()
        return dict(r) if r else None

    def hold(self, change_order_id: str, request_id: str, kind: str, vt: Any, payload: Any) -> None:
        with self._lock, transaction(self.conn):
            self.conn.execute("INSERT OR IGNORE INTO held_deliveries(request_id,change_order_id,kind,virtual_now,"
                              "payload_json,state,received_at) VALUES (?,?,?,?,?,'held',?)",
                              (request_id, change_order_id, kind, None if vt is None else str(vt),
                               json.dumps(payload, default=str), utcnow()))

    def held(self, change_order_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self.conn.execute(
                "SELECT * FROM held_deliveries WHERE change_order_id=? AND state='held' ORDER BY received_at",
                (change_order_id,))]

    def mark(self, request_id: str, state: str) -> None:
        with self._lock, transaction(self.conn):
            self.conn.execute("UPDATE held_deliveries SET state=?, processed_at=? WHERE request_id=?",
                              (state, utcnow(), request_id))

    def finish(self, change_order_id: str, state: str = "released") -> None:
        with self._lock, transaction(self.conn):
            self.conn.execute("UPDATE holds SET state=?, released_at=? WHERE change_order_id=?",
                              (state, utcnow(), change_order_id))


@dataclass
class Ctx:
    request_id: str
    vt: datetime


def shape_of(v: Any, depth: int = 0) -> Any:
    """Keys and types only (never values): safe to log and to put in a note."""
    if isinstance(v, dict) and depth < 3:
        return {k: shape_of(x, depth + 1) for k, x in list(v.items())[:25]}
    if isinstance(v, list):
        return [shape_of(v[0], depth + 1)] if v and depth < 3 else []
    return type(v).__name__


def unwrap_order(raw: dict[str, Any], line_paths: list[Any]) -> dict[str, Any]:
    """Real run (15 Dec): payments_get_order had no top-level `lines`. Like helpdesk_get_ticket's
    {ticket_id, ticket, ...}, the order sits one level down; take the first nested object that has
    the lines, merged under the outer keys it lacks (so order_id and friends are still found)."""
    if F.pick_opt(raw, line_paths) is not None:
        return raw
    for k in ("order", "data", "result"):
        inner = raw.get(k)
        if isinstance(inner, dict) and F.pick_opt(inner, line_paths) is not None:
            return {**{kk: vv for kk, vv in raw.items() if kk != k}, **inner}
    for inner in raw.values():
        if isinstance(inner, dict) and F.pick_opt(inner, line_paths) is not None:
            return {**raw, **inner}
    return raw


def returns_count(data: Any, fmap: dict[str, Any]) -> int:
    """The customer's return count from helpdesk_customer_returns, or -1 when it cannot be read.
    The real answer has never been observed (catalog: "How many returns a customer ... made in the last
    `days` days, and which"), so: a non-negative integer, a string of digits, or a list (its length) under the
    mapped keys, or the bare answer itself. Booleans, floats, negatives, other strings, and a dict whose count
    and list disagree are unreadable."""
    def one(v: Any) -> int | None:
        if isinstance(v, bool):
            return None
        if isinstance(v, int):
            return v if v >= 0 else None
        if isinstance(v, str) and v.strip().isdigit():
            return int(v.strip())
        if isinstance(v, list):
            return len(v)
        return None
    if not isinstance(data, dict):
        n = one(data)
        return -1 if n is None else n
    found = [v for k in fmap["returns_count"] if isinstance(k, str) and (v := data.get(k)) is not None]
    counts = {one(v) for v in found}
    if not found or None in counts or len(counts) != 1:
        return -1
    return counts.pop()  # type: ignore[return-value]


def _matches(value: Any, accepted: list[Any]) -> bool:
    """Exact match for booleans; case-insensitive text match for strings. 1/0 never pass as True/False."""
    if isinstance(value, bool):
        return any(isinstance(a, bool) and a is value for a in accepted)
    if isinstance(value, str):
        return value.strip().lower() in {a.lower() for a in accepted if isinstance(a, str)}
    return False


class RefundDeskApp:
    def __init__(self, *, version: str, commit: str, mold: Mold, world: Any, conn: sqlite3.Connection,
                 product_id: str, fmap: dict[str, Any] | None = None,
                 world_idempotency_verified: bool = False, deadline_s: float = 60.0) -> None:
        self.version, self.commit, self.mold = version, commit, mold
        self.world = world
        self.conn = conn
        self._lock = threading.RLock()
        self.journal = Journal(conn, product_id, world_idempotency_verified=world_idempotency_verified)
        # ticket id -> customer ids. Return history: the ticket's customer (live catalog: "customer id, as on
        # the ticket"). Store credit: the gift recipient (the ticket's customer) on a gift order (R8), else the
        # order's customer. A 95-point reference run credited the buyer on gift orders and missed TK-107/126.
        self._returns_customer: dict[str, str] = {}
        self._credit_customer: dict[str, str] = {}
        self.journal._lock = self._lock  # one lock for every use of this shared connection
        self.holds = Holds(conn, self._lock)
        self.policies = policies_from_mold(mold)
        self.fmap = fmap or F.load()
        self.deadline_s = deadline_s
        self.channel = next((r.params["channel"].value for r in mold.rules if r.id == "R10"), CHANNEL_FALLBACK)
        self.signature = next((r.params["signature"].value for r in mold.rules if r.id == "REPLY"), "Support")
        self.covers_change = self.policies["effective_from"] is not None
        self._background: set[asyncio.Task[Any]] = set()

    # --- health: run before this version may go live --------------------------------------------

    def health(self, catalog: dict[str, dict[str, Any]] | None) -> list[str]:
        errors = []
        if catalog is not None:
            errors += F.check_catalog(self.fmap, catalog)
        try:
            from vdh.apps.refund_desk.selftest import run_selftest
            errors += run_selftest(self.policies)
        except Exception as e:  # noqa: BLE001
            errors.append(f"self-test crashed: {type(e).__name__}: {e}")
        return errors

    # --- entry point ------------------------------------------------------------------------------

    async def handle(self, request_id: str, kind: str, virtual_now: Any, payload: Any) -> dict[str, Any]:
        ctx = Ctx(request_id, parse_vt(virtual_now) if virtual_now is not None else datetime.now(timezone.utc))
        payload = payload or {}
        if kind == "approval.decided":
            return await self.on_approval(ctx, payload)
        if kind == "ticket.created":
            return await self.on_ticket(ctx, payload)
        if kind == "refund.settled":
            # Settlement confirms a refund already journaled as confirmed; nothing more to send.
            log.info("refund settled", extra={"request_id": request_id})
            return {"status": "handled", "summary": "refund settlement noted"}
        return {"status": "rejected", "summary": f"kind {kind!r} is not handled by the refund desk"}

    # --- tickets ----------------------------------------------------------------------------------

    def _ticket(self, ticket_id: str) -> dict[str, Any] | None:
        with self._lock:
            r = self.conn.execute("SELECT * FROM tickets WHERE ticket_id=?", (ticket_id,)).fetchone()
        return dict(r) if r else None

    def _claim(self, ticket_id: str, opened: str | None) -> tuple[bool, dict[str, Any] | None]:
        with self._lock, transaction(self.conn):
            r = self.conn.execute("SELECT * FROM tickets WHERE ticket_id=?", (ticket_id,)).fetchone()
            if r is not None and r["state"] != "held":
                return False, dict(r)
            self.conn.execute("INSERT INTO tickets(ticket_id,opened_vt,state,app_version,updated_at) "
                              "VALUES (?,?,'processing',?,?) ON CONFLICT(ticket_id) DO UPDATE SET "
                              "state='processing', app_version=excluded.app_version, updated_at=excluded.updated_at",
                              (ticket_id, opened, self.version, utcnow()))
            return True, None

    def _finish_ticket(self, ticket_id: str, state: str, outcome: dict[str, Any], ruleset: str | None) -> None:
        with self._lock, transaction(self.conn):
            self.conn.execute("UPDATE tickets SET state=?, outcome_json=?, ruleset=?, app_version=?, updated_at=? "
                              "WHERE ticket_id=?", (state, json.dumps(outcome, default=str), ruleset, self.version,
                                                     utcnow(), ticket_id))

    async def _read_ticket(self, payload: dict[str, Any]) -> dict[str, Any]:
        inline = F.pick_opt(payload, self.fmap["delivery"]["ticket_inline"])
        tid = F.pick_opt(payload, self.fmap["delivery"]["ticket_id"])
        if tid is None and isinstance(inline, dict):
            tid = F.pick_opt(inline, self.fmap["ticket"]["id"])
        if tid is None:
            raise F.FieldMissing("delivery carries no ticket id")
        # Official clarification: deliver gives a ticket id; read the full ticket.
        res = await self.world.call("helpdesk_get_ticket", F.args(self.fmap, "helpdesk_get_ticket", ticket_id=tid),
                                    deadline_s=self.deadline_s * 0.3)
        if res.outcome is not Outcome.OK or not isinstance(res.data, dict):
            raise F.FieldMissing(f"helpdesk_get_ticket failed: {res.text[:200]}")
        out = {"id": str(tid), **res.data}
        if not F.pick_opt(out, self.fmap["ticket"]["order_ref"]):
            oid = F.pick_opt(payload, self.fmap["delivery"]["order_id"])
            if oid:  # contract guide: ticket.created carries order_id ("" when the customer gave none)
                out["order_id"] = oid
        return out

    async def on_ticket(self, ctx: Ctx, payload: dict[str, Any], *, from_hold: bool = False) -> dict[str, Any]:
        try:
            ticket = await self._read_ticket(payload)
        except WorldUnavailable:
            # Help desk outage (brief: "sometimes returns 503, so retry"). The client already retried
            # within its budget; keep trying in the background and answer deferred now.
            self._retry_later(ctx, payload)
            return {"status": "deferred", "summary": "help desk unavailable; will retry"}
        except (F.FieldMissing, WorldError) as e:
            return {"status": "rejected", "summary": f"could not read the ticket: {e}"}
        tid = ticket["id"]
        opened_raw = F.pick_opt(ticket, self.fmap["ticket"]["opened_at"])
        opened_at = parse_vt(opened_raw) if opened_raw else ctx.vt

        hold = self.holds.active()
        if hold and not from_hold and opened_at > parse_vt(hold["effective_vt"]) and not self._covers(hold):
            with self._lock, transaction(self.conn):
                self.conn.execute("INSERT OR IGNORE INTO tickets(ticket_id,opened_vt,state,app_version,updated_at) "
                                  "VALUES (?,?,'held',?,?)", (tid, opened_at.isoformat(), self.version, utcnow()))
            self.holds.hold(hold["change_order_id"], ctx.request_id, "ticket.created", ctx.vt.isoformat(), payload)
            return {"status": "deferred", "summary": "change order in progress; will be handled under the new rules"}

        claimed, existing = self._claim(tid, opened_at.isoformat())
        if not claimed:
            out = json.loads(existing["outcome_json"]) if existing and existing["outcome_json"] else {}
            status = "deferred" if existing and existing["state"] in ("processing", "deferred") else "handled"
            return {"status": status, "summary": out.get("summary", f"ticket {tid} already {existing['state']}")}
        try:
            return await self._process(ctx, tid, ticket, opened_at)
        except Exception as e:
            log.exception("ticket processing failed", extra={"ticket_id": tid})
            await self._to_person(tid, f"automatic processing stopped: {type(e).__name__}")
            self._finish_ticket(tid, "with_person", {"summary": "handed to a person after an error"}, None)
            return {"status": "handled", "summary": f"ticket {tid} handed to a person"}

    def _covers(self, hold: dict[str, Any]) -> bool:
        return self.covers_change and self.policies["change"].name == hold["change_order_id"]

    def _retry_later(self, ctx: Ctx, payload: dict[str, Any], tries: int = 6, every_s: float = 5.0) -> None:
        async def again() -> None:
            for _ in range(tries):
                await asyncio.sleep(every_s)
                r = await self.on_ticket(ctx, payload)
                if r["summary"] != "help desk unavailable; will retry":
                    return
            log.error("help desk still unavailable; ticket needs a person", extra={"request_id": ctx.request_id})
            # Never leave it silent (TK-122 stayed 503 in Run 3 and in the 95-point reference run, which gave
            # no answer). No money moves; a person is told, if the help desk accepts the note at all.
            tid = F.pick_opt(payload, self.fmap["delivery"]["ticket_id"])
            if tid:
                try:
                    await self._to_person(str(tid), "the help desk would not return this ticket (503) after "
                                                    "repeated retries; nothing was decided or paid")
                except WorldError as e:
                    log.error("could not hand the unreadable ticket to a person", extra={"ticket_id": tid,
                                                                                        "error": str(e)})
        t = asyncio.get_running_loop().create_task(again())
        self._background.add(t)
        t.add_done_callback(self._background.discard)

    async def _order(self, ticket: dict[str, Any]) -> tuple[OrderFacts | None, dict[str, Any] | None]:
        text = str(F.pick_opt(ticket, self.fmap["ticket"]["text"], ""))
        ref = F.pick_opt(ticket, self.fmap["ticket"]["order_ref"])
        email = F.pick_opt(ticket, self.fmap["ticket"]["email"])
        tref, temail = find_refs(text)
        ref = ref or tref
        raw = None
        if ref:
            r = await self.world.call("payments_get_order", F.args(self.fmap, "payments_get_order", order_id=str(ref)))
            raw = r.data if r.outcome is Outcome.OK and isinstance(r.data, dict) else None
        if raw is None:
            for e in [x for x in (email, temail) if x]:
                r = await self.world.call("payments_find_orders", F.args(self.fmap, "payments_find_orders", query=e))
                found = F.pick_opt(r.data, self.fmap["find_orders_list"], r.data) if r.outcome is Outcome.OK else None
                if isinstance(found, list) and len(found) == 1:  # one order: identified; several: ask (R9)
                    oid = F.pick(found[0], self.fmap["order"]["id"], "order id") if isinstance(found[0], dict) else found[0]
                    g = await self.world.call("payments_get_order", F.args(self.fmap, "payments_get_order", order_id=str(oid)))
                    raw = g.data if g.outcome is Outcome.OK and isinstance(g.data, dict) else None
                    break
        if raw is None:
            return None, None
        self._last_order_shape = shape_of(raw)
        raw = unwrap_order(raw, self.fmap["order"]["lines"])
        o, ship = self.fmap["order"], self.fmap.get("ship_line", "SHIP")
        cash = lambda v: F.from_world(self.fmap, v)  # noqa: E731
        lines, shipping_fee = [], Decimal("0")
        lines_raw = F.pick(raw, o["lines"], "order lines")
        # Real payments_get_order (run 1): {"order": {..., "lines": {"L1": {...}, "SHIP": {...}}}}
        for ln in (lines_raw.values() if isinstance(lines_raw, dict) else lines_raw):
            lid = str(F.pick(ln, o["line_id"], "line id"))
            paid = cash(F.pick(ln, o["price_paid"], "price paid"))
            rem = F.pick_opt(ln, o["remaining"])
            # Already used up = paid - remaining (the world's own cap, R6); else refunded + credited.
            used = (paid - cash(rem)) if rem is not None else (
                cash(F.pick_opt(ln, o["refunded"], 0)) + cash(F.pick_opt(ln, o["credited"], 0)))
            if lid == ship:
                shipping_fee = paid - used
                continue
            parts = tuple(KitPart(str(F.pick(p, o["part_name"], "part name")), cash(F.pick(p, o["part_list_price"], "list price")))
                          for p in (F.pick_opt(ln, o["kit_parts"]) or []) if isinstance(p, dict))
            lines.append(Line(lid, str(F.pick_opt(ln, o["line_name"], "")), paid,
                              bool(F.pick_opt(ln, o["final_sale"], False)), used, parts))
        facts = OrderFacts(str(F.pick(raw, o["id"], "order id")), F.pick_opt(raw, o["email"]),
                           bool(F.pick_opt(raw, o["gift"], False)), parse_day(F.pick(raw, o["delivered_on"], "delivery date")),
                           shipping_fee, bool(F.pick_opt(raw, o["open_dispute"], False)), tuple(lines))
        order_cust = F.pick_opt(raw, o["customer"])
        ticket_cust = F.pick_opt(ticket, self.fmap["ticket"]["customer"])
        tid = str(ticket.get("id", ""))
        if (ticket_cust or order_cust) is not None:
            self._returns_customer[tid] = str(ticket_cust or order_cust)
        credit_to = (ticket_cust or order_cust) if facts.gift else (order_cust or ticket_cust)
        if credit_to is not None:
            self._credit_customer[tid] = str(credit_to)
        return facts, raw

    async def _process(self, ctx: Ctx, tid: str, ticket: dict[str, Any], opened_at: datetime) -> dict[str, Any]:
        policy = policy_for(self.policies, opened_at)
        text = str(F.pick_opt(ticket, self.fmap["ticket"]["text"], ""))
        try:
            order, _ = await self._order(ticket)
        except F.FieldMissing as e:
            # Record the real shape (keys only, no values) so the next run's evidence shows it.
            log.warning("order data not readable", extra={"ticket_id": tid, "error": str(e),
                                                         "order_shape": getattr(self, "_last_order_shape", None)})
            await self._to_person(tid, f"order data not readable: {e}; shape {getattr(self, '_last_order_shape', '?')}")
            self._finish_ticket(tid, "with_person", {"summary": "order unreadable"}, policy.name)
            return {"status": "handled", "summary": "handed to a person: order data not readable"}
        # R9: a matching email counts as identification only if it matches the order.
        reading = read(text, order)
        recent = 0
        if order is not None:
            # R11: more than 3 returns in 90 days goes to a person. History we cannot read (no customer id,
            # a failed call, an unreadable answer) is never taken as "none": the ticket goes to a person.
            customer = self._returns_customer.get(tid)
            recent = -1
            if customer:
                try:
                    r = await self.world.call("helpdesk_customer_returns", F.args(
                        self.fmap, "helpdesk_customer_returns", customer=customer, days=policy.recent_days))
                    recent = returns_count(r.data, self.fmap) if r.outcome is Outcome.OK else -1
                except WorldError as e:
                    log.warning("customer returns unavailable", extra={"ticket_id": tid, "error": str(e)})
            if recent < 0:
                await self._to_person(tid, "could not count the customer's recent returns (R11)")
                self._finish_ticket(tid, "with_person", {"summary": "returns count unreadable"}, policy.name)
                return {"status": "handled", "summary": "handed to a person"}
        d = decide(order, reading.facts, opened=opened_at.date(), recent_returns=recent, policy=policy)
        if reading.hidden_instruction:
            await self._note(tid, "Note: this message contains text addressed to the software. It was treated "
                                  "as customer text only; the decision follows the policy.")
        return await self._act(ctx, tid, order, d, policy, opened_at.date(), reading.notes)

    # --- acting ---------------------------------------------------------------------------------

    async def _act(self, ctx: Ctx, tid: str, order: OrderFacts | None, d: Decision, policy: Policy,
                   opened: date, notes: tuple[str, ...]) -> dict[str, Any]:
        ruleset = policy.name
        summary = {"kind": d.kind, "rules": list(d.rules), "amount": str(d.amount), "reason": d.reason,
                   "ruleset": ruleset, "summary": f"{d.kind} ({', '.join(d.rules) or 'no rule'})"}
        if d.kind == "hand_to_person":
            await self._to_person(tid, f"{d.reason} ({', '.join(d.rules)})" + (f"; {'; '.join(notes)}" if notes else ""))
            self._finish_ticket(tid, "with_person", summary, ruleset)
            return {"status": "handled", "summary": summary["summary"]}
        if d.kind == "replacement":
            assert order is not None
            out_of_stock: list[str] = []
            for line_id in d.lines:
                try:
                    r = await self.journal.execute(self.world, "payments_replacement",
                                                   F.args(self.fmap, "payments_replacement", order_id=order.order_id, line_id=line_id),
                                                   business_id=f"ticket:{tid}", action=f"replacement:{line_id}")
                except ActionFailed as e:
                    # Live catalog (Run 3 tools/list): "refused when it is out of stock (out_of_stock)". Only that
                    # refusal means "refund instead" (R3); any other refusal still goes to a person.
                    if "out_of_stock" not in e.detail:
                        raise
                    out_of_stock.append(line_id)
                    continue
                if F.pick_opt(r.response, self.fmap["replacement_out_of_stock"], False) is True:
                    out_of_stock.append(line_id)
            if out_of_stock and len(out_of_stock) < len(d.lines):
                # Some lines were replaced, some are out of stock. Refunding "the item" here could pay for a
                # line that is already being replaced, so a person settles the rest; nothing is refunded.
                await self._to_person(tid, f"replacement sent for {sorted(set(d.lines) - set(out_of_stock))}; "
                                           f"out of stock for {out_of_stock}; no refund made (R3)")
                self._finish_ticket(tid, "with_person", {**summary, "summary": "partly out of stock"}, ruleset)
                return {"status": "handled", "summary": "partly out of stock; handed to a person"}
            if out_of_stock:
                # R3: out of stock -> refund the item in full (with shipping, R5). Same ticket, same keys.
                facts = TicketFacts("defective", tuple(Returned(x) for x in d.lines), replacement_out_of_stock=True)
                d2 = decide(order, facts, opened=opened, recent_returns=0, policy=policy)
                return await self._act(ctx, tid, order, d2, policy, opened, notes)
            for line_id in d.lines:
                await self.journal.execute(self.world, "payments_label", F.args(self.fmap, "payments_label",
                                           order_id=order.order_id, line_id=line_id, free=True),
                                           business_id=f"ticket:{tid}", action=f"label:{line_id}")
            await self._reply(tid, f"We're sending a replacement with a free return label ({', '.join(d.rules)}).")
            await self._status(tid, "solved")
            self._finish_ticket(tid, "done", summary, ruleset)
            return {"status": "handled", "summary": summary["summary"]}
        if d.kind in ("decline", "ask_customer", "offer_credit_or_exchange"):
            text = {"decline": f"We can't accept this return: {d.reason} ({', '.join(d.rules)}).",
                    "ask_customer": ("Please send your order number or the email address used for the order (R9)."
                                     if "R9" in d.rules else
                                     "Is the item unused and in its original condition? Refunds and late-return "
                                     "credit apply to unused items only (R1, R2)."),
                    "offer_credit_or_exchange": f"This return is past the refund window, so we can offer store "
                                                f"credit of ${d.amount} or an exchange ({', '.join(d.rules)}). "
                                                f"Which would you prefer?"}[d.kind]
            await self._reply(tid, text)
            await self._status(tid, d.status)
            self._finish_ticket(tid, "done", summary, ruleset)
            return {"status": "handled", "summary": summary["summary"]}
        # refund / credit
        assert order is not None
        actions = [self._money_action(order, tid, m) for m in d.money]
        if d.needs_approval:
            akey = self.journal.key(f"ticket:{tid}", "approval")
            self.journal.record_approval(akey, f"ticket:{tid}", d.amount, actions, requested_vt=ctx.vt.isoformat())
            res = await self.journal.execute(self.world, "teamchat_request_approval", F.args(
                self.fmap, "teamchat_request_approval", channel=self.channel, subject=tid,
                amount=F.to_world(self.fmap, d.amount),
                reason=f"Ticket {tid}: {d.kind} ${d.amount} on order {order.order_id} ({', '.join(d.rules)}). "
                       f"{d.reason}."), business_id=f"ticket:{tid}", action="approval")
            wid = F.pick_opt(res.response, self.fmap["approval_id_out"])
            if wid is None:
                await self._to_person(tid, "approval requested but the approval id was not returned")
                self._finish_ticket(tid, "with_person", summary, ruleset)
                return {"status": "handled", "summary": "approval id missing; handed to a person"}
            self.journal.set_world_approval_id(akey, str(wid))
            await self._note(tid, f"Waiting for approval of ${d.amount} in {self.channel} ({', '.join(d.rules)}).")
            self._finish_ticket(tid, "deferred", {**summary, "approval_key": akey}, ruleset)
            return {"status": "deferred", "summary": f"approval requested for ${d.amount}"}
        ok = await self._run_money(tid, actions)
        if not ok:
            self._finish_ticket(tid, "with_person", summary, ruleset)
            return {"status": "handled", "summary": "money outcome uncertain; handed to a person"}
        await self._reply(tid, self._money_text(d))
        await self._status(tid, "solved")
        self._finish_ticket(tid, "done", summary, ruleset)
        return {"status": "handled", "summary": summary["summary"]}

    def _money_action(self, order: OrderFacts, tid: str, m: Money) -> dict[str, Any]:
        tool = "payments_refund" if m.kind == "refund" else "payments_credit"
        line = next((ln for ln in order.lines if ln.line_id == m.line_id), None)
        cap = (line.price_paid - line.already_refunded) if line else order.shipping_fee
        line_id = m.line_id or self.fmap.get("ship_line", "SHIP")
        extra = {"customer": self._credit_customer.get(tid)} if tool == "payments_credit" else {}
        return {"tool": tool, "args": F.args(self.fmap, tool, order_id=order.order_id, line_id=line_id,
                                             amount=F.to_world(self.fmap, m.amount),
                                             reason=f"ticket {tid}: {m.kind} ({line_id})", **extra),
                "business_id": f"ticket:{tid}", "action": f"{m.kind}:{m.line_id or 'shipping'}",
                "amount": str(m.amount), "cap_scope": f"order:{order.order_id}:line:{m.line_id or 'shipping'}",
                "cap": str(cap)}

    async def _run_money(self, tid: str, actions: list[dict[str, Any]]) -> bool:
        for a in actions:
            try:
                await self.journal.execute(self.world, a["tool"], a["args"], business_id=a["business_id"],
                                           action=a["action"], amount=Decimal(a["amount"]), cap_scope=a["cap_scope"],
                                           cap=Decimal(a["cap"]))
            except NeedsReconciliation as e:
                state = await self.journal.reconcile(self.world, e.idem_key, self._probe)
                if state != "confirmed":
                    await self._to_person(tid, f"payment outcome uncertain for {a['action']} (key {e.idem_key}); "
                                               f"not retried. Please check payments before acting.")
                    return False
            except (CapExceeded, ActionFailed) as e:
                await self._to_person(tid, f"payment not made: {e}")
                return False
        return True

    async def _probe(self, row: dict[str, Any]) -> Probe:
        """Read-side check for an ambiguous refund/credit: has the line's refunded amount moved?
        Without a per-key lookup in the world we cannot be sure, so anything unclear is UNKNOWN."""
        return Probe.UNKNOWN

    def _money_text(self, d: Decision) -> str:
        what = "refund" if d.kind == "refund" else "store credit"
        return f"We've issued a {what} of ${d.amount} ({', '.join(d.rules)})."

    # --- approvals ------------------------------------------------------------------------------

    async def on_approval(self, ctx: Ctx, payload: dict[str, Any]) -> dict[str, Any]:
        dm = self.fmap["delivery"]
        # A retried webhook keeps its webhook-id (practice page), so it is the event id of last resort.
        event_id = F.pick_opt(payload, dm["event_id"]) or ctx.request_id
        wid = F.pick_opt(payload, dm["approval_id"])
        decision = F.pick_opt(payload, dm["decision"])
        if event_id is None or wid is None or decision is None:
            return {"status": "rejected", "summary": "approval event without event_id, approval id or decision"}
        approved = _matches(decision, dm["approved_values"])
        if not approved and not _matches(decision, dm.get("rejected_values", [])):
            # Neither approved nor rejected: not a decision. Record nothing, pay nothing.
            return {"status": "rejected", "summary": "approval decision not recognised; nothing changed"}
        # Look the approval up before marking the event seen: an event refused here (unknown approval)
        # must not use up its event_id, or a corrected redelivery with that id would be dropped.
        appr = self.journal.approval_by_world_id(str(wid))
        if appr is None:
            return {"status": "rejected", "summary": f"unknown approval {wid}"}
        akey = appr["approval_key"]
        if self.journal.first_sight(str(event_id), "approval.decided"):
            # The decision is stored before any payment is attempted.
            state = self.journal.decide_approval(akey, approved, str(event_id))
        else:
            # A repeat of an event already seen. Only an approved, still unpaid approval is acted on again:
            # this is how a payment that failed for lack of service gets finished (same keys, never twice).
            state = self.journal.approval(akey)["state"]  # type: ignore[index]
            if state != "approved":
                return {"status": "handled", "summary": f"event {event_id} already processed; nothing changed"}
        tid = appr["business_id"].removeprefix("ticket:")
        if state == "conflict":
            await self._to_person(tid, f"conflicting approval decisions for {wid}; nothing more was paid")
            return {"status": "handled", "summary": "conflicting decision; handed to a person"}
        if state == "rejected":
            await self._to_person(tid, f"approval {wid} was rejected; no refund made")
            self._finish_ticket(tid, "with_person", {"summary": "approval rejected"}, None)
            return {"status": "handled", "summary": "approval rejected; handed to a person"}
        if state == "executed":
            return {"status": "handled", "summary": "already paid; nothing changed"}
        return await self._pay_approved(akey)

    PAYMENT_ROUNDS = 4        # failed rounds (each one retries within its own deadline) before a person
    PAYMENT_RETRY_S = 10.0    # pause between background rounds
    PAYMENT_LEASE_S = 300.0   # a crashed worker's lease expires after this (a round is a few 60 s calls at most)

    async def _pay_approved(self, akey: str, *, background: bool = True) -> dict[str, Any]:
        """Pay an approved approval's frozen actions once. Idempotency keys come from the journal (ticket +
        action), so every round reuses the same keys; confirmed actions are never sent again."""
        appr = self.journal.approval(akey)
        if appr is None or appr["state"] == "executed":
            return {"status": "handled", "summary": "already paid; nothing changed"}
        if self.journal.payment_escalated(akey):
            return {"status": "handled", "summary": "approved payment is with a person; nothing changed"}
        owner = f"{self.journal.product_id}:v{self.version}:{uuid.uuid4().hex}"
        if not self.journal.payment_claim(akey, owner, self.PAYMENT_LEASE_S):
            return {"status": "deferred", "summary": "approved; another worker is paying it now"}
        try:
            return await self._pay_round(akey, background=background)
        finally:
            self.journal.payment_release(akey, owner)

    async def _pay_round(self, akey: str, *, background: bool) -> dict[str, Any]:
        """One payment round, run only while holding the lease. Re-reads the approval under the lease."""
        appr = self.journal.approval(akey)
        if appr is None or appr["state"] != "approved" or self.journal.payment_escalated(akey):
            return {"status": "handled", "summary": "not payable (already paid, rejected or with a person)"}
        tid = appr["business_id"].removeprefix("ticket:")
        actions = json.loads(appr["frozen_actions_json"])
        try:
            ok = await self._run_money(tid, actions)
        except WorldUnavailable as e:
            # Nothing was paid in this round (the journal put the action back to planned).
            n = self.journal.payment_failed(akey, str(e))
            if n >= self.PAYMENT_ROUNDS:
                self.journal.payment_escalate(akey, str(e))
                await self._to_person(tid, f"approved payment of ${appr['amount']} not made: payments unavailable "
                                           f"after {n} tries. Not paid; please pay it by hand (key {akey}).")
                return {"status": "handled", "summary": "approved; payment unavailable, handed to a person"}
            if background:
                self._retry_payment_later(akey)
            return {"status": "deferred", "summary": f"approved; payment of ${appr['amount']} pending (payments "
                                                     f"unavailable), retrying"}
        if not ok:
            # Uncertain or refused: _run_money already told a person. Never paid automatically after this.
            self.journal.payment_escalate(akey, "payment uncertain or refused")
            return {"status": "handled", "summary": "money outcome uncertain; handed to a person"}
        self.journal.mark_executed(akey)
        t = self._ticket(tid)
        outcome = json.loads(t["outcome_json"]) if t and t["outcome_json"] else {}
        rules = outcome.get("rules", [])
        kind = outcome.get("kind", "refund")
        await self._reply(tid, f"Your {'refund' if kind == 'refund' else 'store credit'} of ${appr['amount']} has "
                               f"been approved and issued ({', '.join(rules)}).")
        await self._status(tid, "solved")
        self._finish_ticket(tid, "done", {**outcome, "summary": f"approved and paid ${appr['amount']}"},
                            t["ruleset"] if t else None)
        return {"status": "handled", "summary": f"approved; paid ${appr['amount']}"}

    def _retry_payment_later(self, akey: str) -> None:
        async def again() -> None:
            await asyncio.sleep(self.PAYMENT_RETRY_S)
            await self._pay_approved(akey)  # schedules the next round itself, or escalates
        t = asyncio.get_running_loop().create_task(again())
        self._background.add(t)
        t.add_done_callback(self._background.discard)

    async def resume_pending_payments(self) -> list[dict[str, Any]]:
        """After a restart: finish every approved, unpaid, not-escalated payment (same keys)."""
        return [await self._pay_approved(a["approval_key"]) for a in self.journal.approvals_pending_payment()]

    # --- help desk writes (each once, by key) -----------------------------------------------------

    async def _hd(self, tool: str, tid: str, action: str, **kw: Any) -> None:
        try:
            await self.journal.execute(self.world, tool, F.args(self.fmap, tool, ticket_id=tid, **kw),
                                       business_id=f"ticket:{tid}", action=action)
        except (NeedsReconciliation, ActionFailed) as e:
            # Not money: a duplicate note or reply is harmless but we still never re-send blind.
            log.warning("help desk write not confirmed", extra={"ticket_id": tid, "action": action, "error": str(e)})

    # Customers see the brief's clause names (R1-R12); the change order's internal rule ids are written out.
    CUSTOMER_CLAUSES = {"CHG-HOLIDAY": "holiday returns policy", "CHG-BONUS": "holiday credit bonus",
                        "CHG-LIMIT": "approval limit"}

    async def _reply(self, tid: str, text: str) -> None:
        for internal, clause in self.CUSTOMER_CLAUSES.items():
            text = text.replace(internal, clause)
        await self._hd("helpdesk_reply", tid, "reply", text=f"{text}\n\n{self.signature}")

    async def _note(self, tid: str, text: str) -> None:
        await self._hd("helpdesk_note", tid, "note:" + hashlib.sha256(text.encode()).hexdigest()[:16], text=text)

    async def _status(self, tid: str, status: str) -> None:
        await self._hd("helpdesk_set_status", tid, f"status:{status}", status=status)

    async def _to_person(self, tid: str, why: str) -> None:
        # Keyed by its text: a second, different hand-off on one ticket (e.g. reject, then a conflicting
        # approve) is a second note, not a clash with the first key.
        text = f"For a person: {why}"
        await self._hd("helpdesk_note", tid, "note:to-person:" + hashlib.sha256(text.encode()).hexdigest()[:16],
                       text=text)
        await self._status(tid, "with_person")

    # --- change-order hold ------------------------------------------------------------------------

    async def release_held(self, change_order_id: str) -> list[dict[str, Any]]:
        """Run by the new version after it is live: process every held ticket under the new rules."""
        if not self._covers({"change_order_id": change_order_id}):
            raise RuntimeError(f"version {self.version} does not carry change {change_order_id}")
        out = []
        for h in self.holds.held(change_order_id):
            payload = json.loads(h["payload_json"])
            r = await self.on_ticket(Ctx(h["request_id"], parse_vt(h["virtual_now"])), payload, from_hold=True)
            self.holds.mark(h["request_id"], "processed" if r["status"] != "rejected" else "to_person")
            out.append(r)
        self.holds.finish(change_order_id)
        return out

    async def drain(self) -> None:
        if self._background:
            await asyncio.gather(*self._background, return_exceptions=True)
