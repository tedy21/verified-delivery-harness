"""Checklist 2.5: local contract test against the MOCK Sim Hours driver (level L1).

A real HTTP server (uvicorn) runs the front door; the mock driver calls it over MCP streamable HTTP
with the contract's Bearer + HMAC headers. Passing here shows our server matches *our reading* of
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

SECRET = "mock-registration-secret-xyz"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def server(tmp_path, request):
    mode = getattr(request, "param", HmacMode.LOG)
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
    assert set(out["order_status"]) == {"state", "stage", "note", "release"}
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


def test_log_mode_records_bad_signature_but_serves(server):
    base, fd = server
    asyncio.run(Driver(base + "/mcp", SECRET, tamper=True).call("describe"))
    assert any(r.reason == "signature mismatch" for r, _ in fd.auth_results)


@pytest.mark.parametrize("server", [HmacMode.ENFORCE], indirect=True)
def test_enforce_mode(server):
    base, fd = server
    assert asyncio.run(Driver(base + "/mcp", SECRET).call("describe"))["contract_version"] == "1"
    for bad in (dict(tamper=True), dict(clock_offset_s=-3600), dict(bearer="wrong")):
        with pytest.raises(BaseException):
            asyncio.run(Driver(base + "/mcp", SECRET, **bad).call("describe"))
    reasons = {r.reason for r, _ in fd.auth_results if not r.ok}
    assert {"signature mismatch", "stale or future timestamp", "bearer token missing or wrong"} <= reasons
    r = httpx.post(base + "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 401
