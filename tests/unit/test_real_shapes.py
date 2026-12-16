"""Real Sim Hours responses captured from Halden run 1 (debrief replay, 15 Dec 2026), emails redacted.
The order reader must parse them: nested "order", key "id", lines keyed by line id, SHIP line, kit parts."""

import json
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace

from vdh.apps.refund_desk import fields as F
from vdh.apps.refund_desk.app import RefundDeskApp
from vdh.world.client import Outcome

REAL = json.loads((Path(__file__).parents[1] / "fixtures/simhours/halden_run1_responses.json").read_text())


class World:
    async def call(self, tool, args, **kw):
        assert tool == "payments_get_order"
        return SimpleNamespace(outcome=Outcome.OK, data=REAL["orders"][args["order_id"]], text="")


async def read(order_id):
    me = SimpleNamespace(fmap=F.load(), world=World(), _returns_customer={}, _credit_customer={})
    me._last_order_shape = None
    facts, _ = await RefundDeskApp._order(me, {"id": "T-1", "order_id": order_id, "text": ""})
    return facts, me._credit_customer  # keyed by ticket id since the benchmark fix (16 Dec)


async def test_plain_order():
    o, cust = await read("HO-131")
    assert o.order_id == "HO-131" and o.delivered_on.isoformat() == "2026-12-08" and not o.gift
    assert [(ln.line_id, ln.price_paid, ln.already_refunded) for ln in o.lines] == [("L1", D("24"), D("0"))]
    assert o.shipping_fee == 0 and cust == {"T-1": "cust-131"}


async def test_ship_line_becomes_shipping_fee():
    o, _ = await read("HO-104")
    assert [ln.line_id for ln in o.lines] == ["L1"] and o.shipping_fee == D("6.95")


async def test_kit_parts():
    o, _ = await read("HO-109")
    (ln,) = o.lines
    assert ln.price_paid == D("120") and [(p.name, p.list_price) for p in ln.kit_parts] == [("Pot", D("80")), ("Pan", D("60"))]


def test_real_ticket_fields():
    t = REAL["ticket"]
    fm = F.load()
    assert F.pick(t, fm["ticket"]["text"], "text").startswith("Returning the hiking socks")
    assert F.pick(t, fm["ticket"]["order_ref"], "order") == "HO-131"
    assert F.pick(t, fm["ticket"]["customer"], "customer") == "cust-131"
    assert F.pick(t, fm["ticket"]["opened_at"], "opened") == "2026-12-14T08:10:00-05:00"


import pytest  # noqa: E402

from vdh.apps.refund_desk.reader import _condition  # noqa: E402


@pytest.mark.parametrize("text,cond", [  # wordings from real Halden run 1 tickets
    ("the rain jacket is too big. The tags are still on.", "unused"),
    ("My headlamp arrived with the lens cracked.", "damaged"),
    ("The tent stakes arrived bent, half of them are unusable.", "damaged"),
    ("The sole of my approach shoes split along the side after normal hiking.", "defective"),
    ("The wool socks got a hole on the first short walk.", "defective"),
    ("Please refund the GPS watch, unused, still boxed.", "unused"),
    ("I changed my mind about the gloves, can I return them?", None),
])
def test_real_ticket_wordings(text, cond):
    assert _condition(text)[0] == cond


async def _decide_real(order_id, text, gift=None):
    from datetime import date
    from dataclasses import replace
    from vdh.apps.refund_desk.policy import decide
    from vdh.apps.refund_desk.reader import read as read_ticket
    from vdh.pipeline.halden_mold import halden_mold_v1, policies_from_mold
    o, _ = await read(order_id)
    if gift is not None:
        o = replace(o, gift=gift)
    r = read_ticket(text, o)
    return r, decide(o, r.facts, opened=date(2026, 12, 14), recent_returns=0, policy=policies_from_mold(halden_mold_v1())["base"])


async def test_change_of_mind_without_condition_asks_not_refunds():
    r, d = await _decide_real("HO-131", "Can I send back the hiking socks? Don't like the colour.")
    assert r.facts.condition is None and d.kind == "ask_customer" and d.amount == 0 and not d.money


async def test_gift_without_condition_gets_credit_like_brief_e7():
    _, d = await _decide_real("HO-131", "I got the socks as a gift and it's not my style. Cash back?", gift=True)
    assert d.kind == "credit" and "R8" in d.rules


async def test_only_kept_kit_part_named_is_not_a_whole_kit_return():
    r, d = await _decide_real("HO-109", "About the cook kit from HO-109: I'm keeping the pot. Unused.")
    assert r.facts.returned is None and d.kind == "hand_to_person" and not d.money


async def test_empty_lines_hand_off_not_zero_refund():
    from vdh.apps.refund_desk.policy import decide
    from vdh.apps.refund_desk.reader import read as read_ticket
    from vdh.pipeline.halden_mold import halden_mold_v1, policies_from_mold
    from datetime import date
    from dataclasses import replace
    o, _ = await read("HO-131")
    o = replace(o, lines=())
    r = read_ticket("Returning the socks, unused.", o)
    d = decide(o, r.facts, opened=date(2026, 12, 14), recent_returns=0, policy=policies_from_mold(halden_mold_v1())["base"])
    assert d.kind == "hand_to_person" and not d.money
