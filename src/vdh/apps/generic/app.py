"""The generic app: one immutable version = (version, commit, mold with a program). Serves any client.

Per case delivery: read facts (payload, read-only lookups, a model only for free-text facts, re-checked by
type) -> Engine.decide (deterministic) -> act through the Journal. The model never chooses an amount or a
tool: amounts come from the mold's expressions over system facts, tools from the mold's actions.

Exactly-once, as in the Halden reference app: the front door replays a repeated request_id; a case (by
business id) is claimed once and its first decision is stored and returned to any later delivery of the
same case (consistency); every world write has a stable journal key; money is capped per business id
across versions; approvals are recorded before they are requested, decision events are deduplicated by
event id, and approved payments run under a one-worker lease with the keys fixed at request time.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from vdh.apps.generic.engine import Decision, Engine, coerce, parse_dt, pick
from vdh.apps.generic.extract import Extractor
from vdh.apps.refund_desk.app import Holds
from vdh.mold.program import Action, Lookup, fact_inputs, template_refs, validate_program
from vdh.mold.schema import Mold
from vdh.sdk.journal import ActionFailed, CapExceeded, Journal, NeedsReconciliation
from vdh.store.db import transaction, utcnow
from vdh.world.client import Outcome, WorldError, WorldUnavailable

log = logging.getLogger("vdh.generic")

_SCHEMA = [
    "CREATE TABLE IF NOT EXISTS generic_cases (business_id TEXT PRIMARY KEY, request_id TEXT NOT NULL, "
    "state TEXT NOT NULL, version TEXT NOT NULL, result_json TEXT, created_at TEXT NOT NULL, updated_at TEXT)",
    "CREATE TABLE IF NOT EXISTS generic_extractions (cache_key TEXT PRIMARY KEY, values_json TEXT NOT NULL, "
    "created_at TEXT NOT NULL)",
]
_ONE = re.compile(r"^\{([a-z_]+)(?:\.([A-Za-z0-9_.]+))?\}$")
_ANY = re.compile(r"\{([a-z_]+)(?:\.([A-Za-z0-9_.]+))?\}")


class GenericApp:
    PAYMENT_ROUNDS = 4
    PAYMENT_RETRY_S = 10.0
    PAYMENT_LEASE_S = 300.0

    def __init__(self, *, version: str, commit: str, mold: Mold, world: Any, conn: sqlite3.Connection,
                 product_id: str, extractor: Extractor | None, deadline_s: float = 60.0,
                 covers_changes: tuple[str, ...] = (), issue_sink: Any = None) -> None:
        self.version, self.commit, self.mold, self.world, self.conn = version, commit, mold, world, conn
        self.product_id, self.extractor, self.deadline_s = product_id, extractor, deadline_s
        self.engine = Engine(mold)
        self.prog = self.engine.prog
        self.roles = {d.kind: d for d in self.prog.deliveries}
        self.actions: dict[str, Action] = {a.id: a for a in self.prog.actions}
        self._lock = threading.RLock()
        self.journal = Journal(conn, product_id)
        self.holds = Holds(conn, self._lock)
        self.covers_changes = set(covers_changes)  # change orders whose rules this version carries
        self._background: set[asyncio.Task[Any]] = set()
        self.issue_sink = issue_sink  # (key, title, body) -> None: opens one issue per distinct problem
        with self._lock, transaction(conn):
            for s in _SCHEMA:
                conn.execute(s)

    # --- release seams ----------------------------------------------------------------------------------
    def health(self, catalog: dict[str, dict[str, Any]] | None) -> list[str]:
        return validate_program(self.prog, {r.id: r for r in self.mold.rules}, catalog)

    def decide_only(self, facts: dict[str, Any], at: Any) -> Decision:
        """Pure decision for the examiner: no world, no model, no state."""
        typed = {f.name: coerce(f.type, facts.get(f.name), f.values) for f in self.prog.facts if f.name in facts}
        return self.engine.decide(typed, parse_dt(at))

    async def handle(self, request_id: str, kind: str, virtual_now: Any, payload: Any) -> dict[str, Any]:
        payload = payload if isinstance(payload, dict) else {}
        vt = parse_dt(virtual_now) if virtual_now is not None else datetime.now(timezone.utc)
        role = self.roles.get(kind)
        if role is None:
            log.warning("delivery kind not in the mold", extra={"kind": kind, "request_id": request_id})
            self._issue(f"kind:{kind}", f"unhandled delivery kind {kind}",
                        f"v{self.version} received `{kind}` (first: {request_id}); the mold has no role for it. "
                        f"Answered rejected, nothing changed. Payload keys: {sorted(payload)}")
            return {"status": "rejected", "summary": f"kind {kind!r} is not part of this product; nothing changed"}
        if role.role == "acknowledge":
            return {"status": "handled", "summary": f"{kind} noted; nothing to do"}
        if role.role == "approval_decision":
            return await self.on_decision(request_id, payload)
        return await self.on_case(request_id, kind, vt, payload, role.business_id_path)

    def _issue(self, key: str, title: str, body: str) -> None:
        if self.issue_sink is not None:
            try:
                self.issue_sink(key, title, body)
            except Exception:  # noqa: BLE001 - issue tracking must never fail a delivery
                log.exception("could not open an issue", extra={"key": key})

    # --- cases --------------------------------------------------------------------------------------------
    def _bid(self, payload: dict[str, Any], path: str | None) -> str:
        v = pick(payload, path)
        if v is not None and str(v):
            return f"case:{v}"
        return "case:h" + hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()[:24]

    def _case(self, bid: str) -> dict[str, Any] | None:
        with self._lock:
            r = self.conn.execute("SELECT * FROM generic_cases WHERE business_id=?", (bid,)).fetchone()
        return dict(r) if r else None

    def _claim(self, bid: str, request_id: str) -> bool:
        with self._lock, transaction(self.conn):
            cur = self.conn.execute("INSERT OR IGNORE INTO generic_cases(business_id,request_id,state,version,"
                                    "created_at) VALUES (?,?,'processing',?,?)", (bid, request_id, self.version, utcnow()))
            return cur.rowcount == 1

    def _store(self, bid: str, state: str, result: dict[str, Any]) -> dict[str, Any]:
        with self._lock, transaction(self.conn):
            self.conn.execute("UPDATE generic_cases SET state=?, result_json=?, version=?, updated_at=? "
                              "WHERE business_id=?", (state, json.dumps(result, default=str), self.version, utcnow(), bid))
        return result

    async def _facts(self, request_id: str, kind: str, vt: datetime, payload: dict[str, Any]) -> dict[str, Any]:
        """Every fact of the case, in the order the facts need each other, whatever order the mold lists them in:
        payload and message first, then each lookup once its arguments are known, and arithmetic as it becomes
        possible. A lookup with an unknown argument is not called; its facts stay unknown and the engine decides
        (normally: a person)."""
        facts: dict[str, Any] = {}
        for f in self.prog.facts:
            if f.source == "payload":
                facts[f.name] = coerce(f.type, pick(payload, f.path), f.values)
            elif f.source == "virtual_now":
                facts[f.name] = coerce(f.type, vt.isoformat(), f.values)
        wanted = [f for f in self.prog.facts if f.source == "extract"]
        if wanted:
            text_path = self.roles[kind].text_path
            text = pick(payload, text_path) if text_path else None
            raw = await self._extract(text, wanted, request_id) if isinstance(text, str) and text.strip() else {}
            for f in wanted:
                facts[f.name] = coerce(f.type, raw.get(f.name), f.values)
        lookups = {lk.id: lk for lk in self.prog.lookups}
        waiting = [f for f in self.prog.facts if f.name not in facts]
        while ready := [f for f in waiting if all(i in facts for i in fact_inputs(f, lookups))]:
            results: dict[str, Any] = {}
            for lid in dict.fromkeys(f.lookup or "" for f in ready if f.source == "lookup"):
                results[lid] = await self._lookup(lookups[lid], payload, facts)
            for f in ready:
                if f.source == "lookup":
                    facts[f.name] = coerce(f.type, pick(results.get(f.lookup or ""), f.path), f.values)
                else:
                    facts[f.name] = self.engine.derived(f, facts)
            waiting = [f for f in waiting if f.name not in facts]
        return facts

    async def _lookup(self, lk: Lookup, payload: dict[str, Any], facts: dict[str, Any]) -> Any:
        unknown = [f"{k}.{s}" for k, s in template_refs(lk.args)
                   if (facts.get(s or "") if k == "fact" else pick(payload, s)) in (None, "")]
        if unknown:
            log.info("lookup skipped", extra={"lookup": lk.id, "unknown": unknown})
            return None
        try:
            res = await self.world.call(lk.tool, self.render(lk.args, payload=payload, facts=facts),
                                        deadline_s=self.deadline_s / 3)
            return res.data if res.outcome is Outcome.OK else None
        except WorldError as e:
            log.warning("lookup failed", extra={"lookup": lk.id, "error": str(e)[:200]})
            return None

    async def _extract(self, text: str, wanted: list[Any], request_id: str) -> dict[str, Any]:
        spec = json.dumps([f.model_dump(mode="json") for f in wanted], sort_keys=True)
        key = hashlib.sha256((spec + "\x00" + text).encode()).hexdigest()
        with self._lock:
            row = self.conn.execute("SELECT values_json FROM generic_extractions WHERE cache_key=?", (key,)).fetchone()
        if row:
            return json.loads(row["values_json"])  # the same text is read once: same facts, same decision
        if self.extractor is None:
            return {}
        raw = await self.extractor.extract(text, wanted, request_id=request_id)
        if raw:
            with self._lock, transaction(self.conn):
                self.conn.execute("INSERT OR IGNORE INTO generic_extractions(cache_key,values_json,created_at) "
                                  "VALUES (?,?,?)", (key, json.dumps(raw, default=str), utcnow()))
        return raw

    def _case_time(self, facts: dict[str, Any], vt: datetime) -> datetime:
        name = self.prog.case_time_fact
        v = facts.get(name) if name else None
        return parse_dt(v) if v is not None else vt

    async def on_case(self, request_id: str, kind: str, vt: datetime, payload: dict[str, Any],
                      bid_path: str | None, *, from_hold: bool = False) -> dict[str, Any]:
        bid = self._bid(payload, bid_path)
        prior = self._case(bid)
        if prior and prior["state"] != "processing" and prior["result_json"]:
            r = json.loads(prior["result_json"])
            return {**r, "summary": f"{r.get('summary', '')} (same case as {prior['request_id']}; not repeated)"}
        if prior and prior["state"] == "processing" and not from_hold:
            return {"status": "deferred", "summary": "this case is already being handled"}
        hold = self.holds.active()
        if hold and not from_hold and hold["change_order_id"] not in self.covers_changes \
                and vt >= parse_dt(hold["effective_vt"]):
            self.holds.hold(hold["change_order_id"], request_id, kind, vt.isoformat(), payload)
            return {"status": "deferred", "summary": f"held for change order {hold['change_order_id']}; "
                                                      "it will be handled under the new rules"}
        if not from_hold and not self._claim(bid, request_id):
            return {"status": "deferred", "summary": "this case is already being handled"}
        facts = await self._facts(request_id, kind, vt, payload)
        d = self.engine.decide(facts, self._case_time(facts, vt))
        log.info("decision", extra={"request_id": request_id, "business_id": bid, **d.key(), "trace": d.trace})
        return await self._act(request_id, bid, payload, facts, d)

    # --- acting ----------------------------------------------------------------------------------------------
    def render(self, v: Any, *, payload: dict[str, Any], facts: dict[str, Any], amount: Decimal | None = None,
               reply: str = "", bid: str = "", reason: str = "", unit: str = "dollars") -> Any:
        def val(kind: str, sub: str | None) -> Any:
            if kind == "payload":
                return pick(payload, sub)
            if kind == "fact":
                x = facts.get(sub or "")
                return x.isoformat() if hasattr(x, "isoformat") else (str(x) if isinstance(x, Decimal) else x)
            if kind == "amount":
                if amount is None:
                    return None
                return int(amount * 100) if unit == "cents" else float(amount)  # wire format only
            return {"reply": reply, "business_id": bid.removeprefix("case:"), "reason": reason}.get(kind)

        if isinstance(v, str):
            m = _ONE.match(v)
            if m:
                return val(m.group(1), m.group(2))
            return _ANY.sub(lambda mm: "" if (x := val(mm.group(1), mm.group(2))) is None else str(x), v)
        if isinstance(v, dict):
            return {k: self.render(x, payload=payload, facts=facts, amount=amount, reply=reply, bid=bid,
                                   reason=reason, unit=unit) for k, x in v.items()}
        if isinstance(v, list):
            return [self.render(x, payload=payload, facts=facts, amount=amount, reply=reply, bid=bid, reason=reason,
                                unit=unit) for x in v]
        return v

    def _frozen(self, outcome: str, payload: dict[str, Any], facts: dict[str, Any], d: Decision, bid: str,
                reason: str) -> list[dict[str, Any]]:
        out = self.engine.outcomes[outcome]
        reply = self.render(out.reply or "", payload=payload, facts=facts, amount=d.amount, bid=bid, reason=reason)
        steps = []
        for sid in out.steps:
            a = self.actions[sid]
            steps.append({"action": sid, "tool": a.tool, "money": a.money,
                          "message": any(k == "reply" for k, _ in template_refs(a.args)),
                          "args": self.render(a.args, payload=payload, facts=facts, amount=d.amount, reply=reply,
                                              bid=bid, reason=reason, unit=a.amount_unit),
                          "amount": str(d.amount) if a.money and d.amount is not None else None,
                          "cap": str(d.cap) if a.money and d.cap is not None else None})
        return steps

    async def _run_steps(self, bid: str, steps: list[dict[str, Any]], tag: str) -> str:
        """'ok', 'unavailable' (nothing sent; safe to retry), 'failed' (a person must look) or 'incomplete' (the same,
        and money was already sent). Steps after a failed one are not run, so nobody is told that something happened
        when it did not. Only a message to the customer may fail without stopping the case."""
        paid = False
        for s in steps:
            try:
                await self.journal.execute(
                    self.world, s["tool"], s["args"], business_id=bid, action=f"{tag}:{s['action']}",
                    amount=Decimal(s["amount"]) if s["money"] else None,
                    cap_scope=f"{bid}:money" if s["money"] else None,
                    cap=Decimal(s["cap"]) if s["money"] and s["cap"] else None, deadline_s=self.deadline_s / 2)
            except WorldUnavailable:
                return "unavailable"
            except (CapExceeded, NeedsReconciliation, ActionFailed) as e:
                log.error("action not confirmed", extra={"business_id": bid, "action": s["action"], "error": str(e)[:300]})
                self._issue(f"action:{s['action']}:{type(e).__name__}", f"{s['action']} not confirmed ({type(e).__name__})",
                            f"v{self.version}, case {bid}: {str(e)[:300]}. Not re-sent; a person was asked.")
                if s["money"] or not s.get("message"):
                    return "incomplete" if paid else "failed"
            paid = paid or s["money"]
        return "ok"

    async def _escalate(self, bid: str, payload: dict[str, Any], facts: dict[str, Any], why: str) -> None:
        d = Decision(self.prog.escalate_outcome, None, [], escalated=True)
        tag = "esc:" + hashlib.sha256(why.encode()).hexdigest()[:12]
        await self._run_steps(bid, self._frozen(self.prog.escalate_outcome, payload, facts, d, bid, why), tag)

    async def _act(self, request_id: str, bid: str, payload: dict[str, Any], facts: dict[str, Any],
                   d: Decision) -> dict[str, Any]:
        why = d.trace[-1] if d.trace else d.outcome
        base = {"rules": d.rules, "outcome": d.outcome, "row": d.row, "trace": d.trace,
                "amount": None if d.amount is None else str(d.amount)}
        if d.needs_approval and self.prog.approval is not None:
            appr = self.prog.approval
            akey = self.journal.key(bid, "approval")
            frozen = self._frozen(d.outcome, payload, facts, d, bid, why)
            self.journal.record_approval(akey, bid, d.amount or Decimal(0), frozen, requested_vt=None)
            req = self.actions[appr.request_action]
            args = self.render(req.args, payload=payload, facts=facts, amount=d.amount, bid=bid, reason=why,
                               unit=req.amount_unit)
            try:
                done = await self.journal.execute(self.world, req.tool, args, business_id=bid, action="approval:request")
            except (WorldError, NeedsReconciliation, ActionFailed) as e:
                await self._escalate(bid, payload, facts, f"approval could not be requested: {e}")
                return self._store(bid, "done", {**base, "status": "handled",
                                                 "summary": "approval request failed; handed to a person, nothing paid"})
            wid = pick(done.response, appr.approval_id_path)
            if wid is None:
                await self._escalate(bid, payload, facts, "approval requested but no approval id came back")
                return self._store(bid, "done", {**base, "status": "handled", "summary": "approval id missing; person"})
            self.journal.set_world_approval_id(akey, str(wid))
            return self._store(bid, "pending_approval", {**base, "status": "deferred",
                                                         "summary": f"{d.outcome} {d.amount} waits for approval {wid}"})
        steps = self._frozen(d.outcome, payload, facts, d, bid, why)
        res = await self._run_steps(bid, steps, "act")
        if res != "ok":
            sent = f"; {d.amount} WAS already sent, do not send it again" if res == "incomplete" else ""
            await self._escalate(bid, payload, facts, f"{d.outcome} not completed ({res}); nothing more was sent{sent}")
            return self._store(bid, "done", {**base, "status": "handled",
                                             "summary": f"{d.outcome} not completed ({res}); handed to a person"})
        return self._store(bid, "done", {**base, "status": "handled",
                                         "summary": f"{d.outcome}" + (f" {d.amount}" if d.amount else "")})

    # --- approvals -----------------------------------------------------------------------------------------
    async def on_decision(self, request_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        appr = self.prog.approval
        if appr is None:
            return {"status": "rejected", "summary": "this product requests no approvals"}
        event_id = pick(payload, appr.event_id_path) or request_id
        wid, decision = pick(payload, appr.decision_approval_id_path), pick(payload, appr.decision_path)
        if wid is None or decision is None:
            return {"status": "rejected", "summary": "approval event without approval id or decision"}
        dec = str(decision).strip().lower()
        approved = dec in [v.lower() for v in appr.approved_values]
        if not approved and dec not in [v.lower() for v in appr.rejected_values]:
            return {"status": "rejected", "summary": "decision value not recognised; nothing changed"}
        row = self.journal.approval_by_world_id(str(wid))
        if row is None:
            return {"status": "rejected", "summary": f"unknown approval {wid}"}
        akey, bid = row["approval_key"], row["business_id"]
        if self.journal.first_sight(str(event_id), "approval.decided"):
            state = self.journal.decide_approval(akey, approved, str(event_id))
        else:
            state = row["state"]
            if state != "approved":
                return {"status": "handled", "summary": f"event {event_id} already processed; nothing changed"}
        if state in ("conflict", "rejected"):
            await self._escalate(bid, {}, {}, f"approval {wid} {state}; nothing paid")
            self._store(bid, "done", {"status": "handled", "summary": f"approval {state}; handed to a person"})
            return {"status": "handled", "summary": f"approval {state}; handed to a person, nothing paid"}
        if state == "executed":
            return {"status": "handled", "summary": "already paid; nothing changed"}
        return await self._pay(akey)

    async def _pay(self, akey: str, *, background: bool = True) -> dict[str, Any]:
        owner = f"{self.product_id}:v{self.version}:{uuid.uuid4().hex}"
        if not self.journal.payment_claim(akey, owner, self.PAYMENT_LEASE_S):
            return {"status": "deferred", "summary": "approved; another worker is paying it now"}
        try:
            row = self.journal.approval(akey)
            if row is None or row["state"] != "approved" or self.journal.payment_escalated(akey):
                return {"status": "handled", "summary": "not payable (paid, rejected or with a person)"}
            bid = row["business_id"]
            res = await self._run_steps(bid, json.loads(row["frozen_actions_json"]), "act")
            if res == "unavailable":
                n = self.journal.payment_failed(akey, "unavailable")
                if n >= self.PAYMENT_ROUNDS:
                    self.journal.payment_escalate(akey, "unavailable")
                    await self._escalate(bid, {}, {}, f"approved payment not made after {n} tries; pay by hand ({akey})")
                    return {"status": "handled", "summary": "approved; payments unavailable, handed to a person"}
                if background:
                    self._later(akey)
                return {"status": "deferred", "summary": "approved; payment pending (service unavailable), retrying"}
            if res == "incomplete":
                self.journal.mark_executed(akey)
                await self._escalate(bid, {}, {}, f"approved {row['amount']} WAS paid, do not pay it again; a later step "
                                                  "failed and needs a person")
                self._store(bid, "done", {"status": "handled", "summary": f"paid {row['amount']}; a later step went to "
                                                                          "a person"})
                return {"status": "handled", "summary": f"approved; paid {row['amount']}; a later step went to a person"}
            if res != "ok":
                self.journal.payment_escalate(akey, "uncertain or refused")
                await self._escalate(bid, {}, {}, "approved payment uncertain or refused; not re-sent")
                return {"status": "handled", "summary": "money outcome uncertain; handed to a person"}
            self.journal.mark_executed(akey)
            self._store(bid, "done", {"status": "handled", "summary": f"approved and paid {row['amount']}"})
            return {"status": "handled", "summary": f"approved; paid {row['amount']}"}
        finally:
            self.journal.payment_release(akey, owner)

    def _later(self, akey: str) -> None:
        async def again() -> None:
            await asyncio.sleep(self.PAYMENT_RETRY_S)
            await self._pay(akey)
        try:
            t = asyncio.get_running_loop().create_task(again())
        except RuntimeError:
            return
        self._background.add(t)
        t.add_done_callback(self._background.discard)

    async def resume_pending_payments(self) -> list[dict[str, Any]]:
        return [await self._pay(a["approval_key"], background=False) for a in self.journal.approvals_pending_payment()]

    # --- change-order hold ------------------------------------------------------------------------------------
    async def release_held(self, change_order_id: str) -> list[dict[str, Any]]:
        if change_order_id not in self.covers_changes:
            raise RuntimeError(f"version {self.version} does not carry change {change_order_id}")
        out = []
        for h in self.holds.held(change_order_id):
            payload = json.loads(h["payload_json"])
            role = self.roles.get(h["kind"])
            bid = self._bid(payload, role.business_id_path if role else None)
            self._claim(bid, h["request_id"])
            r = await self.on_case(h["request_id"], h["kind"], parse_dt(h["virtual_now"]), payload,
                                   role.business_id_path if role else None, from_hold=True)
            self.holds.mark(h["request_id"], "processed")
            out.append(r)
        self.holds.finish(change_order_id)
        return out

    async def abandon_held(self, change_order_id: str, why: str) -> None:
        for h in self.holds.held(change_order_id):
            payload = json.loads(h["payload_json"])
            role = self.roles.get(h["kind"])
            await self._escalate(self._bid(payload, role.business_id_path if role else None), payload, {}, why)
            self.holds.mark(h["request_id"], "to_person")
        self.holds.finish(change_order_id, "abandoned")

    async def drain(self) -> None:
        if self._background:
            await asyncio.gather(*self._background, return_exceptions=True)
