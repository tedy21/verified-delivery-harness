"""Orders: submit_order and order_status (contract FC-2, FC-3).

- The same order_id twice is one order: the first acceptance is stored and returned again.
- submit_order only records the order and schedules the pipeline in the background; it never
  does pipeline work inline.
- World tokens and the model gateway key are secrets: they are kept out of `orders.request_json`
  and the logs, held in memory by `OrderSecrets`, and registered with the log redactor.
  Known gap (until a later phase persists them safely): a harness restart loses the tokens of
  orders in progress.
- The pipeline itself (discovery, build, gate, deploy) is a later phase. `PipelineRunner` is the
  seam; the default runner leaves the order `queued` with a note saying so, and never claims
  progress it has not made.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from vdh.frontdoor.contract import OrderState, OrderStatusOut, SubmitOrder, SubmitOrderOut
from vdh.logs import SECRETS
from vdh.store.db import transaction, utcnow

log = logging.getLogger("vdh.orders")

_TRANSITIONS: dict[str, set[str]] = {
    "queued": {"discovering", "building", "failed"},
    "discovering": {"building", "failed"},
    "building": {"testing", "failed"},
    "testing": {"building", "deploying", "failed"},
    "deploying": {"live", "failed"},
    "live": set(),
    "failed": set(),
}


class OrderError(Exception):
    pass


def _mask(v: Any, seen: Callable[[str], None] | None = None, secret: bool = False) -> Any:
    """`v` with every value under a key/token/secret name replaced, at any depth; `seen` receives those values."""
    if isinstance(v, dict):
        return {k: _mask(x, seen, secret or any(w in k.lower() for w in ("key", "token", "secret", "bearer")))
                for k, x in v.items()}
    if isinstance(v, list):
        return [_mask(x, seen, secret) for x in v]
    if secret and isinstance(v, str) and v:
        if seen is not None:
            seen(v)
        return "[stored in memory only]"
    return v


@dataclass
class OrderSecrets:
    """In-memory store of per-order secrets, never logged. With `keep_dir` (off by default) each order's are also kept
    in a file only this user can read, so a restart does not lose an open run; delete them when the run ends."""

    _by_order: dict[str, dict[str, Any]] = field(default_factory=dict)
    keep_dir: Path | None = None

    def __post_init__(self) -> None:
        if self.keep_dir is not None and self.keep_dir.is_dir():
            for f in sorted(self.keep_dir.glob("*.json"), key=lambda p: p.stat().st_mtime):
                d = json.loads(f.read_text())
                self._hold(d["order_id"], d["world"], d["model_gateway"])

    def _keep(self, order_id: str, world: dict[str, Any], model_gateway: dict[str, Any] | None) -> None:
        assert self.keep_dir is not None
        self.keep_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        f = self.keep_dir / f"{hashlib.sha256(order_id.encode()).hexdigest()[:16]}.json"
        f.unlink(missing_ok=True)
        fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as h:
            json.dump({"order_id": order_id, "world": world, "model_gateway": model_gateway}, h)

    def put(self, order_id: str, world: dict[str, Any], model_gateway: dict[str, Any] | None) -> None:
        self._hold(order_id, world, model_gateway)
        if self.keep_dir is not None:
            try:
                self._keep(order_id, world, model_gateway)
            except OSError as e:
                log.error("run secrets not kept on disk", extra={"error": type(e).__name__})

    def _hold(self, order_id: str, world: dict[str, Any], model_gateway: dict[str, Any] | None) -> None:
        self._by_order[order_id] = {"world": world, "model_gateway": model_gateway}
        for v in (world.get("factory_token"), world.get("app_token"), world.get("webhook_secret"),
                  world.get("inbound_secret")):
            SECRETS.add(v if isinstance(v, str) else None)
        _mask(model_gateway or {}, SECRETS.add)

    def get(self, order_id: str) -> dict[str, Any] | None:
        return self._by_order.get(order_id)

    def webhook_secret(self, product_id: str) -> str | None:
        """The newest order's world.webhook_secret for a product (order_id is the product id by default)."""
        for oid, v in reversed(list(self._by_order.items())):
            if v.get("product_id", oid) == product_id and v["world"].get("webhook_secret"):
                return v["world"]["webhook_secret"]
        return None


def _version(release_json: str | None) -> str | None:
    if not release_json:
        return None
    r = json.loads(release_json)
    return str(r.get("version")) if isinstance(r, dict) and r.get("version") is not None else None


PipelineRunner = Callable[[str], Awaitable[None]]


def _public_request(order: SubmitOrder) -> dict[str, Any]:
    """The order as stored: tokens and gateway credentials removed."""
    data = order.model_dump(mode="json")
    world = dict(data.get("world") or {})
    for k in ("factory_token", "app_token", "webhook_secret", "inbound_secret"):
        if world.get(k):
            world[k] = "[stored in memory only]"
    data["world"] = world
    if data.get("model_gateway") is not None:
        data["model_gateway"] = _mask(data["model_gateway"])
    return data


def _other_run(stored: str | None, incoming: str | None) -> bool:
    """True only when both runs are known and differ. Without a run id the order id alone decides."""
    return bool(stored) and bool(incoming) and stored != incoming


def new_product_id(client_name: str, order_id: str) -> str:
    """Deterministic, path-safe product id: the same order always maps to the same product."""
    slug = re.sub(r"[^a-z0-9]+", "-", client_name.lower()).strip("-")[:32] or "product"
    return f"{slug}-{hashlib.sha256(order_id.encode()).hexdigest()[:8]}"


class OrderService:
    def __init__(self, conn: sqlite3.Connection, secrets: OrderSecrets | None = None,
                 runner: PipelineRunner | None = None) -> None:
        self.conn = conn
        self.secrets = secrets or OrderSecrets()
        self.runner = runner
        self._tasks: set[asyncio.Task[None]] = set()
        self._lock = threading.RLock()  # serialises use of one connection across threads

    def submit(self, order: SubmitOrder) -> SubmitOrderOut:
        with self._lock:
            out, created = self._record(order)
        if created:
            # Committed. Only now keep the secrets and start background work.
            self.secrets.put(order.order_id, order.world.model_dump(mode="json"), order.model_gateway)
            log.info("order accepted", extra={"order_id": order.order_id, "kind": order.kind,
                                              "product_id": out.product_id})
            self._start(order.order_id)
        return out

    def _record(self, order: SubmitOrder) -> tuple[SubmitOrderOut, bool]:
        now = utcnow()
        with transaction(self.conn):
            row = self.conn.execute("SELECT accepted_json, run_id FROM orders WHERE order_id=?",
                                    (order.order_id,)).fetchone()
            if row is not None:
                if not _other_run(row["run_id"], order.run_id):
                    return SubmitOrderOut.model_validate_json(row["accepted_json"]), False
                # A late repeat from an earlier run whose order was already archived: that run's first
                # answer, never a takeover of the newer run's live order.
                old = self.conn.execute("SELECT accepted_json FROM orders WHERE order_id=?",
                                        (f"{order.order_id}@{order.run_id}",)).fetchone()
                if old is not None:
                    return SubmitOrderOut.model_validate_json(old["accepted_json"]), False
                # Real Run 2 (16 Dec): Sim Hours reuses order ids ("halden-order-1") across runs. Idempotency
                # is per run: keep the earlier run's order under an archived id and start this one fresh.
                self.conn.execute("UPDATE orders SET order_id=? WHERE order_id=?",
                                  (f"{order.order_id}@{row['run_id']}", order.order_id))
                log.info("order id reused by a new run; earlier order archived", extra={"order_id": order.order_id})

            if order.kind == "change":
                if not order.product_id:
                    return SubmitOrderOut(accepted=False, product_id=None,
                                          message="change order without product_id"), False
                known = self.conn.execute("SELECT 1 FROM products WHERE product_id=?", (order.product_id,)).fetchone()
                if known is None:
                    return SubmitOrderOut(accepted=False, product_id=order.product_id,
                                          message="unknown product_id for change order"), False
                product_id = order.product_id
            else:
                # The run id is part of the product's identity, so a new run never inherits an earlier
                # run's tickets, journal or versions.
                product_id = new_product_id(order.client_name, f"{order.run_id}:{order.order_id}"
                                            if order.run_id else order.order_id)
                self.conn.execute("INSERT OR IGNORE INTO products(product_id, client_name, created_at) VALUES (?,?,?)",
                                  (product_id, order.client_name, now))

            out = SubmitOrderOut(accepted=True, product_id=product_id,
                                 message=f"order {order.order_id} accepted; working in the background")
            self.conn.execute(
                "INSERT INTO orders(order_id, run_id, kind, product_id, state, stage, note, request_json, accepted_json, "
                "virtual_now, created_at, updated_at) VALUES (?,?,?,?, 'queued', NULL, ?, ?, ?, ?, ?, ?)",
                (order.order_id, order.run_id, order.kind, product_id, "accepted",
                 json.dumps(_public_request(order), sort_keys=True), out.model_dump_json(),
                 json.dumps(order.virtual_now, default=str), now, now),
            )
        return out, True

    def _start(self, order_id: str) -> None:
        if self.runner is None:
            self.set_state(order_id, "queued", stage=None,
                           note="accepted; the build pipeline is not implemented in this version")
            return
        task = asyncio.get_running_loop().create_task(self._run(order_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _run(self, order_id: str) -> None:
        try:
            await self.runner(order_id)  # type: ignore[misc]
        except Exception as e:  # the pipeline must never take the front door down
            log.exception("pipeline failed", extra={"order_id": order_id})
            try:
                self.set_state(order_id, "failed", note=f"pipeline error: {type(e).__name__}")
            except OrderError:
                pass

    def set_state(self, order_id: str, state: OrderState, *, stage: str | None = None, note: str | None = None,
                  release: dict[str, Any] | None = None) -> None:
        with self._lock, transaction(self.conn):
            row = self.conn.execute("SELECT state FROM orders WHERE order_id=?", (order_id,)).fetchone()
            if row is None:
                raise OrderError(f"unknown order {order_id}")
            if state != row["state"] and state not in _TRANSITIONS[row["state"]]:
                raise OrderError(f"illegal transition {row['state']} -> {state}")
            self.conn.execute(
                "UPDATE orders SET state=?, stage=?, note=?, release_json=COALESCE(?, release_json), updated_at=? "
                "WHERE order_id=?",
                (state, stage, note, json.dumps(release) if release is not None else None, utcnow(), order_id),
            )

    def status(self, order_id: str, run_id: str | None = None) -> OrderStatusOut:
        """With a run_id (relay items carry one), answer only that run's order: when the id was reused by a
        later run, the earlier run's order is found under its archived id `order_id@run_id`."""
        q = "SELECT state, stage, note, release_json, run_id FROM orders WHERE order_id=?"
        with self._lock:
            row = self.conn.execute(q, (order_id,)).fetchone()
            if row is not None and _other_run(row["run_id"], run_id):
                row = self.conn.execute(q, (f"{order_id}@{run_id}",)).fetchone()
        if row is None:
            raise OrderError(f"unknown order_id {order_id}")
        return OrderStatusOut(state=row["state"], stage=row["stage"], note=row["note"],
                              release=_version(row["release_json"]))

    async def drain(self) -> None:
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
