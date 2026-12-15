"""Checklist 1.8: crash tests with real process kills (SIGKILL), not simulated exceptions.

What these prove: a row committed before a SIGKILL survives it; an in-flight delivery left by a
crashed process is recovered on restart; a ledger record acknowledged before a SIGKILL survives it.
What they cannot prove: survival of an OS crash or power loss. For that we rely on
synchronous=FULL (asserted in tests/unit/test_db.py) and fsync per ledger line; no test here
claims to simulate power loss.
"""

import os
import signal
import subprocess
import sys
import textwrap
import time

from vdh.ledger.writer import Ledger
from vdh.store.db import connect
from vdh.traffic.delivery_store import BeginState, DeliveryStore

PY = sys.executable


def run_and_kill_after(code: str, ack_target: int, timeout: float = 30) -> list[str]:
    """Run code in a child that prints one ack line per durable write; SIGKILL it after ack_target acks."""
    p = subprocess.Popen([PY, "-c", textwrap.dedent(code)], stdout=subprocess.PIPE, text=True)
    acks: list[str] = []
    deadline = time.monotonic() + timeout
    try:
        while len(acks) < ack_target:
            line = p.stdout.readline()
            if not line:
                break
            acks.append(line.strip())
            assert time.monotonic() < deadline, "child too slow"
        os.kill(p.pid, signal.SIGKILL)
    finally:
        p.wait(10)
    assert p.returncode == -signal.SIGKILL, f"child was not killed (rc={p.returncode})"
    return acks


def test_inflight_delivery_recovered_after_kill(tmp_path):
    db = tmp_path / "h.db"
    acks = run_and_kill_after(
        f"""
        import time
        from vdh.store.db import connect
        from vdh.traffic.delivery_store import DeliveryStore
        s = DeliveryStore(connect({str(db)!r}, "harness"))
        s.begin("p", "r-done", {{"x": 1}})
        s.complete("p", "r-done", {{"status": "handled"}}, served_by_version="1", served_by_commit="a")
        s.begin("p", "r-crash", {{"x": 2}})
        print("begun", flush=True)
        time.sleep(60)   # dispatching... killed here
        """,
        ack_target=1,
    )
    assert acks == ["begun"]
    s = DeliveryStore(connect(db, "harness"))  # "restart"
    stuck = s.recover_in_flight()
    assert [r["request_id"] for r in stuck] == ["r-crash"]
    # A retry of the crashed request is not a NEW dispatch, and the finished one keeps its result.
    assert s.begin("p", "r-crash", {"x": 2}).state is BeginState.IN_FLIGHT
    assert s.begin("p", "r-done", {"x": 1}).result == {"status": "handled"}


def test_committed_rows_survive_sigkill_mid_stream(tmp_path):
    db = tmp_path / "h.db"
    acks = run_and_kill_after(
        f"""
        from vdh.store.db import connect
        from vdh.traffic.delivery_store import DeliveryStore
        s = DeliveryStore(connect({str(db)!r}, "harness"))
        i = 0
        while True:
            rid = f"r-{{i}}"
            s.begin("p", rid, {{"i": i}})                     # committed when begin() returns
            print(rid, flush=True)
            i += 1
        """,
        ack_target=200,
    )
    conn = connect(db, "harness")
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    have = {r[0] for r in conn.execute("SELECT request_id FROM deliveries")}
    missing = [a for a in acks if a not in have]
    assert missing == [], f"acknowledged rows lost: {missing[:5]}"


def test_acknowledged_ledger_lines_survive_sigkill(tmp_path):
    acks = run_and_kill_after(
        f"""
        from vdh.ledger.writer import Ledger
        led = Ledger({str(tmp_path)!r})
        i = 0
        while True:
            led.append("model_calls", dict(id=f"mc-{{i}}", model="m", ok=True, cost_usd="0.0001"))
            print(f"mc-{{i}}", flush=True)
            i += 1
        """,
        ack_target=200,
    )
    res = Ledger(tmp_path).read("model_calls")
    ids = {r.id for r in res.records}
    assert [a for a in acks if a not in ids] == []
    # A torn final line is possible after SIGKILL; it must be reported, and the next append must still work.
    Ledger(tmp_path).append("model_calls", dict(id="mc-after", model="m", ok=True))
    assert "mc-after" in {r.id for r in Ledger(tmp_path).read("model_calls").records}
