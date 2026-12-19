"""Stops the relay when its run is over. A finished run's harness that goes on polling is load for everybody (Sim Hours, 19 Dec).

A run counts as over when its token has expired, or when the world refuses the token (401). A run can be closed long before its
token expires, so after a quiet time the watch asks the world once in a while; a busy run is never asked. Nothing stops before
this process has seen an open run: a relay that waits for its first order waits on."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any

from vdh.world.client import REFUSED_TOKENS, WorldAuthError, WorldClient, WorldError, fingerprint

log = logging.getLogger("vdh.run_watch")
TOKENS = ("app_token", "factory_token")


def expired(world: dict[str, Any], now: datetime) -> bool:
    try:
        end = datetime.fromisoformat(str(world["expires_at"]).replace("Z", "+00:00"))
    except (KeyError, ValueError):
        return False  # unknown: only a refusal ends it
    return now >= (end if end.tzinfo else end.replace(tzinfo=timezone.utc))


def over(world: dict[str, Any], now: datetime) -> bool:
    refused = any(world.get(t) and fingerprint(str(world.get("mcp_url")), world[t]) in REFUSED_TOKENS for t in TOKENS)
    return refused or expired(world, now)


async def ask(world: dict[str, Any]) -> None:
    """One small read. Only a refusal matters, and the client remembers it; any other failure says nothing about the run."""
    try:
        await WorldClient(world["mcp_url"], world["app_token"], timeout_s=20.0, max_attempts=1).connect()
    except (WorldAuthError, WorldError):
        pass


async def watch(secrets: Any, stop: asyncio.Event, *, last_item: Callable[[], float], every_s: float = 5.0, quiet_s: float = 120.0,
                probe: Callable[[dict[str, Any]], Awaitable[None]] = ask, now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> None:
    seen_open, asked = False, time.monotonic()
    while not stop.is_set():
        worlds = [v["world"] for v in list(secrets._by_order.values())]
        open_ = [w for w in worlds if not over(w, now())]
        seen_open = seen_open or bool(open_)
        if seen_open and not open_:
            log.warning("the run is over; the relay stops")
            stop.set()
            return
        if open_ and time.monotonic() - max(last_item(), asked) > quiet_s:
            asked = time.monotonic()
            await probe(open_[-1])
            continue
        try:
            await asyncio.wait_for(stop.wait(), timeout=every_s)
        except asyncio.TimeoutError:
            pass
