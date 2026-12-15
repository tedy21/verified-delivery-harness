import sqlite3
import threading

import pytest

from vdh.store.db import _migration_files, apply_migrations, connect, transaction

HARNESS_VERSIONS = [v for v, _, _ in _migration_files("harness")]


def test_pragmas_are_durable(tmp_path):
    conn = connect(tmp_path / "h.db", "harness")
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_harness_and_product_schemas(tmp_path):
    h = connect(tmp_path / "h.db", "harness")
    p = connect(tmp_path / "p.db", "product")
    names = lambda c: {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"orders", "products", "versions", "live_pointer", "deliveries", "releases"} <= names(h)
    assert {"decisions", "action_journal", "approvals", "events_seen", "extraction_cache"} <= names(p)


def test_migrations_idempotent(tmp_path):
    conn = connect(tmp_path / "h.db", "harness")
    applied = [r[0] for r in conn.execute("SELECT version FROM schema_migrations ORDER BY version")]
    assert applied == HARNESS_VERSIONS and HARNESS_VERSIONS[0] == 1
    assert HARNESS_VERSIONS == list(range(1, len(HARNESS_VERSIONS) + 1))  # no gaps
    assert apply_migrations(conn, "harness") == []
    assert conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0] == len(HARNESS_VERSIONS)


def test_wrong_kind_refused(tmp_path):
    connect(tmp_path / "h.db", "harness").close()
    with pytest.raises(RuntimeError, match="migrated as 'harness'"):
        connect(tmp_path / "h.db", "product")


def test_concurrent_first_open_migrates_once(tmp_path):
    errors = []

    def open_it():
        try:
            connect(tmp_path / "h.db", "harness").close()
        except Exception as e:  # pragma: no cover - reported below
            errors.append(e)

    ts = [threading.Thread(target=open_it) for _ in range(10)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert errors == []
    c = connect(tmp_path / "h.db", "harness")
    assert [r[0] for r in c.execute("SELECT version FROM schema_migrations ORDER BY version")] == HARNESS_VERSIONS


def test_transaction_rolls_back(tmp_path):
    conn = connect(tmp_path / "p.db", "product")
    with pytest.raises(ZeroDivisionError):
        with transaction(conn):
            conn.execute("INSERT INTO events_seen VALUES ('e1','k','t')")
            1 / 0
    assert conn.execute("SELECT COUNT(*) FROM events_seen").fetchone()[0] == 0


def test_journal_state_constraint(tmp_path):
    conn = connect(tmp_path / "p.db", "product")
    for ok in ("planned", "sent", "confirmed", "failed_final", "unknown"):
        conn.execute(
            "INSERT INTO action_journal(idem_key,business_id,tool,args_json,state,updated_at) VALUES (?,?,?,?,?,?)",
            (f"k-{ok}", "b", "t", "{}", ok, "now"),
        )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO action_journal(idem_key,business_id,tool,args_json,state,updated_at) VALUES ('x','b','t','{}','retry','n')"
        )


def test_event_id_unique(tmp_path):
    conn = connect(tmp_path / "p.db", "product")
    conn.execute("INSERT INTO events_seen VALUES ('ev-1','approval.decided','t')")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO events_seen VALUES ('ev-1','approval.decided','t2')")


def test_done_delivery_requires_result(tmp_path):
    conn = connect(tmp_path / "h.db", "harness")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO deliveries(product_id,request_id,payload_sha256,state,received_at) VALUES ('p','r','h','done','t')"
        )
