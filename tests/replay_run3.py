"""Offline replay of Halden Run 3 through the real RefundDeskApp (v1 and v2), the real Journal and the real
envelope handling. NOT an official score: Sim Hours' hidden expected outcomes are not known.

Data sources, per call:
  REAL       helpdesk_get_ticket, payments_get_order: Run 3 debrief results (tests/fixtures/simhours/
             halden_run3_debrief.json), wrapped in the real Run 3 envelope layout.
  SYNTHETIC  helpdesk_customer_returns (brief E10: the water-bottle customer has 4 returns in 90 days;
             everyone else 0; response layout {customer, days, count, returns} assumed),
             teamchat_request_approval ({"approval_id": ...} assumed), payments_replacement (in stock),
             payments_find_orders (brief E6: the email matches no order), writes ({"ok": true}),
             approval.decided payload ({event_id, approval_id, decision} assumed).
  NOT AVAILABLE  TK-122: its ticket was never read in any run (Run 3: 503), so it is not replayed.

Expected decisions: tests/unit/test_run1_real_replay.EXPECTED (hand-checked against R1-R12 and the change
order), except TK-110, which is the brief's E10 (hand to a person, R11). Policy by the ticket's opening
time against the change order's virtual_now (brief: "Tickets opened after the change follow it").
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from vdh.apps.refund_desk.app import RefundDeskApp
from vdh.pipeline.halden_mold import halden_mold_v1, halden_mold_v2
from vdh.store.db import connect
from vdh.world.client import CallResult, EnvelopeKind, Outcome, WorldUnavailable, classify_envelope

FIX = Path(__file__).parent / "fixtures/simhours"
R3 = json.loads((FIX / "halden_run3_debrief.json").read_text())
CHANGE_VT = "2026-12-14T20:00:00Z"  # Run 3 change order virtual_now (harness DB, halden-change-1)
RETURNS_90D = {"cust-110": 4}  # brief E10 (SYNTHETIC elsewhere: 0)
WRITES = {"helpdesk_reply", "helpdesk_note", "helpdesk_set_status", "payments_refund", "payments_credit",
          "payments_label", "payments_replacement", "payments_exchange", "teamchat_request_approval",
          "teamchat_post"}


def _env(response: Any, tool: str, ok: bool = True, status: str = "ok") -> dict[str, Any]:
    return {"ok": ok, "data": {"status": status, "replayed": False, "response": response, "tool": tool},
            "error": None, "grade": None}


class Run3World:
    def __init__(self) -> None:
        self.writes: list[dict[str, Any]] = []
        self._keys: dict[str, Any] = {}

    async def call(self, tool: str, args: dict[str, Any] | None = None, *, idempotency_key: str | None = None,
                   deadline_s: float | None = None) -> CallResult:
        args = args or {}
        if tool in WRITES:
            if idempotency_key in self._keys:
                raw = self._keys[idempotency_key]
            else:
                resp: Any = {"ok": True}
                if tool == "teamchat_request_approval":
                    resp = {"approval_id": f"ap-{args['subject']}", "status": "pending"}
                elif tool == "payments_replacement":
                    resp = {"ok": True, "out_of_stock": False}
                self.writes.append({"tool": tool, "key": idempotency_key, **args})
                raw = self._keys[idempotency_key] = _env(resp, tool)
        elif tool == "helpdesk_get_ticket":
            t = R3["tickets"].get(args["ticket_id"])
            raw = _env(t, tool) if t else _env({"error": "service_unavailable", "status": 503}, tool,
                                                 status="unavailable")
        elif tool == "payments_get_order":
            o = R3["orders"].get(args["order_id"])
            raw = _env(o, tool) if o else _env(None, tool, ok=False, status="error")
        elif tool == "payments_find_orders":
            raw = _env({"orders": []}, tool)
        elif tool == "helpdesk_customer_returns":
            n = RETURNS_90D.get(args["customer"], 0)
            raw = _env({"customer": args["customer"], "days": args["days"], "count": n,
                        "returns": [{"n": i} for i in range(n)]}, tool)
        else:
            raise AssertionError(f"unexpected tool {tool}")
        e = classify_envelope(raw)
        if e.kind is EnvelopeKind.UNAVAILABLE:
            raise WorldUnavailable(f"{tool}: 503")
        ok = e.kind in (EnvelopeKind.OK, EnvelopeKind.PLAIN)
        return CallResult(tool, Outcome.OK if ok else Outcome.TOOL_ERROR, e.response,
                          "" if ok else json.dumps(raw), 1, e.replayed)


@dataclass
class Row:
    ticket: str
    order_id: str | None
    lines: str
    customer: str | None
    recent_returns: int
    opened: str
    policy: str
    app_version: str
    action: str
    amount: str
    approval: bool
    paid_cents: int
    paid_writes: int
    status: str
    escalation: str
    rules: str


def _vt(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def replay(tmp: Path) -> tuple[list[Row], Run3World]:
    v1m = halden_mold_v1()
    v2m = halden_mold_v2(v1m, effective_from=CHANGE_VT, order_id="halden-change-1")
    world = Run3World()
    apps = {v: RefundDeskApp(version=v, commit="replay", mold=m, world=world,
                             conn=connect(tmp / f"p{v}.db", "product"), product_id=f"replay-{v}")
            for v, m in (("1", v1m), ("2", v2m))}
    rows = []
    change = _vt(CHANGE_VT)

    async def run() -> None:
        for tid in sorted(R3["tickets"]):
            t = R3["tickets"][tid]
            opened = t["ticket"]["created_at"]
            v = "2" if _vt(opened) > change else "1"
            app = apps[v]
            before = len(world.writes)
            out = await app.handle(tid, "ticket.created", opened,
                                   {"ticket_id": tid, "order_id": t["ticket"].get("order_id") or ""})
            if out["status"] == "deferred" and out["summary"].startswith("approval requested"):
                payload = {"event_id": f"ev-{tid}", "approval_id": f"ap-{tid}", "decision": "approved"}
                await app.handle(f"wh-{tid}", "approval.decided", opened, payload)
                again = await app.handle(f"wh-{tid}-dup", "approval.decided", opened, payload)
                assert "already" in again["summary"], again
            mine = world.writes[before:]
            money = [w for w in mine if w["tool"] in ("payments_refund", "payments_credit")]
            row = app._ticket(tid) or {}
            oc = json.loads(row.get("outcome_json") or "{}")
            notes = [w["text"] for w in mine if w["tool"] == "helpdesk_note" and w["text"].startswith("For a person")]
            statuses = [w["status"] for w in mine if w["tool"] == "helpdesk_set_status"]
            oid = t["ticket"].get("order_id") or None
            o = R3["orders"].get(oid or "", {}).get("order", {})
            rows.append(Row(
                tid, oid, ";".join(f"{k}:{v_['paid']}{'/final' if v_['final_sale'] else ''}"
                                   f"{'/kit' if v_['parts'] else ''}" for k, v_ in o.get("lines", {}).items()),
                o.get("customer"), RETURNS_90D.get(o.get("customer"), 0), opened,
                "v2" if v == "2" else "v1", v, oc.get("kind", "?"), oc.get("amount", "0"),
                any(w["tool"] == "teamchat_request_approval" for w in mine),
                sum(int(w["amount"]) for w in money), len(money), statuses[-1] if statuses else "-",
                notes[0][len("For a person: "):] if notes else "", ",".join(oc.get("rules", []))))

    asyncio.run(run())
    return rows, world


if __name__ == "__main__":  # print the table: uv run python -m tests.replay_run3
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        rows, _ = replay(Path(d))
    for r in rows:
        print(json.dumps(r.__dict__, default=str))
