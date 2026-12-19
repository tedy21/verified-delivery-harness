"""MOCK world for an UNKNOWN client (verification level L1). Invented for tests; not Sim Hours, not Friday's client.

Brookside Water: a utility whose customers ask for service credits after outages. Nothing here resembles the
refund desk: different people, tools, delivery kinds (case.opened, approval.decided, schedule.daily_digest)
and money in cents. Its people answer only questions that name their topic, so discovery has to ask the
right person the right thing. Writes remember their idempotency_key; billing refuses credits above what is
left of the account's yearly credit allowance.
"""

from __future__ import annotations

import itertools
import json
from dataclasses import dataclass, field
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from mocks.fake_world import Faults, _AuthAndFaults

# persona -> [(words any of which the question must contain, answer)]
KNOWLEDGE: dict[str, list[tuple[tuple[str, ...], str]]] = {
    "dana": [(("cap", "maximum", "most", "limit"),  # before the rate: "maximum on credits" is about the cap
              "Credits in one year can never exceed one monthly charge per account, counting earlier credits."),
             (("credit", "outage", "compensat"),
              "For each full hour of outage we credit 2% of the customer's monthly charge. Outages under 4 hours "
              "get nothing."),
             (("person", "escalat", "staff", "human"),
              "Anything that is not an outage complaint goes to a person. Billing errors too.")],
    "omar": [(("approv", "sign off", "threshold"),
              "Any single credit above $50 needs my approval; I answer in the ops channel. My decision arrives as "
              "approval.decided with event_id, approval_id and decision approved or rejected. It can come twice."),
             (("event", "deliver", "arrive", "digest", "schedule"),
              "Cases arrive as case.opened with case_id, account_id, text and opened_at. A schedule.daily_digest "
              "also arrives; nothing needs doing for it.")],
}


@dataclass
class UnknownWorld:
    tokens: dict[str, str] = field(default_factory=dict)
    faults: Faults = field(default_factory=Faults)
    knowledge: dict[str, list[tuple[tuple[str, ...], str]]] = field(default_factory=lambda: {k: list(v) for k, v in KNOWLEDGE.items()})
    accounts: dict[str, dict[str, Any]] = field(default_factory=dict)
    credits: list[dict[str, Any]] = field(default_factory=list)
    replies: dict[str, list[str]] = field(default_factory=dict)
    escalations: dict[str, list[str]] = field(default_factory=dict)
    approvals: dict[str, dict[str, Any]] = field(default_factory=dict)
    factory_calls: list[dict[str, Any]] = field(default_factory=list)
    effects: list[dict[str, Any]] = field(default_factory=list)
    http_log: list[dict[str, Any]] = field(default_factory=list)
    _keys: dict[str, tuple[str, str]] = field(default_factory=dict)
    _ids: Any = field(default_factory=lambda: itertools.count(1))

    def credited(self, account_id: str) -> int:
        return sum(c["amount_cents"] for c in self.credits if c["account_id"] == account_id)

    def build(self) -> Any:
        mcp = FastMCP("unknown-mock", stateless_http=True, json_response=True, streamable_http_path="/mcp",
                      transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
        w = self

        def once(tool: str, key: str, args: dict[str, Any], fn: Any) -> dict[str, Any]:
            sig = json.dumps(args, sort_keys=True)
            if key in w._keys:
                prev_sig, prev = w._keys[key]
                if prev_sig != sig:
                    raise ValueError("idempotency_key reused with different arguments")
                return json.loads(prev)
            result = fn()
            w.effects.append({"tool": tool, "key": key, **args})
            w._keys[key] = (sig, json.dumps(result))
            return result

        @mcp.tool()
        def view() -> dict[str, Any]:
            return {"virtual_now": "2026-12-18T08:00:00Z",
                    "people": [{"id": "dana", "role": "billing lead"}, {"id": "omar", "role": "operations manager"}],
                    "actions": ["ask_person", "crm_get_account", "billing_credit", "crm_reply", "crm_escalate",
                                "ops_request_approval"]}

        @mcp.tool()
        def ask_person(persona_id: str, question: str) -> dict[str, Any]:
            w.factory_calls.append({"tool": "ask_person", "persona_id": persona_id, "question": question})
            q = question.lower()
            for words, answer in w.knowledge.get(persona_id, []):
                if any(x in q for x in words):
                    return {"persona_id": persona_id, "reply": answer}
            return {"persona_id": persona_id, "reply": "I'm not sure what you mean; ask me something specific."}

        @mcp.tool()
        def mark_build_complete(order_id: str, release: dict[str, Any]) -> dict[str, Any]:
            w.factory_calls.append({"tool": "mark_build_complete", "order_id": order_id, "release": release})
            return {"ok": True}

        @mcp.tool()
        def report_change_live(order_id: str, version: str, commit_sha: str) -> dict[str, Any]:
            w.factory_calls.append({"tool": "report_change_live", "order_id": order_id, "version": version,
                                    "commit_sha": commit_sha})
            return {"ok": True}

        @mcp.tool(description="Read an account: plan, monthly charge and credits this year, in cents.")
        def crm_get_account(account_id: str) -> dict[str, Any]:
            a = w.accounts.get(account_id)
            if a is None:
                raise ValueError("unknown account")
            return {"account": {**a, "credited_this_year_cents": w.credited(account_id) + a.get("earlier_cents", 0)}}

        @mcp.tool(description="Credit an account, in cents. Refused above the yearly allowance.")
        def billing_credit(account_id: str, amount_cents: int, reason: str, idempotency_key: str) -> dict[str, Any]:
            def make() -> dict[str, Any]:
                a = w.accounts[account_id]
                left = a["monthly_charge_cents"] - w.credited(account_id) - a.get("earlier_cents", 0)
                if amount_cents > left:
                    raise ValueError("exceeds yearly allowance")
                w.credits.append({"account_id": account_id, "amount_cents": amount_cents, "reason": reason})
                return {"credit_id": f"cr-{next(w._ids)}"}
            return once("billing_credit", idempotency_key, {"account_id": account_id, "amount_cents": amount_cents,
                                                            "reason": reason}, make)

        @mcp.tool(description="Reply to the customer on a case.")
        def crm_reply(case_id: str, text: str, idempotency_key: str) -> dict[str, Any]:
            return once("crm_reply", idempotency_key, {"case_id": case_id, "text": text},
                        lambda: (w.replies.setdefault(case_id, []).append(text), {"ok": True})[1])

        @mcp.tool(description="Hand a case to a person with a note.")
        def crm_escalate(case_id: str, note: str, idempotency_key: str) -> dict[str, Any]:
            return once("crm_escalate", idempotency_key, {"case_id": case_id, "note": note},
                        lambda: (w.escalations.setdefault(case_id, []).append(note), {"ok": True})[1])

        @mcp.tool(description="Ask operations to approve a credit, in cents.")
        def ops_request_approval(subject: str, amount_cents: int, idempotency_key: str) -> dict[str, Any]:
            def make() -> dict[str, Any]:
                aid = f"ap-{next(w._ids)}"
                w.approvals[aid] = {"subject": subject, "amount_cents": amount_cents}
                return {"approval_id": aid}
            return once("ops_request_approval", idempotency_key, {"subject": subject, "amount_cents": amount_cents},
                        make)

        return _AuthAndFaults(mcp.streamable_http_app(), self)
