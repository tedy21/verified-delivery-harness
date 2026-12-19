"""Three MOCK clients for generalization tests (level L1). Each is data plus a few world tools; nothing in src/ knows them.

  refund       Larkfield Books: the order number is only in the customer's message.
  appointment  Northside Dental: the wanted service and time are only in the message; no money at all.
  inventory    Harbor Hardware: no message; stock -> supplier is a chained lookup, the quantity is computed.

`BriefScript` plays the model. Its answers (questions, mold, checks, extracted facts) were written by hand, so these
fixtures test what the harness can carry out, NOT whether a real model would work the rules out.
"""

from __future__ import annotations

import itertools
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from mocks.fake_world import Faults, _AuthAndFaults

Q = list[tuple[str, str, str]]  # persona, question, answer


@dataclass
class Brief:
    name: str
    client: str
    request: str
    qa: Q
    mold: Callable[[str], dict[str, Any]]
    checks: list[dict[str, Any]]
    read: Callable[[str], dict[str, Any]]  # what a correct reader finds in a message
    tools: Callable[["BriefWorld", Any], None]
    data: dict[str, Any]


@dataclass
class BriefWorld:
    brief: Brief
    tokens: dict[str, str]
    faults: Faults = field(default_factory=Faults)
    http_log: list[dict[str, Any]] = field(default_factory=list)
    factory_calls: list[dict[str, Any]] = field(default_factory=list)
    effects: list[dict[str, Any]] = field(default_factory=list)  # every write that took place
    reads: list[tuple[str, Any]] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)
    _keys: dict[str, tuple[str, Any]] = field(default_factory=dict)
    _ids: Any = field(default_factory=lambda: itertools.count(1))

    def __post_init__(self) -> None:
        self.data = json.loads(json.dumps(self.brief.data))

    def did(self, tool: str) -> list[dict[str, Any]]:
        return [e for e in self.effects if e["tool"] == tool]

    def write(self, tool: str, key: str, result: dict[str, Any] | None = None, **args: Any) -> dict[str, Any]:
        sig = json.dumps(args, sort_keys=True)
        if key in self._keys:
            if self._keys[key][0] != sig:
                raise ValueError("idempotency_key reused with different arguments")
            return self._keys[key][1]
        self.effects.append({"tool": tool, **args})
        self._keys[key] = (sig, result or {"ok": True})
        return self._keys[key][1]

    def build(self) -> Any:
        mcp = FastMCP("brief-mock", stateless_http=True, json_response=True, streamable_http_path="/mcp",
                      transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
        w = self

        @mcp.tool()
        def view() -> dict[str, Any]:
            return {"people": [{"id": p} for p in dict.fromkeys(p for p, _, _ in w.brief.qa)]}

        @mcp.tool()
        def ask_person(persona_id: str, question: str) -> dict[str, Any]:
            return {"reply": next((a for p, q, a in w.brief.qa if (p, q) == (persona_id, question)), "Ask me something specific.")}

        @mcp.tool()
        def mark_build_complete(order_id: str, release: dict[str, Any]) -> dict[str, Any]:
            w.factory_calls.append({"tool": "mark_build_complete", "release": release})
            return {"ok": True}

        w.brief.tools(w, mcp)
        return _AuthAndFaults(mcp.streamable_http_app(), self)


class BriefScript:
    def __init__(self, brief: Brief, mutate: Callable[[dict[str, Any]], None] | None = None) -> None:
        self.brief, self.mutate, self.builder_prompts = brief, mutate, []

    def answer(self, system: str, user: str) -> str:
        if "discovery agent" in system:
            first = "Asked so far (0)" in user
            return json.dumps({"questions": [{"persona_id": p, "question": q} for p, q, _ in self.brief.qa] if first else [],
                               "done": not first})
        if "builder of a delivery harness" in system:
            self.builder_prompts.append(user)
            m = self.brief.mold("ord-1")
            if self.mutate:
                self.mutate(m)
            return json.dumps(m)
        if "independent examiner" in system:
            return json.dumps({"checks": self.brief.checks})
        if "read one customer message" in system:
            return json.dumps(self.brief.read(user.split("<<<")[1].split(">>>")[0]))
        return "{}"


# --- short forms for the hand-written molds ---------------------------------------------------------------------
def rule(order: str, rid: str, kind: str, text: str, q: int, **params: tuple[str, Any]) -> dict[str, Any]:
    return {"id": rid, "kind": kind, "text": text, "source_qids": [f"{order}-q{q}"], "reason": "stated",
            "params": {k: {"type": t, "value": v} for k, (t, v) in params.items()}}


def svc(order: str, tool: str, writes: bool, q: int = 1, amount_field: str | None = None) -> dict[str, Any]:
    return {"tool": tool, "purpose": tool, "writes": writes, "amount_field": amount_field,
            "source_qids": [f"{order}-q{q}"], "reason": "needed"}


def row(rid: str, rules: list[str], prio: int, outcome: str, *when: tuple[Any, ...], amount: Any = None) -> dict[str, Any]:
    return {"id": rid, "implements": rules, "priority": prio, "outcome": outcome, "amount": amount,
            "when": [{"fact": w[0], "op": w[1], "value": w[2] if len(w) > 2 else None} for w in when]}


def ref(x: str) -> dict[str, Any]:
    return {"op": "ref", "args": [x]}


def quotes(brief_qa: Q, order: str, **by_rule: tuple[int, str]) -> dict[str, Any]:
    return {r: [{"qid": f"{order}-q{n}", "speaker": brief_qa[n - 1][0], "kind": "policy", "quote": t}]
            for r, (n, t) in by_rule.items()}


def approval(limit: str) -> dict[str, Any]:
    return {"limit": ref(limit), "request_action": "ask", "approval_id_path": "approval_id",
            "decision_kind": "approval.decided", "event_id_path": "event_id",
            "decision_approval_id_path": "approval_id", "decision_path": "decision",
            "approved_values": ["approved"], "rejected_values": ["rejected"]}


def body(order: str, summary: str, rules: list[Any], kinds: list[tuple[str, str | None, int]], services: list[Any],
         program: dict[str, Any]) -> dict[str, Any]:
    program["rule_basis"] = {r["id"]: "confirmed" for r in rules}
    return {"summary": summary, "rules": rules, "services": services, "rounding": None, "success": [],
            "open_questions": [], "program": program,
            "deliveries": [{"kind": k, "handler": "generic", "business_id": b, "source_qids": [f"{order}-q{q}"],
                            "reason": "stated"} for k, b, q in kinds]}


# --- 1. refunds ---------------------------------------------------------------------------------------------------
REFUND_QA: Q = [
    ("mira", "When do you refund an order?", "We refund the full order total if it was delivered no more than 30 days ago. "
     "Later than that, we decline."),
    ("mira", "What must be true about the customer?", "The order must belong to the customer who wrote in. "
     "If it does not, or anything is unclear, a person looks at it."),
    ("theo", "Which refunds need approval, and what is the most you refund?", "Refunds above $100 need my approval. "
     "We never refund more than the order total."),
    ("theo", "Which events arrive?", "ticket.created with ticket_id, customer_id, message and sent_at. My decision "
     "arrives as approval.decided with event_id, approval_id and decision."),
]


def refund_mold(o: str) -> dict[str, Any]:
    owner = ("order_customer", "eq", {"fact": "customer_id"})
    return body(o, "Refunds for book orders", [
        rule(o, "WINDOW", "window", "refund the order total within 30 days of delivery", 1, days=("int", 30)),
        rule(o, "OWNER", "identification", "the order must belong to the customer who wrote", 2),
        rule(o, "CAP", "cap", "never more than the order total", 3),
        rule(o, "LIMIT", "threshold", "refunds above $100 need approval", 3, limit=("money", "100.00")),
    ], [("ticket.created", "ticket_id", 4), ("approval.decided", None, 4)],
        [svc(o, "orders_find", False), svc(o, "payments_refund", True, amount_field="amount_cents"),
         svc(o, "tickets_reply", True), svc(o, "tickets_to_person", True, 2), svc(o, "approvals_request", True, 3)],
        {"deliveries": [{"kind": "ticket.created", "role": "case", "business_id_path": "ticket_id", "text_path": "message"},
                        {"kind": "approval.decided", "role": "approval_decision"}],
         "facts": [{"name": "customer_id", "type": "string", "source": "payload", "path": "customer_id"},
                   {"name": "sent_at", "type": "datetime", "source": "payload", "path": "sent_at"},
                   {"name": "order_number", "type": "string", "source": "extract", "description": "the order number"},
                   {"name": "order_customer", "type": "string", "source": "lookup", "lookup": "order", "path": "order.customer_id"},
                   {"name": "delivered_on", "type": "date", "source": "lookup", "lookup": "order", "path": "order.delivered_on"},
                   {"name": "total_cents", "type": "int", "source": "lookup", "lookup": "order", "path": "order.total_cents"},
                   {"name": "total", "type": "money", "source": "derived", "expr": {"op": "mul", "args": ["fact:total_cents", "0.01"]}},
                   {"name": "age_days", "type": "int", "source": "derived",
                    "expr": {"op": "days_between", "args": ["fact:delivered_on", "fact:sent_at"]}}],
         "lookups": [{"id": "order", "tool": "orders_find", "args": {"number": "{fact.order_number}"}}],
         "rules": [row("r-owner", ["OWNER"], 10, "person", ("order_customer", "ne", {"fact": "customer_id"})),
                   row("r-late", ["WINDOW"], 20, "declined", ("age_days", "gt", {"param": "WINDOW.days"})),
                   row("r-pay", ["WINDOW", "OWNER", "CAP"], 30, "refund", owner,
                       ("age_days", "le", {"param": "WINDOW.days"}), amount=ref("fact:total"))],
         "outcomes": [{"name": "refund", "steps": ["pay", "reply"], "money_action": "pay", "reply": "We refunded ${amount}."},
                      {"name": "declined", "steps": ["reply"], "reply": "This order is past our refund window."},
                      {"name": "person", "steps": ["hand"], "escalate": True}],
         "actions": [{"id": "pay", "tool": "payments_refund", "money": True, "amount_arg": "amount_cents",
                      "amount_unit": "cents", "cap": ref("fact:total"),
                      "args": {"number": "{fact.order_number}", "amount_cents": "{amount}"}},
                     {"id": "reply", "tool": "tickets_reply", "args": {"ticket_id": "{business_id}", "text": "{reply}"}},
                     {"id": "hand", "tool": "tickets_to_person", "args": {"ticket_id": "{business_id}", "note": "{reason}"}},
                     {"id": "ask", "tool": "approvals_request", "amount_unit": "cents",
                      "args": {"subject": "{business_id}", "amount_cents": "{amount}"}}],
         "escalate_outcome": "person", "approval": approval("param:LIMIT.limit"),
         "evidence": quotes(REFUND_QA, o,
                            WINDOW=(1, "We refund the full order total if it was delivered no more than 30 days ago."),
                            OWNER=(2, "The order must belong to the customer who wrote in."),
                            CAP=(3, "We never refund more than the order total."),
                            LIMIT=(3, "Refunds above $100 need my approval."))})


def refund_tools(w: BriefWorld, mcp: Any) -> None:
    @mcp.tool()
    def orders_find(number: str) -> dict[str, Any]:
        w.reads.append(("orders_find", number))
        return {"order": w.data["orders"][number]}

    @mcp.tool()
    def payments_refund(number: str, amount_cents: int, idempotency_key: str) -> dict[str, Any]:
        return w.write("payments_refund", idempotency_key, number=number, amount_cents=amount_cents)

    @mcp.tool()
    def orders_close(number: str, idempotency_key: str) -> dict[str, Any]:
        raise ValueError("order system refused")

    @mcp.tool()
    def tickets_reply(ticket_id: str, text: str, idempotency_key: str) -> dict[str, Any]:
        return w.write("tickets_reply", idempotency_key, ticket_id=ticket_id, text=text)

    @mcp.tool()
    def tickets_to_person(ticket_id: str, note: str, idempotency_key: str) -> dict[str, Any]:
        return w.write("tickets_to_person", idempotency_key, ticket_id=ticket_id, note=note)

    @mcp.tool()
    def approvals_request(subject: str, amount_cents: int, idempotency_key: str) -> dict[str, Any]:
        return w.write("approvals_request", idempotency_key, {"approval_id": f"ap-{next(w._ids)}"}, subject=subject,
                       amount_cents=amount_cents)


_OWN = {"order_number": "1", "customer_id": "c1", "order_customer": "c1", "sent_at": "2026-12-18"}
REFUND = Brief(
    "refund", "Larkfield Books", "Handle refund requests from our customers.", REFUND_QA, refund_mold,
    [{"id": "x30", "rule_ids": ["WINDOW", "CAP"], "facts": {**_OWN, "delivered_on": "2026-11-18", "total_cents": 2500},
      "expect": {"outcome_in": ["refund"], "amount": "25.00", "needs_approval": False}},
     {"id": "x31", "rule_ids": ["WINDOW"], "facts": {**_OWN, "delivered_on": "2026-11-17", "total_cents": 2500},
      "expect": {"outcome_in": ["declined"]}},
     {"id": "x-other", "rule_ids": ["OWNER"], "facts": {**_OWN, "order_customer": "c2", "delivered_on": "2026-12-10",
                                                        "total_cents": 2500}, "expect": {"outcome_in": ["person"]}},
     {"id": "x100", "rule_ids": ["LIMIT"], "facts": {**_OWN, "delivered_on": "2026-12-10", "total_cents": 10000},
      "expect": {"amount": "100.00", "needs_approval": False}},
     {"id": "x100+", "rule_ids": ["LIMIT"], "facts": {**_OWN, "delivered_on": "2026-12-10", "total_cents": 10001},
      "expect": {"amount": "100.01", "needs_approval": True}}],
    lambda t: {"order_number": m.group(0) if (m := re.search(r"LB-\d+", t)) else None},
    refund_tools,
    {"orders": {"LB-1": {"customer_id": "c1", "delivered_on": "2026-12-10", "total_cents": 2500},
                "LB-2": {"customer_id": "c1", "delivered_on": "2026-10-01", "total_cents": 2500},
                "LB-3": {"customer_id": "c9", "delivered_on": "2026-12-10", "total_cents": 4000},
                "LB-4": {"customer_id": "c1", "delivered_on": "2026-12-10", "total_cents": 15000}}})


# --- 2. appointments ------------------------------------------------------------------------------------------------
APPT_QA: Q = [
    ("june", "When can a patient book?", "We book any free slot at least 1 day ahead. If the slot is taken we say so."),
    ("june", "What goes to a person?", "Pain or an emergency goes to the front desk, and so does anything unclear."),
    ("june", "Which events arrive?", "message.received with thread_id, patient_id, body and sent_at."),
]


def appt_mold(o: str) -> dict[str, Any]:
    return body(o, "Appointment booking", [
        rule(o, "NOTICE", "window", "book at least 1 day ahead", 1, days=("int", 1)),
        rule(o, "FREE", "guard", "only free slots are booked", 1),
        rule(o, "URGENT", "handoff", "pain or emergencies go to the front desk", 2),
    ], [("message.received", "thread_id", 3)],
        [svc(o, "calendar_check", False), svc(o, "calendar_book", True), svc(o, "messages_send", True),
         svc(o, "desk_handoff", True, 2)],
        {"deliveries": [{"kind": "message.received", "role": "case", "business_id_path": "thread_id", "text_path": "body"}],
         "facts": [{"name": "sent_at", "type": "datetime", "source": "payload", "path": "sent_at"},
                   {"name": "urgent", "type": "bool", "source": "extract", "description": "pain or an emergency"},
                   {"name": "service", "type": "enum", "source": "extract", "values": ["cleaning", "checkup"]},
                   {"name": "start", "type": "datetime", "source": "extract", "description": "requested start"},
                   {"name": "free", "type": "bool", "source": "lookup", "lookup": "slot", "path": "free"},
                   {"name": "notice", "type": "int", "source": "derived",
                    "expr": {"op": "days_between", "args": ["fact:sent_at", "fact:start"]}}],
         "lookups": [{"id": "slot", "tool": "calendar_check", "args": {"service": "{fact.service}", "start": "{fact.start}"}}],
         "rules": [row("a-urgent", ["URGENT"], 10, "desk", ("urgent", "is_true")),
                   row("a-short", ["NOTICE"], 20, "too_soon", ("notice", "lt", {"param": "NOTICE.days"})),
                   row("a-taken", ["FREE"], 30, "taken", ("free", "is_false")),
                   row("a-book", ["NOTICE", "FREE"], 40, "booked", ("free", "is_true"),
                       ("service", "present"), ("notice", "ge", {"param": "NOTICE.days"}))],
         "outcomes": [{"name": "booked", "steps": ["book", "send"], "reply": "You are booked: {fact.service}, {fact.start}."},
                      {"name": "taken", "steps": ["send"], "reply": "That time is taken."},
                      {"name": "too_soon", "steps": ["send"], "reply": "We need a day's notice."},
                      {"name": "desk", "steps": ["hand"], "escalate": True}],
         "actions": [{"id": "book", "tool": "calendar_book",
                      "args": {"patient_id": "{payload.patient_id}", "service": "{fact.service}", "start": "{fact.start}"}},
                     {"id": "send", "tool": "messages_send", "args": {"thread_id": "{business_id}", "text": "{reply}"}},
                     {"id": "hand", "tool": "desk_handoff", "args": {"thread_id": "{business_id}", "note": "{reason}"}}],
         "escalate_outcome": "desk"})


def appt_tools(w: BriefWorld, mcp: Any) -> None:
    @mcp.tool()
    def calendar_check(service: str, start: str) -> dict[str, Any]:
        w.reads.append(("calendar_check", start))
        return {"free": start[:16] not in w.data["taken"]}

    @mcp.tool()
    def calendar_book(patient_id: str, service: str, start: str, idempotency_key: str) -> dict[str, Any]:
        if start[:16] in w.data["taken_since_check"]:
            raise ValueError("slot no longer available")
        return w.write("calendar_book", idempotency_key, patient_id=patient_id, service=service, start=start)

    @mcp.tool()
    def messages_send(thread_id: str, text: str, idempotency_key: str) -> dict[str, Any]:
        return w.write("messages_send", idempotency_key, thread_id=thread_id, text=text)

    @mcp.tool()
    def desk_handoff(thread_id: str, note: str, idempotency_key: str) -> dict[str, Any]:
        return w.write("desk_handoff", idempotency_key, thread_id=thread_id, note=note)


def read_appt(t: str) -> dict[str, Any]:
    start = re.search(r"\d{4}-\d\d-\d\d \d\d:\d\d", t)
    return {"urgent": "pain" in t, "service": next((s for s in ("cleaning", "checkup") if s in t), None),
            "start": start.group(0).replace(" ", "T") if start else None}


_SLOT = {"sent_at": "2026-12-18T09:00:00Z", "urgent": False, "service": "cleaning", "start": "2026-12-19T10:00", "free": True}
APPOINTMENT = Brief(
    "appointment", "Northside Dental", "Let patients book appointments by message.", APPT_QA, appt_mold,
    [{"id": "x1day", "rule_ids": ["NOTICE", "FREE"], "facts": _SLOT, "expect": {"outcome_in": ["booked"]}},
     {"id": "x-same-day", "rule_ids": ["NOTICE"], "facts": {**_SLOT, "start": "2026-12-18T15:00"},
      "expect": {"outcome_in": ["too_soon"]}},
     {"id": "x-taken", "rule_ids": ["FREE"], "facts": {**_SLOT, "free": False}, "expect": {"outcome_in": ["taken"]}},
     {"id": "x-pain", "rule_ids": ["URGENT"], "facts": {**_SLOT, "urgent": True}, "expect": {"outcome_in": ["desk"]}}],
    read_appt, appt_tools, {"taken": ["2026-12-21T10:00"], "taken_since_check": ["2026-12-22T10:00"]})


# --- 3. inventory -----------------------------------------------------------------------------------------------------
STOCK_QA: Q = [
    ("ravi", "When do you reorder and how much?", "When stock on hand is below the reorder point we order up to the target level "
     "from the item's supplier. Otherwise we do nothing."),
    ("ravi", "Which suppliers can you use?", "We order only from active suppliers; otherwise a buyer decides."),
    ("lena", "What are the spending limits?", "A purchase order above $500 needs my approval. "
     "We never spend more than $2000 in one go."),
    ("lena", "Which events arrive?", "stock.low with event_id, sku and site. My decision arrives as approval.decided "
     "with event_id, approval_id and decision."),
]


def stock_mold(o: str) -> dict[str, Any]:
    return body(o, "Stock reordering", [
        rule(o, "REORDER", "formula", "below the reorder point, order up to the target level", 1),
        rule(o, "ACTIVE", "guard", "only active suppliers", 2),
        rule(o, "LIMIT", "threshold", "orders above $500 need approval", 3, limit=("money", "500.00")),
        rule(o, "CAP", "cap", "an order never exceeds $2000", 3, cap=("money", "2000.00")),
    ], [("stock.low", "event_id", 4), ("approval.decided", None, 4)],
        [svc(o, "stock_get", False), svc(o, "supplier_get", False, 2), svc(o, "purchase_create", True, amount_field="total_cents"),
         svc(o, "buyer_task", True, 2), svc(o, "approvals_request", True, 3)],
        {"deliveries": [{"kind": "stock.low", "role": "case", "business_id_path": "event_id"},
                        {"kind": "approval.decided", "role": "approval_decision"}],
         "facts": [{"name": n, "type": t, "source": "lookup", "lookup": "stock", "path": n} for n, t in
                   (("on_hand", "int"), ("reorder_point", "int"), ("target", "int"), ("unit_cents", "int"), ("supplier_id", "string"))]
         + [{"name": "active", "type": "bool", "source": "lookup", "lookup": "supplier", "path": "active"},
            {"name": "quantity", "type": "int", "source": "derived", "expr": {"op": "sub", "args": ["fact:target", "fact:on_hand"]}},
            {"name": "cost", "type": "money", "source": "derived",
             "expr": {"op": "mul", "args": ["fact:quantity", "fact:unit_cents", "0.01"]}}],
         # listed before the lookup it depends on: the order of this list must not matter
         "lookups": [{"id": "supplier", "tool": "supplier_get", "args": {"supplier_id": "{fact.supplier_id}"}},
                     {"id": "stock", "tool": "stock_get", "args": {"sku": "{payload.sku}", "site": "{payload.site}"}}],
         "rules": [row("s-enough", ["REORDER"], 10, "nothing", ("on_hand", "ge", {"fact": "reorder_point"})),
                   row("s-inactive", ["ACTIVE"], 20, "buyer", ("active", "is_false")),
                   row("s-order", ["REORDER", "ACTIVE"], 30, "ordered", ("active", "is_true"),
                       ("on_hand", "lt", {"fact": "reorder_point"}), amount=ref("fact:cost"))],
         "outcomes": [{"name": "ordered", "steps": ["buy"], "money_action": "buy"}, {"name": "nothing", "steps": []},
                      {"name": "buyer", "steps": ["hand"], "escalate": True}],
         "actions": [{"id": "buy", "tool": "purchase_create", "money": True, "amount_arg": "total_cents", "amount_unit": "cents",
                      "cap": ref("param:CAP.cap"),
                      "args": {"sku": "{payload.sku}", "supplier_id": "{fact.supplier_id}", "quantity": "{fact.quantity}",
                               "total_cents": "{amount}"}},
                     {"id": "hand", "tool": "buyer_task", "args": {"ref": "{business_id}", "note": "{reason}"}},
                     {"id": "ask", "tool": "approvals_request", "amount_unit": "cents",
                      "args": {"subject": "{business_id}", "amount_cents": "{amount}"}}],
         "escalate_outcome": "buyer", "approval": approval("param:LIMIT.limit"),
         "evidence": quotes(STOCK_QA, o,
                            REORDER=(1, "When stock on hand is below the reorder point we order up to the target level"),
                            ACTIVE=(2, "We order only from active suppliers"),
                            LIMIT=(3, "A purchase order above $500 needs my approval."),
                            CAP=(3, "We never spend more than $2000 in one go."))})


def stock_tools(w: BriefWorld, mcp: Any) -> None:
    @mcp.tool()
    def stock_get(sku: str, site: str) -> dict[str, Any]:
        w.reads.append(("stock_get", sku))
        return w.data["stock"][sku]

    @mcp.tool()
    def supplier_get(supplier_id: str) -> dict[str, Any]:
        w.reads.append(("supplier_get", supplier_id))
        return {"active": w.data["suppliers"][supplier_id]}

    @mcp.tool()
    def purchase_create(sku: str, supplier_id: str, quantity: int, total_cents: int, idempotency_key: str) -> dict[str, Any]:
        return w.write("purchase_create", idempotency_key, sku=sku, supplier_id=supplier_id, quantity=quantity,
                       total_cents=total_cents)

    @mcp.tool()
    def buyer_task(ref: str, note: str, idempotency_key: str) -> dict[str, Any]:
        return w.write("buyer_task", idempotency_key, ref=ref, note=note)

    @mcp.tool()
    def approvals_request(subject: str, amount_cents: int, idempotency_key: str) -> dict[str, Any]:
        return w.write("approvals_request", idempotency_key, {"approval_id": f"ap-{next(w._ids)}"}, subject=subject,
                       amount_cents=amount_cents)


def _stock(on_hand: int, unit: int, **kw: Any) -> dict[str, Any]:
    return {"on_hand": on_hand, "reorder_point": 10, "target": 50, "unit_cents": unit, "supplier_id": "s1", **kw}


INVENTORY = Brief(
    "inventory", "Harbor Hardware", "Keep our shelves stocked.", STOCK_QA, stock_mold,
    [{"id": "x9", "rule_ids": ["REORDER", "CAP"], "facts": {**_stock(9, 100), "active": True},
      "expect": {"outcome_in": ["ordered"], "amount": "41.00", "needs_approval": False}},
     {"id": "x10", "rule_ids": ["REORDER"], "facts": {**_stock(10, 100), "active": True}, "expect": {"outcome_in": ["nothing"]}},
     {"id": "x-inactive", "rule_ids": ["ACTIVE"], "facts": {**_stock(9, 100), "active": False}, "expect": {"outcome_in": ["buyer"]}},
     {"id": "x500", "rule_ids": ["LIMIT"], "facts": {**_stock(0, 1000), "active": True},
      "expect": {"amount": "500.00", "needs_approval": False}},
     {"id": "x500+", "rule_ids": ["LIMIT"], "facts": {**_stock(0, 1001), "active": True},
      "expect": {"amount": "500.50", "needs_approval": True}},
     {"id": "x2000+", "rule_ids": ["CAP"], "facts": {**_stock(0, 4001), "active": True}, "expect": {"outcome_in": ["buyer"]}}],
    lambda t: {}, stock_tools,
    {"stock": {"bolt": _stock(5, 100), "nail": _stock(30, 100), "saw": _stock(0, 2000), "drill": _stock(0, 9000),
               "glue": _stock(5, 100, supplier_id="s2")}, "suppliers": {"s1": True, "s2": False}})

BRIEFS = {b.name: b for b in (REFUND, APPOINTMENT, INVENTORY)}
