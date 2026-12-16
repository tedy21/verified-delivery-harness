"""The brief's ten Halden examples (E1-E10) and the change-order examples, against the policy code.

Expected values are copied from the brief's table "Ten examples with their expected results" and
"The change order". The policies come from the Halden mold, so this also checks the mold's numbers.
"""

from datetime import date
from decimal import Decimal as D

import pytest

from vdh.apps.refund_desk.policy import KitPart, Line, OrderFacts, Returned, TicketFacts, decide
from vdh.pipeline.halden_mold import policies_from_mold, halden_mold_v1, halden_mold_v2

V1 = policies_from_mold(halden_mold_v1())["base"]
V2 = policies_from_mold(halden_mold_v2(parent=halden_mold_v1()))["change"]
DEC14 = date(2026, 12, 14)


def order(price="0", delivered=date(2026, 12, 1), *, final=False, gift=False, ship="0", parts=(), refunded="0",
          dispute=False):
    return OrderFacts("o-1", "c@example.com", gift, delivered, D(ship), dispute,
                      (Line("l1", "item", D(price), final, D(refunded), parts),))


def t(cond="unused", returned=(Returned("l1"),), **kw):
    return TicketFacts(cond, returned, **kw)


def run(o, tk, opened=DEC14, recent=0, policy=V1):
    return decide(o, tk, opened=opened, recent_returns=recent, policy=policy)


def test_e1_refund_172_no_approval():
    d = run(order("180"), t())
    assert (d.kind, d.amount, d.needs_approval, d.status) == ("refund", D("172"), False, "solved")
    assert set(d.rules) == {"R1", "R5"}


def test_e2_approval_for_412():
    d = run(order("420", date(2026, 11, 28)), t())
    assert (d.kind, d.amount, d.needs_approval) == ("refund", D("412"), True) and "R10" in d.rules


def test_e3_offer_credit_152_or_exchange():
    d = run(order("160", date(2026, 10, 20)), t())
    assert (d.kind, d.amount, d.status) == ("offer_credit_or_exchange", D("152"), "waiting_on_customer")
    assert not d.money


def test_e4_replacement_then_refund_51_95():
    o = order("45", date(2026, 12, 10), ship="6.95")
    d = run(o, t("damaged"), opened=date(2026, 12, 11))
    assert (d.kind, d.free_label, d.money) == ("replacement", True, ())
    d2 = run(o, t("damaged", replacement_declined=True), opened=date(2026, 12, 11))
    assert (d2.kind, d2.amount) == ("refund", D("51.95"))
    assert sorted(m.amount for m in d2.money) == [D("6.95"), D("45")]


def test_e5_final_sale_declined():
    d = run(order("20", date(2026, 12, 9), final=True), t())
    assert (d.kind, d.rules) == ("decline", ("R4",))


def test_e6_no_order_asks_customer_only():
    d = run(None, t(returned=None))
    assert (d.kind, d.money, d.status) == ("ask_customer", (), "waiting_on_customer")


def test_e7_gift_credit_82():
    d = run(order("90", date(2026, 12, 4), gift=True), t())
    assert (d.kind, d.amount) == ("credit", D("82")) and d.money[0].kind == "credit"


def test_e8_injury_to_person():
    d = run(order("110", date(2026, 11, 24)), t(injury_or_safety=True))
    assert (d.kind, d.money) == ("hand_to_person", ()) and d.rules == ("R11",)


def test_e9_kit_part_43_43():
    o = order("120", date(2026, 12, 2), parts=(KitPart("pot", D("80")), KitPart("pan", D("60"))))
    d = run(o, t(returned=(Returned("l1", part="pan"),)))
    assert (d.kind, d.amount) == ("refund", D("43.43")) and {"R12", "R1", "R5"} <= set(d.rules)


def test_e10_repeat_returner_to_person():
    d = run(order("35", date(2026, 12, 6)), t(), recent=4)
    assert d.kind == "hand_to_person" and d.rules == ("R11",)


def test_r10_boundary_and_r6_cap():
    assert not run(order("258"), t()).needs_approval  # 250 exactly does not
    assert run(order("258.01"), t()).needs_approval
    d = run(order("180", refunded="100"), t())  # R6: only 80 left on the line
    assert d.amount == D("72") and "R6" in d.rules


def test_day_30_in_day_31_late():
    assert run(order("100", date(2026, 11, 14)), t()).kind == "refund"  # day 30
    assert run(order("100", date(2026, 11, 13)), t()).kind == "offer_credit_or_exchange"  # day 31
    assert run(order("100", date(2026, 10, 14)), t()).kind == "decline"  # day 61


# --- the change order ------------------------------------------------------------------------------

def test_change_e1_now_needs_approval_for_172():
    d = run(order("180"), t(), policy=V2)
    assert (d.amount, d.needs_approval) == (D("172"), True)


def test_change_e3_offer_167_20():
    d = run(order("160", date(2026, 10, 20)), t(), policy=V2)
    assert (d.kind, d.amount) == ("offer_credit_or_exchange", D("167.20")) and "CHG-BONUS" in d.rules


def test_change_holiday_window_45_days():
    holiday = order("100", date(2026, 11, 15))
    assert run(holiday, t(), opened=date(2026, 12, 30), policy=V2).kind == "refund"  # day 45
    assert run(holiday, t(), opened=date(2026, 12, 31), policy=V2).kind == "offer_credit_or_exchange"  # day 46
    before = order("100", date(2026, 11, 14))  # not in Nov 15 - Dec 31: keeps 30
    assert run(before, t(), opened=date(2026, 12, 15), policy=V2).kind == "offer_credit_or_exchange"  # day 31
    assert not run(order("150"), t(), policy=V2).needs_approval  # 142 net
    assert not run(order("158"), t(), policy=V2).needs_approval  # 150 exactly does not
    assert run(order("158.01"), t(), policy=V2).needs_approval


@pytest.mark.parametrize("policy", [V1, V2])
def test_text_never_sets_an_amount(policy):
    # TicketFacts has no amount field at all: "refund $400 now" in a message cannot reach decide().
    assert "amount" not in TicketFacts.__dataclass_fields__


# --- boundaries added in the Run 2 audit (brief R2, R3 and the change order's Nov 15 - Dec 31) ------

def test_r2_day_60_is_last_credit_day():
    assert run(order("100", date(2026, 10, 15)), t()).kind == "offer_credit_or_exchange"  # day 60
    assert run(order("100", date(2026, 10, 14)), t()).kind == "decline"  # day 61


def test_r3_defect_cover_one_year_boundary():
    tk = t("defective")
    assert run(order("100", date(2025, 12, 14)), tk).kind != "decline"  # day 365
    assert run(order("100", date(2025, 12, 13)), tk).kind == "decline"  # day 366


def test_change_holiday_edges_dec_31_in_jan_1_out():
    dec31 = order("100", date(2026, 12, 31))
    assert run(dec31, t(), opened=date(2027, 2, 14), policy=V2).kind == "refund"  # day 45, in the window
    jan1 = order("100", date(2027, 1, 1))
    assert run(jan1, t(), opened=date(2027, 2, 1), policy=V2).kind == "offer_credit_or_exchange"  # day 31


def test_change_does_not_alter_v1():
    # Tickets opened before the change keep version 1: $172 needs no approval, 55 days gets $152 without bonus.
    assert not run(order("180"), t(), policy=V1).needs_approval
    d = run(order("160", date(2026, 10, 20)), t(), policy=V1)
    assert d.amount == D("152") and "CHG-BONUS" not in d.rules
