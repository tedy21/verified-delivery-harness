"""MOCK Halden Trail world (verification level L1). Not Sim Hours, not its schemas.

Tool and argument NAMES copy the Sim Hours practice-run page (15 Dec 2026): amounts in cents, the
shipping fee as line SHIP, refunds refused above a line's remaining amount (exceeds_remaining). Response
JSON keys are our reading of that page's descriptions (BLOCKERS FM-1). This world exists to
test the app's behaviour end to end: exactly-once money, approvals arriving twice, the help-desk
outage, ambiguous refunds, the per-line cap (payments_refund refuses more than the line's remaining
paid amount, as the brief says), and the change order.

Every write remembers its idempotency_key: a repeated key returns the first result and changes
nothing (the behaviour the brief's E2 walk-through describes: "The app sees the refund already exists
for that key and changes nothing"). `faults.idempotency = False` turns that off for worst-case tests.
"""

from __future__ import annotations

import asyncio
import itertools
import json
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from mocks.fake_world import Faults, _AuthAndFaults


@dataclass
class HaldenWorld:
    tokens: dict[str, str]
    faults: Faults = field(default_factory=Faults)
    tickets: dict[str, dict[str, Any]] = field(default_factory=dict)
    orders: dict[str, dict[str, Any]] = field(default_factory=dict)
    returns_by_customer: dict[str, int] = field(default_factory=dict)
    down_tools: set[str] = field(default_factory=set)  # tools answering 503 (no effect) while listed
    out_of_stock: set[str] = field(default_factory=set)  # line ids
    money: list[dict[str, Any]] = field(default_factory=list)  # every refund/credit applied
    replies: dict[str, list[str]] = field(default_factory=dict)
    notes: dict[str, list[str]] = field(default_factory=dict)
    status: dict[str, str] = field(default_factory=dict)
    approvals: dict[str, dict[str, Any]] = field(default_factory=dict)
    factory_calls: list[dict[str, Any]] = field(default_factory=list)
    http_log: list[dict[str, Any]] = field(default_factory=list)
    effects: list[dict[str, Any]] = field(default_factory=list)
    slow_tools: dict[str, float] = field(default_factory=dict)  # tool -> delay after the effect (once)
    _keys: dict[str, tuple[str, str]] = field(default_factory=dict)
    _ids: Any = field(default_factory=lambda: itertools.count(1))

    def _sum(self, kind: str, order_id: str, line_id: str) -> int:
        return sum(m["amount"] for m in self.money
                   if m["order_id"] == order_id and m["line_id"] == line_id and m["kind"] == kind)

    def refunded(self, order_id: str, line_id: str) -> int:
        return self._sum("refund", order_id, line_id)

    def credited(self, order_id: str, line_id: str) -> int:
        return self._sum("credit", order_id, line_id)

    def build(self) -> Any:
        mcp = FastMCP("halden-mock", stateless_http=True, json_response=True, streamable_http_path="/mcp",
                      transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
        w = self
        self.mcp = mcp  # tests call tools directly

        async def once(tool: str, key: str, args: dict[str, Any], fn: Any) -> dict[str, Any]:
            if tool in w.down_tools:  # the inner 503 body recorded in Run 3 (TK-122); nothing applied
                return {"error": "service_unavailable", "status": 503}
            sig = json.dumps(args, sort_keys=True)
            if w.faults.idempotency and key in w._keys:
                prev_sig, prev = w._keys[key]
                if prev_sig != sig:
                    raise ValueError("idempotency_key reused with different arguments")
                return json.loads(prev)
            result = fn()
            w.effects.append({"tool": tool, "key": key, **args})
            w._keys[key] = (sig, json.dumps(result))
            delay = w.slow_tools.pop(tool, 0.0)
            if delay:
                await asyncio.sleep(delay)
            return result

        @mcp.tool()
        def view() -> dict[str, Any]:
            return {"virtual_now": "2026-12-14T09:00:00Z", "people": ["rosa", "tomas", "ivy", "sam"]}

        @mcp.tool()
        def ask_person(persona_id: str, question: str) -> str:
            w.factory_calls.append({"tool": "ask_person", "persona_id": persona_id})
            return f"MOCK answer from {persona_id}"

        @mcp.tool()
        def mark_build_complete(order_id: str, release: dict[str, Any]) -> dict[str, Any]:
            w.factory_calls.append({"tool": "mark_build_complete", "order_id": order_id, "release": release})
            return {"ok": True}

        @mcp.tool()
        def report_change_live(order_id: str, version: str, commit_sha: str) -> dict[str, Any]:
            w.factory_calls.append({"tool": "report_change_live", "order_id": order_id, "version": version})
            return {"ok": True}

        @mcp.tool()
        def helpdesk_get_ticket(ticket_id: str) -> dict[str, Any]:
            if ticket_id not in w.tickets:
                raise ValueError(f"no ticket {ticket_id}")
            t = w.tickets[ticket_id]  # real shape (run 1 debrief): top-level text + nested ticket
            inner = {"id": ticket_id, "channel": t.get("channel", "email"), "created_at": t.get("created_at"),
                     "customer": t.get("customer"), "email": t.get("email"), "order_id": t.get("order_id") or "",
                     "status": t.get("status", "open"), "text": t.get("text", "")}
            return {"ticket_id": ticket_id, "text": t.get("text", ""), "ticket": inner, "merged_into": "",
                    "notes": 0, "replies": 0}

        @mcp.tool()
        async def helpdesk_reply(ticket_id: str, text: str, idempotency_key: str) -> dict[str, Any]:
            return await once("helpdesk_reply", idempotency_key, {"ticket_id": ticket_id, "text": text},
                              lambda: (w.replies.setdefault(ticket_id, []).append(text), {"ok": True})[1])

        @mcp.tool()
        async def helpdesk_note(ticket_id: str, text: str, idempotency_key: str) -> dict[str, Any]:
            return await once("helpdesk_note", idempotency_key, {"ticket_id": ticket_id, "text": text},
                              lambda: (w.notes.setdefault(ticket_id, []).append(text), {"ok": True})[1])

        @mcp.tool()
        async def helpdesk_set_status(ticket_id: str, status: str, idempotency_key: str) -> dict[str, Any]:
            if status not in ("waiting_on_customer", "with_person", "solved", "open"):
                raise ValueError(f"bad status {status}")
            return await once("helpdesk_set_status", idempotency_key, {"ticket_id": ticket_id, "status": status},
                              lambda: (w.status.__setitem__(ticket_id, status), {"ok": True})[1])

        @mcp.tool()
        def helpdesk_customer_returns(customer: str, days: int) -> dict[str, Any]:
            return {"count": w.returns_by_customer.get(customer, 0)}

        @mcp.tool()
        def payments_get_order(order_id: str) -> dict[str, Any]:
            if order_id not in w.orders:
                raise ValueError(f"no order {order_id}")
            o = json.loads(json.dumps(w.orders[order_id]))
            for ln in o["lines"]:
                ln["refunded"] = w.refunded(order_id, ln["line_id"])
                ln["credited"] = w.credited(order_id, ln["line_id"])
                ln["remaining"] = ln["paid"] - ln["refunded"] - ln["credited"]
            # Real shape (run 1 debrief): wrapped in "order", key "id", lines keyed by line id.
            o["id"] = o.pop("order_id")
            o["lines"] = {ln["line_id"]: ln for ln in o["lines"]}
            return {"order": o}

        @mcp.tool()
        def payments_find_orders(query: str) -> dict[str, Any]:
            return {"orders": [o["order_id"] for o in w.orders.values() if query in (o["email"], o["customer"])]}

        def _remaining(order_id: str, line_id: str) -> int:
            ln = next(x for x in w.orders[order_id]["lines"] if x["line_id"] == line_id)
            return ln["paid"] - w.refunded(order_id, line_id) - w.credited(order_id, line_id)

        def _money(kind: str, order_id: str, line_id: str, amount: int) -> dict[str, Any]:
            if not isinstance(amount, int):
                raise ValueError("amount must be whole cents")
            if amount > _remaining(order_id, line_id):
                raise ValueError("exceeds_remaining")
            w.money.append({"kind": kind, "order_id": order_id, "line_id": line_id, "amount": amount})
            return {"ok": True, "id": f"{kind}-{next(w._ids)}"}

        @mcp.tool()
        async def payments_refund(order_id: str, line_id: str, amount: int, reason: str,
                                  idempotency_key: str) -> dict[str, Any]:
            return await once("payments_refund", idempotency_key,
                              {"order_id": order_id, "line_id": line_id, "amount": amount},
                              lambda: _money("refund", order_id, line_id, amount))

        @mcp.tool()
        async def payments_credit(order_id: str, line_id: str, amount: int, customer: str, reason: str,
                                  idempotency_key: str) -> dict[str, Any]:
            return await once("payments_credit", idempotency_key,
                              {"order_id": order_id, "line_id": line_id, "amount": amount, "customer": customer},
                              lambda: _money("credit", order_id, line_id, amount))

        @mcp.tool()
        async def payments_exchange(order_id: str, line_id: str, sku: str, idempotency_key: str) -> dict[str, Any]:
            return await once("payments_exchange", idempotency_key, {"order_id": order_id, "line_id": line_id, "sku": sku},
                              lambda: {"ok": True})

        @mcp.tool()
        async def payments_replacement(order_id: str, line_id: str, idempotency_key: str) -> dict[str, Any]:
            return await once("payments_replacement", idempotency_key, {"order_id": order_id, "line_id": line_id},
                              lambda: _replace(line_id))

        def _replace(line_id: str) -> dict[str, Any]:
            # Live catalog (Run 3): "refused when it is out of stock (out_of_stock)": a tool error, not a flag.
            if line_id in w.out_of_stock:
                raise ValueError("out_of_stock")
            return {"ok": True, "line_id": line_id}

        @mcp.tool()
        async def payments_label(order_id: str, line_id: str, free: bool, idempotency_key: str) -> dict[str, Any]:
            return await once("payments_label", idempotency_key, {"order_id": order_id, "line_id": line_id, "free": free},
                              lambda: {"ok": True})

        @mcp.tool()
        async def teamchat_request_approval(channel: str, subject: str, amount: int, reason: str,
                                            idempotency_key: str) -> dict[str, Any]:
            def make() -> dict[str, Any]:
                aid = f"appr-{next(w._ids)}"
                w.approvals[aid] = {"channel": channel, "subject": subject, "amount": amount, "reason": reason}
                return {"approval_id": aid}
            return await once("teamchat_request_approval", idempotency_key,
                              {"channel": channel, "subject": subject, "amount": amount, "reason": reason}, make)

        @mcp.tool()
        async def teamchat_post(channel: str, text: str, idempotency_key: str) -> dict[str, Any]:
            return await once("teamchat_post", idempotency_key, {"channel": channel, "text": text}, lambda: {"ok": True})

        return _AuthAndFaults(mcp.streamable_http_app(), self)
