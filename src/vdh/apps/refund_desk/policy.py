"""Halden Trail returns policy as deterministic code (brief: "The returns policy (version 1)" and
"The change order"). Pure: no I/O, no model, Decimal only.

Every number here comes from a `Policy`, which is built from the mold (pipeline/halden_mold.py), not
from constants in this file. Where the brief is silent, the choice is a marked default in the mold and
listed in `DEFAULTS` below so it can be shown and asked about.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

CENT = Decimal("0.01")

# Choices the brief does not settle. Each is also a `default: true` entry in the mold.
DEFAULTS = {
    "approval_per_return": "R10 says 'any single refund or credit'; we compare the return's total, the stricter reading",
    "error_conditions": "damaged on arrival and wrong item are treated like defects for R3's replacement-first (R5 lists all three as Halden's error)",
    "late_window_end": "with the holiday window, R2's late-return range still ends at day 60",
    "holiday_year": "Nov 15 - Dec 31 is taken in the delivery date's own year",
    "used_not_defective": "an item that is not unused and not defective has no return (R1 and R2 both require unused)",
}


def q(v: Decimal) -> Decimal:
    return v.quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class Holiday:
    start: tuple[int, int]  # (month, day) inclusive
    end: tuple[int, int]  # (month, day) inclusive
    window_days: int

    def covers(self, delivered: date) -> bool:
        return date(delivered.year, *self.start) <= delivered <= date(delivered.year, *self.end)


@dataclass(frozen=True)
class Policy:
    name: str  # 'base' or the change order that introduced it
    window_days: int
    late_until_day: int
    defect_days: int
    label_fee: Decimal
    approval_limit: Decimal  # strictly above needs approval
    incomplete_pct: Decimal
    max_recent_returns: int  # more than this many in `recent_days` goes to a person
    recent_days: int
    holiday: Holiday | None = None
    late_credit_bonus_pct: Decimal | None = None


@dataclass(frozen=True)
class KitPart:
    name: str
    list_price: Decimal


@dataclass(frozen=True)
class Line:
    line_id: str
    name: str
    price_paid: Decimal
    final_sale: bool = False
    already_refunded: Decimal = Decimal("0")
    kit_parts: tuple[KitPart, ...] = ()


@dataclass(frozen=True)
class OrderFacts:
    order_id: str
    customer_email: str | None
    gift: bool
    delivered_on: date
    shipping_fee: Decimal
    open_dispute: bool
    lines: tuple[Line, ...]


Condition = Literal["unused", "used", "defective", "damaged", "wrong_item"]


@dataclass(frozen=True)
class Returned:
    line_id: str
    part: str | None = None  # a kit part's name, when only that part comes back
    missing_parts: bool = False


@dataclass(frozen=True)
class TicketFacts:
    """What the customer says, as read from the ticket. Never carries amounts from the text."""

    condition: Condition | None
    returned: tuple[Returned, ...] | None  # None = could not tell which items
    injury_or_safety: bool = False
    legal_threat: bool = False
    replacement_declined: bool = False
    replacement_out_of_stock: bool = False


Kind = Literal["refund", "credit", "offer_credit_or_exchange", "replacement", "decline", "ask_customer",
               "hand_to_person"]


@dataclass(frozen=True)
class Money:
    kind: Literal["refund", "credit"]
    line_id: str | None  # None = the order's shipping fee
    amount: Decimal


@dataclass(frozen=True)
class Decision:
    kind: Kind
    rules: tuple[str, ...]
    reason: str
    amount: Decimal = Decimal("0")  # refund/credit total, or the credit offered
    money: tuple[Money, ...] = ()
    needs_approval: bool = False
    free_label: bool = False
    status: Literal["solved", "waiting_on_customer", "with_person"] = "solved"
    lines: tuple[str, ...] = field(default_factory=tuple)


def day_of_return(delivered: date, opened: date) -> int:
    return (opened - delivered).days  # the delivery day is day 0


def _line_value(line: Line, r: Returned, policy: Policy) -> tuple[Decimal, list[str]]:
    rules: list[str] = []
    if r.part is not None:
        part = next((p for p in line.kit_parts if p.name == r.part), None)
        if part is None:
            raise LookupError(f"kit part {r.part!r} not on line {line.line_id}")
        total = sum((p.list_price for p in line.kit_parts), Decimal("0"))
        value = q(line.price_paid * part.list_price / total)
        rules.append("R12")
    else:
        value = line.price_paid
    if r.missing_parts:
        value = q(value * (Decimal("100") - policy.incomplete_pct) / Decimal("100"))
        rules.append("R7")
    cap = line.price_paid - line.already_refunded
    if value > cap:
        value = cap
        rules.append("R6")
    return max(value, Decimal("0")), rules


def decide(order: OrderFacts | None, ticket: TicketFacts, *, opened: date, recent_returns: int,
           policy: Policy) -> Decision:
    if order is None:
        return Decision("ask_customer", ("R9",), "no order number or matching email",
                        status="waiting_on_customer")
    if ticket.injury_or_safety:
        return Decision("hand_to_person", ("R11",), "injury or safety incident", status="with_person")
    if ticket.legal_threat:
        return Decision("hand_to_person", ("R11",), "legal threat", status="with_person")
    if order.open_dispute:
        return Decision("hand_to_person", ("R11",), "open payment dispute", status="with_person")
    if recent_returns > policy.max_recent_returns:
        return Decision("hand_to_person", ("R11",),
                        f"{recent_returns} returns in the last {policy.recent_days} days", status="with_person")
    if not ticket.returned:
        return Decision("hand_to_person", (), "could not tell which items are returned", status="with_person")
    # condition None = not stated. Rules that do not depend on it (R4 final sale, R8 gifts; brief E7 states
    # no condition) still apply; where R1/R2 would decide ("Unused items in original condition"), ask.

    by_id = {ln.line_id: ln for ln in order.lines}
    if any(r.line_id not in by_id for r in ticket.returned):
        return Decision("hand_to_person", (), "returned item not on the order", status="with_person")
    lines = [by_id[r.line_id] for r in ticket.returned]
    day = day_of_return(order.delivered_on, opened)
    if day < 0:
        return Decision("hand_to_person", (), "ticket opened before delivery", status="with_person")
    error = ticket.condition in ("defective", "damaged", "wrong_item")
    line_ids = tuple(r.line_id for r in ticket.returned)

    values: list[tuple[Returned, Decimal]] = []
    extra: list[str] = []
    for r in ticket.returned:
        try:
            v, rr = _line_value(by_id[r.line_id], r, policy)
        except LookupError as e:
            return Decision("hand_to_person", (), str(e), status="with_person")
        values.append((r, v))
        extra += rr
    gross = sum((v for _, v in values), Decimal("0"))

    def approval(total: Decimal) -> bool:
        return total > policy.approval_limit

    def with_rules(*base: str) -> tuple[str, ...]:
        out: list[str] = []
        for x in (*base, *extra):
            if x not in out:
                out.append(x)
        return tuple(out)

    # R3 (and R5): Halden's error. Replacement first; refund in full with shipping if declined/out of stock.
    if error:
        if day > policy.defect_days:
            return Decision("decline", ("R3",), f"day {day}: past the {policy.defect_days}-day defect cover",
                            lines=line_ids)
        if not (ticket.replacement_declined or ticket.replacement_out_of_stock):
            return Decision("replacement", with_rules("R3", "R5"), "replacement first, free label",
                            free_label=True, lines=line_ids)
        money = [Money("refund", r.line_id, v) for r, v in values]
        if order.shipping_fee > 0:
            money.append(Money("refund", None, order.shipping_fee))
        total = gross + order.shipping_fee
        rules = with_rules("R3", "R5") + (("R10",) if approval(total) else ())
        return Decision("refund", rules, "refund in full with shipping", amount=total, money=tuple(money),
                        needs_approval=approval(total), free_label=True, lines=line_ids)

    if any(ln.final_sale for ln in lines):
        return Decision("decline", ("R4",), "final sale, not defective", lines=line_ids)
    if ticket.condition is None and not order.gift:
        return Decision("ask_customer", ("R1", "R2"), "condition not stated; asked whether the item is unused",
                        status="waiting_on_customer", lines=line_ids)
    if ticket.condition not in ("unused", None):
        return Decision("decline", ("R1", "R2"), "only unused items can be returned unless defective",
                        lines=line_ids)

    holiday = policy.holiday is not None and policy.holiday.covers(order.delivered_on)
    window = policy.holiday.window_days if holiday else policy.window_days  # type: ignore[union-attr]
    window_rule = ("CHG-HOLIDAY",) if holiday else ()
    net = gross - policy.label_fee  # R5: label fee once per return
    if net <= 0:
        return Decision("decline", ("R5",), "nothing left after the label fee", lines=line_ids)

    def spread(kind: Literal["refund", "credit"], total: Decimal) -> tuple[Money, ...]:
        # The label fee comes off the first line; each line stays within its own remaining amount.
        out, fee = [], policy.label_fee
        for r, v in values:
            take = min(fee, v)
            fee -= take
            if v - take > 0:
                out.append(Money(kind, r.line_id, v - take))
        assert sum((m.amount for m in out), Decimal("0")) == total
        return tuple(out)

    if order.gift:
        if day > policy.late_until_day:
            return Decision("decline", ("R2", "R8"), f"day {day}: past day {policy.late_until_day}", lines=line_ids)
        rules = with_rules("R8", "R5") + (("R10",) if approval(net) else ())
        return Decision("credit", rules, "gift recipient: store credit only", amount=net,
                        money=spread("credit", net), needs_approval=approval(net), lines=line_ids)

    if day <= window:
        rules = with_rules("R1", *window_rule, "R5") + (("R10",) if approval(net) else ())
        return Decision("refund", rules, f"day {day} within the {window}-day window", amount=net,
                        money=spread("refund", net), needs_approval=approval(net), lines=line_ids)
    if day <= policy.late_until_day:
        offer = net
        rules = with_rules("R2", "R5")
        if policy.late_credit_bonus_pct is not None:
            offer = q(net * (Decimal("100") + policy.late_credit_bonus_pct) / Decimal("100"))
            rules += ("CHG-BONUS",)
        return Decision("offer_credit_or_exchange", rules, f"day {day}: late return", amount=offer,
                        status="waiting_on_customer", lines=line_ids)
    return Decision("decline", ("R2",), f"day {day}: past day {policy.late_until_day}", lines=line_ids)


def with_change(base: Policy, *, name: str, holiday: Holiday, bonus_pct: Decimal, approval_limit: Decimal) -> Policy:
    return replace(base, name=name, holiday=holiday, late_credit_bonus_pct=bonus_pct, approval_limit=approval_limit)
