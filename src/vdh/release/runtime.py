"""Minimal release runtime: immutable versions, health gate, atomic live pointer, rollback.

Simplest design that meets the requirement (plan M5, reduced for Wednesday): every version is an
app object in this process, keyed by (product, version) and never replaced once registered. The
live pointer is a row in the harness database, switched in one transaction. A delivery resolves the
pointer once and is served by that version to the end, so a delivery that arrives during a switch is
served by exactly one version (old or new), never dropped. Old versions stay registered and can be
switched back to (`rollback`). All versions of a product share the product database, so the
journal's exactly-once guarantees hold across a switch.

Separate processes per version (plan C.2) remain the Friday design; this runtime keeps the same
interface (`Dispatcher`) so that change does not touch the front door.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from typing import Any, Protocol

from vdh.frontdoor.contract import Deliver
from vdh.ledger.writer import Ledger
from vdh.store.db import transaction, utcnow
from vdh.traffic.deliver import LiveVersion

log = logging.getLogger("vdh.release")


class App(Protocol):
    version: str
    commit: str

    def health(self, catalog: dict[str, dict[str, Any]] | None) -> list[str]: ...

    async def handle(self, request_id: str, kind: str, virtual_now: Any, payload: Any) -> dict[str, Any]: ...


class ReleaseError(Exception):
    pass


class Runtime:
    def __init__(self, conn: sqlite3.Connection, ledger: Ledger | None = None, *, sim_run_id: str | None = None) -> None:
        self.conn = conn
        self.ledger = ledger
        self.sim_run_id = sim_run_id
        self._lock = threading.RLock()
        self._apps: dict[tuple[str, str], App] = {}

    # --- versions -----------------------------------------------------------------------------

    def register(self, product_id: str, app: App, *, order_id: str | None) -> None:
        key = (product_id, app.version)
        with self._lock, transaction(self.conn):
            row = self.conn.execute("SELECT commit_sha FROM versions WHERE product_id=? AND version=?", key).fetchone()
            if row is not None or key in self._apps:
                raise ReleaseError(f"version {app.version} of {product_id} already exists; versions are immutable")
            self.conn.execute("INSERT INTO versions(product_id,version,commit_sha,order_id,state,created_at) "
                              "VALUES (?,?,?,?,'starting',?)", (product_id, app.version, app.commit, order_id, utcnow()))
            self._apps[key] = app

    def _state(self, product_id: str, version: str, state: str) -> None:
        self.conn.execute("UPDATE versions SET state=? WHERE product_id=? AND version=?", (state, product_id, version))

    def check_health(self, product_id: str, version: str, catalog: dict[str, dict[str, Any]] | None,
                     rounds: int = 3) -> list[str]:
        app = self._apps.get((product_id, version))
        if app is None:
            raise ReleaseError(f"unknown version {version}")
        errors: list[str] = []
        for _ in range(rounds):
            errors = app.health(catalog)
            if errors:
                break
        with self._lock, transaction(self.conn):
            self._state(product_id, version, "failed" if errors else "healthy")
        return errors

    def state(self, product_id: str, version: str) -> str | None:
        with self._lock:
            r = self.conn.execute("SELECT state FROM versions WHERE product_id=? AND version=?",
                                  (product_id, version)).fetchone()
        return r["state"] if r else None

    def app(self, product_id: str, version: str) -> App:
        return self._apps[(product_id, version)]

    # --- switching ----------------------------------------------------------------------------

    def promote(self, product_id: str, version: str, *, order_id: str | None = None) -> str | None:
        """Atomically make `version` live. Only a healthy (or previously live) version may go live.
        Returns the version it replaced."""
        app = self._apps.get((product_id, version))
        if app is None:
            raise ReleaseError(f"unknown version {version}")
        with self._lock, transaction(self.conn):
            st = self.conn.execute("SELECT state FROM versions WHERE product_id=? AND version=?",
                                   (product_id, version)).fetchone()
            if st is None or st["state"] not in ("healthy", "draining", "live"):
                raise ReleaseError(f"version {version} is {st['state'] if st else 'unknown'}; it must pass health first")
            old = self.conn.execute("SELECT version FROM live_pointer WHERE product_id=?", (product_id,)).fetchone()
            old_v = old["version"] if old else None
            if old_v == version:
                return old_v
            self.conn.execute("INSERT INTO live_pointer(product_id,version,commit_sha,switched_at) VALUES (?,?,?,?) "
                              "ON CONFLICT(product_id) DO UPDATE SET version=excluded.version, "
                              "commit_sha=excluded.commit_sha, switched_at=excluded.switched_at",
                              (product_id, version, app.commit, utcnow()))
            self._state(product_id, version, "live")
            if old_v is not None:
                self._state(product_id, old_v, "draining")  # kept: in-flight work finishes, rollback possible
        if self.ledger is not None:
            self.ledger.append("switches", {"product_id": product_id, "sim_run_id": self.sim_run_id,
                                          "from_version": old_v, "to_version": version, "to_commit": app.commit,
                                          "order_id": order_id, "switched_at": utcnow()})
        log.info("switched", extra={"product_id": product_id, "from": old_v, "to": version})
        return old_v

    def rollback(self, product_id: str) -> str:
        """Switch back to the most recent earlier version still kept."""
        with self._lock:
            live = self.resolve(product_id)
            rows = self.conn.execute("SELECT version FROM versions WHERE product_id=? AND state='draining' "
                                     "ORDER BY created_at DESC", (product_id,)).fetchall()
        for r in rows:
            if (product_id, r["version"]) in self._apps and (live is None or r["version"] != live.version):
                self.promote(product_id, r["version"])
                if live is not None:
                    with self._lock, transaction(self.conn):
                        self._state(product_id, live.version, "failed")
                return r["version"]
        raise ReleaseError("no earlier version to roll back to")

    # --- Dispatcher (front door seam) -----------------------------------------------------------

    def resolve(self, product_id: str) -> LiveVersion | None:
        with self._lock:
            r = self.conn.execute("SELECT version, commit_sha FROM live_pointer WHERE product_id=?",
                                  (product_id,)).fetchone()
        if r is None or (product_id, r["version"]) not in self._apps:
            return None
        return LiveVersion(r["version"], r["commit_sha"])

    async def dispatch(self, live: LiveVersion, delivery: Deliver) -> dict[str, Any]:
        app = self._apps[(delivery.product_id, live.version)]
        return await app.handle(delivery.request_id, delivery.kind, delivery.virtual_now, delivery.payload)
