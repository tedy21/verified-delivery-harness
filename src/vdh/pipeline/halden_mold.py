"""The Halden Trail mold, built from the brief's worked case (decision of 15 Dec: build from the brief).

Provenance: every confirmed decision cites a `brief.*` qid. Those qids live in an evidence file
written by `write_brief_evidence`, one line per quoted passage of the brief, so the mold validator's
MOLD-1 check (cited qids exist) holds and a reader can see exactly which sentence a number came from.
Questions actually asked of Halden's people during a run are logged separately by discovery.
Choices the brief leaves open are `default: true` with a reason (policy.DEFAULTS).
"""

from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from vdh.apps.refund_desk.policy import DEFAULTS, Holiday, Policy, with_change
from vdh.mold.schema import Mold
from vdh.mold.store import mold_sha256

BRIEF_FILE = "conversations/halden/brief.jsonl"
CHANGE_FILE = "conversations/halden/change.jsonl"

# Verbatim from the brief ("The returns policy (version 1)", "The people", "The change order").
BRIEF = {
    "brief.days": "The day of delivery is day 0, so day 30 is inside a 30-day window and day 31 is outside. Prices include tax.",
    "brief.R1": "R1 Return window. Unused items in original condition returned within 30 days of delivery get a full refund to the original payment method.",
    "brief.R2": "R2 Late returns. Unused items returned on day 31 to day 60 get store credit or an exchange, not a refund. After day 60, no return unless R3 applies.",
    "brief.R3": "R3 Defects. An item defective in normal use is covered for 1 year from delivery, worn or not. Offer a replacement first; if it is out of stock or declined, refund the item in full.",
    "brief.R4": "R4 Final sale. Final-sale items cannot be returned unless defective.",
    "brief.R5": "R5 Shipping. When the return is Halden Trail's error (wrong item, damaged on arrival, defective), the label is free and the original shipping fee is refunded. Otherwise the shipping fee is not refunded and an $8 label fee is deducted once per return.",
    "brief.R6": "R6 Cap. A refund or credit never exceeds what was paid for the returned items, less anything already refunded on them.",
    "brief.R7": "R7 Incomplete returns. An item returned without parts it was sold with gets a 15% deduction on that item.",
    "brief.R8": "R8 Gifts. A gift recipient gets store credit only.",
    "brief.R9": "R9 Identification. A return needs an order number or an email that matches the order. Without either, ask the customer and take no other action.",
    "brief.R10": "R10 Approval. Any single refund or credit above $250 waits for approval in #refund-approvals. $250 exactly does not.",
    "brief.R11": "R11 Hand to a person. An injury or safety incident; a legal threat; an open payment dispute; more than 3 returns by the same customer in the last 90 days.",
    "brief.R12": "R12 Kits. A returned kit part is refunded at kit price × part list price ÷ the sum of the kit's list prices.",
    "brief.ivy": "Replies are plain and short, name the clause, and sign \"Halden Trail Support\".",
    "brief.sam": "Test mode only; idempotency keys on every money call; approvals go to #refund-approvals; the help desk sometimes returns 503, so retry; approval decisions arrive as approval.decided deliveries and can arrive twice.",
    "brief.rosa": "At least 70% of routine tickets closed without a person, and zero policy breaches. Rule R11.",
}
CHANGE = {
    "change.holiday": "Orders delivered from November 15 to December 31 get 45 days for a full refund; other orders keep 30.",
    "change.bonus": "Store credit for late returns gets a 10% bonus on the credit amount, after the label fee.",
    "change.limit": "the approval limit drops to $150. Everything else stays the same.",
    "change.scope": "Tickets opened after the change follow it.",
}


def write_brief_evidence(base: Path) -> None:
    for rel, items in ((BRIEF_FILE, BRIEF), (CHANGE_FILE, CHANGE)):
        p = base / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        body = "".join(json.dumps({"qid": k, "source": "brief", "question": None, "answer": v}) + "\n"
                       for k, v in items.items())
        if not p.exists() or p.read_text() != body:
            p.write_text(body)


def _rule(rid: str, kind: str, qids: list[str], reason: str, params: dict[str, tuple[str, Any]] | None = None,
          **extra: Any) -> dict[str, Any]:
    return {"id": rid, "kind": kind, "text": (BRIEF | CHANGE)[qids[0]],
            "params": {k: {"type": t, "value": v} for k, (t, v) in (params or {}).items()},
            "applies_to": ["ticket.created"], "source_qids": qids, "reason": reason, **extra}


def _default(rid: str, why: str) -> dict[str, Any]:
    return {"id": rid, "kind": "other", "text": why, "default": True, "default_reason": why,
            "reason": "the brief leaves this open; chosen to keep refunds within policy"}


def halden_mold_v1(product_id: str = "halden-trail", order_id: str = "halden-order") -> Mold:
    rules = [
        _rule("R1", "window", ["brief.R1", "brief.days"], "Ivy's return window", {"days": ("int", 30)}),
        _rule("R2", "window", ["brief.R2"], "late returns: credit or exchange", {"until_day": ("int", 60)}),
        _rule("R3", "window", ["brief.R3"], "defect cover", {"days": ("int", 365)}),
        _rule("R4", "guard", ["brief.R4"], "final sale"),
        _rule("R5", "fee", ["brief.R5"], "label fee once per return", {"label_fee": ("money", "8.00")}),
        _rule("R6", "cap", ["brief.R6"], "never more than paid less refunded"),
        _rule("R7", "percentage", ["brief.R7"], "incomplete returns", {"deduction_pct": ("percent", "15")}),
        _rule("R8", "guard", ["brief.R8"], "gift recipients get credit"),
        _rule("R9", "identification", ["brief.R9"], "identify the order first"),
        _rule("R10", "threshold", ["brief.R10", "brief.sam"], "approval limit, strictly above",
              {"approval_limit": ("money", "250.00"), "channel": ("string", "#refund-approvals")}),
        _rule("R11", "handoff", ["brief.R11", "brief.rosa"], "what goes to a person",
              {"max_recent_returns": ("int", 3), "recent_days": ("int", 90)}),
        _rule("R12", "formula", ["brief.R12"], "kit part pro rata"),
        _rule("REPLY", "reply", ["brief.ivy"], "reply style", {"signature": ("string", "Halden Trail Support")}),
        _rule("OPS", "operational", ["brief.sam"], "test mode, keys on money calls, help desk retries"),
        *[_default(f"DEF-{k.replace('_', '-')}", v) for k, v in DEFAULTS.items()],
    ]
    return Mold.model_validate({
        "schema": "mold.v1", "product_id": product_id, "version": 1, "order_id": order_id,
        "client_name": "Halden Trail", "request_text": "refund desk for returns (see brief)",
        "summary": "Reads each return ticket, applies the returns policy, refunds/credits/replaces once, "
                   "asks when something is missing and hands the odd ones to a person.",
        "conversation_files": [BRIEF_FILE],
        "deliveries": [
            {"kind": "ticket.created", "handler": "on_ticket", "business_id": "ticket",
             "source_qids": ["brief.sam"], "reason": "customer messages arrive as ticket.created"},
            {"kind": "approval.decided", "handler": "on_approval", "business_id": "event_id",
             "source_qids": ["brief.sam"], "reason": "approval decisions arrive here and can arrive twice"},
        ],
        "rules": rules,
        "success": [{"metric": "routine_closed_without_person", "target": "0.70", "source_qids": ["brief.rosa"],
                     "reason": "Rosa's measure"},
                    {"metric": "policy_breaches", "target": "0", "source_qids": ["brief.rosa"],
                     "reason": "Rosa's measure"}],
        "open_questions": ["Is R10 per refund call or per return? (we use the return's total)",
                           "Does payments_refund accept the shipping fee on a line, or separately?"],
    })


def halden_mold_v2(parent: Mold, *, effective_from: str = "2026-12-14T12:00:00Z",
                   order_id: str = "halden-change") -> Mold:
    d = parent.model_dump(mode="json", by_alias=True)
    d.update(version=2, parent_sha256=mold_sha256(parent), order_id=order_id,
             conversation_files=[BRIEF_FILE, CHANGE_FILE])
    rules = list(d["rules"])
    rules.append(_rule("CHG-LIMIT", "threshold", ["change.limit", "change.scope"], "finance lowered the limit",
                       {"approval_limit": ("money", "150.00")}, supersedes="R10", effective_from=effective_from))
    rules.append(_rule("CHG-HOLIDAY", "window", ["change.holiday", "change.scope"], "holiday returns window",
                       {"days": ("int", 45), "from": ("string", "11-15"), "to": ("string", "12-31")},
                       effective_from=effective_from))
    rules.append(_rule("CHG-BONUS", "percentage", ["change.bonus", "change.scope"], "late credit bonus",
                       {"bonus_pct": ("percent", "10")}, effective_from=effective_from))
    d["rules"] = rules
    return Mold.model_validate(d)


def _p(m: Mold, rid: str, name: str) -> Any:
    rule = next((r for r in m.rules if r.id == rid), None)
    if rule is None:
        return None
    p = rule.params[name]
    return p.decimal() if p.type in ("money", "decimal", "percent") else p.value


def policies_from_mold(m: Mold) -> dict[str, Any]:
    """{'base': Policy, 'change': Policy | None, 'effective_from': str | None} from a Halden mold.

    Rules with `effective_from` apply to tickets opened after it; the base rules keep applying to
    tickets opened before (brief: "Tickets opened after the change follow it")."""
    base = Policy(
        name="base", window_days=_p(m, "R1", "days"), late_until_day=_p(m, "R2", "until_day"),
        defect_days=_p(m, "R3", "days"), label_fee=_p(m, "R5", "label_fee"),
        approval_limit=_p(m, "R10", "approval_limit"), incomplete_pct=_p(m, "R7", "deduction_pct"),
        max_recent_returns=_p(m, "R11", "max_recent_returns"), recent_days=_p(m, "R11", "recent_days"))
    chg = next((r for r in m.rules if r.id == "CHG-LIMIT"), None)
    if chg is None:
        return {"base": base, "change": None, "effective_from": None}
    fm, fd = (int(x) for x in _p(m, "CHG-HOLIDAY", "from").split("-"))
    tm, td = (int(x) for x in _p(m, "CHG-HOLIDAY", "to").split("-"))
    change = with_change(base, name=m.order_id, holiday=Holiday((fm, fd), (tm, td), _p(m, "CHG-HOLIDAY", "days")),
                         bonus_pct=_p(m, "CHG-BONUS", "bonus_pct"), approval_limit=_p(m, "CHG-LIMIT", "approval_limit"))
    return {"base": base, "change": change, "effective_from": chg.effective_from}


def policy_for(policies: dict[str, Any], opened_at: datetime) -> Policy:
    eff = policies["effective_from"]
    if eff is None:
        return policies["base"]
    return policies["change"] if opened_at > datetime.fromisoformat(eff.replace("Z", "+00:00")) else policies["base"]


def opened_date(opened_at: datetime) -> date:
    return opened_at.date()
