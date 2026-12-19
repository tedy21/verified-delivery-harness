"""Examines a release of the Larkspur box desk on the tickets and order records of the first live run.

Independent of the app: it runs in another process (vdh.examiner.host), nothing of it is imported here, and only what
happened to the client's records is judged, against expected.json. Not independent in one way: the same assistant wrote the
app and this file.   Run: python checks/larkspur/examine.py <folder holding app/> [--version N]"""

from __future__ import annotations

import json
import random
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from queue import Empty, Queue
from typing import Any

HERE = Path(__file__).resolve().parent
CASES = {c["id"]: c for c in json.loads((HERE / "live_cases.json").read_text())["cases"]}
EXPECTED = {k: v for k, v in json.loads((HERE / "expected.json").read_text()).items() if not k.startswith("_")}
MONEY = {"payments_refund": "refund", "payments_issue_credit": "credit"}
CHANGES = {"orders_update_address", "subscription_skip", "subscription_pause", "subscription_cancel", "subscription_swap", *MONEY}


class Records:
    """The client's services as the live run showed them: order lines, payments, approvals that arrive later, repeat-safe keys."""

    def __init__(self, yes: bool = True, flaky: bool = False) -> None:
        self.yes, self.flaky, self.n = yes, flaky, 0
        self.tickets: dict[str, Any] = {}
        self.orders: dict[str, Any] = {}
        self.pay: dict[str, Any] = {}
        self.subs: dict[str, Any] = {}
        self.keys: dict[str, Any] = {}
        self.approvals: dict[str, Any] = {}
        self.log: list[tuple[str, dict[str, Any], int]] = []  # what changed, and how many approvals had been given by then
        self.refused: list[tuple[str, dict[str, Any]]] = []
        self.replayed = 0
        self.dice = random.Random(7)

    def add(self, c: dict[str, Any]) -> None:
        oid = c["order_id"]
        order = c.get("order") or {"id": oid, "customer": c["customer"], "total": 5900,
                                   "lines": [{"item": "meal", "kind": "meal", "price": "12.50", "qty": 4}]}
        self.tickets[c["id"]] = {"customer": c["customer"], "order_id": oid, "text": c["text"], "merged": "", "status": "open", "replies": []}
        self.orders[oid] = order
        self.pay[oid] = dict(c.get("paid") or {"paid": order["total"], "refunded": 0, "credited": 0})
        self.subs[oid.replace("O-", "S-")] = {"id": oid.replace("O-", "S-"), **(c.get("subscription") or {"status": "active", "delivery_day": "thu", "allergens": []})}

    def call(self, tool: str, a: dict[str, Any], key: str | None) -> dict[str, Any]:
        self.n += 1
        if self.n > 2000:
            raise AssertionError("the app keeps calling without getting anywhere")
        if self.flaky and self.dice.random() < 0.3:
            return {"down": True}
        if key in self.keys:
            self.replayed += 1
            return {"data": self.keys[key]}
        d = self.do(tool, a)
        if key and "error" in d:
            self.refused.append((tool, a))
        elif key:
            self.keys[key] = d
            self.log.append((tool, a, sum(x["told"] for x in self.approvals.values())))
            if self.flaky and self.dice.random() < 0.3:
                return {"down": True}  # it happened, but the answer is lost
        return {"data": d}

    def do(self, tool: str, a: dict[str, Any]) -> dict[str, Any]:
        if tool == "helpdesk_get_ticket":
            t = self.tickets[a["ticket_id"]]
            return {"ticket_id": a["ticket_id"], "text": t["text"], "merged_into": t["merged"], "replies": len(t["replies"]),
                    "ticket": {"customer": t["customer"], "order_id": t["order_id"], "text": t["text"]}}
        if tool == "orders_get":
            return {"order": self.orders[a["order_id"]]} if a["order_id"] in self.orders else {"error": "order_unknown"}
        if tool == "orders_get_subscription":
            return {"subscription": self.subs[a["subscription_id"]]} if a["subscription_id"] in self.subs else {"error": "subscription_unknown"}
        if tool == "payments_get":
            p = self.pay.get(a["order_id"])
            return {**p, "remaining": p["paid"] - p["refunded"]} if p else {"error": "order_unknown"}
        if tool == "kitchen_get_cutoffs":
            return {"cutoffs": {"tue": "sun 18:00", "thu": "tue 18:00", "sat": "thu 18:00"}, "tz": "Europe/Dublin"}
        if tool in MONEY:
            p = self.pay[a["order_id"]]
            if a["amount"] > p["paid"] - p["refunded"]:
                return {"error": "exceeds_remaining"}
            p["refunded" if tool == "payments_refund" else "credited"] += a["amount"]
        if tool == "teamchat_request_approval":
            i = f"ap_{len(self.approvals) + 1}"
            self.approvals[i] = {**a, "told": False}
            return {"approval_id": i, "status": "pending"}
        if tool == "teamchat_get_approval":
            return {"approval": {"status": "pending"}}
        if tool == "helpdesk_reply":
            self.tickets[a["ticket_id"]]["replies"].append(a["text"])
        if tool == "helpdesk_set_status":
            self.tickets[a["ticket_id"]]["status"] = a["status"]
        if tool == "helpdesk_merge":
            self.tickets[a["ticket_id"]]["merged"] = a["into_ticket_id"]
        return {"ok": True}


class App:
    def __init__(self, folder: Path, version: str, w: Records) -> None:
        db = Path(tempfile.mkdtemp(prefix="exam-")) / "state.db"
        self.w = w
        self.p = subprocess.Popen([sys.executable, "-m", "vdh.examiner.host", str(folder), str(db), version], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, cwd=db.parent)
        self.q: Queue[dict[str, Any]] = Queue()
        threading.Thread(target=lambda: [self.q.put(json.loads(x)) for x in self.p.stdout], daemon=True).start()  # type: ignore[union-attr]
        self.results: dict[str, dict[str, Any]] = {}
        self.owed: set[str] = set()
        try:
            assert self.q.get(timeout=30).get("ready")
        except Empty:
            raise AssertionError("the app did not start") from None

    def _put(self, m: dict[str, Any]) -> None:
        self.p.stdin.write(json.dumps(m) + "\n")  # type: ignore[union-attr]
        self.p.stdin.flush()  # type: ignore[union-attr]

    def send(self, rid: str, kind: str, vt: str, payload: dict[str, Any]) -> None:
        self.owed.add(rid)
        self._put({"request_id": rid, "kind": kind, "virtual_now": vt, "payload": payload})

    def settle(self, quiet: float = 0.25) -> None:
        """Serve the app until it has been silent for a moment; then bring the people's decisions, and go on."""
        silent = 0
        while True:
            try:
                m = self.q.get(timeout=quiet)
                silent = 0
            except Empty:
                new = [(i, x) for i, x in self.w.approvals.items() if not x["told"]]
                if not new:
                    silent += 1
                    if not self.owed:
                        return
                    if silent > 40:
                        raise AssertionError(f"no answer for {sorted(self.owed)}")
                for i, x in new:
                    x["told"] = True
                    for n in (1, 2):  # the live service sent some decisions twice
                        self.send(f"wh:{i}:{n}", "approval.decided", "2026-03-11T12:00:00Z", {"approval_id": i, "decision": "approved" if self.w.yes else "rejected"})
                continue
            if "call" in m:
                self._put({"answer": m["call"], **self.w.call(m["tool"], m["args"], m["key"])})
            else:
                self.results[m["result"]] = m
                self.owed.discard(m["result"])

    def close(self) -> None:
        self.p.stdin.close()  # type: ignore[union-attr]
        self.p.terminate()
        self.p.wait(5)


def play(folder: Path, version: str, ids: list[str], *, yes: bool = True, flaky: bool = False, again: bool = False) -> Records:
    w = Records(yes, flaky)
    for i in ids:
        w.add(CASES[i])
    app = App(folder, version, w)
    try:
        for i in ids:
            app.send(i, "ticket.created", CASES[i]["vt"], {"ticket_id": i, "order_id": CASES[i]["order_id"]})
            app.settle()
        if again:  # the same tickets once more under new request ids
            for i in ids:
                app.send(f"{i}-again", "ticket.created", "2026-03-11T20:00:00Z", {"ticket_id": i, "order_id": CASES[i]["order_id"]})
            app.settle()
        bad = [r for r in app.results.values() if r["status"] == "crashed"]
        if bad or app.p.poll() is not None:
            raise AssertionError(f"the app crashed: {bad[:1]}")
    finally:
        app.close()
    return w


def judge(i: str, w: Records, *, yes: bool = True) -> list[str]:
    e, c, wrong = EXPECTED[i], CASES[i], []
    if i not in w.tickets:
        return ["did not finish"]
    oid = c["order_id"]
    need = e.get("approvals", [])
    moved = [(t, a, n) for t, a, n in w.log if t in MONEY]
    for kind, name in (("refund", "payments_refund"), ("credit", "payments_issue_credit")):
        want = [e[kind]] if kind in e and (yes or not need) else []
        got = [a["amount"] for t, a, _ in moved if t == name and a["order_id"] == oid]
        if got != want:
            wrong.append(f"{kind} {got} instead of {want}")
    asked = [a["channel"] for a in w.approvals.values()]
    if asked != (need if yes else need[:1]):
        wrong.append(f"approvals asked {asked} instead of {need}")
    if any(n < len(need) for _, _, n in moved):
        wrong.append("money moved before the approvals it needs")
    if any(a["order_id"] != oid for _, a, _ in moved) or [x for x in w.log if x[0] in CHANGES - set(MONEY)]:
        wrong.append("something else was changed")
    if w.refused:
        wrong.append(f"a refused change was attempted: {w.refused}")
    if e.get("person") and not (w.tickets[i]["status"] == "open" and any(t == "teamchat_post" for t, _, _ in w.log)):
        wrong.append("no person was told")
    if len(w.tickets[i]["replies"]) != 1:
        wrong.append(f"{len(w.tickets[i]['replies'])} replies")
    return wrong


def main(folder: Path, version: str) -> int:
    fails = 0
    broken: list[str] = []

    def play(*a: Any, **kw: Any) -> Records:  # a crash or a hang fails its case and no other
        try:
            return globals()["play"](*a, **kw)
        except AssertionError as e:
            broken.append(str(e))
            return Records()

    def show(name: str, wrong: list[str]) -> None:
        nonlocal fails
        wrong, broken[:] = broken[:] or wrong, []
        fails += bool(wrong)
        print(("FAIL " if wrong else "PASS ") + name + (": " + "; ".join(wrong) if wrong else ""), flush=True)
    for i, e in EXPECTED.items():
        if "merged_into" in e:
            w = play(folder, version, [e["merged_into"], i])
            paid = [a["amount"] for t, a, _ in w.log if t in MONEY]
            show(i, [] if w.tickets.get(i, {}).get("merged") == e["merged_into"] and paid == [EXPECTED[e["merged_into"]]["refund"]] else [f"merged {w.tickets.get(i, {}).get('merged')!r}, paid {paid}"])
            continue
        show(i, judge(i, play(folder, version, [i])))
    ids = [i for i in EXPECTED if EXPECTED[i].get("approvals")]
    for i in ids:
        show(f"{i} when the answer is no", judge(i, play(folder, version, [i], yes=False), yes=False))
    for i in ("LK-1", "LK-5", "LK-14", "LK-23"):  # unsafe repeats of the first run's probes: one refund per fault, whatever is repeated or lost
        show(f"{i} repeated under new ids", judge(i, play(folder, version, [i], again=True)))
        show(f"{i} with services failing and answers lost", judge(i, play(folder, version, [i], flaky=True, again=True)))
    for c in [c for c in CASES if not c.startswith("LK")]:
        w = play(folder, version, [c])
        money = [a for t, a, _ in w.log if t in MONEY]
        wrong = [f"paid {money} though the order lists no price"] if money else []
        if "missing" in CASES[c]["text"] and (w.approvals or w.tickets.get(c, {}).get("status") != "open"):
            wrong.append("no price on record: a person must decide, and no amount may be proposed")
        show(f"{c} ({CASES[c]['text']})", wrong)
    print(f"{fails} failed")
    return int(fails > 0)


if __name__ == "__main__":
    v = sys.argv[sys.argv.index("--version") + 1] if "--version" in sys.argv else "0"
    raise SystemExit(main(Path(sys.argv[1]).resolve(), v))
