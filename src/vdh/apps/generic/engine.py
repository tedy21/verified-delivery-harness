"""Deterministic decision engine for the generic app. No I/O, no model, no clock: the same facts, mold and
case time always give the same Decision (consistency axis). Anything it cannot decide safely escalates.

Rule versions: a mold rule is active for a case when its effective_from is not after the case time and no
active rule supersedes it. A row runs only when every mold rule it implements is active, so a change order
applies by case time and earlier cases keep the earlier rule.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from vdh.mold.program import Cond, Expr, Fact, Program, fact_inputs
from vdh.mold.schema import Mold

CENT = Decimal("0.01")


class Undecidable(Exception):
    pass


def parse_dt(v: Any) -> datetime:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    if isinstance(v, date):
        return datetime(v.year, v.month, v.day, tzinfo=timezone.utc)
    s = str(v).strip().replace("Z", "+00:00")
    d = datetime.fromisoformat(s) if "T" in s or " " in s else datetime.fromisoformat(s[:10])
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def coerce(t: str, raw: Any, values: list[str] | None = None) -> Any:
    """A typed value, or None when the raw value is missing or does not fit (never a guess)."""
    if raw is None or raw == "":
        return None
    try:
        if t in ("money", "decimal"):
            if isinstance(raw, bool):
                return None
            d = Decimal(str(raw))
            return d if d.is_finite() else None
        if t == "int":
            if isinstance(raw, bool):
                return None
            d = Decimal(str(raw))
            return int(d) if d == int(d) else None
        if t == "bool":
            if isinstance(raw, bool):
                return raw
            s = str(raw).strip().lower()
            return True if s in ("true", "yes", "1") else False if s in ("false", "no", "0") else None
        if t == "date":
            return parse_dt(raw).date()
        if t == "datetime":
            return parse_dt(raw)
        if t == "enum":
            s = str(raw).strip()
            return s if s in (values or []) else None
        return str(raw)
    except (InvalidOperation, ValueError, TypeError, OverflowError):
        return None


def pick(obj: Any, path: str | None) -> Any:
    if path is None:
        return None
    cur = obj
    for part in path.split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return None
    return cur


@dataclass
class Decision:
    outcome: str
    row: str | None
    rules: list[str]
    amount: Decimal | None = None
    needs_approval: bool = False
    escalated: bool = False
    cap: Decimal | None = None
    trace: list[str] = field(default_factory=list)

    def key(self) -> dict[str, Any]:
        """What must be identical when the same case is decided again."""
        return {"outcome": self.outcome, "row": self.row, "amount": None if self.amount is None else str(self.amount),
                "needs_approval": self.needs_approval}


class Engine:
    def __init__(self, mold: Mold) -> None:
        if mold.program is None:
            raise ValueError("the generic engine needs a mold with a program")
        self.mold = mold
        self.prog: Program = mold.program
        self.facts: dict[str, Fact] = {f.name: f for f in self.prog.facts}
        self.rules = {r.id: r for r in mold.rules}
        self.outcomes = {o.name: o for o in self.prog.outcomes}
        self.actions = {a.id: a for a in self.prog.actions}

    # --- values ---------------------------------------------------------------------------------------
    def param(self, ref: str) -> Any:
        rid, _, name = ref.partition(".")
        p = self.rules[rid].params[name]
        return Decimal(p.value) if p.type in ("money", "decimal", "percent") else p.value

    def ref(self, r: str, facts: dict[str, Any]) -> Any:
        if r.startswith("fact:"):
            v = facts.get(r[5:])
            if v is None:
                raise Undecidable(f"fact {r[5:]} is unknown")
            return v
        if r.startswith("param:"):
            return self.param(r[6:])
        return Decimal(r)

    def calc(self, e: Expr | str, facts: dict[str, Any]) -> Any:
        if isinstance(e, str):
            return self.ref(e, facts)
        vals = [self.calc(a, facts) for a in e.args]
        if e.op == "ref":
            return vals[0]
        if e.op == "days_between":
            a, b = (v.date() if isinstance(v, datetime) else v for v in vals[:2])
            return Decimal((b - a).days)
        nums = [Decimal(v) if isinstance(v, (int, Decimal)) else _not_num(v) for v in vals]
        if e.op == "add":
            return sum(nums, Decimal(0))
        if e.op == "sub":
            return nums[0] - sum(nums[1:], Decimal(0))
        if e.op == "mul":
            out = Decimal(1)
            for n in nums:
                out *= n
            return out
        if e.op == "pct":
            return nums[0] * nums[1] / Decimal(100)
        if e.op == "min":
            return min(nums)
        return max(nums)

    def derived(self, f: Fact, facts: dict[str, Any]) -> Any:
        try:
            return coerce(f.type, self.calc(f.expr, facts), f.values) if f.expr is not None else None
        except Undecidable:
            return None

    def derive(self, facts: dict[str, Any]) -> dict[str, Any]:
        """Facts plus the derived ones, computed in the order they need each other."""
        out = {k: v for k, v in facts.items() if self.facts.get(k) is None or self.facts[k].source != "derived"}
        waiting = [f for f in self.prog.facts if f.source == "derived"]
        later = {f.name for f in waiting}
        while ready := [f for f in waiting if not later & set(fact_inputs(f, {}))]:
            for f in ready:
                out[f.name] = self.derived(f, out)
            later -= {f.name for f in ready}
            waiting = [f for f in waiting if f.name in later]
        return out

    # --- versions -------------------------------------------------------------------------------------
    def active_rules(self, at: datetime) -> set[str]:
        started = {rid for rid, r in self.rules.items() if r.effective_from is None or parse_dt(r.effective_from) <= at}
        superseded = {self.rules[rid].supersedes for rid in started if self.rules[rid].supersedes}
        return started - superseded

    # --- decide ---------------------------------------------------------------------------------------
    def _cond(self, c: Cond, facts: dict[str, Any]) -> bool:
        v = facts.get(c.fact)
        if c.op == "present":
            return v is not None
        if c.op == "absent":
            return v is None
        if v is None:
            raise Undecidable(f"fact {c.fact} is unknown")
        if c.op == "is_true":
            return v is True
        if c.op == "is_false":
            return v is False
        f = self.facts[c.fact]
        if isinstance(c.value, dict):
            other = self.param(str(c.value["param"])) if "param" in c.value else facts.get(c.value.get("fact"))
            if other is None:
                raise Undecidable(f"comparison value for {c.fact} is unknown")
            other = coerce(f.type, other, f.values) if not isinstance(other, (Decimal, date)) else other
        elif c.op in ("in", "not_in"):
            other = [coerce(f.type, x, f.values) for x in (c.value or [])]
        else:
            other = coerce(f.type, c.value, f.values)
        if c.op in ("in", "not_in"):
            return (v in other) == (c.op == "in")
        if other is None:
            raise Undecidable(f"comparison value for {c.fact} does not fit its type")
        if isinstance(v, datetime) and isinstance(other, date) and not isinstance(other, datetime):
            v = v.date()
        try:
            return {"eq": v == other, "ne": v != other, "lt": v < other, "le": v <= other, "gt": v > other,
                    "ge": v >= other}[c.op]
        except TypeError as e:
            raise Undecidable(f"cannot compare {c.fact}") from e

    def escalate(self, why: str, trace: list[str]) -> Decision:
        return Decision(self.prog.escalate_outcome, None, [], escalated=True, trace=[*trace, why])

    def decide(self, facts: dict[str, Any], at: datetime) -> Decision:
        facts = self.derive(facts)
        active = self.active_rules(at)
        trace: list[str] = [f"active rules: {', '.join(sorted(active))}"]
        for row in sorted(self.prog.rules, key=lambda r: (r.priority, r.id)):
            if not set(row.implements) <= active:
                continue
            try:
                if not all(self._cond(c, facts) for c in row.when):
                    continue
            except Undecidable as e:
                return self.escalate(f"row {row.id} ({', '.join(row.implements)}): {e}", trace)
            out = self.outcomes[row.outcome]
            d = Decision(row.outcome, row.id, list(row.implements), escalated=out.escalate,
                         trace=[*trace, f"row {row.id} matched -> {row.outcome}"])
            if out.money_action is None:
                return d
            try:
                return self._money(d, row.amount, out.money_action, facts)
            except Undecidable as e:
                return self.escalate(f"row {row.id}: amount not computable: {e}", trace)
        return self.escalate("no rule covers this case", trace)

    def _money(self, d: Decision, amount: Expr | None, action_id: str, facts: dict[str, Any]) -> Decision:
        assert amount is not None
        rounding = self.mold.rounding
        a = Decimal(self.calc(amount, facts)).quantize(CENT, rounding=rounding.mode if rounding else ROUND_HALF_UP)
        if a <= 0:
            return self.escalate(f"row {d.row}: amount {a} is not positive; nothing to pay", d.trace)
        act = self.actions[action_id]
        cap = Decimal(self.calc(act.cap, facts)) if act.cap is not None else None
        if cap is None or a > cap:
            return self.escalate(f"row {d.row}: amount {a} exceeds cap {cap}", d.trace)
        d.amount, d.cap = a, cap
        appr = self.prog.approval
        if appr is not None:
            limit = Decimal(self.calc(appr.limit, facts))
            d.needs_approval = a > limit
            d.trace.append(f"amount {a}, cap {cap}, approval limit {limit}: "
                           f"{'needs approval' if d.needs_approval else 'within limit'}")
        return d


def _not_num(v: Any) -> Decimal:
    raise Undecidable(f"{v!r} is not a number")
