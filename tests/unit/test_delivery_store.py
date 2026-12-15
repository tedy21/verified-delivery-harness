import asyncio
import multiprocessing as mp
import threading
from pathlib import Path

import pytest

from vdh.store.db import connect
from vdh.traffic.delivery_store import BeginState, DeliveryStore, DeliveryStoreError, payload_sha256

PAYLOAD = {"ticket": {"id": "T-1", "text": "hello"}, "n": 1}


def store(path):
    return DeliveryStore(connect(path, "harness"))


def test_new_then_inflight_then_done(tmp_path):
    s = store(tmp_path / "h.db")
    assert s.begin("p", "r1", PAYLOAD).state is BeginState.NEW
    assert s.begin("p", "r1", PAYLOAD).state is BeginState.IN_FLIGHT
    s.complete("p", "r1", {"status": "handled"}, served_by_version="1.0.0", served_by_commit="abc")
    again = s.begin("p", "r1", PAYLOAD)
    assert again.state is BeginState.DONE
    assert again.result == {"status": "handled"} and again.served_by_version == "1.0.0"
    assert s.get("p", "r1")["attempts"] == 3


def test_first_result_never_overwritten(tmp_path):
    s = store(tmp_path / "h.db")
    s.begin("p", "r1", PAYLOAD)
    s.complete("p", "r1", {"status": "handled", "v": 1}, served_by_version="1", served_by_commit="a")
    stored = s.complete("p", "r1", {"status": "rejected", "v": 2}, served_by_version="2", served_by_commit="b")
    assert stored == {"status": "handled", "v": 1}
    row = s.get("p", "r1")
    assert row["served_by_version"] == "1"


def test_complete_requires_version_and_known_delivery(tmp_path):
    s = store(tmp_path / "h.db")
    s.begin("p", "r1", PAYLOAD)
    with pytest.raises(DeliveryStoreError):
        s.complete("p", "r1", {}, served_by_version="", served_by_commit="a")
    with pytest.raises(DeliveryStoreError):
        s.complete("p", "nope", {}, served_by_version="1", served_by_commit="a")


def test_request_ids_are_scoped_per_product(tmp_path):
    s = store(tmp_path / "h.db")
    assert s.begin("p1", "r1", PAYLOAD).state is BeginState.NEW
    assert s.begin("p2", "r1", PAYLOAD).state is BeginState.NEW


def test_payload_mismatch_flagged_not_acted_on(tmp_path):
    s = store(tmp_path / "h.db")
    s.begin("p", "r1", PAYLOAD)
    r = s.begin("p", "r1", {**PAYLOAD, "n": 2})
    assert r.state is BeginState.IN_FLIGHT and r.payload_mismatch
    assert s.get("p", "r1")["payload_mismatch"] == 1


def test_payload_hash_canonical():
    assert payload_sha256({"a": 1, "b": [1, 2]}) == payload_sha256({"b": [1, 2], "a": 1})


def test_50_concurrent_identical_request_ids_one_new(tmp_path):
    """Checklist 1.7: 50 concurrent identical request_ids give exactly 1 NEW (separate connections)."""
    path = tmp_path / "h.db"
    connect(path, "harness").close()
    results, errors = [], []
    barrier = threading.Barrier(50)

    def worker():
        try:
            s = store(path)
            barrier.wait()
            results.append(s.begin("p", "dup-1", PAYLOAD).state)
        except Exception as e:
            errors.append(e)

    ts = [threading.Thread(target=worker) for _ in range(50)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert errors == []
    assert results.count(BeginState.NEW) == 1
    assert results.count(BeginState.IN_FLIGHT) == 49
    assert store(path).get("p", "dup-1")["attempts"] == 50


def _proc_begin(path: str, q) -> None:
    s = DeliveryStore(connect(Path(path), "harness"))
    q.put(s.begin("p", "dup-proc", PAYLOAD).state.value)


def test_concurrent_processes_one_new(tmp_path):
    path = tmp_path / "h.db"
    connect(path, "harness").close()
    ctx = mp.get_context("spawn")
    q = ctx.Queue()
    ps = [ctx.Process(target=_proc_begin, args=(str(path), q)) for _ in range(12)]
    [p.start() for p in ps]
    [p.join(30) for p in ps]
    states = [q.get(timeout=5) for _ in ps]
    assert states.count("new") == 1 and states.count("in_flight") == 11


async def test_wait_done_returns_other_callers_result(tmp_path):
    path = tmp_path / "h.db"
    s1, s2 = store(path), store(path)
    s1.begin("p", "r1", PAYLOAD)

    async def finish_later():
        await asyncio.sleep(0.1)
        s1.complete("p", "r1", {"status": "deferred"}, served_by_version="1", served_by_commit="a")

    task = asyncio.create_task(finish_later())
    got = await s2.wait_done("p", "r1", timeout_s=2)
    await task
    assert got == {"status": "deferred"}


async def test_wait_done_times_out(tmp_path):
    s = store(tmp_path / "h.db")
    s.begin("p", "r1", PAYLOAD)
    assert await s.wait_done("p", "r1", timeout_s=0.1) is None
