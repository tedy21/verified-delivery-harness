"""World client against the MOCK fake world (level L1). Real HTTP, real MCP Streamable HTTP, but the
world is ours: passing here does not show compatibility with a Sim Hours world (that is L2/L3).
"""

import asyncio
import json
import time

import pytest

from mocks.fake_world import FakeWorld
from mocks.serve import free_port, serve
from vdh.world.client import (AmbiguousOutcome, Outcome, WorldAuthError, WorldClient, WorldContractError,
                              WorldUnavailable)

TOKENS = {"factory-token-x": "factory", "app-token-y": "app"}


@pytest.fixture
def world():
    w = FakeWorld(tokens=dict(TOKENS))
    with serve(w.build()) as base:
        yield w, base + "/mcp"


def client(url, token="factory-token-x", **kw):
    kw.setdefault("timeout_s", 2.0)
    kw.setdefault("max_attempts", 3)
    from vdh.world.pool import PooledWorldClient
    return PooledWorldClient(url, token, **kw)


def run(coro):
    return asyncio.run(coro)


# --- discovery of the contract -----------------------------------------------------------------

def test_catalog_comes_from_tools_list_and_is_saved(world, tmp_path):
    w, url = world
    c = client(url, catalog_path=tmp_path / "world" / "catalog" / "run-x.json")
    tools = run(c.connect())
    assert sorted(tools) == ["always_fails", "records_get", "records_update", "view"]
    assert tools["records_update"].is_write and not tools["records_get"].is_write
    saved = json.loads((tmp_path / "world" / "catalog" / "run-x.json").read_text())
    assert {t["name"] for t in saved["tools"]} == set(tools)
    assert "factory-token-x" not in json.dumps(saved)  # the token is never written to evidence
    assert url not in json.dumps(saved)  # nor the run's world address
    # Output schemas and descriptions are kept: they are the evidence for response shapes (BLOCKERS FM-1).
    rec = {t["name"]: t for t in saved["tools"]}["records_get"]
    assert set(rec) == {"name", "description", "inputSchema", "outputSchema"}
    assert rec["outputSchema"] == tools["records_get"].output_schema


def test_both_tokens_are_sent_as_bearer(world):
    w, url = world
    run(client(url, "factory-token-x").connect())
    run(client(url, "app-token-y").connect())
    assert {e["token_kind"] for e in w.http_log} == {"factory", "app"}


# --- refused before sending --------------------------------------------------------------------

def test_calls_outside_the_catalog_are_refused_before_sending(world):
    w, url = world
    c = client(url)
    run(c.connect())
    sent = len(w.http_log)
    with pytest.raises(WorldContractError, match="not in the world's tools/list"):
        run(c.call("payments_refund", {"amount": "1"}))
    with pytest.raises(WorldContractError, match="do not match"):
        run(c.call("records_get", {"wrong_field": 1}))
    with pytest.raises(WorldContractError, match="idempotency_key is required"):
        run(c.call("records_update", {"record_id": "rec-1", "delta": 1}))
    with pytest.raises(WorldContractError, match="takes no idempotency_key"):
        run(c.call("records_get", {"record_id": "rec-1"}, idempotency_key="k"))
    assert len(w.http_log) == sent and w.effects == []


def test_call_before_connect_refused(world):
    _, url = world
    with pytest.raises(WorldContractError, match="connect"):
        run(client(url).call("records_get", {"record_id": "rec-1"}))


# --- success and repeats -----------------------------------------------------------------------

def test_read_and_write(world):
    w, url = world
    c = client(url)
    run(c.connect())
    assert run(c.call("records_get", {"record_id": "rec-1"})).data == {"record_id": "rec-1", "value": 0}
    r = run(c.call("records_update", {"record_id": "rec-1", "delta": 5}, idempotency_key="k1"))
    assert r.outcome is Outcome.OK and r.data["value"] == 5 and r.attempts == 1
    # The caller repeating the same key (e.g. after a crash) changes nothing in a world with key memory.
    assert run(c.call("records_update", {"record_id": "rec-1", "delta": 5}, idempotency_key="k1")).data["value"] == 5
    assert len(w.effects) == 1


# --- failures ----------------------------------------------------------------------------------

def test_503_on_a_write_is_retried_with_the_same_key_once_applied(world):
    w, url = world
    c = client(url)
    run(c.connect())
    w.faults.fail_next = [503, 503]
    r = run(c.call("records_update", {"record_id": "rec-1", "delta": 2}, idempotency_key="k-503"))
    assert r.outcome is Outcome.OK and r.attempts == 3
    assert [e["key"] for e in w.effects] == ["k-503"]


def test_429_is_retried(world):
    w, url = world
    c = client(url)
    run(c.connect())
    w.faults.fail_next = [429]
    assert run(c.call("records_get", {"record_id": "rec-1"})).attempts == 2


def test_outage_gives_unavailable_within_the_deadline(world):
    w, url = world
    c = client(url, max_attempts=10)
    run(c.connect())
    w.faults.outage_status = 503
    t0 = time.monotonic()
    with pytest.raises(WorldUnavailable):
        run(c.call("records_update", {"record_id": "rec-1", "delta": 1}, idempotency_key="k-out", deadline_s=1.5))
    assert time.monotonic() - t0 < 2.5 and w.effects == []


def test_ambiguous_write_is_not_retried(world):
    w, url = world
    w.faults.idempotency = False  # worst case: a world that would apply a repeated key again
    c = client(url, timeout_s=1.0)
    run(c.connect())
    w.faults.delay_after_effect_s = 3.0  # the effect is applied, the answer comes too late
    with pytest.raises(AmbiguousOutcome) as e:
        run(c.call("records_update", {"record_id": "rec-1", "delta": 7}, idempotency_key="k-amb"))
    assert e.value.idempotency_key == "k-amb"
    time.sleep(0.2)
    assert len(w.effects) == 1  # applied once, never re-sent


def test_ambiguous_write_retried_only_when_world_key_semantics_are_verified(world):
    w, url = world
    c = client(url, timeout_s=1.0, world_idempotency_verified=True)
    run(c.connect())
    w.faults.delay_after_effect_s = 3.0
    r = run(c.call("records_update", {"record_id": "rec-1", "delta": 7}, idempotency_key="k-ver"))
    assert r.outcome is Outcome.OK and r.attempts == 2 and r.data["value"] == 7
    assert len(w.effects) == 1  # the same key returned the first result


def test_ambiguous_read_is_retried(world):
    w, url = world
    c = client(url, timeout_s=1.0)
    run(c.connect())
    w.faults.fail_next = [504]
    assert run(c.call("records_get", {"record_id": "rec-1"})).attempts == 2


def test_auth_failure_is_not_retried(world):
    w, url = world
    with pytest.raises(WorldAuthError):
        run(client(url, token="wrong-token").connect())
    assert len(w.http_log) == 1


def test_tool_error_is_returned_not_retried(world):
    w, url = world
    c = client(url)
    run(c.connect())
    before = len(w.http_log)
    r = run(c.call("always_fails"))
    assert r.outcome is Outcome.TOOL_ERROR and "refused" in r.text and r.attempts == 1
    assert len(w.http_log) - before <= 3  # one MCP session: initialize, initialized, tools/call


def test_connection_refused_is_not_sent_and_retried_then_unavailable():
    url = f"http://127.0.0.1:{free_port()}/mcp"  # nothing listens here
    c = client(url, timeout_s=0.5, max_attempts=3)
    with pytest.raises(WorldUnavailable):
        run(c.connect())


def test_sim_hours_result_envelope_is_removed(world):
    # Halden Run 3 (16 Dec): every world result came as {ok, data: {status, replayed, response, tool}, ...}.
    w, url = world
    w.envelope = "ok"
    c = client(url)

    async def go():
        await c.connect()
        return await c.call("records_get", {"record_id": next(iter(w.records))})

    res = run(go())
    assert res.outcome is Outcome.OK and set(res.data) == {"record_id", "value"} and res.replayed is False
