"""SQLite connections and migrations.

Durability settings (plan G.8-4): WAL journal, synchronous=FULL (WAL+NORMAL can lose the last
commits on power loss), busy_timeout for burst contention, foreign keys on.
Connections run in autocommit mode (isolation_level=None); callers open explicit transactions
with `transaction()` so that BEGIN IMMEDIATE takes the write lock up front.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from importlib import resources
from pathlib import Path
from typing import Literal

DbKind = Literal["harness", "product"]
BUSY_TIMEOUT_MS = 5000


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def connect(path: Path | str, kind: DbKind, *, migrate: bool = True, shared: bool = False) -> sqlite3.Connection:
    """shared=True lets the connection cross threads; the caller must serialise its use with a lock."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None, timeout=BUSY_TIMEOUT_MS / 1000, check_same_thread=not shared)
    conn.row_factory = sqlite3.Row
    try:
        _retry_busy(lambda: _setup(conn, path, kind, migrate))
    except BaseException:
        conn.close()
        raise
    return conn


def _setup(conn: sqlite3.Connection, path: Path, kind: DbKind, migrate: bool) -> None:
    conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
    if mode.lower() != "wal":
        raise RuntimeError(f"could not enable WAL on {path} (got {mode})")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA foreign_keys=ON")
    if migrate:
        apply_migrations(conn, kind)


def _retry_busy(fn: Callable[[], None], limit_s: float = BUSY_TIMEOUT_MS / 1000) -> None:
    """Retry one-time setup on SQLITE_BUSY.

    Switching a new database to WAL can fail with "database is locked" at once, without waiting on
    the busy timeout, when several connections open it together. Each step of the setup is
    idempotent, so retrying it is safe. Ordinary transactions are not retried here.
    """
    deadline = time.monotonic() + limit_s
    delay = 0.005
    while True:
        try:
            fn()
            return
        except sqlite3.OperationalError as e:
            if "locked" not in str(e) and "busy" not in str(e):
                raise
            if time.monotonic() >= deadline:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.1)


@contextmanager
def transaction(conn: sqlite3.Connection, mode: str = "IMMEDIATE") -> Iterator[sqlite3.Connection]:
    """BEGIN IMMEDIATE ... COMMIT, rolling back on any exception."""
    conn.execute(f"BEGIN {mode}")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def _migration_files(kind: DbKind) -> list[tuple[int, str, str]]:
    pkg = resources.files("vdh.store") / "migrations" / kind
    out = []
    for entry in pkg.iterdir():
        name = entry.name
        if name.endswith(".sql"):
            out.append((int(name.split("_", 1)[0]), name, entry.read_text(encoding="utf-8")))
    out.sort()
    versions = [v for v, _, _ in out]
    if len(versions) != len(set(versions)):
        raise RuntimeError(f"duplicate migration numbers in {kind}: {versions}")
    return out


def _statements(sql: str) -> Iterator[str]:
    buf = ""
    for line in sql.splitlines(keepends=True):
        if not buf and line.strip().startswith("--"):
            continue
        buf += line
        if sqlite3.complete_statement(buf):
            if buf.strip():
                yield buf
            buf = ""
    if buf.strip() and not all(l.strip().startswith("--") or not l.strip() for l in buf.splitlines()):
        raise RuntimeError("incomplete SQL statement at end of migration")


def apply_migrations(conn: sqlite3.Connection, kind: DbKind) -> list[int]:
    """Apply pending migrations, each in its own transaction. Safe to call concurrently."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, "
        "kind TEXT NOT NULL, applied_at TEXT NOT NULL)"
    )
    applied: list[int] = []
    for version, name, sql in _migration_files(kind):
        with transaction(conn):
            row = conn.execute("SELECT kind FROM schema_migrations WHERE version=?", (version,)).fetchone()
            if row is not None:
                if row["kind"] != kind:
                    raise RuntimeError(f"database was migrated as {row['kind']!r}, opened as {kind!r}")
                continue
            for stmt in _statements(sql):
                conn.execute(stmt)
            conn.execute(
                "INSERT INTO schema_migrations(version, name, kind, applied_at) VALUES (?,?,?,?)",
                (version, name, kind, utcnow()),
            )
            applied.append(version)
    return applied
