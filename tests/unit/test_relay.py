"""Relay transport: the item handler (unit) and the poll/ack/reply loop against a fake relay (mock).

The item layouts here are our readings of the contract guide (fields inside an item are not stated:
BLOCKERS RELAY-1). These tests prove the handler's behaviour per layout; they do not prove the real
relay uses these layouts.
"""
from __future__ import annotations

import asyncio
import socket
import threading
import time
from typing import Any

import pytest
import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from mocks.simhours_driver import sample_order
from vdh.config import Settings
from vdh.frontdoor.auth import webhook_ledger_for
from vdh.frontdoor.relay import RelayHandler, parse_call, run_relay
from vdh.frontdoor.server import build_mcp, create_front_door

from tests.unit.test_app_webhooks import Recorder


@pytest.fixture
def h(tmp_path):
    s = Settings(vdh_home=tmp_path, vdh_repo_url="https://example.invalid/harness")
    rec = Recorder()
    fd = create_front_door(s, dispatcher=rec)
    handler = RelayHandler(fd, build_mcp(fd), webhook_ledger_for(s.harness_db_path), wait_s=2)
    return handler, fd, rec


def run(c):
    return asyncio.run(c)


def test_parse_call_layouts():
    assert parse_call({"tool": "describe", "arguments": {}}) == ("describe", {})
    assert parse_call({"call": {"name": "order_status", "arguments": '{"order_id": "o1"}'}}) == \
        ("order_status", {"order_id": "o1"})
    assert parse_call({"body": {"method": "tools/call", "params": {"name": "deliver", "arguments": {"a": 1}}}}) == \
        ("deliver", {"a": 1})


def test_health_and_probe_answer_describe(h):
    handler, *_ = h
    for kind in ("health", "probe"):
        out = run(handler.handle({"message_id": f"m-{kind}", "kind": kind}))["output"]
        assert out["contract_version"] == "1" and out["name"]


def test_four_tools_over_relay_and_submit_idempotent(h):
    handler, fd, _ = h
    o = sample_order()
    a = run(handler.handle({"message_id": "m1", "kind": "call", "tool": "submit_order", "arguments": o}))
    assert a["output"]["accepted"] is True
    # Same order in a new message: same answer, one order.
    b = run(handler.handle({"message_id": "m2", "kind": "call", "tool": "submit_order", "arguments": o}))
    assert b == a
    st = run(handler.handle({"message_id": "m3", "kind": "call", "tool": "order_status",
                             "arguments": {"order_id": o["order_id"]}}))["output"]
    assert "state" in st and None not in st.values()
    d = run(handler.handle({"message_id": "m4", "kind": "call", "tool": "describe", "arguments": {}}))
    assert d["output"]["contract_version"] == "1"


def test_deliver_once_per_message_and_per_request_id(h):
    handler, _, rec = h
    args = {"product_id": "P1", "request_id": "r1", "kind": "ticket.created", "virtual_now": "2026-12-14T09:00:00Z",
            "payload": {"ticket_id": "T1"}}
    item = {"message_id": "m1", "kind": "call", "tool": "deliver", "arguments": args}
    first = run(handler.handle(item))
    again = run(handler.handle(dict(item)))  # re-offered with the same message_id
    other = run(handler.handle({**item, "message_id": "m2"}))  # retried in a new message, same request_id
    assert first["output"]["status"] == "handled" and again == first and other["output"] == first["output"]
    assert len(rec.calls) == 1


def test_repeated_webhook_id_not_acted_on_twice(h):
    handler, _, rec = h
    base = {"kind": "call", "webhook_id": "wh-1", "tool": "deliver",
            "arguments": {"product_id": "P1", "request_id": "r9", "kind": "ticket.created",
                          "virtual_now": "2026-12-14T09:00:00Z", "payload": {}}}
    a = run(handler.handle({**base, "message_id": "m1"}))
    b = run(handler.handle({**base, "message_id": "m2"}))
    assert a == b and len(rec.calls) == 1


def test_webhook_item_goes_to_the_app_once(h):
    handler, fd, rec = h
    run(handler.handle({"message_id": "m0", "kind": "call", "tool": "submit_order",
                        "arguments": sample_order(product_id=None)}))
    ev = {"type": "approval.decided", "timestamp": "2026-12-14T10:00:00Z",
          "data": {"approval_id": "a1", "decision": "approved"}}
    a = run(handler.handle({"message_id": "m1", "kind": "webhook", "webhook_id": "w1", "product_id": "P1", "body": ev}))
    b = run(handler.handle({"message_id": "m2", "kind": "webhook", "webhook_id": "w1", "product_id": "P1", "body": ev}))
    assert a["output"]["status"] == "handled" and a == b
    assert rec.calls == [("wh:w1", "approval.decided", {"approval_id": "a1", "decision": "approved"})]


def test_unreadable_or_unknown_items_are_refused_not_guessed(h):
    handler, _, rec = h
    assert run(handler.handle({"message_id": "m1", "kind": "call", "tool": "rm_rf", "arguments": {}})) == \
        {"error": {"code": "unknown_tool"}}
    assert run(handler.handle({"message_id": "m2", "kind": "call", "body": 42})) == {"error": {"code": "unreadable_item"}}
    assert run(handler.handle({"message_id": "m3", "kind": "teleport"})) == {"error": {"code": "unsupported_kind"}}
    assert run(handler.handle({"message_id": "m4", "kind": "webhook", "body": {"no": "type"}})) == \
        {"error": {"code": "unreadable_item"}}
    assert rec.calls == []


def test_tool_error_is_answered_and_retry_is_processed(h):
    handler, *_ = h
    bad = {"message_id": "m1", "kind": "call", "tool": "order_status", "arguments": {"order_id": "nope"}}
    out = run(handler.handle(bad))
    assert out["error"]["code"] == "tool_error"
    # The failed claim was released: a retry is processed again (still an error), not replayed as success.
    assert run(handler.handle(dict(bad)))["error"]["code"] == "tool_error"


# --- the loop, against a fake relay server (mock: our reading of the guide's relay tools) ---

class FakeRelay:
    def __init__(self, items: list[dict[str, Any]]) -> None:
        self.queue = list(items)
        self.acked: list[str] = []
        self.replies: dict[str, dict[str, Any]] = {}
        self.auth: list[str] = []

    def app(self) -> Any:
        mcp = FastMCP("fake-relay", stateless_http=True, json_response=True, streamable_http_path="/relay",
                      transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
        f = self

        @mcp.tool()
        async def endpoint_inbox_next(wait_s: int = 20) -> dict[str, Any]:
            if f.queue:
                return {"item": f.queue.pop(0)}
            await asyncio.sleep(min(wait_s, 0.2))
            return {"item": None}

        @mcp.tool()
        def endpoint_inbox_ack(message_id: str) -> dict[str, Any]:
            f.acked.append(message_id)
            return {"acked": True}

        @mcp.tool()
        def endpoint_reply(message_id: str, output: dict[str, Any] | None = None,
                           error: dict[str, Any] | None = None) -> dict[str, Any]:
            dup = message_id in f.replies
            f.replies.setdefault(message_id, {"output": output} if output is not None else {"error": error})
            return {"status": "duplicate" if dup else "accepted"}

        inner = mcp.streamable_http_app()

        async def asgi(scope, receive, send):
            if scope["type"] == "http":
                hdr = dict(scope.get("headers") or [])
                f.auth.append(hdr.get(b"authorization", b"").decode())
            await inner(scope, receive, send)
        return asgi


def test_loop_polls_acks_and_replies(tmp_path):
    s = Settings(vdh_home=tmp_path, vdh_repo_url="https://example.invalid/harness")
    rec = Recorder()
    fd = create_front_door(s, dispatcher=rec)
    args = {"product_id": "P1", "request_id": "r1", "kind": "ticket.created", "virtual_now": "2026-12-14T09:00:00Z",
            "payload": {}}
    relay = FakeRelay([
        {"message_id": "h1", "kind": "health", "sent_wall_ms": 1},
        {"message_id": "c1", "kind": "call", "tool": "deliver", "arguments": args},
        {"message_id": "c1", "kind": "call", "tool": "deliver", "arguments": args},  # re-offered
    ])
    with socket.socket() as so:
        so.bind(("127.0.0.1", 0))
        port = so.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(relay.app(), host="127.0.0.1", port=port, log_config=None, lifespan="on"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    for _ in range(200):
        if srv.started:
            break
        time.sleep(0.02)

    async def go() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(run_relay(fd, f"http://127.0.0.1:{port}/relay", "swrelay.v1.test", pollers=2,
                                             stop=stop))
        for _ in range(150):
            if "h1" in relay.replies and "c1" in relay.replies and len(relay.acked) >= 2:
                break
            await asyncio.sleep(0.05)
        stop.set()
        await asyncio.wait_for(task, 10)

    try:
        asyncio.run(go())
    finally:
        srv.should_exit = True
        th.join(10)
    assert relay.replies["h1"]["output"]["contract_version"] == "1"
    assert relay.replies["c1"]["output"]["status"] == "handled"
    # Handled once and acked. A re-offer that lands while the first is still in flight is ignored
    # (no second, competing reply: Run 4); one that lands after is answered from the ledger and acked.
    assert relay.acked.count("c1") in (1, 2) and len(rec.calls) == 1
    assert all(a == "Bearer swrelay.v1.test" for a in relay.auth if a)


def test_real_relay_item_layout_16_dec():
    """Layout logged from the real relay during Check contract (16 Dec, keys only; values invented)."""
    real = {"message_id": "m", "run_id": None, "kind": "call", "sent_at": "2026-12-16T03:52:14Z",
            "deadline": "2026-12-16T03:52:24Z", "deadline_ms": 10000, "delivery": 1,
            "tool": "order_status", "args": {"order_id": "o1"}}
    assert parse_call(real) == ("order_status", {"order_id": "o1"})


def test_deliver_answers_deferred_inside_the_relay_items_deadline(tmp_path):
    """A slow app must not push the reply past the item's own deadline (real items carry `deadline`)."""
    from datetime import datetime, timedelta, timezone

    class Slow(Recorder):
        async def dispatch(self, live, d):
            await asyncio.sleep(5)
            return await super().dispatch(live, d)

    s = Settings(vdh_home=tmp_path, vdh_deliver_deadline_s=120)
    fd = create_front_door(s, dispatcher=Slow())
    handler = RelayHandler(fd, build_mcp(fd), webhook_ledger_for(s.harness_db_path), wait_s=120)
    dl = (datetime.now(timezone.utc) + timedelta(seconds=3.5)).isoformat()
    item = {"message_id": "m1", "kind": "call", "deadline": dl, "deadline_ms": 3500, "tool": "deliver",
            "args": {"product_id": "P1", "request_id": "r1", "kind": "ticket.created",
                     "virtual_now": "2026-12-14T09:00:00Z", "payload": {}}}
    t0 = time.monotonic()
    out = run(handler.handle(item))
    assert time.monotonic() - t0 < 3.0  # 3.5 s deadline less the 2 s reply margin (floored at 0.5 s)
    assert out["output"]["status"] == "deferred"


def test_seconds_left_reads_absolute_deadline():
    from datetime import datetime, timezone
    from vdh.frontdoor.relay import seconds_left
    now = datetime(2026, 12, 16, 3, 52, 14, tzinfo=timezone.utc)
    assert seconds_left({"deadline": "2026-12-16T03:52:24Z"}, now) == 8.0
    assert seconds_left({"deadline_ms": 10000}, now) is None


@pytest.mark.parametrize("layout", ["args", "args_headers_body", "body"])
def test_webhook_item_layouts_reach_the_app_once(h, layout):
    handler, fd, rec = h
    run(handler.handle({"message_id": "m0", "kind": "call", "tool": "submit_order",
                        "arguments": sample_order(product_id=None)}))
    ev = {"type": "approval.decided", "timestamp": "2026-12-14T10:00:00Z",
          "data": {"approval_id": "a1", "subject": "TK-102", "amount": 41200, "decision": "approved", "by": "tomas"}}
    item = {"args": {"args": {"product_id": "P1", "webhook_id": "w1", **ev}},
            "args_headers_body": {"args": {"headers": {"webhook-id": "w1"}, "body": ev}, "product_id": "P1"},
            "body": {"webhook_id": "w1", "product_id": "P1", "body": ev}}[layout]
    a = run(handler.handle({"message_id": "m1", "kind": "webhook", **item}))
    b = run(handler.handle({"message_id": "m2", "kind": "webhook", **item}))  # duplicate approval event
    assert a["output"]["status"] == "handled" and a == b
    assert [c[0] for c in rec.calls] == ["wh:w1"]


def test_summary_capped_at_2000_chars():
    from vdh.traffic.deliver import DeliverService
    out = DeliverService._out("r1", {"status": "handled", "summary": "x" * 5000})
    assert len(out.summary) == 2000


def test_order_status_over_relay_answers_for_the_items_run(h):
    """Real relay items carry run_id (Check contract, 16 Dec). Order ids are reused across runs."""
    handler, fd, _ = h
    o = sample_order()
    for i, run_id in enumerate(("run-1", "run-3")):
        o2 = {**o, "run_id": run_id}
        assert run(handler.handle({"message_id": f"s{i}", "kind": "call", "run_id": run_id, "tool": "submit_order",
                                   "arguments": o2}))["output"]["accepted"]
    fd.orders.set_state(o["order_id"], "discovering", stage="discovery", note="run-3 order")

    def status(mid, run_id):
        return run(handler.handle({"message_id": mid, "kind": "call", "run_id": run_id, "tool": "order_status",
                                   "arguments": {"order_id": o["order_id"]}}))

    assert status("q3", "run-3")["output"]["note"] == "run-3 order"
    assert status("q1", "run-1")["output"]["note"] != "run-3 order"     # run 1's archived order
    assert status("q2", "run-2")["error"]["code"] == "tool_error"        # run 2 has none: never run 3's


# --- Run 4 regression (01a27fef): Sim Hours re-offers an unacked item ~30 s later with the same
# message_id but new sent_at / deadline / delivery. Observed item layout; synthetic ticket body.

def test_reoffer_with_new_transport_fields_gets_the_first_answer(h):
    handler, _, rec = h
    args = {"product_id": "P1", "request_id": "r9", "kind": "ticket.created", "virtual_now": "2026-12-14T09:00:00Z",
            "payload": {"ticket_id": "T9"}}
    first_offer = {"message_id": "msg_x", "run_id": "run-1", "kind": "call", "sent_at": "2026-12-16T17:50:10Z",
                   "deadline": "2026-12-16T17:52:10Z", "deadline_ms": 120000, "delivery": 1,
                   "tool": "deliver", "args": args}
    re_offer = {**first_offer, "sent_at": "2026-12-16T17:50:40Z", "deadline": "2026-12-16T17:52:40Z", "delivery": 2}
    first = run(handler.handle(first_offer))
    again = run(handler.handle(re_offer))
    assert "error" not in again and again == first


def test_changed_business_body_under_same_id_is_still_refused(h):
    handler, *_ = h
    base = {"message_id": "msg_y", "kind": "call", "tool": "deliver", "delivery": 1,
            "args": {"product_id": "P1", "request_id": "r10", "kind": "ticket.created",
                     "virtual_now": "2026-12-14T09:00:00Z", "payload": {"ticket_id": "T10"}}}
    run(handler.handle(base))
    changed = {**base, "delivery": 2, "args": {**base["args"], "payload": {"ticket_id": "OTHER"}}}
    assert run(handler.handle(changed)) == {"error": {"code": "duplicate_id_different_body"}}


def test_reoffer_while_first_offer_in_flight_is_ignored():
    from vdh.frontdoor.relay import claim_inflight
    inflight: set[str] = set()
    assert claim_inflight(inflight, "msg_z") is True      # first offer starts work
    assert claim_inflight(inflight, "msg_z") is False     # re-offer mid-work: no second, competing reply
    inflight.discard("msg_z")                             # first offer replied and acked
    assert claim_inflight(inflight, "msg_z") is True      # a later re-offer is answered from the ledger
