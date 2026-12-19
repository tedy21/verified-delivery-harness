"""A WorldClient that keeps a few service connections open instead of opening one for every call.

Seen on 18 Dec: a fresh connection per call cost about 3 s under load, a call on an open one about 0.5 s. Everything that
decides about retries and lost answers stays in WorldClient: one connection carries one call at a time, its exchanges are
recorded for that call only, and a connection on which a call went wrong is thrown away.

Seen on 19 Dec: opening a connection takes three exchanges. With Sim Hours slow, they did not fit into the time of the call that
asked for it, so it was cancelled and begun again, hundreds of times, and no call got through for 35 minutes although the server
kept answering. Opening a connection now has its own time, and goes on when its caller has stopped waiting; the next call uses it.
A call whose caller has stopped waiting is not sent."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from vdh.world.client import WorldClient, _Exchange, _RecordingTransport


class PooledWorldClient(WorldClient):
    SIZE, IDLE_S, OPEN_S = 6, 20.0, 30.0

    def __init__(self, *a: Any, **kw: Any) -> None:
        super().__init__(*a, **kw)
        self._jobs: asyncio.Queue[Any] = asyncio.Queue()
        self._workers: set[asyncio.Task[None]] = set()
        self._idle = 0

    async def _session_call(self, fn: Any, exchanges: list[_Exchange], timeout_s: float) -> Any:
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        self._jobs.put_nowait((fn, exchanges, loop.time() + timeout_s, fut))
        if self._idle < self._jobs.qsize() and len(self._workers) < self.SIZE:
            t = loop.create_task(self._work())
            self._workers.add(t)
            t.add_done_callback(self._done)
        try:
            async with asyncio.timeout(timeout_s + 1):  # the worker keeps the real deadline; this covers a wait in the queue
                return await fut
        finally:
            fut.cancel()

    def _done(self, t: asyncio.Task[None]) -> None:
        self._workers.discard(t)
        if not t.cancelled():
            t.exception()  # already given to the caller
        if self._jobs.qsize() and len(self._workers) < self.SIZE:
            n = asyncio.get_running_loop().create_task(self._work())
            self._workers.add(n)
            n.add_done_callback(self._done)

    async def _next(self) -> Any:
        self._idle += 1
        try:
            while True:
                job = await asyncio.wait_for(self._jobs.get(), self.IDLE_S)
                if not job[3].done():  # its caller gave up while it waited: it was never sent
                    return job
        except TimeoutError:
            return None
        finally:
            self._idle -= 1

    async def _work(self) -> None:
        job = await self._next()
        if job is None:
            return
        transports: list[_RecordingTransport] = []

        def factory(headers: dict[str, str] | None = None, timeout: httpx.Timeout | None = None,
                    auth: httpx.Auth | None = None) -> httpx.AsyncClient:
            transports.append(_RecordingTransport(job[1]))
            return httpx.AsyncClient(transport=transports[-1], headers=headers, timeout=httpx.Timeout(longest, connect=10.0),
                                     auth=auth, follow_redirects=False)
        longest = max(self.timeout_s, self.OPEN_S)
        try:
            async with streamablehttp_client(self.mcp_url, headers={"Authorization": f"Bearer {self._token}"}, timeout=longest,
                                             httpx_client_factory=factory) as (r, w, _):
                async with ClientSession(r, w, read_timeout_seconds=timedelta(seconds=longest)) as s:
                    async with asyncio.timeout(self.OPEN_S):
                        await s.initialize()
                    while job is not None:
                        fn, exchanges, deadline, fut = job
                        if not fut.done() and asyncio.get_running_loop().time() >= deadline:
                            fut.set_exception(TimeoutError())  # opening took all its time: not sent, and the connection is kept
                        if fut.done():
                            job = await self._next()
                            continue
                        for t in transports:
                            t.log = exchanges
                        async with asyncio.timeout_at(deadline):
                            res = await fn(s)
                        if not fut.done():
                            fut.set_result(res)
                        job = await self._next()
        except BaseException as e:
            if job is not None and not job[3].done():
                job[3].set_exception(e if isinstance(e, Exception) else ConnectionError(type(e).__name__))
            raise
