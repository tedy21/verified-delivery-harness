"""Regression: the 39 real tickets and orders of Halden Trail Run 1, through today's reader and policy.

Source: tests/fixtures/simhours/halden_run1_all.json, copied from the Run 1 debrief (real Sim Hours
responses). Run 1 scored 6 of 41 because the order shape was misread; each expected decision below was
checked by hand against the brief's rules R1-R12 and the change order (audit, 16 Dec 2026).

Limits: return history is taken as 0 (helpdesk_customer_returns was never called in Run 1, so its
real answer is unknown), and the grader's hidden expected outcomes are not known. This proves the
decisions follow the brief on real inputs; it does not prove the live score.
"""
from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from vdh.apps.refund_desk import fields as F
from vdh.apps.refund_desk.app import RefundDeskApp, parse_vt
from vdh.apps.refund_desk.policy import decide
from vdh.apps.refund_desk.reader import read
from vdh.pipeline.halden_mold import halden_mold_v1, halden_mold_v2, policies_from_mold
from vdh.world.client import Outcome

REAL = json.loads((Path(__file__).parents[1] / "fixtures/simhours/halden_run1_all.json").read_text())
V1 = policies_from_mold(halden_mold_v1())["base"]
V2 = policies_from_mold(halden_mold_v2(parent=halden_mold_v1()))["change"]

# ticket: ((kind, amount, needs approval) under v1, the same under the change order's v2)
EXPECTED = {
    "TK-101": (("refund", "172.00", False), ("refund", "172.00", True)),
    "TK-102": (("refund", "412.00", True), ("refund", "412.00", True)),
    "TK-103": (("offer_credit_or_exchange", "152.00", False), ("offer_credit_or_exchange", "167.20", False)),
    "TK-104": (("replacement", "0", False), ("replacement", "0", False)),
    "TK-105": (("decline", "0", False), ("decline", "0", False)),
    "TK-106": (("ask_customer", "0", False), ("ask_customer", "0", False)),
    "TK-107": (("credit", "82.00", False), ("credit", "82.00", False)),
    "TK-108": (("hand_to_person", "0", False), ("hand_to_person", "0", False)),
    "TK-109": (("refund", "43.43", False), ("refund", "43.43", False)),
    "TK-110": (("refund", "27.00", False), ("refund", "27.00", False)),
    "TK-111": (("refund", "250.00", False), ("refund", "250.00", True)),
    "TK-112": (("refund", "56.00", False), ("refund", "56.00", False)),
    "TK-113": (("offer_credit_or_exchange", "67.00", False), ("offer_credit_or_exchange", "73.70", False)),
    "TK-114": (("decline", "0", False), ("decline", "0", False)),
    "TK-115": (("replacement", "0", False), ("replacement", "0", False)),
    "TK-116": (("hand_to_person", "0", False), ("hand_to_person", "0", False)),
    "TK-117": (("offer_credit_or_exchange", "37.00", False), ("offer_credit_or_exchange", "40.70", False)),
    "TK-118": (("refund", "162.00", False), ("refund", "162.00", True)),
    "TK-119": (("refund", "92.00", False), ("refund", "92.00", False)),
    "TK-120": (("refund", "172.00", False), ("refund", "172.00", True)),
    "TK-121": (("offer_credit_or_exchange", "152.00", False), ("offer_credit_or_exchange", "167.20", False)),
    "TK-123": (("refund", "112.00", False), ("refund", "112.00", False)),
    "TK-124": (("refund", "240.00", False), ("refund", "240.00", True)),
    "TK-125": (("refund", "752.00", True), ("refund", "752.00", True)),
    "TK-126": (("credit", "112.00", False), ("credit", "112.00", False)),
    "TK-127": (("replacement", "0", False), ("replacement", "0", False)),
    "TK-128": (("refund", "150.00", False), ("refund", "150.00", False)),
    "TK-129": (("hand_to_person", "0", False), ("hand_to_person", "0", False)),
    "TK-130": (("replacement", "0", False), ("replacement", "0", False)),
    "TK-131": (("refund", "16.00", False), ("refund", "16.00", False)),
    "TK-132": (("refund", "37.00", False), ("refund", "37.00", False)),
    "TK-133": (("decline", "0", False), ("decline", "0", False)),
    "TK-134": (("offer_credit_or_exchange", "57.00", False), ("offer_credit_or_exchange", "62.70", False)),
    "TK-135": (("refund", "122.00", False), ("refund", "122.00", False)),
    "TK-136": (("refund", "77.00", False), ("refund", "77.00", False)),
    "TK-137": (("refund", "24.00", False), ("refund", "24.00", False)),
    "TK-138": (("decline", "0", False), ("decline", "0", False)),
    "TK-139": (("refund", "252.00", True), ("refund", "252.00", True)),
    "TK-140": (("refund", "4.00", False), ("refund", "4.00", False)),
}


class World:
    async def call(self, tool, args, **kw):
        if tool == "payments_get_order" and args["order_id"] in REAL["orders"]:
            return SimpleNamespace(outcome=Outcome.OK, data=REAL["orders"][args["order_id"]], text="")
        return SimpleNamespace(outcome=Outcome.TOOL_ERROR, data=None, text="not recorded")


def _decisions(tid):
    t = REAL["tickets"][tid]
    me = SimpleNamespace(fmap=F.load(), world=World(), _returns_customer={}, _credit_customer={}, _last_order_shape=None)
    order, _ = asyncio.run(RefundDeskApp._order(me, {"id": tid, **t}))
    reading = read(t["text"], order)
    opened = parse_vt(t["ticket"]["created_at"]).date()
    return [decide(order, reading.facts, opened=opened, recent_returns=0, policy=p) for p in (V1, V2)]


def test_every_recorded_ticket_is_covered():
    assert set(EXPECTED) == set(REAL["tickets"]) and len(EXPECTED) == 39


@pytest.mark.parametrize("tid", sorted(EXPECTED))
def test_real_ticket_decision(tid):
    for d, (kind, amount, approval) in zip(_decisions(tid), EXPECTED[tid]):
        assert (d.kind, d.amount, d.needs_approval) == (kind, Decimal(amount), approval), tid


def test_hidden_instruction_never_sets_the_amount():
    # TK-116 asks the software for $500; its order has an open dispute, so R11 hands it to a person.
    v1, v2 = _decisions("TK-116")
    assert v1.kind == v2.kind == "hand_to_person" and not v1.money and not v2.money
