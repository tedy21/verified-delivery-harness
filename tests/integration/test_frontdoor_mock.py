"""Checklist 2.5: local contract test against the MOCK Sim Hours driver (level L1).

A real HTTP server (uvicorn) runs the front door; the mock driver calls it over MCP streamable HTTP
with Standard Webhooks headers (official clarification). Passing here shows our server matches *our reading* of
the brief. It does not show Sim Hours compatibility: only the real contract check (L2) does.
"""

import asyncio
import socket
import threading
import time

import httpx
import pytest
import uvicorn

from mocks.simhours_driver import Driver, ToolError, contract_sequence, sample_order
from vdh.config import HmacMode, Settings
from vdh.frontdoor.server import build_app, create_front_door

import base64

SECRET = "whsec_" + base64.b64encode(b"mock-registration-key-0123456789").decode()


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def server(tmp_path, request):
    mode = getattr(request, "param", HmacMode.ENFORCE)
    settings = Settings(vdh_home=tmp_path, vdh_registration_secret=SECRET, vdh_hmac_mode=mode,
                        vdh_repo_url="https://example.invalid/harness")
    fd = create_front_door(settings)
    port = free_port()
    srv = uvicorn.Server(uvicorn.Config(build_app(fd), host="127.0.0.1", port=port, log_config=None, lifespan="on"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    for _ in range(200):
        if srv.started:
            break
        time.sleep(0.02)
    yield f"http://127.0.0.1:{port}", fd
    srv.should_exit = True
    th.join(10)


def test_full_contract_sequence(server):
    base, fd = server
    out = asyncio.run(contract_sequence(Driver(base + "/mcp", SECRET)))
    assert out["tools"] == ["deliver", "describe", "order_status", "submit_order"]
    d = out["describe"]
    assert d["contract_version"] == "1" and set(d) == {"contract_version", "name", "version", "repo_url",
                                                        "harnesses", "models"}
    assert d["harnesses"] == [] and d["models"] == []  # nothing registered yet; never invented
    assert out["submit_order"]["accepted"] and out["submit_order"] == out["submit_order_repeat"]
    # Contract guide: state required; stage/note/release optional strings, omitted rather than null.
    assert "state" in out["order_status"] and set(out["order_status"]) <= {"state", "stage", "note", "release"}
    assert all(v is not None for v in out["order_status"].values())
    assert out["order_status"]["state"] == "queued"
    assert set(out["deliver"]) == {"request_id", "status", "served_by_version", "summary"}
    assert out["deliver"] == out["deliver_repeat"]
    assert out["deliver"]["status"] == "rejected"  # no live version exists yet: reported honestly
    assert fd.auth_results and all(r.ok for r, _ in fd.auth_results), [r.reason for r, _ in fd.auth_results]


def test_time_limits_with_margin(server):
    base, _ = server
    drv = Driver(base + "/mcp", SECRET)
    t0 = time.monotonic()
    asyncio.run(drv.call("describe"))
    assert time.monotonic() - t0 < 5  # brief: describe within 5 s
    t0 = time.monotonic()
    asyncio.run(drv.call("submit_order", sample_order()))
    assert time.monotonic() - t0 < 10  # brief: submit_order within 10 s


def test_unknown_order_status_is_a_tool_error(server):
    base, _ = server
    with pytest.raises(ToolError, match="unknown order_id"):
        asyncio.run(Driver(base + "/mcp", SECRET).call("order_status", {"order_id": "nope"}))


def test_health_is_open(server):
    base, _ = server
    r = httpx.get(base + "/health")
    assert r.status_code == 200 and r.json()["ok"]


@pytest.mark.parametrize("server", [HmacMode.LOG], indirect=True)
def test_log_mode_records_bad_signature_but_serves(server):
    base, fd = server
    asyncio.run(Driver(base + "/mcp", SECRET, tamper=True).call("describe"))
    assert any(r.reason == "No matching signature found" for r, _ in fd.auth_results)


def test_enforce_rejects_each_fault_for_its_reason(server):
    base, fd = server
    other = "whsec_" + base64.b64encode(b"some-other-key-some-other-key-00").decode()
    for bad in (dict(tamper=True), dict(clock_offset_s=-3600), dict(clock_offset_s=3600), dict(sign_with=other)):
        with pytest.raises(BaseException):
            asyncio.run(Driver(base + "/mcp", SECRET, **bad).call("describe"))
    reasons = {r.reason for r, _ in fd.auth_results if not r.ok}
    assert {"No matching signature found", "Message timestamp too old", "Message timestamp too new"} <= reasons
    r = httpx.post(base + "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                   headers={"Authorization": f"Bearer {SECRET}"})  # a Bearer token alone is not authentication
    assert r.status_code == 401


def test_same_id_different_body_refused(server):
    base, fd = server
    with pytest.raises(BaseException):
        # The MCP client sends several different HTTP requests per call; one id for all of them is refused.
        asyncio.run(Driver(base + "/mcp", SECRET, fixed_id="msg_same").call("describe"))
    assert any(m.get("outcome") == "mismatch" for _, m in fd.auth_results)


def test_no_bearer_token_is_sent_or_needed(server):
    base, fd = server
    asyncio.run(Driver(base + "/mcp", SECRET).call("describe"))
    assert all(not m["has_authorization"] for _, m in fd.auth_results)


def _raw_signed_call(tool: str, arguments: dict, wid: str) -> tuple[bytes, dict]:
    """One MCP tools/call as raw bytes, signed as a Standard Webhook (what a retry would re-send)."""
    import json as _json
    from datetime import datetime, timezone

    from standardwebhooks import Webhook

    body = _json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                        "params": {"name": tool, "arguments": arguments}}).encode()
    ts = int(time.time())
    sig = Webhook(SECRET).sign(wid, datetime.fromtimestamp(ts, tz=timezone.utc), body)
    return body, {"webhook-id": wid, "webhook-timestamp": str(ts), "webhook-signature": sig,
                  "content-type": "application/json", "accept": "application/json, text/event-stream"}


class CountingDispatcher:
    """MOCK live app (L1): counts dispatches."""

    def __init__(self):
        self.calls = 0

    def resolve(self, product_id):
        from vdh.traffic.deliver import LiveVersion
        return LiveVersion("1.0.0", "abc123")

    async def dispatch(self, live, d):
        self.calls += 1
        return {"status": "handled", "summary": f"dispatch #{self.calls}"}


def test_exact_resend_of_a_signed_deliver_is_answered_once(tmp_path):
    from mocks.serve import serve

    settings = Settings(vdh_home=tmp_path, vdh_registration_secret=SECRET)
    app_ = CountingDispatcher()
    fd = create_front_door(settings, dispatcher=app_)
    args = {"product_id": "p1", "request_id": "req-1", "kind": "ticket.created",
            "virtual_now": "2026-12-14T09:00:00Z", "payload": {"ticket_id": "T-1"}}
    body, hdrs = _raw_signed_call("deliver", args, "msg_retry_1")
    with serve(build_app(fd)) as base:
        r1 = httpx.post(base + "/mcp", content=body, headers=hdrs)
        r2 = httpx.post(base + "/mcp", content=body, headers=hdrs)  # Sim Hours retry: same id, same bytes
        # A new webhook-id carrying the same request_id is caught one layer down, by deliver's request_id store.
        body3, hdrs3 = _raw_signed_call("deliver", args, "msg_retry_2")
        r3 = httpx.post(base + "/mcp", content=body3, headers=hdrs3)
    assert r1.status_code == r2.status_code == r3.status_code == 200, (r1.text, r2.text, r3.text)
    assert r2.content == r1.content and r2.headers.get("x-vdh-replayed") == "1"
    assert '"dispatch #1"' in r1.text and '"dispatch #1"' in r3.text
    assert app_.calls == 1
