"""The relay ends with its run (Sim Hours, 19 Dec: "stop your harness as soon as a run ends"). No network."""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from vdh.frontdoor.run_watch import watch
from vdh.world.client import REFUSED_TOKENS, fingerprint

NOW = datetime(2026, 12, 19, 12, tzinfo=timezone.utc)


def order(token: str, minutes: float | None) -> dict:
    return {"world": {"mcp_url": "https://w.invalid", "app_token": token, "factory_token": token + "f",
                      "expires_at": None if minutes is None else (NOW + timedelta(minutes=minutes)).isoformat()}}


async def stops(orders, *, clock=lambda: NOW, probe=None, quiet_s=99.0, change=None, idle_since=None, wait=0.3):
    stop, asked = asyncio.Event(), []

    async def ask(w):
        asked.append(w["app_token"])
        if probe:
            await probe(w)
    began = time.monotonic() if idle_since is None else idle_since
    t = asyncio.create_task(watch(SimpleNamespace(_by_order=orders), stop, last_item=lambda: began, every_s=0.01, quiet_s=quiet_s, probe=ask, now=clock))
    await asyncio.sleep(0.05)
    if change:
        change()
    await asyncio.sleep(wait)
    t.cancel()
    return stop.is_set(), asked


def test_it_stops_when_every_token_has_expired_and_not_before():
    t = [NOW]
    assert asyncio.run(stops({"a": order("t1", 10)}, clock=lambda: t[0])) == (False, [])
    assert asyncio.run(stops({"a": order("t1", 10), "b": order("t2", 20)}, clock=lambda: t[0], change=lambda: t.__setitem__(0, NOW + timedelta(minutes=15))))[0] is False
    t[0] = NOW
    assert asyncio.run(stops({"a": order("t1", 10)}, clock=lambda: t[0], change=lambda: t.__setitem__(0, NOW + timedelta(minutes=15))))[0] is True


def test_a_relay_waiting_for_its_first_order_waits_on():
    assert asyncio.run(stops({})) == (False, [])
    assert asyncio.run(stops({"old": order("t1", -60)})) == (False, [])  # kept from an earlier run


def test_a_quiet_run_is_asked_rarely_and_a_refusal_ends_it():
    async def refuse(w):
        REFUSED_TOKENS.add(fingerprint(w["mcp_url"], w["app_token"]))
    try:
        assert asyncio.run(stops({"a": order("closed", 100)}, quiet_s=0.02, probe=refuse)) == (True, ["closed"])
    finally:
        REFUSED_TOKENS.discard(fingerprint("https://w.invalid", "closed"))
    stopped, asked = asyncio.run(stops({"a": order("slow", 100)}, quiet_s=0.1, wait=0.35))
    assert not stopped and 2 <= len(asked) <= 4  # an answer, or no answer, says nothing: the relay stays, and asks no faster
    assert asyncio.run(stops({"a": order("busy", 100)}))[1] == []
