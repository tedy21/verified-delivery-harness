"""The outage of 19 Dec, replayed offline (level L1: our own fake services on this computer, nothing of Sim Hours).

What happened: slow handshakes were cut off and begun again for 35 minutes, one slow reply or poll took the whole relay connection
down, and nothing said that no call got through."""
from __future__ import annotations

import asyncio
import logging
import time
from types import SimpleNamespace

import httpx
import pytest

from mocks.fake_world import FakeWorld
from mocks.serve import free_port, serve
from vdh.frontdoor import relay
from vdh.frontdoor.relay import _Patient, _poll_group, answer_item, run_relay
from vdh.world.client import Outcome, WorldAuthError, WorldUnavailable
from vdh.world.health import CallHealth
from vdh.world.pool import PooledWorldClient

from tests.unit.test_relay_answer_timing import Handler, item

SLOW = {"handshake": 0.0}


class SlowStart:
    """The fake world, with a first exchange that takes as long as told."""

    def __init__(self, app):
        self.app, self.starts = app, 0

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST":
            return await self.app(scope, receive, send)
        first = await receive()
        if b'"initialize"' in first.get("body", b""):
            self.starts += 1
            await asyncio.sleep(SLOW["handshake"])
        given = [first]

        async def again():
            return given.pop() if given else await receive()
        await self.app(scope, again, send)


@pytest.fixture
def world():
    w = FakeWorld(tokens={"tok": "app", "tok2": "app"})
    front = SlowStart(w.build())
    SLOW["handshake"] = 0.0
    with serve(front) as base:
        yield w, front, base + "/mcp"


def client(url, token="tok", **kw):
    return PooledWorldClient(url, token, **{"timeout_s": 2.0, "max_attempts": 3, "backoff_s": (0.02, 0.1), **kw})


# --- the world's side ----------------------------------------------------------------------------------

def test_a_handshake_slower_than_the_call_is_finished_and_used_by_the_next_try(world):
    w, front, url = world

    async def go():
        c = client(url, timeout_s=0.5, max_attempts=6)
        await c.connect()
        fresh = client(url, timeout_s=0.5, max_attempts=6)
        fresh.tools = c.tools
        before = front.starts
        SLOW["handshake"] = 0.9  # longer than one try
        r = await fresh.call("records_get", {"record_id": "rec-1"})
        return r, front.starts - before
    r, starts = asyncio.run(go())
    assert r.outcome is Outcome.OK and starts <= 3  # with the old client it never came through


def test_an_outage_is_waited_out_and_a_write_happens_once(world):
    w, _, url = world

    async def go():
        c = client(url, max_attempts=6)
        await c.connect()
        w.faults.fail_next = [503, 503, 503]
        return await c.call("records_update", {"record_id": "rec-1", "delta": 1}, idempotency_key="k1")
    r = asyncio.run(go())
    assert r.outcome is Outcome.OK and r.attempts > 1 and len(w.effects) == 1


def test_nothing_is_sent_again_after_a_refused_token(world):
    w, _, url = world

    async def go():
        c = client(url, "tok2")
        await c.connect()
        del w.tokens["tok2"]  # the run ended
        with pytest.raises(WorldAuthError):
            await c.call("records_get", {"record_id": "rec-1"})
        sent = len(w.http_log)
        for k in (c, client(url, "tok2")):  # nor with another client
            with pytest.raises(WorldAuthError, match="refused before"):
                await k.connect()
        return sent
    sent = asyncio.run(go())
    assert len(w.http_log) == sent


def test_a_server_that_is_gone_gives_up_in_bounded_time_and_works_after_its_restart():
    port, t0 = free_port(), time.monotonic()
    with pytest.raises(WorldUnavailable):
        asyncio.run(client(f"http://127.0.0.1:{port}/mcp", timeout_s=0.5).connect())
    assert time.monotonic() - t0 < 5
    w = FakeWorld(tokens={"tok": "app"})
    with serve(w.build()) as base:
        assert asyncio.run(client(base + "/mcp").connect())


def test_failing_calls_are_reported_once_and_so_is_their_end(caplog):
    now = [0.0]
    h = CallHealth(clock=lambda: now[0])
    with caplog.at_level(logging.WARNING):
        for _ in range(7):
            h.record(False)
        assert not h.failing  # too few calls to say anything
        for _ in range(20):
            h.record(False)
        assert h.failing and h.status()["failed"] == 27
        for _ in range(200):
            now[0] += 1
            h.record(True)
    assert [r.getMessage() for r in caplog.records] == ["WORLD CALLS FAILING", "world calls work again"] and not h.failing


# --- the relay's side ----------------------------------------------------------------------------------

def ok(**kv):
    return SimpleNamespace(isError=False, structuredContent=kv, content=[])


def test_a_slow_reply_is_not_cut_off_and_the_connection_stays():
    """19 Dec: 21 of 23 cut replies would have arrived. The second send starts beside the first, which may still win."""
    class Slow:
        sent = 0

        async def call_tool(self, name, args):
            if name == "endpoint_reply":
                Slow.sent += 1
                await asyncio.sleep(0.15)
            return ok(status="accepted")
    marked = []

    async def get(peek=False):
        return s
    s, h = Slow(), Handler()
    out = asyncio.run(answer_item(h, get, "m1", item(deadline_in=5), received_wall=time.time(), send_timeout_s=0.1, lost=marked.append, tries=6))
    assert out == "replied" and h.calls == 1 and Slow.sent == 2 and not marked


def test_polls_survive_slow_answers_but_not_a_dead_connection():
    async def go(fails):
        stop, got = asyncio.Event(), []

        class S:
            n = 0

            async def call_tool(self, name, args):
                S.n += 1
                if S.n <= fails:
                    raise TimeoutError
                return ok(item={"message_id": f"m{S.n}"})

        def on(mid, it):
            got.append(mid)
            stop.set()
        await _poll_group(S(), 1, stop, on, retry_unit_s=0.001)
        return got
    assert asyncio.run(go(relay.POLL_FAILS - 1)) == [f"m{relay.POLL_FAILS}"]
    with pytest.raises(TimeoutError):
        asyncio.run(go(99))


def test_refused_requests_are_sent_again_later_and_retry_after_is_kept(monkeypatch):
    waits, answers = [], [httpx.Response(503), httpx.Response(429, headers={"retry-after": "7"}), httpx.Response(200)]

    async def sleep(s):
        waits.append(s)
    monkeypatch.setattr(relay.asyncio, "sleep", sleep)
    t = _Patient(httpx.MockTransport(lambda r: answers.pop(0)))
    r = asyncio.run(t.handle_async_request(httpx.Request("GET", "http://x")))
    assert r.status_code == 200 and 1.0 <= waits[0] <= 1.5 and waits[1] == 7.0
    always, waits[:] = _Patient(httpx.MockTransport(lambda r: httpx.Response(503))), []
    assert asyncio.run(always.handle_async_request(httpx.Request("GET", "http://x"))).status_code == 503 and len(waits) == 4


def test_a_refused_relay_key_stops_the_relay(tmp_path):
    from vdh.config import Settings
    from vdh.frontdoor.server import create_front_door

    from tests.unit.test_app_webhooks import Recorder
    fd = create_front_door(Settings(_env_file=None, vdh_home=tmp_path), dispatcher=Recorder())
    w = FakeWorld(tokens={"right": "app"})
    with serve(w.build()) as base:
        asyncio.run(asyncio.wait_for(run_relay(fd, base + "/mcp", "wrong"), 10))
    assert len(w.http_log) == 1  # asked once


def test_a_delivery_that_came_too_late_is_worked_once_afterwards(tmp_path, monkeypatch):
    from vdh.config import Settings
    from vdh.frontdoor.auth import webhook_ledger_for
    from vdh.frontdoor.relay import RelayHandler
    from vdh.frontdoor.server import build_mcp, create_front_door
    from vdh.traffic.deliver import NOT_STARTED

    from tests.unit.test_app_webhooks import Recorder
    monkeypatch.setattr(relay, "LATE_WORK_S", 0.05)
    s, rec = Settings(_env_file=None, vdh_home=tmp_path), Recorder()
    fd = create_front_door(s, dispatcher=rec)
    h = RelayHandler(fd, build_mcp(fd), webhook_ledger_for(s.harness_db_path), wait_s=2)
    late = {**item("m1", deadline_in=-5, kind="call"), "tool": "deliver",
            "args": {"product_id": "p", "request_id": "r1", "kind": "ticket.created", "virtual_now": "2026-03-09T09:00:00Z", "payload": {"ticket_id": "T"}}}

    async def go():
        out = [await h.handle(late), await h.handle({**late, "message_id": "m2"})]  # offered twice, both times too late
        first = len(rec.calls)
        await asyncio.sleep(0.4)
        return out, first
    out, first = asyncio.run(go())
    assert all(o["output"]["summary"] == NOT_STARTED for o in out) and first == 0 and len(rec.calls) == 1
