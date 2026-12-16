"""Approval lifecycle in the real RefundDeskApp, on the real Run 3 ticket TK-102 (tent, $420, day 16: a $412
refund above the $250 limit -> approval; brief E2).

LIVE EVIDENCE for approvals: none beyond the Run 3 catalog (teamchat_request_approval {amount, channel,
subject, reason, idempotency_key}: "The decision arrives later as an approval.decided webhook to your app";
teamchat_get_approval: "status (pending, approved, rejected)") and the brief (event_id; can arrive twice).
No approval was ever requested in Runs 1-3. SYNTHETIC here: the approval id key in the request's answer and
the approval.decided payload {event_id, approval_id, decision}.
"""
from __future__ import annotations

import asyncio

import pytest

from tests.replay_run3 import R3, Run3World
from vdh.apps.refund_desk.app import RefundDeskApp
from vdh.pipeline.halden_mold import halden_mold_v1
from vdh.store.db import connect
from vdh.world.client import CallResult, Outcome, WorldUnavailable

TID, VT = "TK-102", R3["tickets"]["TK-102"]["ticket"]["created_at"]


def setup(tmp_path, world=None):
    w = world or Run3World()
    app = RefundDeskApp(version="1", commit="t", mold=halden_mold_v1(), world=w,
                        conn=connect(tmp_path / "p.db", "product"), product_id="p")
    run = lambda c: asyncio.run(c)  # noqa: E731
    out = run(app.handle(TID, "ticket.created", VT, {"ticket_id": TID, "order_id": "HO-102"}))
    return app, w, run, out


def money(w):
    return [x for x in w.writes if x["tool"] in ("payments_refund", "payments_credit")]


def decide(app, run, decision, *, event="ev-1", approval="ap-TK-102", req="wh-1"):
    return run(app.handle(req, "approval.decided", VT, {"event_id": event, "approval_id": approval,
                                                       "decision": decision}))


def test_request_goes_to_the_channel_with_the_frozen_amount_and_pays_nothing_yet(tmp_path):
    app, w, run, out = setup(tmp_path)
    (req,) = [x for x in w.writes if x["tool"] == "teamchat_request_approval"]
    assert out["status"] == "deferred" and req["amount"] == 41200 and req["channel"] == "refund-approvals"
    assert req["subject"] == TID and money(w) == []


def test_approved_pays_the_frozen_amount_once_even_when_delivered_twice(tmp_path):
    app, w, run, _ = setup(tmp_path)
    assert decide(app, run, "approved")["summary"] == "approved; paid $412.00"
    assert "already" in decide(app, run, "approved", req="wh-1-retry")["summary"]   # same event again
    assert "already" in decide(app, run, "approved", event="ev-2", req="wh-2")["summary"]  # new event, same approval
    assert [p["amount"] for p in money(w)] == [41200]


def test_rejected_pays_nothing_and_goes_to_a_person(tmp_path):
    app, w, run, _ = setup(tmp_path)
    assert "rejected" in decide(app, run, "rejected")["summary"]
    assert money(w) == [] and any(x.get("status") == "with_person" for x in w.writes)


def test_conflicting_second_decision_pays_nothing_more(tmp_path):
    app, w, run, _ = setup(tmp_path)
    decide(app, run, "rejected")
    assert "conflicting" in decide(app, run, "approved", event="ev-2", req="wh-2")["summary"]
    assert money(w) == []


@pytest.mark.parametrize("payload", [
    {"event_id": "ev-1", "approval_id": "ap-TK-102"},                         # no decision
    {"event_id": "ev-1", "approval_id": "ap-TK-102", "decision": "maybe"},    # not a decision
])
def test_missing_or_unknown_decision_changes_nothing(tmp_path, payload):
    app, w, run, _ = setup(tmp_path)
    assert run(app.handle("wh-1", "approval.decided", VT, payload))["status"] == "rejected"
    assert money(w) == []
    assert decide(app, run, "approved")["summary"].startswith("approved")  # the event id was not used up


def test_approval_for_another_ticket_or_unknown_id_pays_nothing(tmp_path):
    app, w, run, _ = setup(tmp_path)
    assert decide(app, run, "approved", approval="ap-TK-999")["status"] == "rejected"
    assert money(w) == []


def test_missing_approval_id_in_the_answer_goes_to_a_person(tmp_path):
    class NoId(Run3World):
        async def call(self, tool, args=None, **kw):
            if tool == "teamchat_request_approval":
                self.writes.append({"tool": tool, **(args or {})})
                return CallResult(tool, Outcome.OK, {"status": "pending"}, "", 1)
            return await super().call(tool, args, **kw)

    app, w, run, out = setup(tmp_path, NoId())
    assert "approval id missing" in out["summary"] and money(w) == []


def test_late_approval_still_pays_once(tmp_path):
    # No expiry is stated anywhere for approvals; a decision days later pays the frozen amount once.
    app, w, run, _ = setup(tmp_path)
    run(app.handle("wh-1", "approval.decided", "2026-12-20T09:00:00Z",
                   {"event_id": "ev-1", "approval_id": "ap-TK-102", "decision": "approved"}))
    assert [p["amount"] for p in money(w)] == [41200]


class Down(Run3World):
    """payments_refund unavailable (503 after the client's retries) while `down`; nothing applied meanwhile."""
    down = True
    ambiguous = False

    async def call(self, tool, args=None, **kw):
        if tool == "payments_refund" and self.down:
            if self.ambiguous:
                from vdh.world.client import AmbiguousOutcome
                raise AmbiguousOutcome(tool, kw.get("idempotency_key") or "", "timeout after send")
            raise WorldUnavailable("payments_refund: 503")
        return await super().call(tool, args, **kw)


def keys_sent(w):
    return [p["key"] for p in money(w)]


def test_payment_outage_after_approval_is_recovered_or_escalated(tmp_path):
    # Was a strict xfail (known gap). Fixed: the approved payment stays pending and a redelivery finishes it.
    w = Down()
    app, w, run, _ = setup(tmp_path, w)
    first = decide(app, run, "approved")
    assert first["status"] == "deferred" and "pending" in first["summary"] and money(w) == []
    assert app.journal.approval(app.journal.key("ticket:TK-102", "approval"))["state"] == "approved"  # decided, unpaid
    w.down = False
    decide(app, run, "approved", req="wh-1-retry")  # Sim Hours redelivers the same event
    paid = [p["amount"] for p in money(w)]
    escalated = any(x.get("status") == "with_person" for x in w.writes)
    assert paid == [41200] or escalated
    assert paid == [41200] and not escalated  # stronger: recovered, not just escalated
    assert "already" in decide(app, run, "approved", req="wh-1-again")["summary"] and len(money(w)) == 1


def test_pending_payment_survives_a_restart_and_pays_once_with_the_same_key(tmp_path):
    w = Down()
    app, w, run, _ = setup(tmp_path, w)
    decide(app, run, "approved")
    key = app.journal.key("ticket:TK-102", "refund:L1")
    assert app.journal.get(key)["state"] == "planned"  # never sent successfully, never confirmed
    w.down = False
    restarted = RefundDeskApp(version="1", commit="t", mold=halden_mold_v1(), world=w,
                              conn=connect(tmp_path / "p.db", "product"), product_id="p")
    out = run(restarted.resume_pending_payments())
    assert [o["summary"] for o in out] == ["approved; paid $412.00"]
    assert keys_sent(w) == [key] and restarted.journal.get(key)["state"] == "confirmed"
    assert run(restarted.resume_pending_payments()) == []  # nothing left pending
    assert "already" in decide(restarted, run, "approved", req="wh-late")["summary"] and len(money(w)) == 1


def test_persistent_outage_escalates_and_is_never_paid_automatically_afterwards(tmp_path):
    w = Down()
    app, w, run, _ = setup(tmp_path, w)
    outs = [decide(app, run, "approved", req=f"wh-{i}") for i in range(app.PAYMENT_ROUNDS)]
    assert [o["status"] for o in outs] == ["deferred"] * (app.PAYMENT_ROUNDS - 1) + ["handled"]
    assert "handed to a person" in outs[-1]["summary"] and money(w) == []
    notes = [x["text"] for x in w.writes if x["tool"] == "helpdesk_note" and "Not paid" in x.get("text", "")]
    assert len(notes) == 1 and "$412.00" in notes[0]
    w.down = False  # service back: an escalated payment is left to the person (no double payment)
    assert "with a person" in decide(app, run, "approved", req="wh-after")["summary"]
    assert run(app.resume_pending_payments()) == [] and money(w) == []


def test_ambiguous_payment_after_approval_is_never_resent(tmp_path):
    w = Down()
    w.ambiguous = True
    app, w, run, _ = setup(tmp_path, w)
    assert "uncertain" in decide(app, run, "approved")["summary"]
    w.down = False
    assert "with a person" in decide(app, run, "approved", req="wh-2")["summary"]
    assert run(app.resume_pending_payments()) == []
    key = app.journal.key("ticket:TK-102", "refund:L1")
    assert app.journal.get(key)["state"] == "unknown" and money(w) == []  # never resent, never confirmed


def test_background_round_finishes_the_payment_without_a_redelivery(tmp_path):
    w = Down()
    app, w, run, _ = setup(tmp_path, w)
    app.PAYMENT_RETRY_S = 0.05

    async def go():
        first = await app.handle("wh-1", "approval.decided", VT,
                                 {"event_id": "ev-1", "approval_id": "ap-TK-102", "decision": "approved"})
        w.down = False
        await asyncio.sleep(0.2)
        await app.drain()
        return first

    assert run(go())["status"] == "deferred"
    assert [p["amount"] for p in money(w)] == [41200]
