import asyncio
import json
import time

import pytest

from mocks.simhours_driver import sample_order
from vdh.frontdoor.contract import SubmitOrder
from vdh.logs import SECRETS
from vdh.orders.service import OrderError, OrderService
from vdh.store.db import connect


def svc(tmp_path, runner=None):
    return OrderService(connect(tmp_path / "h.db", "harness"), runner=runner)


def test_same_order_id_is_one_order(tmp_path):
    s = svc(tmp_path)
    o = SubmitOrder(**sample_order())
    a, b = s.submit(o), s.submit(o)
    assert a == b and a.accepted
    assert s.conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1
    assert s.conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 1


def test_product_id_deterministic_and_path_safe(tmp_path):
    o = sample_order()
    a = svc(tmp_path / "a").submit(SubmitOrder(**o))
    b = svc(tmp_path / "b").submit(SubmitOrder(**o))
    assert a.product_id == b.product_id
    assert "/" not in a.product_id and a.product_id.startswith("mock-client-")


def test_tokens_never_stored_in_db_and_registered_for_redaction(tmp_path):
    s = svc(tmp_path)
    o = sample_order()
    o["model_gateway"] = {"openai_base_url": "http://gw", "api_key": "gw-key-abcdef", "budget_usd": "5"}
    s.submit(SubmitOrder(**o))
    stored = s.conn.execute("SELECT request_json FROM orders").fetchone()[0]
    for secret in ("mock-factory-token-123", "mock-app-token-456", "gw-key-abcdef"):
        assert secret not in stored
        assert secret in SECRETS.snapshot()
    assert json.loads(stored)["model_gateway"]["openai_base_url"] == "http://gw"
    assert s.secrets.get(o["order_id"])["world"]["app_token"] == "mock-app-token-456"


def test_change_order_rules(tmp_path):
    s = svc(tmp_path)
    assert not s.submit(SubmitOrder(**sample_order("change"))).accepted  # no product_id
    unknown = s.submit(SubmitOrder(**sample_order("change", "nope")))
    assert not unknown.accepted and "unknown product_id" in unknown.message
    first = s.submit(SubmitOrder(**sample_order()))
    ch = s.submit(SubmitOrder(**sample_order("change", first.product_id)))
    assert ch.accepted and ch.product_id == first.product_id


def test_invalid_kind_rejected():
    with pytest.raises(Exception):
        SubmitOrder(**{**sample_order(), "kind": "other"})


def test_unknown_extra_fields_kept(tmp_path):
    s = svc(tmp_path)
    s.submit(SubmitOrder(**{**sample_order(), "new_field": {"x": 1}}))
    assert json.loads(s.conn.execute("SELECT request_json FROM orders").fetchone()[0])["new_field"] == {"x": 1}


def test_status_and_transitions(tmp_path):
    s = svc(tmp_path)
    o = sample_order()
    s.submit(SubmitOrder(**o))
    st = s.status(o["order_id"])
    assert st.state == "queued" and "not implemented" in st.note and st.release is None
    s.set_state(o["order_id"], "discovering", stage="discovery")
    with pytest.raises(OrderError):
        s.set_state(o["order_id"], "live")
    with pytest.raises(OrderError):
        s.status("missing")


async def test_submit_returns_before_slow_pipeline(tmp_path):
    started = asyncio.Event()

    async def slow(order_id):
        started.set()
        await asyncio.sleep(5)

    s = svc(tmp_path, runner=slow)
    t0 = time.monotonic()
    out = s.submit(SubmitOrder(**sample_order()))
    assert out.accepted and time.monotonic() - t0 < 1.0
    await asyncio.wait_for(started.wait(), 1)
    for t in list(s._tasks):
        t.cancel()


async def test_pipeline_crash_marks_failed_not_front_door(tmp_path):
    async def boom(order_id):
        raise RuntimeError("x")

    s = svc(tmp_path, runner=boom)
    o = sample_order()
    s.submit(SubmitOrder(**o))
    await s.drain()
    st = s.status(o["order_id"])
    assert st.state == "failed" and "RuntimeError" in st.note


def test_order_id_reused_by_a_new_run_is_a_new_order(tmp_path):
    """Real Run 2 (16 Dec): Sim Hours sent order_id "halden-order-1" again in a new run. The harness
    returned Run 1's stored answer, kept no new world tokens and built nothing."""
    s = svc(tmp_path)
    o1 = sample_order(); o1["run_id"] = "run-1"
    o2 = json.loads(json.dumps(o1)); o2["run_id"] = "run-2"; o2["world"]["app_token"] = "run2-app-token-789"
    a = s.submit(SubmitOrder(**o1))
    b = s.submit(SubmitOrder(**o2))
    assert a.accepted and b.accepted and a.product_id != b.product_id  # a fresh product for the new run
    assert s.secrets.get(o1["order_id"])["world"]["app_token"] == "run2-app-token-789"  # the new run's world
    ids = {r[0]: r[1] for r in s.conn.execute("SELECT order_id, run_id FROM orders")}
    assert ids == {o1["order_id"]: "run-2", f"{o1['order_id']}@run-1": "run-1"}  # run 1 kept, archived
    assert s.submit(SubmitOrder(**o2)) == b  # a repeat inside run 2 is still one order


async def test_new_run_after_restart_starts_the_pipeline_once(tmp_path):
    """Run 2's real failure end to end: Run 1 recorded, the harness restarts, Run 2 reuses the order id.
    The pipeline must start for Run 2 (exactly once, even if Sim Hours repeats the call), with Run 2's
    credentials, and a repeat of Run 1's call must still get Run 1's stored answer."""
    o1 = sample_order(); o1["run_id"] = "run-1"
    first = svc(tmp_path).submit(SubmitOrder(**o1))  # Run 1, no pipeline (runner None)

    started = []

    async def runner(order_id):
        started.append(order_id)

    s = svc(tmp_path, runner=runner)  # restart: same database, new process
    o2 = json.loads(json.dumps(o1)); o2["run_id"] = "run-2"; o2["world"]["factory_token"] = "run2-factory-tok-1"
    b = s.submit(SubmitOrder(**o2))
    again = s.submit(SubmitOrder(**o2))  # Sim Hours retries the same call
    await s.drain()
    assert b == again and b.accepted and b.product_id != first.product_id
    assert started == [o1["order_id"]]  # the build started once, for Run 2
    assert s.secrets.get(o1["order_id"])["world"]["factory_token"] == "run2-factory-tok-1"
    assert s.status(o1["order_id"]).state == "queued"  # Run 2's order, not Run 1's
    row = s.conn.execute("SELECT run_id FROM orders WHERE order_id=?", (f"{o1['order_id']}@run-1",)).fetchone()
    assert row[0] == "run-1"  # Run 1's evidence kept


def test_change_order_targets_the_new_runs_product(tmp_path):
    s = svc(tmp_path)
    o1 = sample_order(); o1["run_id"] = "run-1"
    p1 = s.submit(SubmitOrder(**o1)).product_id
    o2 = json.loads(json.dumps(o1)); o2["run_id"] = "run-2"
    p2 = s.submit(SubmitOrder(**o2)).product_id
    ch = json.loads(json.dumps(o2)); ch.update(order_id="change-1", kind="change", product_id=p2)
    assert s.submit(SubmitOrder(**ch)).product_id == p2 != p1
    ch3 = json.loads(json.dumps(ch)); ch3["run_id"] = "run-3"; ch3["product_id"] = "never-issued"
    assert not s.submit(SubmitOrder(**ch3)).accepted  # a change for an unknown product is refused


def test_three_runs_archive_without_collisions(tmp_path):
    s = svc(tmp_path)
    base = sample_order()
    pids = set()
    for run in ("r1", "r2", "r3"):
        o = json.loads(json.dumps(base)); o["run_id"] = run
        pids.add(s.submit(SubmitOrder(**o)).product_id)
    ids = sorted(r[0] for r in s.conn.execute("SELECT order_id FROM orders"))
    oid = base["order_id"]
    assert ids == sorted([oid, f"{oid}@r1", f"{oid}@r2"]) and len(pids) == 3


def test_cross_run_isolation_status_and_late_repeats(tmp_path):
    """Run 1 / Run 2 / Run 3 reuse one order id (real, 16 Dec). Each run sees only its own order; a late
    repeat from an earlier run gets that run's first answer and never takes over the newer run's order."""
    s = svc(tmp_path)
    base = sample_order()
    oid = base["order_id"]
    out = {}
    for run in ("run-1", "run-3"):
        o = json.loads(json.dumps(base)); o["run_id"] = run
        out[run] = s.submit(SubmitOrder(**o))
    s.set_state(oid, "discovering", stage="discovery", note="run-3 live")
    # status scoped by run (relay items carry run_id)
    assert s.status(oid, run_id="run-3").note == "run-3 live"
    assert s.status(oid, run_id="run-1").note.startswith("accepted")  # run 1's archived order
    with pytest.raises(OrderError):
        s.status(oid, run_id="run-2")                                 # run 2 has no order: never run 3's
    assert s.status(oid).note == "run-3 live"                         # no run context: the newest (unchanged)
    # a late repeat of run 1's submit_order
    o1 = json.loads(json.dumps(base)); o1["run_id"] = "run-1"
    assert s.submit(SubmitOrder(**o1)) == out["run-1"]
    assert s.status(oid, run_id="run-3").note == "run-3 live"          # run 3 untouched
    ids = {r[0]: r[1] for r in s.conn.execute("SELECT order_id, run_id FROM orders")}
    assert ids == {oid: "run-3", f"{oid}@run-1": "run-1"}             # archive kept for audit
    o3 = json.loads(json.dumps(base)); o3["run_id"] = "run-3"
    assert s.submit(SubmitOrder(**o3)) == out["run-3"]                 # same run: idempotent
