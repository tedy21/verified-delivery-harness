"""A hand-written product released by the harness (level L1: mock services): checks, refusal, switch, change order, restart."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from vdh.config import Settings
from vdh.frontdoor.contract import Deliver, SubmitOrder
from vdh.pipeline.discovery import Discoverer, Transcript
from vdh.pipeline.operator import create_operator_front_door
from vdh.release.product_repo import ProductRepo
from vdh.world.client import CallResult, EnvelopeKind, Outcome, classify_envelope

DESK = '''
from vdh.apps.refund_desk.app import Holds
import json, threading
class ParcelDesk:
    RULE = "%s"
    def __init__(self, *, version, commit, world, conn, product_id, deadline_s, covers_changes=()):
        self.version, self.commit, self.conn, self.covers_changes = version, commit, conn, set(covers_changes)
        self.holds, self.served = Holds(conn, threading.RLock()), []
    def health(self, catalog): return [] if "t" in catalog else ["no t"]
    async def handle(self, request_id, kind, virtual_now, payload, held=False):
        h = self.holds.active()
        if h and not held and h["change_order_id"] not in self.covers_changes:
            self.holds.hold(h["change_order_id"], request_id, kind, virtual_now, payload)
            return {"status": "deferred", "summary": "held"}
        self.served.append(request_id)
        return {"status": "handled", "summary": self.RULE}
    async def release_held(self, oid):
        rows = self.holds.held(oid); self.holds.finish(oid)
        for r in rows:
            await self.handle(r["request_id"], r["kind"], r["virtual_now"], json.loads(r["payload_json"]), held=True)
            self.holds.mark(r["request_id"], "processed")
        return len(rows)
    async def resume(self): return 0
'''


class Fake:
    calls: list = []

    def __init__(self, url: str, token: str) -> None:
        self.token, self.tools = token, {"t": SimpleNamespace(input_schema={})}

    async def connect(self):
        return self.tools

    async def call(self, tool, args=None, **kw):
        Fake.calls.append((self.token, tool, args))
        return CallResult(tool, Outcome.OK, {"ok": True}, '{"ok": true}', 1)


def order(oid: str, kind: str = "new_product", pid: str | None = None) -> SubmitOrder:
    return SubmitOrder.model_validate({
        "order_id": oid, "run_id": "r1", "kind": kind, "product_id": pid, "client_name": "Acme Boxes", "request_text": "x",
        "virtual_now": "2026-03-08T18:00:00Z", "model_gateway": None,
        "world": {"mcp_url": "https://w.invalid/mcp", "factory_token": "fac", "app_token": "app", "expires_at": None}})


async def until(f, n: int = 400) -> None:
    for _ in range(n):
        if f():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("timed out")


def test_hand_written_versions_are_checked_released_changed_and_restored(tmp_path, monkeypatch):
    Fake.calls = []
    monkeypatch.setenv("VDH_HOME", str(tmp_path / "home"))
    s = Settings(_env_file=None, vdh_home=tmp_path / "home", vdh_registration_secret="s" * 32, vdh_keep_run_secrets=True)

    def release(pid: str, oid: str, v: int, rule: str, ok: bool) -> str:
        repo = ProductRepo(tmp_path / "home" / "products" / pid / "repo", pid)
        repo.init()
        (repo.path / "app").mkdir(exist_ok=True)
        (repo.path / "app" / "__init__.py").write_text("")
        (repo.path / "app" / "desk.py").write_text(DESK % rule)
        sha = repo.commit(f"v{v}", issue="ISSUE-0001", run_id="r1")
        (repo.path / "app" / "desk.py").write_text("raise SystemExit('the working copy must never be what runs')")
        d = tmp_path / "home" / "checks" / pid / f"v{v}"
        d.mkdir(parents=True, exist_ok=True)
        (d / "acceptance.py").write_text("print('1 passed, 0 failed')" if ok else "print('FAIL rule'); raise SystemExit(1)")
        h = tmp_path / "home" / "products" / pid / "handover"
        h.mkdir(exist_ok=True)
        (h / f"{oid}.json").write_text(json.dumps({"version": v, "commit": sha}))
        return sha

    def start():
        fd = create_operator_front_door(s, client_factory=Fake)
        fd.pipeline.poll_s = 0.01
        return fd

    def restart(old):  # a stopped process no longer waits for a version; left running, it would race with the new one
        for task in list(old.orders._tasks):
            task.cancel()
        return start()

    async def send(fd, pid: str, rid: str) -> dict:
        d = Deliver(product_id=pid, request_id=rid, kind="k", virtual_now="2026-03-09T09:00:00Z", payload={})
        return await fd.runtime.dispatch(fd.runtime.resolve(pid), d)

    async def go() -> None:
        fd = start()
        pid = fd.orders.submit(order("o1")).product_id
        state = lambda f, o: f.orders.status(o).state  # noqa: E731
        await until(lambda: state(fd, "o1") == "building")
        release(pid, "o1", 1, "one", ok=False)
        await until(lambda: "FAIL rule" in (fd.orders.status("o1").note or ""))
        assert fd.runtime.resolve(pid) is None and not Fake.calls  # a refused version is neither live nor reported

        fd = restart(fd)  # the process restarts while the order waits
        await fd.pipeline.resume()
        sha1 = release(pid, "o1", 1, "one", ok=True)
        await until(lambda: state(fd, "o1") == "live")
        assert [(t, n, a["release"]["commit_sha"]) for t, n, a in Fake.calls] == [("fac", "mark_build_complete", sha1)]
        assert (await send(fd, pid, "a"))["summary"] == "one"

        fd.orders.submit(order("o2", "change", pid))
        await until(lambda: state(fd, "o2") == "building")
        assert (await send(fd, pid, "b"))["status"] == "deferred"  # kept for the new rules, not lost
        sha2 = release(pid, "o2", 2, "two", ok=True)
        await until(lambda: state(fd, "o2") == "live")
        assert Fake.calls[-1] == ("fac", "report_change_live", {"order_id": "o2", "version": "2", "commit_sha": sha2})
        assert fd.pipeline.apps[pid].served == ["b"] and (await send(fd, pid, "c"))["summary"] == "two"

        # the process stops in the middle of an answer: 18 Dec, such deliveries were never answered
        fd.orders.conn.execute("INSERT INTO deliveries(product_id,request_id,payload_sha256,kind,state,virtual_now,received_at) "
                               "VALUES (?,'cut','h','k','in_flight','2026-03-09T09:00:00Z','2026-03-09T09:00:00Z')", (pid,))
        fd = restart(fd)  # and again after the change
        await fd.pipeline.resume()
        assert not fd.orders.conn.execute("SELECT 1 FROM deliveries WHERE state='in_flight'").fetchall()
        assert (await asyncio.wait_for(send(fd, pid, "cut"), 2))["summary"] == "two"  # offered again: answered now
        assert fd.runtime.resolve(pid).commit == sha2 and (await send(fd, pid, "d"))["summary"] == "two"

        fd.orders.submit(order("o3", "change", pid))
        await until(lambda: state(fd, "o3") == "building")
        assert (await send(fd, pid, "e"))["status"] == "deferred"
        await fd.pipeline._abandon("o3", fd.pipeline.apps[pid])  # nobody delivered a version in time
        assert fd.pipeline.apps[pid].served == ["cut", "d", "e"] and state(fd, "o3") == "failed"
        assert len([c for c in Fake.calls if c[1] == "report_change_live"]) == 1
    asyncio.run(go())


def test_the_real_answer_envelope_counts_as_an_answer(tmp_path):
    """Observed on 18 Dec: ask_person answers {"ok": true, "data": {"persona_id", "reply"}, "error": null}."""
    def res(body: dict) -> CallResult:  # exactly what WorldClient.call makes of such a body
        env = classify_envelope(body)
        assert env.kind is EnvelopeKind.MALFORMED or not body["ok"]
        return CallResult("ask_person", Outcome.TOOL_ERROR, env.response, json.dumps(body), 1)

    class World:
        def __init__(self, body: dict) -> None:
            self.body = body

        async def call(self, tool, args=None, **kw):
            return res(self.body)

    d = Discoverer.__new__(Discoverer)
    d.ledger, d.ask_deadline_s = SimpleNamespace(append=lambda *a: None), 5
    tr = Transcript("o", tmp_path / "c.jsonl")
    good = {"ok": True, "data": {"persona_id": "p", "reply": "yes"}, "error": None, "grade": None}
    for body in (good, {**good, "ok": False, "data": None, "error": {"code": "x"}}):
        asyncio.run(d._ask(World(body), tr, "p", "q?", "", None, None))
    assert tr.items[0]["answer"] == "yes" and tr.items[1]["answer"].startswith("(no answer")
