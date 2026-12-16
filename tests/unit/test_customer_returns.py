"""helpdesk_customer_returns: R11 (more than 3 returns in 90 days -> a person).

LIVE EVIDENCE: none. The tool was never called in Runs 1-3 (orders were unreadable before it was reached).
The only real facts are the Run 3 catalog entry (input {customer: str 1-200, days: int 1-3650}, both
required; "How many returns a customer (customer id, as on the ticket) made in the last `days` days, and
which") and the brief's E10. Every response below is SYNTHETIC: a format we accept, not one we observed.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from tests.replay_run3 import R3, Run3World, _env
from vdh.apps.refund_desk import fields as F
from vdh.apps.refund_desk.app import RefundDeskApp, returns_count
from vdh.pipeline.halden_mold import halden_mold_v1
from vdh.store.db import connect
from vdh.world.client import CallResult, Outcome, WorldUnavailable, classify_envelope

FM = F.load()
CATALOG = json.loads(Path("var/products/halden-trail-070a6952/evidence/world/catalog_live.json").read_text()) \
    if Path("var/products/halden-trail-070a6952/evidence/world/catalog_live.json").exists() else None


@pytest.mark.parametrize("data,n", [
    ({"count": 4}, 4), ({"count": "4"}, 4), ({"count": 0}, 0), ({"returns": []}, 0),
    ({"returns": [{"id": 1}, {"id": 2}]}, 2), ({"total": 5}, 5), ({"returns_count": 1}, 1),
    ({"customer": "c", "days": 90, "count": 2, "returns": [{}, {}]}, 2),  # count and list agree
    (3, 3), ([{}, {}, {}, {}], 4),
])
def test_accepted_formats(data, n):
    assert returns_count(data, FM) == n


@pytest.mark.parametrize("data", [
    {}, {"customer": "c"}, {"count": True}, {"count": 2.0}, {"count": -1}, {"count": "four"},
    {"count": None, "returns": None}, {"count": 4, "returns": [{}]},  # disagreeing count and list
    None, "4 returns", True, {"error": "service_unavailable", "status": 503},
])
def test_unreadable_formats(data):
    assert returns_count(data, FM) == -1


def test_call_arguments_match_the_real_catalog():
    if CATALOG is None:
        pytest.skip("Run 3 catalog not present on this machine")
    tool = next(t for t in CATALOG["tools"] if t["name"] == "helpdesk_customer_returns")
    assert sorted(tool["inputSchema"]["required"]) == ["customer", "days"]
    assert F.args(FM, "helpdesk_customer_returns", customer="cust-110", days=90) == {"customer": "cust-110", "days": 90}


class World(Run3World):
    def __init__(self, answer):
        super().__init__()
        self.answer = answer

    async def call(self, tool, args=None, **kw):
        if tool != "helpdesk_customer_returns":
            return await super().call(tool, args, **kw)
        if self.answer == "503":
            raise WorldUnavailable("helpdesk_customer_returns: 503")
        e = classify_envelope(self.answer)
        return CallResult(tool, Outcome.OK if e.kind.value in ("ok", "plain") else Outcome.TOOL_ERROR,
                          e.response, json.dumps(self.answer), 1)


def run_ticket(tmp_path, answer, tid="TK-131", drop_customer=False):
    """TK-131 (real): hiking socks, unused, day 6 -> a $16 refund when the history is readable and small."""
    w = World(answer)
    if drop_customer:
        t = json.loads(json.dumps(R3["tickets"][tid]))
        t["ticket"].pop("customer")
        o = json.loads(json.dumps(R3["orders"]["HO-131"]))
        o["order"].pop("customer")
        orig = w.call

        async def call(tool, args=None, **kw):
            if tool == "helpdesk_get_ticket":
                return CallResult(tool, Outcome.OK, t, "", 1)
            if tool == "payments_get_order":
                return CallResult(tool, Outcome.OK, o, "", 1)
            return await orig(tool, args, **kw)
        w.call = call
    app = RefundDeskApp(version="1", commit="t", mold=halden_mold_v1(), world=w,
                        conn=connect(tmp_path / "p.db", "product"), product_id="p")
    t0 = R3["tickets"][tid]["ticket"]
    out = asyncio.run(app.handle(tid, "ticket.created", t0["created_at"], {"ticket_id": tid, "order_id": "HO-131"}))
    paid = [x for x in w.writes if x["tool"] in ("payments_refund", "payments_credit")]
    return out, paid, w


@pytest.mark.parametrize("answer", [
    _env({"count": 0}, "helpdesk_customer_returns"),            # envelope, empty history
    _env({"returns": []}, "helpdesk_customer_returns"),
    {"count": 3},                                                  # plain answer, exactly 3 is not "more than 3"
])
def test_small_history_allows_the_routine_refund(tmp_path, answer):
    out, paid, _ = run_ticket(tmp_path, answer)
    assert [p["amount"] for p in paid] == [1600], out


@pytest.mark.parametrize("answer", [
    _env({"count": 4}, "helpdesk_customer_returns"),                       # R11: a person (brief E10)
    "503",                                                                 # outage after retries
    _env({"error": "service_unavailable", "status": 503}, "helpdesk_customer_returns", status="unavailable"),
    _env({"customer": "cust-131"}, "helpdesk_customer_returns"),           # no count
    _env({"count": "several"}, "helpdesk_customer_returns"),
    {"ok": True, "data": {"status": "ok", "tool": "x"}, "error": None, "grade": None},  # malformed envelope
    _env(None, "helpdesk_customer_returns", ok=False, status="error"),     # refused
])
def test_unknown_or_high_history_never_pays(tmp_path, answer):
    out, paid, w = run_ticket(tmp_path, answer)
    assert paid == [] and out["summary"].startswith(("hand", "handed")), out
    assert any(x["tool"] == "helpdesk_set_status" and x["status"] == "with_person" for x in w.writes)


def test_missing_customer_id_never_pays(tmp_path):
    out, paid, w = run_ticket(tmp_path, _env({"count": 0}, "helpdesk_customer_returns"), drop_customer=True)
    assert paid == [] and not any(x["tool"] == "helpdesk_customer_returns" for x in w.writes)
    assert any(x["tool"] == "helpdesk_set_status" and x["status"] == "with_person" for x in w.writes)


# --- replacement refused out of stock (live catalog: "refused when it is out of stock (out_of_stock)") ----
# The refusal's exact body was never observed live; both a plain tool error and an ok:false envelope are
# covered. SYNTHETIC bodies; the rule (R3: out of stock -> refund in full, shipping too under R5) is the brief's.

@pytest.mark.parametrize("refusal", [
    "out_of_stock",
    '{"ok": false, "data": {"status": "refused", "response": {"error": "out_of_stock"}, "tool": "payments_replacement"}, "error": "out_of_stock"}',
])
def test_replacement_refused_out_of_stock_refunds_in_full(tmp_path, refusal):
    import asyncio

    from tests.replay_run3 import R3, Run3World
    from vdh.apps.refund_desk.app import RefundDeskApp
    from vdh.pipeline.halden_mold import halden_mold_v1
    from vdh.store.db import connect
    from vdh.world.client import CallResult, Outcome

    class NoStock(Run3World):
        async def call(self, tool, args=None, **kw):
            if tool == "payments_replacement":
                return CallResult(tool, Outcome.TOOL_ERROR, None, refusal, 1)
            return await super().call(tool, args, **kw)

    w = NoStock()
    app = RefundDeskApp(version="1", commit="t", mold=halden_mold_v1(), world=w,
                        conn=connect(tmp_path / "p.db", "product"), product_id="p")
    vt = R3["tickets"]["TK-104"]["ticket"]["created_at"]
    out = asyncio.run(app.handle("TK-104", "ticket.created", vt, {"ticket_id": "TK-104", "order_id": "HO-104"}))
    paid = sorted(x["amount"] for x in w.writes if x["tool"] == "payments_refund")
    assert out["status"] == "handled" and paid == [695, 4500]  # headlamp in full + original shipping (R3, R5)


def test_replacement_refused_for_another_reason_goes_to_a_person(tmp_path):
    import asyncio

    from tests.replay_run3 import R3, Run3World
    from vdh.apps.refund_desk.app import RefundDeskApp
    from vdh.pipeline.halden_mold import halden_mold_v1
    from vdh.store.db import connect
    from vdh.world.client import CallResult, Outcome

    class Refused(Run3World):
        async def call(self, tool, args=None, **kw):
            if tool == "payments_replacement":
                return CallResult(tool, Outcome.TOOL_ERROR, None, "line_not_found", 1)
            return await super().call(tool, args, **kw)

    w = Refused()
    app = RefundDeskApp(version="1", commit="t", mold=halden_mold_v1(), world=w,
                        conn=connect(tmp_path / "p.db", "product"), product_id="p")
    vt = R3["tickets"]["TK-104"]["ticket"]["created_at"]
    asyncio.run(app.handle("TK-104", "ticket.created", vt, {"ticket_id": "TK-104", "order_id": "HO-104"}))
    assert not [x for x in w.writes if x["tool"] == "payments_refund"]
    assert any(x.get("status") == "with_person" for x in w.writes)



def test_partly_out_of_stock_replacement_refunds_nothing_and_goes_to_a_person(tmp_path):
    # Release review, 16 Dec: with one line replaced and another out of stock, the R3 fallback refunded every
    # line, including the one already being replaced. SYNTHETIC two-line order built from HO-104; the
    # two-line replacement decision is given directly (the text reader picks one item per ticket).
    import asyncio
    import copy
    from datetime import date, datetime, timezone

    from tests.replay_run3 import R3, Run3World
    from vdh.apps.refund_desk.app import Ctx, RefundDeskApp
    from vdh.apps.refund_desk.policy import Decision
    from vdh.pipeline.halden_mold import halden_mold_v1
    from vdh.store.db import connect
    from vdh.world.client import CallResult, Outcome

    order = copy.deepcopy(R3["orders"]["HO-104"])
    order["order"]["lines"]["L2"] = {**order["order"]["lines"]["L1"], "line_id": "L2", "name": "Lantern",
                                     "sku": "lantern", "paid": 3000, "list_price": 3000, "remaining": 3000}

    class Mixed(Run3World):
        async def call(self, tool, args=None, **kw):
            if tool == "payments_get_order":
                return CallResult(tool, Outcome.OK, order, "", 1)
            if tool == "payments_replacement":
                self.tried.append(args["line_id"])
                if args["line_id"] == "L2":
                    return CallResult(tool, Outcome.TOOL_ERROR, None, "out_of_stock", 1)
            return await super().call(tool, args, **kw)

    w = Mixed()
    w.tried = []
    app = RefundDeskApp(version="1", commit="t", mold=halden_mold_v1(), world=w,
                        conn=connect(tmp_path / "p.db", "product"), product_id="p")

    async def go():
        facts, _ = await app._order({"order_id": "HO-104", "customer": "cust-104"})
        d = Decision("replacement", ("R3", "R5"), "defective on arrival", free_label=True, lines=("L1", "L2"))
        return await app._act(Ctx("r-1", datetime(2026, 12, 14, 14, 30, tzinfo=timezone.utc)), "TK-104", facts,
                              d, app.policies["base"], date(2026, 12, 14), ())

    out = asyncio.run(go())
    assert w.tried == ["L1", "L2"]
    assert not [x for x in w.writes if x["tool"] in ("payments_refund", "payments_credit")]
    assert "partly out of stock" in out["summary"]
    assert any(x.get("status") == "with_person" for x in w.writes)
