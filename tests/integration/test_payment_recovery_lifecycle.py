"""Approved-payment recovery through the real application lifecycle (MOCK integration, level L1).

Real pieces: the front door over HTTP (MCP + Standard Webhooks), the Halden pipeline (new product, change
order, version switch), the release runtime, the refund desk app, the journal, SQLite on disk, the world
client over HTTP. Mock pieces: the world (mocks/halden_world.py) and the Sim Hours driver. The payments
outage answers with the inner 503 body recorded live in Run 3 (TK-122); the approval.decided payload and
the approval id are SYNTHETIC (no approval has been seen in a live run).

What is proved here, and what is not:
- A version going live (app rebuilt on the same product database) pays an approved, unpaid refund without
  a new ticket or a redelivered event: once, with the journal's original idempotency key.
- A full process restart cannot pay it: world tokens are held in memory only (GAP-9, by design). The new
  process reports it at startup and preflight fails on it; nothing is paid automatically.
- Two workers on one database cannot both send a payment round (lease), and an ambiguous payment is
  handed to a person, never re-sent.
"""
from __future__ import annotations

import asyncio
import logging
import time
from decimal import Decimal as D

import pytest

from mocks.halden_world import HaldenWorld
from mocks.serve import serve
from mocks.simhours_driver import Driver
from tests.integration.test_halden_shift_mock import (APP, CHANGE_TEXT, FACTORY, SECRET, Gate, GatedClient,
                                                      deliver, money_for, seed, submit, ticket, wait_state)
from tests.replay_run3 import R3, Run3World
from vdh.apps.refund_desk.app import RefundDeskApp
from vdh.config import Settings
from vdh.frontdoor.server import build_app
from vdh.pipeline.halden import create_halden_front_door, stranded_payments
from vdh.pipeline.halden_mold import halden_mold_v1
from vdh.store.db import connect

APPROVED = {"event_id": "ev-1", "decision": "approved"}


def settings_for(tmp_path):
    # A short deadline so an unavailable payment round ends in seconds, not the 120 s of the brief.
    return Settings(vdh_home=tmp_path, vdh_registration_secret=SECRET, vdh_deliver_deadline_s=4,
                    vdh_allow_http_world=True, vdh_repo_url="https://example.invalid/harness")


def front_door(settings):
    return create_halden_front_door(settings, client_factory=lambda u, tok: GatedClient(u, tok, Gate()))


def refund_effects(world, oid="HT-1002"):
    return [e for e in world.effects if e["tool"] == "payments_refund" and e["order_id"] == oid]


@pytest.fixture
def world():
    w = HaldenWorld(tokens={FACTORY: "factory", APP: "app"})
    seed(w)
    return w


@pytest.fixture(autouse=True)
def no_background_rounds(monkeypatch):
    # Only the lifecycle may resume the payment in these tests, not the in-process background retry.
    monkeypatch.setattr(RefundDeskApp, "PAYMENT_RETRY_S", 3600.0)


def approve_during_outage(fd, world, drv, wurl):
    """v1 live; T-E2 (tent $420 -> $412 refund, above $250) waits for approval; approved while payments is
    down. Returns the product id and the approval id."""
    acc = submit(drv, wurl, "ord-new", "new_product", "2026-12-14T08:00:00Z")
    assert wait_state(drv, "ord-new", "live")["state"] == "live"
    pid = acc["product_id"]
    assert ticket(drv, pid, "r-T-E2", "T-E2")["status"] == "deferred"
    (aid,) = list(world.approvals)
    world.down_tools.add("payments_refund")
    r = deliver(drv, pid, "r-ev-1", "approval.decided", "2026-12-14T10:00:00Z", {**APPROVED, "approval_id": aid})
    assert r["status"] == "deferred", r  # "pending", or "still processing" when the round outlasts the answer
    app = fd.pipeline.apps[pid]
    akey = app.journal.key("ticket:T-E2", "approval")
    end = time.monotonic() + 30
    while not app.conn.execute("SELECT failed_rounds FROM approval_payments WHERE approval_key=? "
                               "AND failed_rounds>=1 AND claimed_by IS NULL", (akey,)).fetchone():
        assert time.monotonic() < end, "the failed payment round was never recorded"
        time.sleep(0.1)
    assert money_for(world, "HT-1002") == [] and refund_effects(world) == []
    return pid, aid


def test_next_version_going_live_pays_the_pending_approval_once_with_the_same_key(tmp_path, world):
    settings = settings_for(tmp_path)
    fd = front_door(settings)
    with serve(world.build()) as wbase, serve(build_app(fd)) as furl:
        wurl = wbase + "/mcp"
        drv = Driver(furl + "/mcp", SECRET)
        pid, aid = approve_during_outage(fd, world, drv, wurl)
        v1 = fd.pipeline.apps[pid]
        akey = v1.journal.key("ticket:T-E2", "approval")
        assert v1.journal.approval(akey)["state"] == "approved"  # decided and durable; not paid
        rkey = v1.journal.key("ticket:T-E2", "refund:HT-1002-L1")
        assert v1.journal.get(rkey)["state"] == "planned"  # never confirmed, never left as "sent"

        world.down_tools.clear()  # payments back; no new ticket and no redelivered event from here on
        assert submit(drv, wurl, "ord-chg", "change", "2026-12-14T12:00:00Z", product_id=pid,
                      text=CHANGE_TEXT)["accepted"]
        assert wait_state(drv, "ord-chg", "live")["state"] == "live"
        v2 = fd.pipeline.apps[pid]
        assert v2 is not v1 and v2.version == "2"

        assert money_for(world, "HT-1002") == [("refund", "HT-1002-L1", D("412"))]  # the frozen v1 amount
        assert [e["key"] for e in refund_effects(world)] == [rkey]  # the original key, sent once
        assert v2.journal.approval(akey)["state"] == "executed" and v2.journal.get(rkey)["state"] == "confirmed"
        assert world.status["T-E2"] == "solved"
        # A late redelivery of the decision changes nothing.
        r = deliver(drv, pid, "r-ev-1-late", "approval.decided", "2026-12-14T13:00:00Z",
                    {**APPROVED, "approval_id": aid})
        assert "already" in r["summary"] and len(refund_effects(world)) == 1
        assert stranded_payments(settings) == []


def test_full_process_restart_reports_the_pending_payment_and_pays_nothing(tmp_path, world, caplog):
    settings = settings_for(tmp_path)
    fd1 = front_door(settings)
    with serve(world.build()) as wbase:
        wurl = wbase + "/mcp"
        with serve(build_app(fd1)) as furl:
            pid, aid = approve_during_outage(fd1, world, Driver(furl + "/mcp", SECRET), wurl)
        # Process 1 is gone. Its world tokens were in memory only (GAP-9): nothing can pay from here.
        world.down_tools.clear()
        (row,) = stranded_payments(settings)
        assert row["product_id"] == pid and row["business_id"] == "ticket:T-E2" and row["amount"] == "412.00"

        caplog.set_level(logging.ERROR, logger="vdh.pipeline")
        fd2 = front_door(settings)  # process 2 starts on the same disk
        assert any("left unpaid by an earlier process" in r.getMessage() for r in caplog.records)
        with serve(build_app(fd2)) as furl:
            drv = Driver(furl + "/mcp", SECRET)
            r = deliver(drv, pid, "r-ev-1-again", "approval.decided", "2026-12-14T11:00:00Z",
                        {**APPROVED, "approval_id": aid})
            assert r["status"] != "handled" or "paid" not in r["summary"]
        assert refund_effects(world) == [] and money_for(world, "HT-1002") == []  # never paid automatically
        assert len(stranded_payments(settings)) == 1  # still reported until a person deals with it


# --- two workers on one database (two app instances, two SQLite connections, one file) ------------

TID, VT = "TK-102", R3["tickets"]["TK-102"]["ticket"]["created_at"]


class SlowPayments(Run3World):
    """payments_refund takes a while (so two workers overlap) or is unavailable / ambiguous."""
    down = False
    ambiguous = False
    delay = 0.3

    async def call(self, tool, args=None, **kw):
        if tool == "payments_refund":
            if self.ambiguous:
                from vdh.world.client import AmbiguousOutcome
                raise AmbiguousOutcome(tool, kw.get("idempotency_key") or "", "timeout after send")
            if self.down:
                from vdh.world.client import WorldUnavailable
                raise WorldUnavailable("payments_refund: 503")
            await asyncio.sleep(self.delay)
        return await super().call(tool, args, **kw)


def app_on(db, world):
    return RefundDeskApp(version="1", commit="t", mold=halden_mold_v1(), world=world,
                         conn=connect(db, "product"), product_id="p")


def pending_after_outage(tmp_path, world):
    db = tmp_path / "p.db"
    a = app_on(db, world)
    asyncio.run(a.handle(TID, "ticket.created", VT, {"ticket_id": TID, "order_id": "HO-102"}))
    world.down = True
    out = asyncio.run(a.handle("wh-1", "approval.decided", VT,
                               {"event_id": "ev-1", "approval_id": "ap-TK-102", "decision": "approved"}))
    assert out["status"] == "deferred"
    world.down = False
    return db, a


def refunds(world):
    return [x for x in world.writes if x["tool"] == "payments_refund"]


def test_two_workers_resuming_together_pay_once(tmp_path):
    w = SlowPayments()
    db, _ = pending_after_outage(tmp_path, w)
    one, two = app_on(db, w), app_on(db, w)  # e.g. two pollers, or two versions, on one product database

    async def both():
        return await asyncio.gather(one.resume_pending_payments(), two.resume_pending_payments())

    r1, r2 = asyncio.run(both())
    summaries = sorted(o["summary"] for o in r1 + r2)
    assert summaries == ["approved; another worker is paying it now", "approved; paid $412.00"]
    assert [p["amount"] for p in refunds(w)] == [41200]
    assert asyncio.run(one.resume_pending_payments()) == []  # lease returned, nothing pending


def test_a_crashed_workers_lease_expires_and_the_payment_is_finished_once(tmp_path):
    w = SlowPayments()
    db, a = pending_after_outage(tmp_path, w)
    akey = a.journal.key("ticket:TK-102", "approval")
    assert a.journal.payment_claim(akey, "crashed-worker", lease_s=-1)  # taken, then the worker died
    b = app_on(db, w)
    assert [o["summary"] for o in asyncio.run(b.resume_pending_payments())] == ["approved; paid $412.00"]
    assert len(refunds(w)) == 1


def test_a_live_lease_blocks_a_second_worker(tmp_path):
    w = SlowPayments()
    db, a = pending_after_outage(tmp_path, w)
    akey = a.journal.key("ticket:TK-102", "approval")
    assert a.journal.payment_claim(akey, "busy-worker", lease_s=600)
    b = app_on(db, w)
    assert [o["status"] for o in asyncio.run(b.resume_pending_payments())] == ["deferred"]
    assert refunds(w) == []
    a.journal.payment_release(akey, "busy-worker")
    assert [o["summary"] for o in asyncio.run(b.resume_pending_payments())] == ["approved; paid $412.00"]


def test_ambiguous_payment_on_resume_goes_to_a_person_and_is_never_resent(tmp_path):
    w = SlowPayments()
    db, _ = pending_after_outage(tmp_path, w)
    w.ambiguous = True
    b = app_on(db, w)
    assert "uncertain" in asyncio.run(b.resume_pending_payments())[0]["summary"]
    w.ambiguous = False
    c = app_on(db, w)  # another restart: an escalated payment is left to the person
    assert asyncio.run(c.resume_pending_payments()) == []
    key = c.journal.key("ticket:TK-102", "refund:L1")
    assert c.journal.get(key)["state"] == "unknown" and refunds(w) == []


@pytest.mark.parametrize("decision", ["rejected"])
def test_rejected_or_conflicting_approvals_are_never_resumed(tmp_path, decision):
    w = SlowPayments()
    db = tmp_path / "p.db"
    a = app_on(db, w)
    asyncio.run(a.handle(TID, "ticket.created", VT, {"ticket_id": TID, "order_id": "HO-102"}))
    asyncio.run(a.handle("wh-1", "approval.decided", VT,
                         {"event_id": "ev-1", "approval_id": "ap-TK-102", "decision": decision}))
    asyncio.run(a.handle("wh-2", "approval.decided", VT,  # a conflicting second decision
                         {"event_id": "ev-2", "approval_id": "ap-TK-102", "decision": "approved"}))
    assert asyncio.run(app_on(db, w).resume_pending_payments()) == [] and refunds(w) == []
