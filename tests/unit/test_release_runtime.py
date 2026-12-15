"""Release runtime (Phase 3): immutable versions, health gate, atomic switch, rollback, no dropped delivery."""

import asyncio

import pytest

from vdh.frontdoor.contract import Deliver
from vdh.ledger.writer import Ledger
from vdh.release.runtime import ReleaseError, Runtime
from vdh.store.db import connect


class FakeApp:
    def __init__(self, version, healthy=True, delay=0.0):
        self.version, self.commit, self.healthy, self.delay = version, f"c{version}" * 8, healthy, delay
        self.served = []

    def health(self, catalog):
        return [] if self.healthy else ["self-test failed"]

    async def handle(self, request_id, kind, vt, payload):
        await asyncio.sleep(self.delay)
        self.served.append(request_id)
        return {"status": "handled", "summary": self.version}


@pytest.fixture
def rt(tmp_path):
    conn = connect(tmp_path / "h.db", "harness")
    conn.execute("INSERT INTO products(product_id, created_at) VALUES ('p', 'x')")
    return Runtime(conn, Ledger(tmp_path / "ledger"))


def d(rid):
    return Deliver(product_id="p", request_id=rid, kind="ticket.created", virtual_now="2026-12-14T09:00:00Z")


def test_versions_are_immutable_and_must_pass_health(rt):
    rt.register("p", FakeApp("1"), order_id="o")
    with pytest.raises(ReleaseError, match="immutable"):
        rt.register("p", FakeApp("1"), order_id="o")
    with pytest.raises(ReleaseError, match="health"):
        rt.promote("p", "1")
    assert rt.resolve("p") is None
    rt.register("p", FakeApp("2", healthy=False), order_id="o")
    assert rt.check_health("p", "2", None) == ["self-test failed"] and rt.state("p", "2") == "failed"
    with pytest.raises(ReleaseError):
        rt.promote("p", "2")


def test_switch_is_atomic_recorded_and_reversible(rt, tmp_path):
    for v in ("1", "2"):
        rt.register("p", FakeApp(v), order_id="o")
        assert rt.check_health("p", v, None) == []
    assert rt.promote("p", "1") is None and rt.resolve("p").version == "1"
    assert rt.promote("p", "2") == "1" and rt.resolve("p").version == "2"
    assert rt.state("p", "1") == "draining"  # kept, not stopped
    assert rt.rollback("p") == "1" and rt.resolve("p").version == "1" and rt.state("p", "2") == "failed"
    lines = (tmp_path / "ledger" / "switches.jsonl").read_text().splitlines()
    assert len(lines) == 3


async def test_delivery_in_flight_during_a_switch_finishes_on_its_version(rt):
    old, new = FakeApp("1", delay=0.2), FakeApp("2")
    for a in (old, new):
        rt.register("p", a, order_id="o")
        rt.check_health("p", a.version, None)
    rt.promote("p", "1")
    live = rt.resolve("p")
    task = asyncio.create_task(rt.dispatch(live, d("r-1")))
    await asyncio.sleep(0.05)
    rt.promote("p", "2")  # switch while r-1 is being served
    r2 = await rt.dispatch(rt.resolve("p"), d("r-2"))
    r1 = await task
    assert (r1["summary"], r2["summary"]) == ("1", "2")
    assert old.served == ["r-1"] and new.served == ["r-2"]
