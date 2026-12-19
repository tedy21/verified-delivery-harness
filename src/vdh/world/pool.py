"""A WorldClient that keeps a few service connections open instead of opening one for every call.

Seen on 18 Dec: a fresh connection per call cost about 3 s under load, a call on an open one about 0.5 s. Everything that
decides about retries and lost answers stays in WorldClient: one connection carries one call at a time, its exchanges are
recorded for that call only, and a connection on which anything went wrong is thrown away."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from vdh.world.client import WorldClient, _Exchange, _RecordingTransport


class PooledWorldClient(WorldClient):
    SIZE, IDLE_S = 6, 20.0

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
            return httpx.AsyncClient(transport=transports[-1], headers=headers, timeout=timeout or httpx.Timeout(self.timeout_s),
                                     auth=auth, follow_redirects=False)
        ready = False
        try:
            async with streamablehttp_client(self.mcp_url, headers={"Authorization": f"Bearer {self._token}"}, timeout=self.timeout_s,
                                             httpx_client_factory=factory) as (r, w, _):
                async with ClientSession(r, w, read_timeout_seconds=timedelta(seconds=self.timeout_s)) as s:
                    while job is not None:
                        fn, exchanges, deadline, fut = job
                        for t in transports:
                            t.log = exchanges
                        async with asyncio.timeout_at(deadline):
                            if not ready:
                                await s.initialize()
                                ready = True
                            res = await fn(s)
                        if not fut.done():
                            fut.set_result(res)
                        job = await self._next()
        except BaseException as e:
            if job is not None and not job[3].done():
                job[3].set_exception(e if isinstance(e, Exception) else ConnectionError(type(e).__name__))
            raise
