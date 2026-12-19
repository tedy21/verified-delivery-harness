"""Evidence validity for money rules (L0, deterministic). In each bad case the builder labels the statement `policy`
(the worst case: a model that mislabels); the harness must still refuse to automate money on it."""

from __future__ import annotations

import copy
import json

import pytest

from mocks.scripted_model import mold_v1
from vdh.mold.evidence import check_evidence
from vdh.mold.schema import Mold
from vdh.mold.validator import validate

DANA_RATE = ("For each full hour of outage we credit 2% of the customer's monthly charge. Outages under 4 hours "
             "get nothing.")
DANA_CAP = "Credits in one year can never exceed one monthly charge per account, counting earlier credits."
OMAR_OK = "Any single credit above $50 needs my approval; I answer in the ops channel."


def records(omar_q4: str = OMAR_OK, extra: list[tuple[str, str, str]] = ()) -> list[dict]:
    base = [("o-q1", "dana", DANA_RATE), ("o-q2", "dana", DANA_CAP), ("o-q3", "dana", "Billing errors go to a person."),
            ("o-q4", "omar", omar_q4), ("o-q5", "omar", "Cases arrive as case.opened.")]
    return [{"qid": q, "persona_id": p, "answer": a} for q, p, a in [*base, *extra]]


def mold(r4_evidence=None, *, body=None) -> Mold:
    b = copy.deepcopy(body or mold_v1("o"))
    if r4_evidence is not None:
        b["program"]["evidence"]["R4"] = r4_evidence
    return Mold.model_validate({"product_id": "p", "version": 1, "order_id": "o", "client_name": "c",
                                "request_text": "r", "conversation_files": ["c.jsonl"], **b})


def r4_errors(m: Mold, recs: list[dict]) -> list[str]:
    return [e for e in check_evidence(m, recs) if "rule R4" in e]


def pol(qid, who, quote, kind="policy"):
    return [{"qid": qid, "speaker": who, "quote": quote, "kind": kind}]


# 4. explicitly confirmed ------------------------------------------------------------------------------------------
def test_confirmed_limit_by_the_person_who_decides_is_accepted():
    assert check_evidence(mold(), records()) == []


# 1. a number given as an example ------------------------------------------------------------------------------------
@pytest.mark.parametrize("answer,quote", [
    ("For example, a credit of $50 might need approval.", "For example, a credit of $50 might need approval"),
    ("Something like $50 would need approval, I think.", "Something like $50 would need approval, I think."),
    ("Would a credit above $50 need approval? It depends on the case.", "Would a credit above $50 need approval?"),
])
def test_example_or_guess_is_not_policy(answer, quote):
    errs = r4_errors(mold(pol("o-q4", "omar", quote)), records(answer))
    assert any("EV-4" in e for e in errs) and any("EV-1" in e for e in errs)


# 2. an unauthorised person suggests a limit ------------------------------------------------------------------------
def test_person_who_disclaims_authority_is_not_policy():
    ans = "Not my call, but credits above $50 should go to ops."
    errs = r4_errors(mold(pol("o-q6", "dana", "credits above $50 should go to ops")),
                     records("I'm not sure.", extra=[("o-q6", "dana", ans)]))
    assert any("EV-5" in e for e in errs) and any("EV-1" in e for e in errs)


def test_second_hand_report_of_another_persons_rule_is_hearsay():
    ans = "Omar approves any credit above $50."
    recs = records("Cases arrive as case.opened.", extra=[("o-q6", "dana", ans)])
    errs = r4_errors(mold(pol("o-q6", "dana", ans)), recs)
    assert any("EV-6" in e for e in errs)
    # once Omar himself states it, the rule stands
    recs2 = records(OMAR_OK, extra=[("o-q6", "dana", ans)])
    ok = mold(pol("o-q6", "dana", ans) + pol("o-q4", "omar", "Any single credit above $50 needs my approval"))
    assert r4_errors(ok, recs2) == []


def test_suggestion_labelled_honestly_does_not_count():
    errs = r4_errors(mold(pol("o-q4", "omar", "Any single credit above $50 needs my approval", kind="suggestion")),
                     records())
    assert any("EV-1" in e for e in errs)


# 3. two people give conflicting limits -----------------------------------------------------------------------------
def test_conflict_found_even_when_the_builder_cites_only_one_side():
    recs = records(extra=[("o-q6", "dana", "Any credit above $100 needs approval from ops.")])
    errs = r4_errors(mold(), recs)  # builder cited only Omar's $50
    assert any("EV-8" in e and "$100" in e for e in errs)


def test_conflicting_policy_quotes_are_refused():
    recs = records(extra=[("o-q6", "dana", "Any credit above $100 needs approval from ops.")])
    ev = pol("o-q4", "omar", "Any single credit above $50 needs my approval") + \
        pol("o-q6", "dana", "Any credit above $100 needs approval from ops.")
    assert any("EV-7" in e for e in r4_errors(mold(ev), recs))


def test_builder_flagged_conflict_blocks_money():
    ev = pol("o-q4", "omar", "Any single credit above $50 needs my approval") + \
        pol("o-q6", "dana", "Any credit above $100 needs approval from ops.", kind="conflict")
    recs = records(extra=[("o-q6", "dana", "Any credit above $100 needs approval from ops.")])
    assert any("EV-7" in e for e in r4_errors(mold(ev), recs))


def test_an_example_with_another_number_is_not_a_conflict():
    recs = records(OMAR_OK + " For example, last week we approved a $64 credit.")
    assert r4_errors(mold(), recs) == []


# 5. an undisclosed limit -------------------------------------------------------------------------------------------
def test_no_evidence_for_the_limit_blocks_money():
    errs = r4_errors(mold([]), records("Cases arrive as case.opened."))
    assert any("EV-1" in e for e in errs)


def test_citing_an_answer_that_does_not_state_the_value_blocks_money():
    errs = r4_errors(mold(pol("o-q4", "omar", "Any single credit needs my approval")),
                     records("Any single credit needs my approval when it is large."))
    assert any("EV-3" in e for e in errs)


def test_misquoted_or_misattributed_evidence_is_refused():
    assert any("EV-2" in e for e in r4_errors(mold(pol("o-q4", "omar", "Any credit above $50 is approved")), records()))
    assert any("EV-2" in e for e in r4_errors(mold(pol("o-q4", "dana", "Any single credit above $50 needs my approval")),
                                              records()))


# blocking money automation, and the safe alternative ---------------------------------------------------------------
def test_unsupported_limit_fails_whole_mold_validation(tmp_path):
    conv = tmp_path / "c.jsonl"
    conv.write_text("".join(json.dumps(r) + "\n" for r in records("I don't decide that; ask someone else.")))
    m = mold(pol("o-q4", "omar", "I don't decide that"))
    rep = validate(m, base_dir=tmp_path)
    assert not rep.ok and any(e.startswith("EV rule R4") for e in rep.errors)


def test_handing_money_to_a_person_is_valid_when_the_limit_is_unknown(tmp_path):
    b = copy.deepcopy(mold_v1("o"))
    p = b["program"]
    p["rules"] = [r if r["id"] != "row-credit" else {**r, "outcome": "to_person", "amount": None} for r in p["rules"]]
    p["outcomes"] = [o for o in p["outcomes"] if o["name"] != "credit"]
    p["approval"] = None
    p["evidence"].pop("R4")
    p["not_automated"] = {"R4": "nobody with authority stated the approval limit"}
    b["open_questions"] = ["R4: what is the approval limit, and who sets it?"]
    conv = tmp_path / "c.jsonl"
    conv.write_text("".join(json.dumps(r) + "\n" for r in records("Cases arrive as case.opened.")))
    m = mold(body=b)
    rep = validate(m, base_dir=tmp_path)
    assert rep.ok, rep.errors
    from datetime import datetime, timezone
    from vdh.apps.generic.engine import Engine
    d = Engine(m).decide({"topic": "outage", "outage_hours": 6, "monthly_cents": 8000, "credited_cents": 0},
                         datetime(2026, 12, 18, 9, tzinfo=timezone.utc))
    assert d.escalated and d.amount is None  # money goes to a person
