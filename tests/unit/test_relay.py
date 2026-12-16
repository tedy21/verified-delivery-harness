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
            if "h1" in relay.replies and "c1" in relay.replies and len(relay.acked) == 3:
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
    assert relay.acked.count("c1") == 2 and len(rec.calls) == 1  # handled once
    assert all(a == "Bearer swrelay.v1.test" for a in relay.auth if a)


def test_real_relay_item_layout_16_dec():
    """Layout logged from the real relay during Check contract (16 Dec, keys only; values invented)."""
    real = {"message_id": "m", "run_id": None, "kind": "call", "sent_at": "2026-12-16T03:52:14Z",
            "deadline": "2026-12-16T03:52:24Z", "deadline_ms": 10000, "delivery": 1,
            "tool": "order_status", "args": {"order_id": "o1"}}
    assert parse_call(real) == ("order_status", {"order_id": "o1"})
