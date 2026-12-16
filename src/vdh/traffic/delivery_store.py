"""Delivery idempotency store (plan G.4 step 1, contract FC-4).

Contract: "The same request_id twice returns the first result and changes nothing." A delivery not
answered in time "is retried once with the same request_id".

`begin()` is the only way in. Under BEGIN IMMEDIATE (one writer at a time, across threads and
processes) it either inserts a new in_flight row (NEW: this caller must dispatch), or reports the
existing row (IN_FLIGHT: someone else is dispatching; DONE: return the stored result). Exactly one
caller ever gets NEW for a (product_id, request_id).

`complete()` is compare-and-set from in_flight to done: a stored result is never overwritten.
`recover_in_flight()` lists rows left in_flight by a crash, for re-dispatch on startup. Re-dispatch
is safe only because the app below is idempotent on the business id (plan G.4 step 3); this store
does not by itself make side effects exactly-once.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from enum import Enum
from collections.abc import Callable
from typing import Any, TypeVar

T = TypeVar("T")

from vdh.store.db import transaction, utcnow


class BeginState(str, Enum):
    NEW = "new"
    IN_FLIGHT = "in_flight"
    DONE = "done"


@dataclass(frozen=True)
class BeginResult:
    state: BeginState
    result: dict[str, Any] | None = None
    served_by_version: str | None = None
    payload_mismatch: bool = False


class DeliveryStoreError(Exception):
    pass


def payload_sha256(payload: Any) -> str:
    """Canonical hash of a delivery payload (key order and whitespace do not matter)."""
    canon = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def _locked(fn: Callable[..., T]) -> Callable[..., T]:
    @functools.wraps(fn)
    def wrapper(self: "DeliveryStore", *args: Any, **kwargs: Any) -> T:
        with self._lock:
            return fn(self, *args, **kwargs)

    return wrapper


class DeliveryStore:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self._lock = threading.RLock()  # serialises use of one connection across threads

    @_locked
    def begin(
        self,
        product_id: str,
        request_id: str,
        payload: Any,
        *,
        kind: str | None = None,
        virtual_now: str | None = None,
    ) -> BeginResult:
        if not product_id or not request_id:
            raise DeliveryStoreError("product_id and request_id are required")
        digest = payload_sha256(payload)
        with transaction(self.conn):
            row = self.conn.execute(
                "SELECT state, result_json, served_by_version, payload_sha256 FROM deliveries "
                "WHERE product_id=? AND request_id=?",
                (product_id, request_id),
            ).fetchone()
            if row is None:
                self.conn.execute(
                    "INSERT INTO deliveries(product_id, request_id, kind, payload_sha256, state, virtual_now, "
                    "received_at) VALUES (?,?,?,?, 'in_flight', ?, ?)",
                    (product_id, request_id, kind, digest, virtual_now, utcnow()),
                )
                return BeginResult(BeginState.NEW)
            mismatch = row["payload_sha256"] != digest
            # Count every repeat arrival; flag (never act on) a repeat whose payload differs.
            self.conn.execute(
                "UPDATE deliveries SET attempts = attempts + 1, payload_mismatch = MAX(payload_mismatch, ?) "
                "WHERE product_id=? AND request_id=?",
                (int(mismatch), product_id, request_id),
            )
            if row["state"] == "done":
                return BeginResult(
                    BeginState.DONE, json.loads(row["result_json"]), row["served_by_version"], mismatch
                )
            return BeginResult(BeginState.IN_FLIGHT, payload_mismatch=mismatch)

    @_locked
    def complete(
        self,
        product_id: str,
        request_id: str,
        result: dict[str, Any],
        *,
        served_by_version: str,
        served_by_commit: str,
    ) -> dict[str, Any]:
        """Store the first result. Returns the result that is stored (the earlier one if already done)."""
        if not served_by_version or not served_by_commit:
            raise DeliveryStoreError("every answered delivery must name the version and commit that served it")
        body = json.dumps(result, sort_keys=True, ensure_ascii=False, default=str)
        with transaction(self.conn):
            cur = self.conn.execute(
                "UPDATE deliveries SET state='done', result_json=?, served_by_version=?, served_by_commit=?, "
                "answered_at=? WHERE product_id=? AND request_id=? AND state='in_flight'",
                (body, served_by_version, served_by_commit, utcnow(), product_id, request_id),
            )
            if cur.rowcount == 1:
                return result
            row = self.conn.execute(
                "SELECT state, result_json FROM deliveries WHERE product_id=? AND request_id=?",
                (product_id, request_id),
            ).fetchone()
            if row is None:
                raise DeliveryStoreError(f"complete() for unknown delivery {product_id}/{request_id}")
            return json.loads(row["result_json"])

    @_locked
    def abandon(self, product_id: str, request_id: str) -> bool:
        """Undo a NEW claim that was never dispatched (its caller's deadline passed first), so a retry
        with the same request_id is processed. Never touches a done row."""
        with transaction(self.conn):
            cur = self.conn.execute(
                "DELETE FROM deliveries WHERE product_id=? AND request_id=? AND state='in_flight'",
                (product_id, request_id))
            return cur.rowcount == 1

    @_locked
    def get(self, product_id: str, request_id: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM deliveries WHERE product_id=? AND request_id=?", (product_id, request_id)
        ).fetchone()

    @_locked
    def recover_in_flight(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM deliveries WHERE state='in_flight' ORDER BY received_at"
        ).fetchall()

    async def wait_done(
        self, product_id: str, request_id: str, timeout_s: float, poll_s: float = 0.02
    ) -> dict[str, Any] | None:
        """Wait for another caller's in-flight delivery to finish. None if it does not finish in time."""
        deadline = time.monotonic() + timeout_s
        while True:
            row = self.get(product_id, request_id)
            if row is not None and row["state"] == "done":
                return json.loads(row["result_json"])
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(poll_s)
