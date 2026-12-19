"""Attempt two rehearsed offline (level L1): both orders through the real harness, the real corrected app and recorded answers.
The client's services are a fake; nothing here shows what the live run will do."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from vdh.config import Settings
from vdh.frontdoor.contract import Deliver, SubmitOrder
from vdh.pipeline.operator import create_operator_front_door
from vdh.world.client import CallResult, Outcome

ROOT = Path(__file__).resolve().parents[2]
QUESTIONS = ROOT / "checks/larkspur/questions.json"


def load(name: str):
    spec = importlib.util.spec_from_file_location(f"larkspur_{name}", ROOT / f"checks/larkspur/{name}.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = m
    spec.loader.exec_module(m)
    return m


kit, ex = load("kit"), load("examine")
pytestmark = pytest.mark.skipif(not kit.CHECKS.exists(), reason="the corrected app is in the local run folder only")
NOW, CHANGE_AT = "2026-03-08T18:00:00Z", "2026-03-10T13:00:02Z"  # two seconds later than in the first run, on purpose


def texts():
    s = kit.MoldStore(kit.FIRST, kit.FIRST)
    return s.load(1).request_text, s.load(3).request_text


def people():
    """What each person really said in the first run, found by question; anything else gets small talk."""
    out = {}
    for x in (kit.FIRST / "conversations/larkspur-order-1.jsonl").read_text().splitlines():
        r = json.loads(x)
        said = kit.reply_of(r["answer"])
        if said.endswith(".") and not kit.SMALL_TALK.search(said) and said not in out.setdefault(r["persona_id"], []):
            out[r["persona_id"]].append(said)
    return out


class World:
    """One client: ask_person, the release calls, and the records of checks/larkspur/examine.py."""
    records = None
    extra = ""
    reported: list = []

    def __init__(self, url: str, token: str) -> None:
        self.token = token

    async def connect(self):
        from types import SimpleNamespace
        self.tools = {t: SimpleNamespace(input_schema={}) for t in NEEDS}
        return self.tools

    async def call(self, tool, args=None, *, idempotency_key=None, **kw):
        if tool == "ask_person":
            who, q = args["persona_id"], args["question"].lower()
            key = {"approv": "€300", "spoiled": "Spoiled", "missing": "Missing", "refund": "Missing", "swap": "Never swap", "threshold": "€300",
                   "cutoff": "packing cutoff", "duplicate": "Merge", "office account": "office-", "complains twice": "Merge"}
            said = next((a for k, v in key.items() if k in q for a in SAID[who] if v in a), "At 09:00: busy.")
            if World.extra and "pay for their boxes" in q:
                said = World.extra
            d = {"ok": True, "data": {"persona_id": who, "reply": said}, "error": None}
            return CallResult(tool, Outcome.TOOL_ERROR, d, json.dumps(d), 1)
        if tool in ("mark_build_complete", "report_change_live"):
            World.reported.append((tool, args))
            return CallResult(tool, Outcome.OK, {"ok": True}, '{"ok": true}', 1)
        d = World.records.call(tool, args or {}, idempotency_key)["data"]
        return CallResult(tool, Outcome.TOOL_ERROR if "error" in d else Outcome.OK, d, json.dumps(d), 1)


SAID = people() if kit.CHECKS.exists() else {}
NEEDS: set[str] = set()
if kit.CHECKS.exists():
    import ast
    tree = ast.parse((kit.FIRST / "app/desk.py").read_text())
    NEEDS = next(ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "NEEDS")


def submit(oid: str, kind: str, text: str, now: str, pid: str | None = None) -> SubmitOrder:
    return SubmitOrder.model_validate({"order_id": oid, "run_id": "run-two", "kind": kind, "product_id": pid, "client_name": "Larkspur Pantry",
                                       "request_text": text, "virtual_now": now, "model_gateway": None,
                                       "world": {"mcp_url": "https://w.invalid/mcp", "factory_token": "f", "app_token": "a", "expires_at": None}})


async def until(f, why, n: int = 1500) -> None:
    for _ in range(n):
        if f():
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"timed out: {why()}")


def test_both_orders_run_through_and_every_known_ticket_comes_out_right(tmp_path):
    home = tmp_path / "home"
    World.reported, World.extra, World.records = [], "", ex.Records()
    s = Settings(_env_file=None, vdh_home=home, vdh_registration_secret="s" * 32, vdh_prepared_questions=QUESTIONS, vdh_deliver_deadline_s=27)
    first, second = texts()

    async def go():
        fd = create_operator_front_door(s, client_factory=World)
        fd.pipeline.poll_s = 0.01
        pid = fd.orders.submit(submit("larkspur-order-1", "new_product", first, NOW)).product_id
        st = lambda o: fd.orders.status(o)  # noqa: E731
        found = home / "products" / pid / "evidence/findings/larkspur-order-1-prepared.json"
        assert kit.first_version(home, kit.order(home, "new_product"), False) is None  # never before the interview is over
        await until(found.exists, lambda: "interview")
        assert await asyncio.to_thread(kit.first_version, home, kit.order(home, "new_product"), False)
        await until(lambda: st("larkspur-order-1").state == "live", lambda: st("larkspur-order-1").note)
        policy = json.loads((next((home / "products" / pid / "releases").glob("v1-*")) / "app/policy.json").read_text())
        assert policy["changes"] == [] and policy["version"] == 1

        async def ticket(i: str) -> None:
            c = ex.CASES[i]
            World.records.add(c)
            d = Deliver(product_id=pid, request_id=i, kind="ticket.created", virtual_now=c["vt"], payload={"ticket_id": i, "order_id": c["order_id"]})
            await fd.runtime.dispatch(fd.runtime.resolve(pid), d)
            for a, x in list(World.records.approvals.items()):
                if not x["told"]:
                    x["told"] = True
                    ev = Deliver(product_id=pid, request_id=f"wh:{a}", kind="approval.decided", virtual_now=c["vt"], payload={"approval_id": a, "decision": "approved"})
                    await fd.runtime.dispatch(fd.runtime.resolve(pid), ev)
                    for b, y in list(World.records.approvals.items()):
                        if not y["told"]:
                            y["told"] = True
                            await fd.runtime.dispatch(fd.runtime.resolve(pid), ev.model_copy(update={"request_id": f"wh:{b}", "payload": {"approval_id": b, "decision": "approved"}}))
        ids = sorted((i for i in ex.EXPECTED), key=lambda i: ex.CASES[i]["vt"])
        before = [i for i in ids if ex.CASES[i]["vt"] < "2026-03-10T13"]
        for i in before:
            await ticket(i)
        fd.orders.submit(submit("larkspur-change-1", "change", second, CHANGE_AT, pid))
        await until(lambda: st("larkspur-change-1").state == "building", lambda: "change")
        early = [i for i in ids if i not in before][0]
        World.records.add(ex.CASES[early])
        held = await fd.runtime.dispatch(fd.runtime.resolve(pid), Deliver(product_id=pid, request_id=early, kind="ticket.created", virtual_now=ex.CASES[early]["vt"],
                                         payload={"ticket_id": early, "order_id": ex.CASES[early]["order_id"]}))
        assert held["status"] == "deferred" and not World.records.tickets[early]["replies"]
        assert await asyncio.to_thread(kit.second_version, home, kit.order(home, "change"))
        await until(lambda: st("larkspur-change-1").state == "live", lambda: st("larkspur-change-1").note)
        for i in ids:
            if i not in before and i != early:
                await ticket(i)
        return pid, early, before, ids
    pid, early, before, ids = asyncio.run(go())
    assert [t for t, _ in World.reported] == ["mark_build_complete", "report_change_live"]
    w, wrong = World.records, {}
    for i in ids:
        e, oid = ex.EXPECTED[i], ex.CASES[i]["order_id"]
        if "merged_into" in e:
            if w.tickets[i]["merged"] != e["merged_into"]:
                wrong[i] = "not merged"
            continue
        got = {k: [a["amount"] for t, a, _ in w.log if t == n and a["order_id"] == oid] for k, n in (("refund", "payments_refund"), ("credit", "payments_issue_credit"))}
        want = {k: [e[k]] if k in e else [] for k in ("refund", "credit")}
        asked = [a["channel"] for a in w.approvals.values() if a["subject"] == i]
        if i == early:
            continue  # its approval, if any, was not answered here
        if got != want or asked != e.get("approvals", []) or (len(w.tickets[i]["replies"]) != 1):
            wrong[i] = (got, want, asked, len(w.tickets[i]["replies"]))
    assert not wrong and len(before) > 5 and len(ids) - len(before) > 5
    repo = home / "products" / pid / "repo"
    assert kit.MoldStore(repo, repo).load(1).rules != kit.MoldStore(repo, repo).load(2).rules
    v1 = kit.MoldStore(repo, repo).load(1)
    assert not [r for r in v1.rules if "From the change" in r.text] and v1.product_id == pid


def prepared(tmp_path, extra: str):
    """The interview alone, with one new answer."""
    from vdh.pipeline.prepared import ask
    World.extra, World.records = extra, ex.Records()
    conv = tmp_path / "c.jsonl"
    res = asyncio.run(ask(World("", ""), json.loads(QUESTIONS.read_text()), order_id="o", conv_path=conv))
    return res, [json.loads(x) for x in conv.read_text().splitlines()]


def test_a_new_answer_or_a_missing_rule_stops_version_one(tmp_path):
    (tmp_path / "a").mkdir(), (tmp_path / "b").mkdir()
    res, conv = prepared(tmp_path / "a", "")
    assert kit.review(res, conv) == []
    res, conv = prepared(tmp_path / "b", "Offices pay by invoice; their refunds become a credit note.")
    assert len(kit.review(res, conv)) == 1 and "credit note" in kit.review(res, conv)[0]
    less = [r for r in conv if "office-" not in r["answer"]]
    from vdh.pipeline.prepared import report
    assert any("not confirmed again: office-orders" in x for x in kit.review(report(json.loads(QUESTIONS.read_text()), less), less))
    assert kit.review({"error": "down"}, []) == ["the interview failed: down"]


def test_another_order_text_is_refused(tmp_path):
    o = {"order_id": "o", "run_id": "r", "pid": "larkspur-x", "state": "building", "now": NOW, "text": "Something else"}
    for f in (lambda: kit.first_version(tmp_path, o, True), lambda: kit.second_version(tmp_path, o)):
        with pytest.raises(kit.Stop):
            f()
    assert not (tmp_path / "products").exists()
