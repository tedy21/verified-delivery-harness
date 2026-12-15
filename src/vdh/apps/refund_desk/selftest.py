"""Health self-test: a version must reproduce the brief's worked examples before it may go live.

E1-E10 come from the brief's table "Ten examples with their expected results"; the change examples
from "The change order". Dates use 2026, the year of the Halden run.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal as D
from typing import Any

from vdh.apps.refund_desk.policy import KitPart, Line, OrderFacts, Returned, TicketFacts, decide


def _o(price: str, delivered: date, **kw: Any) -> OrderFacts:
    return OrderFacts("o", "c@x", kw.get("gift", False), delivered, D(kw.get("ship", "0")), False,
                      (Line("l1", "item", D(price), kw.get("final", False), D("0"), kw.get("parts", ())),))


def _t(cond: str = "unused", **kw: Any) -> TicketFacts:
    return TicketFacts(cond, (Returned("l1", part=kw.pop("part", None)),), **kw)  # type: ignore[arg-type]


DEC14 = date(2026, 12, 14)
BASE = [
    ("E1", _o("180", date(2026, 12, 1)), _t(), DEC14, 0, ("refund", D("172"), False)),
    ("E2", _o("420", date(2026, 11, 28)), _t(), DEC14, 0, ("refund", D("412"), True)),
    ("E3", _o("160", date(2026, 10, 20)), _t(), DEC14, 0, ("offer_credit_or_exchange", D("152"), False)),
    ("E4", _o("45", date(2026, 12, 10), ship="6.95"), _t("damaged"), date(2026, 12, 11), 0, ("replacement", D("0"), False)),
    ("E4b", _o("45", date(2026, 12, 10), ship="6.95"), _t("damaged", replacement_declined=True), date(2026, 12, 11), 0,
     ("refund", D("51.95"), False)),
    ("E5", _o("20", date(2026, 12, 9), final=True), _t(), DEC14, 0, ("decline", D("0"), False)),
    ("E7", _o("90", date(2026, 12, 4), gift=True), _t(), DEC14, 0, ("credit", D("82"), False)),
    ("E8", _o("110", date(2026, 11, 24)), _t(injury_or_safety=True), DEC14, 0, ("hand_to_person", D("0"), False)),
    ("E9", _o("120", date(2026, 12, 2), parts=(KitPart("pot", D("80")), KitPart("pan", D("60")))), _t(part="pan"),
     DEC14, 0, ("refund", D("43.43"), False)),
    ("E10", _o("35", date(2026, 12, 6)), _t(), DEC14, 4, ("hand_to_person", D("0"), False)),
]
CHANGE = [
    ("E1-after", _o("180", date(2026, 12, 1)), _t(), DEC14, 0, ("refund", D("172"), True)),
    ("E3-after", _o("160", date(2026, 10, 20)), _t(), DEC14, 0, ("offer_credit_or_exchange", D("167.20"), False)),
]


def run_selftest(policies: dict[str, Any]) -> list[str]:
    errors = []
    cases = [(policies["base"], BASE)]
    if policies.get("change") is not None:
        cases.append((policies["change"], CHANGE))
    for policy, table in cases:
        for name, o, t, opened, recent, (kind, amount, approval) in table:
            d = decide(o, t, opened=opened, recent_returns=recent, policy=policy)
            got = (d.kind, d.amount, d.needs_approval)
            if got != (kind, amount, approval):
                errors.append(f"self-test {name} ({policy.name}): expected {(kind, amount, approval)}, got {got}")
    if decide(None, TicketFacts(None, None), opened=DEC14, recent_returns=0, policy=policies["base"]).kind != "ask_customer":
        errors.append("self-test E6: expected ask_customer")
    return errors
