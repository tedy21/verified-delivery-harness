"""Full-pipeline offline replay of Halden Run 3 (see tests/replay_run3.py for what is real and what is
synthetic). Not an official score: it proves the app's decisions on the real Run 3 tickets and orders
follow the brief, through the real envelope, journal, approvals and v1/v2 versions."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal

import pytest

from tests.replay_run3 import CHANGE_VT, R3, replay
from tests.unit.test_run1_real_replay import EXPECTED as RUN1_EXPECTED
from vdh.pipeline.halden_mold import halden_mold_v1, halden_mold_v2, policies_from_mold, policy_for

# TK-110 is the brief's E10 (water bottle, $35, day 8, unused, 4 returns in 90 days): hand to a person (R11).
# The Run 1 table assumed 0 returns (customer_returns was never called) and so expected a $27 refund.
# Corroborated: Run 2 and Run 3 both graded TK-110 correct while the harness handed it to a person.
EXPECTED = {**RUN1_EXPECTED, "TK-110": (("hand_to_person", "0", False), ("hand_to_person", "0", False))}
NOT_REPLAYABLE = {"TK-122"}  # never read in any run (Run 3: 503); no data to decide it


@pytest.fixture(scope="module")
def rows(tmp_path_factory):
    rows, world = replay(tmp_path_factory.mktemp("replay"))
    return {r.ticket: r for r in rows}, world


def test_coverage(rows):
    got, _ = rows
    assert set(got) == set(R3["tickets"]) == set(EXPECTED)
    assert len(got) == 39 and not (NOT_REPLAYABLE & set(got))


@pytest.mark.parametrize("tid", sorted(EXPECTED))
def test_ticket_outcome(rows, tid):
    r = rows[0][tid]
    exp_v1, exp_v2 = EXPECTED[tid]
    kind, amount, approval = exp_v2 if r.policy == "v2" else exp_v1
    assert (r.action, Decimal(r.amount), r.approval) == (kind, Decimal(amount), approval), r
    money = kind in ("refund", "credit")
    # exactly the decided amount reaches payments, once per line, after approval when one is needed
    assert r.paid_cents == (int(Decimal(amount) * 100) if money else 0), r
    expected_status = {"hand_to_person": "with_person", "ask_customer": "waiting_on_customer",
                       "offer_credit_or_exchange": "waiting_on_customer"}.get(kind, "solved")
    assert r.status == expected_status, r
    assert bool(r.escalation) == (kind == "hand_to_person"), r


def test_no_money_twice(rows):
    _, world = rows
    keys = [w["key"] for w in world.writes if w["tool"] in ("payments_refund", "payments_credit")]
    assert len(keys) == len(set(keys))


@pytest.mark.parametrize("tid", ["TK-115", "TK-117", "TK-135"])
def test_tickets_opened_before_the_change_keep_v1_even_on_v2(tid):
    # Answered around the switch in Run 3 (and counted on the change axis), but opened before 20:00Z.
    opened = datetime.fromisoformat(R3["tickets"][tid]["ticket"]["created_at"])
    v1 = halden_mold_v1()
    pol = policies_from_mold(halden_mold_v2(v1, effective_from=CHANGE_VT, order_id="c"))
    assert policy_for(pol, opened) is pol["base"]


def test_customer_replies_never_show_internal_rule_ids(rows):
    _, world = rows
    replies = [w["text"] for w in world.writes if w["tool"] == "helpdesk_reply"]
    assert replies and not any("CHG-" in t for t in replies)
    assert any("holiday returns policy" in t for t in replies)       # the change is still named
    assert all(t.endswith("Halden Trail Support") for t in replies)  # brief: sign every reply
