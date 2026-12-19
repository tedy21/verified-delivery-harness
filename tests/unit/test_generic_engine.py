"""Program validation (money safety, contradictions, coverage) and the deterministic engine (L0)."""

from __future__ import annotations

import asyncio
import copy
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from mocks.briefs import REFUND
from mocks.scripted_model import mold_v1, mold_v2
from vdh.apps.generic.app import GenericApp
from vdh.apps.generic.engine import Engine
from vdh.mold.program import validate_program
from vdh.mold.schema import Mold
from vdh.store.db import connect
from vdh.world.client import CallResult, Outcome

T = datetime(2026, 12, 18, 9, tzinfo=timezone.utc)


def mold(body=None, version=1, parent=None):
    b = body or mold_v1("o")
    return Mold.model_validate({"product_id": "p", "version": version, "parent_sha256": parent, "order_id": "o",
                                "client_name": "c", "request_text": "r", "conversation_files": ["c.jsonl"], **b})


def errors(body):
    m = mold(body)
    return validate_program(m.program, {r.id: r for r in m.rules})


def facts(**kw):
    base = {"topic": "outage", "outage_hours": 4, "monthly_cents": 8000, "credited_cents": 0, "opened_at": T}
    return {**base, **kw}


def test_fixture_program_is_valid():
    assert errors(mold_v1("o")) == []


@pytest.mark.parametrize("mutate,expect", [
    (lambda b: b["program"]["actions"][0].pop("cap"), "needs a cap"),
    (lambda b: b["program"].__setitem__("approval", None), "no approval route"),
    (lambda b: b["rules"][0].update(default=True, default_reason="guess", source_qids=[]), "default rule R1"),
    (lambda b: b["program"]["facts"].append({"name": "claim", "type": "money", "source": "extract"}),
     "money may not be extracted"),
    (lambda b: b["program"]["rules"].append({**b["program"]["rules"][1], "id": "row-x", "outcome": "to_person"}),
     "decide differently"),
    (lambda b: b["program"]["rules"].pop(0), "R5 (handoff) is neither implemented"),
    (lambda b: b["program"]["rules"][2].pop("amount"), "has no amount"),
    (lambda b: b["program"]["rules"][2]["when"][0].update(fact="nope"), "unknown fact nope"),
    (lambda b: b["program"]["outcomes"][1].update(steps=["pay", "reply"]), "must be named as money_action"),
])
def test_unsafe_or_broken_programs_are_refused(mutate, expect):
    b = copy.deepcopy(mold_v1("o"))
    mutate(b)
    assert any(expect in e for e in errors(b)), errors(b)


def test_decisions_are_deterministic_and_traced():
    e = Engine(mold())
    d1, d2 = e.decide(facts(), T), e.decide(facts(), T)
    assert d1.key() == d2.key() and d1.amount == Decimal("6.40") and d1.rules == ["R1", "R2", "R3"]
    assert any("row-credit matched" in t for t in d1.trace)


def test_missing_fact_escalates_never_guesses():
    d = Engine(mold()).decide(facts(outage_hours=None), T)
    assert d.escalated and d.outcome == "to_person" and d.amount is None and "outage_hours" in d.trace[-1]


def test_cap_and_approval_are_enforced_by_the_engine():
    e = Engine(mold())
    assert e.decide(facts(outage_hours=10, credited_cents=7000), T).escalated  # 16.00 > 10.00 left
    big = e.decide(facts(outage_hours=40), T)
    assert big.amount == Decimal("64.00") and big.needs_approval
    assert not e.decide(facts(outage_hours=31), T).needs_approval  # 49.60


def test_change_applies_by_case_time_and_keeps_the_old_rule():
    v1 = mold()
    from vdh.mold.store import mold_sha256
    v2 = mold(mold_v2("c", "2026-12-18T12:00:00Z", mold_v1("o")), version=2, parent=mold_sha256(v1))
    e = Engine(v2)
    before = e.decide(facts(), datetime(2026, 12, 18, 11, tzinfo=timezone.utc))
    after = e.decide(facts(), datetime(2026, 12, 18, 13, tzinfo=timezone.utc))
    assert before.amount == Decimal("6.40") and "R1" in before.rules
    assert after.amount == Decimal("9.60") and "R1b" in after.rules
    assert Engine(v1).decide(facts(), datetime(2026, 12, 18, 13, tzinfo=timezone.utc)).amount == Decimal("6.40")


def test_no_matching_row_escalates():
    b = copy.deepcopy(mold_v1("o"))
    b["program"]["rules"] = b["program"]["rules"][:1]
    b["program"]["not_automated"] = {"R1": "x", "R2": "x", "R3": "x", "R4": "x"}
    d = Engine(mold(b)).decide(facts(), T)
    assert d.escalated and "no rule covers" in d.trace[-1]


# ---------------- facts that need other facts ----------------
def brief_errors(brief, mutate=lambda p: None):
    b = brief.mold("o")
    mutate(b["program"])
    return errors(b)


def drop_owner_condition(p):
    r = next(r for r in p["rules"] if r["id"] == "r-pay")
    r["when"] = [c for c in r["when"] if c["fact"] != "order_customer"]


def owner_is_what_the_customer_says(p):
    drop_owner_condition(p)
    p["facts"].append({"name": "claimed", "type": "string", "source": "extract"})
    next(r for r in p["rules"] if r["id"] == "r-pay")["when"].append(
        {"fact": "order_customer", "op": "eq", "value": {"fact": "claimed"}})


def pay_another_record(p):
    p["facts"].append({"name": "account", "type": "string", "source": "extract"})
    p["actions"][0]["args"]["account"] = "{fact.account}"


@pytest.mark.parametrize("mutate,expect", [
    (drop_owner_condition, "without an eq condition tying"),
    (owner_is_what_the_customer_says, "without an eq condition tying"),
    (pay_another_record, "checked against no record"),
    (lambda p: p["lookups"][0]["args"].update(number="{fact.nope}"), "unknown fact nope"),
    (lambda p: p["lookups"][0]["args"].update(number="{fact.order_customer}"), "in a circle"),
])
def test_money_on_a_record_the_customer_named_must_be_tied_to_the_customer(mutate, expect):
    assert brief_errors(REFUND) == []
    assert any(expect in e for e in brief_errors(REFUND, mutate)), brief_errors(REFUND, mutate)


def test_a_record_reached_from_the_named_one_can_prove_ownership():
    """message -> order -> account; the account's email equals the sender's: both records are tied."""
    def chain(p):
        p["lookups"].append({"id": "account", "tool": "t", "args": {"id": "{fact.order_customer}"}})
        p["facts"] += [{"name": "email", "type": "string", "source": "lookup", "lookup": "account", "path": "email"},
                       {"name": "sender", "type": "string", "source": "payload", "path": "from"}]
        drop_owner_condition(p)
        next(r for r in p["rules"] if r["id"] == "r-pay")["when"].append(
            {"fact": "email", "op": "eq", "value": {"fact": "sender"}})
    assert brief_errors(REFUND, chain) == []


# ---------------- steps after a failure ----------------
class World:
    def __init__(self, refuse):
        self.refuse, self.sent = refuse, []

    async def call(self, tool, args=None, **kw):
        if tool == self.refuse:
            return CallResult(tool, Outcome.TOOL_ERROR, None, "no", 1)
        self.sent.append(tool)
        return CallResult(tool, Outcome.OK, {"ok": True}, "", 1)


@pytest.mark.parametrize("refuse,res,sent", [("restock", "incomplete", ["pay"]), ("reply", "ok", ["pay", "restock"]),
                                             ("pay", "failed", [])])
def test_a_failed_step_stops_the_rest_and_says_whether_money_moved(tmp_path, refuse, res, sent):
    w = World(refuse)
    app = GenericApp(version="1", commit="c", mold=mold(), world=w, conn=connect(tmp_path / "s.db", "product", shared=True),
                     product_id="p", extractor=None)
    steps = [{"action": t, "tool": t, "money": t == "pay", "message": t == "reply", "args": {}, "cap": "5",
              "amount": "5" if t == "pay" else None} for t in ("pay", "restock", "reply")]
    assert asyncio.run(app._run_steps("case:1", steps, "act")) == res and w.sent == sent
