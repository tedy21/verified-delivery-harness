"""The deliver tool's logic (contract FC-4, FC-6, FC-7).

Brief: "Answers within the scenario's deadline (60 s unless the scenario says otherwise). The same
request_id twice returns the first result and changes nothing. deferred means the app accepted the
request and will finish it later ... A delivery not answered in time is retried once with the same
request_id, then counted as missed."

Flow:
1. DeliveryStore.begin() under BEGIN IMMEDIATE: exactly one caller per (product, request_id) gets NEW.
2. A DONE row returns its stored first result. An IN_FLIGHT row means another call is dispatching:
   wait for its stored result.
3. NEW: resolve the live version and dispatch, with a budget of fraction × deadline. If the app has
   not answered by then, the stored first result is `deferred` (the app is still working, and the
   app layer is idempotent on the business id), and dispatch continues in the background.
4. The version is captured once, at dispatch, and stored with the result.

The live-version pointer and real app processes are phase P12. Here `Dispatcher` is the seam:
`resolve(product_id)` gives the live (version, commit) or None; `dispatch(...)` calls that version.
With no live version the answer is `rejected` with a summary saying so; it never pretends a
version served the request.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol

from vdh.frontdoor.contract import Deliver, DeliverOut
from vdh.traffic.delivery_store import BeginState, DeliveryStore

log = logging.getLogger("vdh.traffic")

NO_VERSION = "none"

# The caller's own deadline for this delivery, as a time.monotonic() value, already less the time the
# caller keeps back to send its reply. Set per call by the relay from the item's deadline. None: only
# the configured budget applies (the HTTPS path, where Sim Hours waits on the open request).
CALLER_DEADLINE: contextvars.ContextVar[float | None] = contextvars.ContextVar("caller_deadline", default=None)

NOT_STARTED = "deadline passed before the delivery could start; not started and not recorded"


@dataclass(frozen=True)
class LiveVersion:
    version: str
    commit: str


class Dispatcher(Protocol):
    def resolve(self, product_id: str) -> LiveVersion | None: ...

    async def dispatch(self, live: LiveVersion, delivery: Deliver) -> dict[str, Any]:
        """Return {"status": handled|deferred|rejected, "summary": str}."""
        ...


class NoLiveVersions:
    """Default dispatcher until deployment exists (P12): nothing is live."""

    def resolve(self, product_id: str) -> LiveVersion | None:
        return None

    async def dispatch(self, live: LiveVersion, delivery: Deliver) -> dict[str, Any]:  # pragma: no cover
        raise RuntimeError("no live versions")


class DeliverService:
    def __init__(self, store: DeliveryStore, dispatcher: Dispatcher, *, deadline_s: float,
                 fraction: Decimal = Decimal("0.75"), clock: Any = time.monotonic) -> None:
        self.store = store
        self.dispatcher = dispatcher
        self.budget_s = float(Decimal(str(deadline_s)) * fraction)
        self.clock = clock
        self._background: set[asyncio.Task[Any]] = set()

    def _deadline(self, started: float) -> float:
        """The earlier of our own budget and the caller's deadline. No floor: an expired caller
        deadline stays expired."""
        own = started + self.budget_s
        caller = CALLER_DEADLINE.get()
        return own if caller is None else min(own, caller)

    def _not_started(self, d: Deliver) -> DeliverOut:
        # Contract statuses are handled/deferred/rejected. Nothing was started and nothing is stored,
        # so the contract's retry with the same request_id is processed normally.
        log.warning("delivery not started: caller deadline passed",
                    extra={"product_id": d.product_id, "request_id": d.request_id})
        return DeliverOut(request_id=d.request_id, status="rejected", served_by_version=NO_VERSION,
                          summary=NOT_STARTED)

    async def deliver(self, d: Deliver) -> DeliverOut:
        started = self.clock()
        deadline = self._deadline(started)
        if deadline <= started:
            row = self.store.get(d.product_id, d.request_id)
            if row is not None and row["state"] == "done":  # a finished first result is still the answer
                return self._out(d.request_id, json.loads(row["result_json"]))
            return self._not_started(d)
        begin = self.store.begin(d.product_id, d.request_id, d.payload, kind=d.kind,
                                 virtual_now=None if d.virtual_now is None else str(d.virtual_now))
        if begin.payload_mismatch:
            log.warning("repeat request_id with a different payload; returning the first result",
                        extra={"product_id": d.product_id, "request_id": d.request_id})
        if begin.state is BeginState.DONE:
            return self._out(d.request_id, begin.result)  # type: ignore[arg-type]
        if begin.state is BeginState.IN_FLIGHT:
            stored = await self.store.wait_done(d.product_id, d.request_id,
                                                timeout_s=max(0.0, deadline - self.clock()))
            if stored is not None:
                return self._out(d.request_id, stored)
            # The original dispatch stores its answer within the same budget, so this means the
            # original call died (e.g. a crash before restart recovery). Nothing is stored here,
            # so the first result, when it comes, is still the one every later repeat gets.
            log.error("in-flight delivery has no stored result after the budget",
                      extra={"product_id": d.product_id, "request_id": d.request_id})
            return DeliverOut(request_id=d.request_id, status="deferred", served_by_version=NO_VERSION,
                              summary="still processing")

        if self.clock() >= deadline:  # the deadline passed while claiming: release the claim, start nothing
            self.store.abandon(d.product_id, d.request_id)
            return self._not_started(d)
        live = self.dispatcher.resolve(d.product_id)
        if live is None:
            result = {"status": "rejected", "summary": "no live version for this product",
                      "served_by_version": NO_VERSION, "served_by_commit": NO_VERSION}
            stored = self.store.complete(d.product_id, d.request_id, result,
                                         served_by_version=NO_VERSION, served_by_commit=NO_VERSION)
            return self._out(d.request_id, stored)

        task = asyncio.get_running_loop().create_task(self.dispatcher.dispatch(live, d))
        remaining = max(0.0, deadline - self.clock())
        try:
            app_result = await asyncio.wait_for(asyncio.shield(task), timeout=remaining)
            result = {"status": app_result["status"], "summary": str(app_result.get("summary", ""))}
            if result["status"] not in ("handled", "deferred", "rejected"):
                raise ValueError(f"app returned invalid status {result['status']!r}")
        except asyncio.TimeoutError:
            self._keep(task, d)
            result = {"status": "deferred", "summary": "accepted; still processing"}
        except Exception:
            log.exception("dispatch failed", extra={"product_id": d.product_id, "request_id": d.request_id})
            # The app may have acted before failing. It is idempotent on the business id, so the
            # honest answer is deferred, not handled and not a silent drop.
            result = {"status": "deferred", "summary": "accepted; processing error, will be retried internally"}
        result |= {"served_by_version": live.version, "served_by_commit": live.commit}
        stored = self.store.complete(d.product_id, d.request_id, result,
                                     served_by_version=live.version, served_by_commit=live.commit)
        return self._out(d.request_id, stored)

    def _keep(self, task: asyncio.Task[Any], d: Deliver) -> None:
        self._background.add(task)

        def done(t: asyncio.Task[Any]) -> None:
            self._background.discard(t)
            if not t.cancelled() and t.exception() is not None:
                log.error("background dispatch failed", extra={"product_id": d.product_id,
                                                               "request_id": d.request_id})

        task.add_done_callback(done)

    @staticmethod
    def _out(request_id: str, stored: dict[str, Any]) -> DeliverOut:
        return DeliverOut(request_id=request_id, status=stored["status"],
                          served_by_version=stored.get("served_by_version", NO_VERSION),
                          summary=str(stored.get("summary", ""))[:2000])  # contract: summary <= 2,000 chars

    async def drain(self) -> None:
        if self._background:
            await asyncio.gather(*self._background, return_exceptions=True)
