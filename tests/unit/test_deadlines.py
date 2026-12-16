"""Deadline enforcement, idempotency under deadlines, webhook identity and relay shutdown (P0 before run 2).

Time is injected (a fake monotonic clock and CALLER_DEADLINE values) wherever a test is about the
deadline arithmetic; no test depends on sleeping past a deadline. All of this is mock-tested:
the real relay's deadlines and webhook layout are only checked by a real Sim Hours run.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from vdh.config import Settings
from vdh.frontdoor.auth import webhook_ledger_for
from vdh.frontdoor.contract import Deliver
from vdh.frontdoor.relay import REPLY_MARGIN_S, RelayHandler, _drain, seconds_left, time_left
from vdh.frontdoor.server import build_mcp, create_front_door
from vdh.store.db import connect
from vdh.traffic.deliver import CALLER_DEADLINE, NOT_STARTED, DeliverService, LiveVersion
from vdh.traffic.delivery_store import DeliveryStore


class Clock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


class Counting:
    """Dispatcher that counts dispatches; optionally advances the fake clock while 'claiming'."""

    def __init__(self, clock: Clock | None = None, advance_on_resolve: float = 0.0) -> None:
        self.calls: list[str] = []
        self.clock, self.advance = clock, advance_on_resolve

    def resolve(self, product_id: str) -> LiveVersion:
        return LiveVersion("1.0.0", "abc1234")

    async def dispatch(self, live: LiveVersion, d: Deliver) -> dict[str, Any]:
        self.calls.append(d.request_id)
        return {"status": "handled", "summary": f"did {d.request_id}"}


@pytest.fixture
def svc(tmp_path):
    clock = Clock()
    store = DeliveryStore(connect(tmp_path / "h.db", "harness", shared=True))
    disp = Counting(clock)
    return DeliverService(store, disp, deadline_s=120, clock=clock), store, disp, clock


def d(rid: str = "r1", payload: Any = None) -> Deliver:
    return Deliver(product_id="P1", request_id=rid, kind="ticket.created", virtual_now="2026-12-14T09:00:00Z",
                   payload=payload if payload is not None else {"ticket_id": "T1"})


def with_deadline(value: float | None, coro_fn):
    async def go():
        tok = CALLER_DEADLINE.set(value)
        try:
            return await coro_fn()
        finally:
            CALLER_DEADLINE.reset(tok)
    return asyncio.run(go())


# 1
def test_expired_new_delivery_does_not_dispatch_and_records_nothing(svc):
    s, store, disp, clock = svc
    out = with_deadline(clock.t - 1, lambda: s.deliver(d()))
    assert out.status == "rejected" and out.summary == NOT_STARTED
    assert disp.calls == [] and store.get("P1", "r1") is None  # a contract retry is processed normally


# 2
def test_budget_used_up_by_reply_margin_does_not_dispatch(svc):
    s, store, disp, clock = svc
    # The relay passes deadline = now + (time_left - margin); time_left below the margin -> already past.
    item_left = REPLY_MARGIN_S - 0.5
    out = with_deadline(clock.t + (item_left - REPLY_MARGIN_S), lambda: s.deliver(d()))
    assert out.summary == NOT_STARTED and disp.calls == []


# 3
def test_small_positive_caller_budget_is_respected_without_a_floor(svc):
    s, _, _, clock = svc
    assert s._deadline(clock.t) == clock.t + s.budget_s
    tok = CALLER_DEADLINE.set(clock.t + 0.1)
    try:
        assert s._deadline(clock.t) == pytest.approx(clock.t + 0.1)  # not raised to 0.5 s
    finally:
        CALLER_DEADLINE.reset(tok)


# 4
def test_missing_caller_deadline_uses_configured_budget(svc):
    s, _, disp, clock = svc
    assert s.budget_s == 90.0  # 0.75 x 120
    out = with_deadline(None, lambda: s.deliver(d()))
    assert out.status == "handled" and disp.calls == ["r1"]


# 5
def test_completed_duplicate_returns_stored_result_even_after_expiry(svc):
    s, _, disp, clock = svc
    first = with_deadline(None, lambda: s.deliver(d()))
    again = with_deadline(clock.t - 5, lambda: s.deliver(d()))
    assert again == first and disp.calls == ["r1"]


# 6
def test_in_flight_duplicate_waits_only_within_its_remaining_budget(tmp_path):
    store = DeliveryStore(connect(tmp_path / "h.db", "harness", shared=True))
    s = DeliverService(store, Counting(), deadline_s=120)  # real clock: the wait is what is measured
    store.begin("P1", "r1", {"ticket_id": "T1"})  # another caller is dispatching r1
    import time
    t0 = time.monotonic()
    out = with_deadline(time.monotonic() + 0.3, lambda: s.deliver(d()))
    assert time.monotonic() - t0 < 1.0  # not the 90 s configured budget
    assert out.status == "deferred"


# 7
def test_same_request_and_payload_cannot_dispatch_twice_even_concurrently(svc):
    s, _, disp, _ = svc

    async def both():
        return await asyncio.gather(*(s.deliver(d()) for _ in range(10)))
    outs = asyncio.run(both())
    assert disp.calls == ["r1"] and len({o.status for o in outs}) == 1


# 8
def test_same_request_with_different_payload_returns_first_result_and_never_dispatches(svc):
    """Contract: "The same request_id twice returns the first result and changes nothing." So a
    different payload is not acted on (no second side effect) and gets the first answer; it is
    flagged in the store, not answered with a new status."""
    s, store, disp, _ = svc
    first = with_deadline(None, lambda: s.deliver(d(payload={"ticket_id": "T1"})))
    other = with_deadline(None, lambda: s.deliver(d(payload={"ticket_id": "T999"})))
    assert other == first and disp.calls == ["r1"]
    assert store.get("P1", "r1")["payload_mismatch"] == 1


def test_deadline_passing_while_claiming_releases_the_claim(svc):
    s, store, disp, clock = svc
    real_begin = store.begin

    def slow_begin(*a, **k):  # the deadline passes between the first check and dispatch
        r = real_begin(*a, **k)
        clock.t += 10
        return r
    store.begin = slow_begin
    out = with_deadline(clock.t + 5, lambda: s.deliver(d()))
    assert out.summary == NOT_STARTED and disp.calls == [] and store.get("P1", "r1") is None


# 9
def test_reply_window_and_work_window():
    now = datetime(2026, 12, 16, 3, 52, 14, tzinfo=timezone.utc)
    item = {"deadline": (now + timedelta(seconds=1)).isoformat()}
    assert time_left(item, now) == 1.0                 # reply may still be sent
    assert seconds_left(item, now) == 1.0 - REPLY_MARGIN_S  # but no new work may start
    late = {"deadline": (now - timedelta(seconds=0.1)).isoformat()}
    assert time_left(late, now) < 0                    # answer() does not send this one
    assert time_left({"deadline": "not a date"}, now) is None and time_left({}, now) is None


def test_relay_does_not_start_work_when_only_the_reply_margin_is_left(tmp_path):
    s = Settings(vdh_home=tmp_path)
    disp = Counting()
    fd = create_front_door(s, dispatcher=disp)
    h = RelayHandler(fd, build_mcp(fd), webhook_ledger_for(s.harness_db_path), wait_s=5)
    dl = (datetime.now(timezone.utc) + timedelta(seconds=REPLY_MARGIN_S - 0.5)).isoformat()
    item = {"message_id": "m1", "kind": "call", "deadline": dl, "tool": "deliver",
            "args": {"product_id": "P1", "request_id": "r1", "kind": "ticket.created",
                     "virtual_now": "2026-12-14T09:00:00Z", "payload": {}}}
    out = asyncio.run(h.handle(item))
    assert out["output"]["summary"] == NOT_STARTED and disp.calls == []
    # The claim was released, so the re-offer with a live deadline is processed, not replayed.
    item2 = {**item, "deadline": (datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat()}
    assert asyncio.run(h.handle(item2))["output"]["status"] == "handled" and disp.calls == ["r1"]


# 10, 11
@pytest.fixture
def relay(tmp_path):
    s = Settings(vdh_home=tmp_path)
    disp = Counting()
    fd = create_front_door(s, dispatcher=disp)
    return RelayHandler(fd, build_mcp(fd), webhook_ledger_for(s.harness_db_path), wait_s=2), disp


EV = {"type": "approval.decided", "timestamp": "2026-12-14T10:00:00Z",
      "data": {"approval_id": "a1", "subject": "TK-102", "amount": 41200, "decision": "approved", "by": "tomas"}}


def test_webhook_duplicate_uses_stable_webhook_id_not_message_id(relay):
    h, disp = relay
    for mid in ("m1", "m2", "m3"):  # three relay messages, one webhook
        out = asyncio.run(h.handle({"message_id": mid, "kind": "webhook", "product_id": "P1",
                                    "args": {"headers": {"webhook-id": "msg_stable"}, "body": EV}}))
        assert out["output"]["status"] == "handled"
    assert disp.calls == ["wh:msg_stable"]


@pytest.mark.parametrize("item", [
    {"kind": "webhook", "product_id": "P1", "args": {"data": EV["data"]}},          # no type
    {"kind": "webhook", "product_id": "P1", "payload": EV},                          # unobserved layout
    {"kind": "webhook", "product_id": "P1", "args": "not json"},
    {"kind": "webhook", "args": EV},                                                 # no product known
])
def test_invalid_webhook_fails_safely(relay, item):
    h, disp = relay
    out = asyncio.run(h.handle({"message_id": "m1", **item}))
    assert "error" in out and disp.calls == []


# 12
def test_shutdown_drains_then_cancels_and_reports():
    async def go():
        fast = asyncio.create_task(asyncio.sleep(0.01))
        slow = asyncio.create_task(asyncio.sleep(30))
        tasks = {fast, slow}
        await _drain(tasks, 0.2)
        return fast, slow
    fast, slow = asyncio.run(go())
    assert fast.done() and not fast.cancelled()
    assert slow.cancelled()  # bounded: not left running, not silently abandoned
