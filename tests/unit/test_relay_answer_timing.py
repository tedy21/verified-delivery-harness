"""answer_item: reply first, then ack; timing recorded; failures visible (relay timing fix, 16 Dec).

Observed (relay log, contract check 17:20:55 UTC): describe answered in ~0 ms, relay round trips 1-3.5 s,
the second health reply marked "expired". These tests use a fake relay session; timings are synthetic."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from vdh.frontdoor.relay import answer_item, transport_lag_ms


def iso(dt):
    return dt.isoformat().replace("+00:00", "Z")


def item(mid="m1", deadline_in=5.0, sent_ago=0.0, kind="health"):
    now = datetime.now(timezone.utc)
    return {"message_id": mid, "kind": kind, "sent_at": iso(now - timedelta(seconds=sent_ago)),
            "deadline": iso(now + timedelta(seconds=deadline_in))}


class Session:
    def __init__(self, reply_s=0.0, reply_fails=0, status="accepted", ack_fails=False):
        self.reply_s, self.reply_fails, self.status, self.ack_fails = reply_s, reply_fails, status, ack_fails
        self.events: list[str] = []

    async def call_tool(self, name, args):
        if name == "endpoint_reply":
            self.events.append("reply-start")
            await asyncio.sleep(self.reply_s)
            if self.reply_fails:
                self.reply_fails -= 1
                raise ConnectionError("reply lost")
            self.events.append("reply-done")
            return SimpleNamespace(isError=False, structuredContent={"status": self.status}, content=[])
        if name == "endpoint_inbox_ack":
            self.events.append("ack")
            if self.ack_fails:
                raise ConnectionError("ack lost")
            return SimpleNamespace(isError=False, structuredContent={"acked": True}, content=[])
        raise AssertionError(name)


class Handler:
    def __init__(self, work_s=0.0):
        self.work_s, self.calls = work_s, 0

    async def handle(self, it):
        self.calls += 1
        await asyncio.sleep(self.work_s)
        return {"output": {"ok": True}}


def getter(s):
    async def get(peek=False):
        return s
    return get


def run(coro):
    return asyncio.run(coro)


def test_reply_is_sent_before_the_ack():
    s = Session()
    out = run(answer_item(Handler(), getter(s), "m1", item(), received_wall=time.time(), retry_pause_s=0))
    assert out == "replied" and s.events == ["reply-start", "reply-done", "ack"]


def test_slow_transport_is_measured_separately_from_processing(caplog):
    caplog.set_level(logging.INFO, logger="vdh.relay")
    s = Session(reply_s=0.2)
    run(answer_item(Handler(), getter(s), "m1", item(sent_ago=1.5), received_wall=time.time(), retry_pause_s=0))
    (rec,) = [r for r in caplog.records if r.getMessage() == "relay reply sent"]
    assert rec.transport_lag_ms >= 1400 and rec.process_ms < 100 and rec.reply_ms >= 190


def test_failed_reply_is_retried_once_and_then_acked():
    s = Session(reply_fails=1)
    out = run(answer_item(Handler(), getter(s), "m1", item(), received_wall=time.time(), retry_pause_s=0))
    assert out == "replied" and s.events == ["reply-start", "reply-start", "reply-done", "ack"]


def test_reply_that_never_gets_through_is_not_acked():
    # Not acked -> Sim Hours re-offers it; the durable ledger then answers with the first result.
    s = Session(reply_fails=2)
    out = run(answer_item(Handler(), getter(s), "m1", item(), received_wall=time.time(), retry_pause_s=0))
    assert out == "unsent" and "ack" not in s.events


def test_processing_past_the_deadline_still_replies_records_and_acks(caplog, tmp_path):
    # An answer is never dropped: it is sent late, logged as an ERROR, recorded durably, then acked.
    import json
    caplog.set_level(logging.INFO, logger="vdh.relay")
    s, late = Session(status="expired"), tmp_path / "relay" / "late_replies.jsonl"
    it = {**item(deadline_in=0.1, kind="call"), "args": {"request_id": "TK-1"}}
    out = run(answer_item(Handler(work_s=0.3), getter(s), "m1", it, received_wall=time.time(),
                          retry_pause_s=0, late_log=late))
    assert out == "replied" and s.events == ["reply-start", "reply-done", "ack"]
    assert any(r.levelno == logging.ERROR and "past its deadline" in r.getMessage() for r in caplog.records)
    (row,) = [json.loads(x) for x in late.read_text().splitlines()]
    assert row["message_id"] == "m1" and row["request_id"] == "TK-1" and row["late_s"] > 0


def test_late_reply_that_never_gets_through_is_not_acked(tmp_path):
    s = Session(reply_fails=2)
    out = run(answer_item(Handler(work_s=0.2), getter(s), "m1", item(deadline_in=0.05),
                          received_wall=time.time(), retry_pause_s=0, late_log=tmp_path / "late.jsonl"))
    assert out == "unsent" and "ack" not in s.events  # re-offered; the ledger answers with the first result


def test_relay_saying_expired_is_logged_as_an_error(caplog):
    caplog.set_level(logging.INFO, logger="vdh.relay")
    s = Session(status="expired")
    run(answer_item(Handler(), getter(s), "m1", item(), received_wall=time.time(), retry_pause_s=0))
    assert any(r.levelno == logging.ERROR and "after the deadline" in r.getMessage() for r in caplog.records)


def test_ack_failure_after_a_reply_is_not_fatal():
    s = Session(ack_fails=True)
    out = run(answer_item(Handler(), getter(s), "m1", item(), received_wall=time.time(), retry_pause_s=0))
    assert out == "replied" and s.events == ["reply-start", "reply-done", "ack"]


def test_duplicate_delivery_is_answered_by_the_handler_each_time():
    # Exactly-once side effects come from the handler's durable ledger (tests/unit/test_relay.py); the
    # transport answers each offer and acks each after its reply.
    s, h = Session(), Handler()
    for _ in range(2):
        run(answer_item(h, getter(s), "m1", item(), received_wall=time.time(), retry_pause_s=0))
    assert h.calls == 2 and s.events.count("ack") == 2 and s.events.count("reply-done") == 2


def test_transport_lag_handles_missing_or_bad_sent_at():
    assert transport_lag_ms({}, time.time()) is None and transport_lag_ms({"sent_at": "x"}, time.time()) is None
