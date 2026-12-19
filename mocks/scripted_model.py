"""SCRIPTED model gateway for tests (L1). Its answers are fixtures written by a person for mocks/unknown_world.py;
they show the harness's mechanics (logging, validation, gating, versioning), NOT what a real model would write.

Requests go through the real ModelGateway over httpx (MockTransport), so metering and the ledger are real.
The script picks its answer from the stage's system prompt.
"""

from __future__ import annotations

import json
from typing import Any

import httpx


def _cite(qs: list[str], reason: str) -> dict[str, Any]:
    return {"source_qids": qs, "reason": reason}


def mold_v1(order: str, *, rate: str = "2", formula_bug: bool = False) -> dict[str, Any]:
    q = lambda n: f"{order}-q{n}"  # noqa: E731 - qids in the order discovery asks them
    return {
        "summary": "Outage service credits for water customers",
        "rules": [
            {"id": "R1", "kind": "formula", "text": "2% of the monthly charge per full hour of outage",
             "params": {"rate": {"type": "percent", "value": rate}}, **_cite([q(1)], "Dana stated the rate")},
            {"id": "R2", "kind": "threshold", "text": "no credit for outages under 4 hours",
             "params": {"min_hours": {"type": "int", "value": 4}}, **_cite([q(1)], "Dana stated the minimum")},
            {"id": "R3", "kind": "cap", "text": "credits per year never exceed one monthly charge",
             **_cite([q(2)], "Dana stated the cap")},
            {"id": "R4", "kind": "threshold", "text": "a credit above $50 needs Omar's approval",
             "params": {"limit": {"type": "money", "value": "50.00"}}, **_cite([q(4)], "Omar stated the limit")},
            {"id": "R5", "kind": "handoff", "text": "non-outage cases go to a person",
             **_cite([q(3)], "Dana said so")},
            {"id": "D1", "kind": "reply", "text": "replies are short and plain", "default": True,
             "default_reason": "nobody was asked about reply style", "reason": "safe neutral wording"},
        ],
        "deliveries": [
            {"kind": "case.opened", "handler": "generic", "business_id": "case_id", **_cite([q(5)], "Omar")},
            {"kind": "approval.decided", "handler": "generic", **_cite([q(4)], "Omar")},
            {"kind": "schedule.daily_digest", "handler": "generic", **_cite([q(5)], "Omar: nothing to do")},
        ],
        "services": [
            {"tool": "crm_get_account", "purpose": "charge and earlier credits", "writes": False,
             "default": True, "default_reason": "read from the tool list", "reason": "needed for amounts"},
            {"tool": "billing_credit", "purpose": "credit", "writes": True, "amount_field": "amount_cents",
             **_cite([q(1)], "credits are paid here")},
            {"tool": "crm_reply", "purpose": "reply", "writes": True, "default": True,
             "default_reason": "from the tool list", "reason": "customers get an answer"},
            {"tool": "crm_escalate", "purpose": "to a person", "writes": True, **_cite([q(3)], "hand-off")},
            {"tool": "ops_request_approval", "purpose": "approval", "writes": True, **_cite([q(4)], "Omar")},
        ],
        "rounding": None, "success": [], "open_questions": ["D1: reply style"],
        "program": {
            "deliveries": [{"kind": "case.opened", "role": "case", "business_id_path": "case_id", "text_path": "text"},
                           {"kind": "approval.decided", "role": "approval_decision"},
                           {"kind": "schedule.daily_digest", "role": "acknowledge"}],
            "facts": [
                {"name": "opened_at", "type": "datetime", "source": "payload", "path": "opened_at"},
                {"name": "topic", "type": "enum", "source": "extract", "values": ["outage", "billing_error", "other"],
                 "description": "what the customer is complaining about"},
                {"name": "outage_hours", "type": "int", "source": "lookup", "lookup": "acct",
                 "path": "account.last_outage_hours"},
                {"name": "monthly_cents", "type": "int", "source": "lookup", "lookup": "acct",
                 "path": "account.monthly_charge_cents"},
                {"name": "credited_cents", "type": "int", "source": "lookup", "lookup": "acct",
                 "path": "account.credited_this_year_cents"},
                {"name": "monthly_usd", "type": "money", "source": "derived",
                 "expr": {"op": "mul", "args": ["fact:monthly_cents", "0.01"]}},
                {"name": "remaining_usd", "type": "money", "source": "derived",
                 "expr": {"op": "mul", "args": [{"op": "sub", "args": ["fact:monthly_cents", "fact:credited_cents"]},
                                                "0.01"]}},
            ],
            "lookups": [{"id": "acct", "tool": "crm_get_account", "args": {"account_id": "{payload.account_id}"}}],
            "rules": [
                {"id": "row-handoff", "implements": ["R5"], "priority": 10,
                 "when": [{"fact": "topic", "op": "ne", "value": "outage"}], "outcome": "to_person"},
                {"id": "row-short", "implements": ["R2"], "priority": 20,
                 "when": [{"fact": "outage_hours", "op": "lt", "value": {"param": "R2.min_hours"}}],
                 "outcome": "no_credit"},
                {"id": "row-credit", "implements": ["R1", "R2", "R3"], "priority": 30,
                 "when": [{"fact": "outage_hours", "op": "ge", "value": {"param": "R2.min_hours"}}],
                 "outcome": "credit",
                 "amount": {"op": "pct", "args": [{"op": "mul", "args": ["fact:outage_hours", "fact:monthly_usd"]
                                                   + (["10"] if formula_bug else [])}, "param:R1.rate"]}},
            ],
            "outcomes": [
                {"name": "credit", "steps": ["pay", "reply"], "money_action": "pay",
                 "reply": "We credited ${amount} for the outage."},
                {"name": "no_credit", "steps": ["reply"], "reply": "Outages under 4 hours get no credit."},
                {"name": "to_person", "steps": ["escalate"], "escalate": True},
            ],
            "actions": [
                {"id": "pay", "tool": "billing_credit", "money": True, "amount_arg": "amount_cents",
                 "amount_unit": "cents", "cap": {"op": "ref", "args": ["fact:remaining_usd"]},
                 "args": {"account_id": "{payload.account_id}", "amount_cents": "{amount}", "reason": "outage credit"}},
                {"id": "reply", "tool": "crm_reply", "args": {"case_id": "{business_id}", "text": "{reply}"}},
                {"id": "escalate", "tool": "crm_escalate", "args": {"case_id": "{business_id}", "note": "{reason}"}},
                {"id": "ask_ops", "tool": "ops_request_approval", "amount_unit": "cents",
                 "args": {"subject": "credit for case {business_id}", "amount_cents": "{amount}"}},
            ],
            "escalate_outcome": "to_person",
            "approval": {"limit": {"op": "ref", "args": ["param:R4.limit"]}, "request_action": "ask_ops",
                         "approval_id_path": "approval_id", "decision_kind": "approval.decided",
                         "event_id_path": "event_id", "decision_approval_id_path": "approval_id",
                         "decision_path": "decision", "approved_values": ["approved"],
                         "rejected_values": ["rejected"]},
            "case_time_fact": "opened_at",
            "evidence": {
                "R1": [{"qid": q(1), "speaker": "dana", "kind": "policy",
                        "quote": "For each full hour of outage we credit 2% of the customer's monthly charge."}],
                "R2": [{"qid": q(1), "speaker": "dana", "kind": "policy", "quote": "Outages under 4 hours get nothing."}],
                "R3": [{"qid": q(2), "speaker": "dana", "kind": "policy",
                        "quote": "Credits in one year can never exceed one monthly charge per account"}],
                "R4": [{"qid": q(4), "speaker": "omar", "kind": "policy",
                        "quote": "Any single credit above $50 needs my approval"}],
            },
            "rule_basis": {"R1": "confirmed", "R2": "confirmed", "R3": "confirmed", "R4": "confirmed",
                           "R5": "confirmed", "D1": "default"},
        },
    }


def mold_v2(order: str, effective: str, prev: dict[str, Any]) -> dict[str, Any]:
    body = json.loads(json.dumps(prev))
    body["rules"].append({"id": "R1b", "kind": "formula", "text": "3% of the monthly charge per full hour of outage",
                          "params": {"rate": {"type": "percent", "value": "3"}}, "supersedes": "R1",
                          "effective_from": effective, "source_qids": [f"{order}-q1"], "reason": "Dana: new rate"})
    prog = body["program"]
    row = json.loads(json.dumps(next(r for r in prog["rules"] if r["id"] == "row-credit")))
    row.update(id="row-credit-b", implements=["R1b", "R2", "R3"])
    row["amount"]["args"][1] = "param:R1b.rate"
    prog["rules"].append(row)
    prog["rule_basis"]["R1b"] = "confirmed"
    prog["evidence"]["R1b"] = [{"qid": f"{order}-q1", "speaker": "dana", "kind": "policy",
                                "quote": "each full hour of outage earns 3% of the monthly charge"}]
    return body


def checks(order: str, *, change_at: str | None = None) -> dict[str, Any]:
    """The examiner's checks, worked out by hand from the people's answers (not from the program)."""
    t = "2026-12-18T09:00:00Z"
    acct = {"monthly_cents": 8000, "credited_cents": 0}
    out = [
        {"id": "x-handoff", "rule_ids": ["R5"], "facts": {"topic": "other", **acct, "outage_hours": 10},
         "case_time": t, "expect": {"outcome_in": ["to_person"]}},
        {"id": "x-short-3h", "rule_ids": ["R2"], "facts": {"topic": "outage", **acct, "outage_hours": 3},
         "case_time": t, "expect": {"outcome_in": ["no_credit"]}},
        {"id": "x-4h", "rule_ids": ["R1", "R2"], "facts": {"topic": "outage", **acct, "outage_hours": 4},
         "case_time": t, "expect": {"outcome_in": ["credit"], "amount": "6.40", "needs_approval": False}},
        {"id": "x-cap", "rule_ids": ["R3"], "facts": {"topic": "outage", "monthly_cents": 8000,
                                                     "credited_cents": 7000, "outage_hours": 10},
         "case_time": t, "expect": {"outcome_in": ["credit", "to_person"], "max_amount": "10.00"}},
        {"id": "x-approval", "rule_ids": ["R4"], "facts": {"topic": "outage", **acct, "outage_hours": 40},
         "case_time": t, "expect": {"outcome_in": ["credit"], "amount": "64.00", "needs_approval": True}},
        {"id": "x-no-approval-31h", "rule_ids": ["R4"], "facts": {"topic": "outage", **acct, "outage_hours": 31},
         "case_time": t, "expect": {"outcome_in": ["credit"], "amount": "49.60", "needs_approval": False}},
    ]
    if change_at:
        out.append({"id": "x-new-rate", "rule_ids": ["R1b"], "facts": {"topic": "outage", **acct, "outage_hours": 4},
                    "case_time": "2026-12-18T23:00:00Z", "expect": {"outcome_in": ["credit"], "amount": "9.60"}})
        out.append({"id": "x-old-rate-before", "rule_ids": ["R1"], "facts": {"topic": "outage", **acct,
                                                                             "outage_hours": 4},
                    "case_time": "2026-12-18T08:30:00Z", "expect": {"outcome_in": ["credit"], "amount": "6.40"}})
    return {"checks": out}


class Script:
    """State of the scripted model: which builder fixture to give, and what was asked."""

    def __init__(self, *, rate: str = "2", formula_bug: bool = False) -> None:
        self.rate, self.formula_bug = rate, formula_bug
        self.v1: dict[str, Any] | None = None
        self.plans = 0
        self.prompts: list[tuple[str, str]] = []

    def answer(self, system: str, user: str) -> str:
        self.prompts.append((system[:40], user))
        if "discovery agent" in system:
            self.plans += 1
            if "CHANGE ORDER" in user:
                if "Asked so far (0)" in user:
                    return json.dumps({"questions": [{"persona_id": "dana", "topic": "rate",
                                                      "question": "What is the outage credit rate per hour now?"}]})
                return json.dumps({"questions": [], "done": True})
            if "Asked so far (0)" in user:
                return json.dumps({"questions": [
                    {"persona_id": "dana", "question": "How do you compensate customers for an outage?", "topic": "credit"},
                    {"persona_id": "dana", "question": "Is there a maximum on credits per year?", "topic": "cap"},
                    {"persona_id": "dana", "question": "Which cases must go to a person on your team?", "topic": "handoff"},
                    {"persona_id": "omar", "question": "Which credits need your approval, and how do decisions reach us?",
                     "topic": "approval"},
                    {"persona_id": "omar", "question": "Which events arrive, and what do they contain?", "topic": "events"},
                    {"persona_id": "nobody", "question": "Hello?", "topic": "invalid persona"}]})
            return json.dumps({"questions": [], "done": True})
        if "builder of a delivery harness" in system:
            order = user.split("Conversation (cite these qids):\n[")[1].split("-q")[0] if "[" in user else "x"
            if "CHANGE ORDER" in user:
                change_order = [ln for ln in user.splitlines() if ln.startswith("[") and "rate per hour now" in ln]
                cid = change_order[-1][1:].split("-q")[0]
                eff = user.split('effective_from="')[1].split('"')[0]
                return json.dumps(mold_v2(cid, eff, self.v1 or mold_v1(order, rate=self.rate)))
            self.v1 = mold_v1(order, rate=self.rate, formula_bug=self.formula_bug)
            return json.dumps(self.v1)
        if "independent examiner" in system:
            return json.dumps(checks("x", change_at="y" if "R1b" in user else None))
        if "read one customer message" in system:
            text = user.split("<<<")[1].lower()
            return json.dumps({"topic": "outage" if ("outage" in text or "no water" in text) else "other"})
        return "{}"


def transport(script: Script) -> httpx.MockTransport:
    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        if req.url.path.endswith("/v1/messages"):
            text = script.answer(body.get("system", ""), body["messages"][0]["content"])
            return httpx.Response(200, json={"content": [{"type": "text", "text": text}],
                                             "usage": {"input_tokens": len(req.content) // 4, "output_tokens": len(text) // 4}})
        msgs = body["messages"]
        text = script.answer(msgs[0]["content"], msgs[1]["content"])
        return httpx.Response(200, json={"choices": [{"message": {"content": text}}],
                                         "usage": {"prompt_tokens": len(req.content) // 4,
                                                   "completion_tokens": len(text) // 4}})
    return httpx.MockTransport(handler)
