import asyncio
from decimal import Decimal

from vdh.frontdoor.contract import Deliver
from vdh.store.db import connect
from vdh.traffic.deliver import DeliverService, LiveVersion, NoLiveVersions
from vdh.traffic.delivery_store import DeliveryStore


class FakeDispatcher:
    """MOCK app (L1): records each dispatch; behaviour configurable."""

    def __init__(self, delay=0.0, status="handled", raise_exc=False):
        self.calls = []
        self.delay, self.status, self.raise_exc = delay, status, raise_exc
        self.finished = 0

    def resolve(self, product_id):
        return LiveVersion("1.0.0", "c0ffee")

    async def dispatch(self, live, d):
        self.calls.append(d.request_id)
        await asyncio.sleep(self.delay)
        if self.raise_exc:
            raise RuntimeError("app crashed")
        self.finished += 1
        return {"status": self.status, "summary": f"done {d.request_id}"}


def make(tmp_path, dispatcher, deadline=2.0):
    store = DeliveryStore(connect(tmp_path / "h.db", "harness"))
    return DeliverService(store, dispatcher, deadline_s=deadline, fraction=Decimal("0.75")), store


def dl(rid="r1", payload=None):
    return Deliver(product_id="p", request_id=rid, kind="ticket.created", virtual_now="2026-12-14T09:00:00Z",
                   payload=payload or {"t": 1})


async def test_no_live_version_is_rejected_honestly(tmp_path):
    svc, store = make(tmp_path, NoLiveVersions())
    out = await svc.deliver(dl())
    assert out.status == "rejected" and out.served_by_version == "none"
    assert (await svc.deliver(dl())).status == "rejected"


async def test_handled_records_version_and_repeat_returns_first(tmp_path):
    app = FakeDispatcher()
    svc, store = make(tmp_path, app)
    a = await svc.deliver(dl())
    b = await svc.deliver(dl())
    assert a == b and a.status == "handled" and a.served_by_version == "1.0.0"
    assert app.calls == ["r1"]
    assert store.get("p", "r1")["served_by_commit"] == "c0ffee"


async def test_20_concurrent_duplicates_dispatch_once(tmp_path):
    app = FakeDispatcher(delay=0.2)
    svc, _ = make(tmp_path, app)
    outs = await asyncio.gather(*[svc.deliver(dl()) for _ in range(20)])
    assert app.calls == ["r1"]
    assert {o.status for o in outs} == {"handled"} and len({o.summary for o in outs}) == 1


async def test_slow_app_answers_deferred_within_budget_and_keeps_working(tmp_path):
    app = FakeDispatcher(delay=2.0)
    svc, _ = make(tmp_path, app, deadline=1.0)  # budget 0.75 s
    t0 = asyncio.get_running_loop().time()
    out = await svc.deliver(dl())
    elapsed = asyncio.get_running_loop().time() - t0
    assert out.status == "deferred" and elapsed < 1.0
    # The retry Sim Hours sends gets the same first result, with no second dispatch.
    assert (await svc.deliver(dl())).status == "deferred"
    await svc.drain()
    assert app.finished == 1 and app.calls == ["r1"]


async def test_app_exception_is_deferred_not_dropped(tmp_path):
    svc, _ = make(tmp_path, FakeDispatcher(raise_exc=True))
    out = await svc.deliver(dl())
    assert out.status == "deferred" and out.served_by_version == "1.0.0"


async def test_invalid_app_status_is_not_passed_through(tmp_path):
    svc, _ = make(tmp_path, FakeDispatcher(status="ok"))
    assert (await svc.deliver(dl())).status == "deferred"


async def test_repeat_with_different_payload_returns_first_result(tmp_path):
    app = FakeDispatcher()
    svc, store = make(tmp_path, app)
    a = await svc.deliver(dl(payload={"t": 1}))
    b = await svc.deliver(dl(payload={"t": 2}))
    assert a == b and app.calls == ["r1"] and store.get("p", "r1")["payload_mismatch"] == 1
