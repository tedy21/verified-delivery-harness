"""Independent examiner (brief: checks kept from the builders; a second opinion from a different model).

What the examiner reads: the mold's rules (text, params, kind, cited qids), the logged conversation, and the
program's *interface* (fact names, types and allowed values; outcome names). What it never reads: the
builder's decision rows, amount expressions, caps or action templates. So a check states what the client's
people said should happen, not what the builder's program does.

Checks are written to a checks directory outside the product repository (the builders' prompts are built from
the conversation and tool list only and never include it). Each check is run against the candidate version
through `decide_only` (no world, no money); checks that expect money are run twice and must agree. Two
properties are added by code: with no facts at all a case must go to a person, and the same facts twice give
the same decision. Planted bugs (mutants of the candidate's program) are then run against the same checks and
the ones caught are recorded.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import asdict, dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from vdh.apps.generic.engine import Engine
from vdh.apps.generic.extract import parse_json_object
from vdh.models.gateway import ModelGateway
from vdh.mold.program import MONEY_KINDS, Cond, Program
from vdh.mold.schema import Mold
from vdh.release.gate import CheckResult

log = logging.getLogger("vdh.examiner")
CHECKABLE = MONEY_KINDS | {"handoff", "identification", "other"}
FLIP = {"lt": "ge", "ge": "lt", "gt": "le", "le": "gt", "eq": "ne", "ne": "eq", "is_true": "is_false",
        "is_false": "is_true", "in": "not_in", "not_in": "in", "present": "absent", "absent": "present"}

SYSTEM = (
    "You are an independent examiner. From a client's business rules and the conversation they came from, write "
    "test cases for a decision app. You do not see the app's logic. For every rule write cases on both sides of "
    "each boundary (at, just below, just above), a case with information missing, and for money rules the exact "
    "expected amount when the rules fix it. Facts use only the fact names given; dates YYYY-MM-DD, money as "
    "strings. Output JSON only: {\"checks\": [{\"id\", \"rule_ids\": [...], \"facts\": {...}, \"case_time\": ISO, "
    "\"expect\": {\"outcome_in\": [outcome names] , \"amount\": \"x.xx\"|null, \"max_amount\": \"x.xx\"|null, "
    "\"needs_approval\": true|false|null}, \"why\": text}]}")


@dataclass
class Check:
    id: str
    rule_ids: list[str]
    facts: dict[str, Any]
    case_time: str
    expect: dict[str, Any]
    why: str = ""
    origin: str = "examiner-model"

    @property
    def money(self) -> bool:
        e = self.expect
        return bool(e.get("amount") or e.get("max_amount") or e.get("needs_approval"))


def interface(mold: Mold) -> dict[str, Any]:
    """What the examiner may know about the candidate: names and types, never its logic."""
    p = mold.program
    assert p is not None
    return {"facts": [{"name": f.name, "type": f.type, "values": f.values, "meaning": f.description,
                       "source": f.source} for f in p.facts if f.source != "derived"],
            "outcomes": [{"name": o.name, "escalate": o.escalate} for o in p.outcomes],
            "escalate_outcome": p.escalate_outcome}


def rules_view(mold: Mold) -> list[dict[str, Any]]:
    return [{"id": r.id, "kind": r.kind, "text": r.text, "params": {k: v.value for k, v in r.params.items()},
             "effective_from": r.effective_from, "supersedes": r.supersedes, "source_qids": r.source_qids,
             "default": r.default} for r in mold.rules]


def evaluate(engine: Engine, chk: Check) -> tuple[bool, dict[str, Any]]:
    from vdh.apps.generic.engine import coerce, parse_dt
    typed = {f.name: coerce(f.type, chk.facts.get(f.name), f.values) for f in engine.prog.facts if f.name in chk.facts}
    d = engine.decide(typed, parse_dt(chk.case_time))
    e, ok = chk.expect, True
    if e.get("outcome_in") and d.outcome not in e["outcome_in"]:
        ok = False
    if e.get("amount") is not None and (d.amount is None or d.amount != Decimal(str(e["amount"]))):
        ok = False
    if e.get("max_amount") is not None and d.amount is not None and d.amount > Decimal(str(e["max_amount"])):
        ok = False
    if e.get("needs_approval") is not None and bool(d.needs_approval) != bool(e["needs_approval"]):
        ok = False
    return ok, d.key() | {"escalated": d.escalated}


class Examiner:
    def __init__(self, gateway: ModelGateway | None, *, provider: str, model: str, checks_dir: Path) -> None:
        self.gw, self.provider, self.model, self.dir = gateway, provider, model, Path(checks_dir)

    # --- writing checks ---------------------------------------------------------------------------------
    def _ask(self, mold: Mold, transcript_text: str, sim_run_id: str | None, missing: list[str]) -> list[Check]:
        assert self.gw is not None
        user = (f"Rules:\n{json.dumps(rules_view(mold), default=str)}\n\nApp interface:\n"
                f"{json.dumps(interface(mold))}\n\nConversation:\n{transcript_text[:20000]}")
        if missing:
            user += f"\n\nWrite checks for these rules too, which have none yet: {missing}"
        r = self.gw.complete(provider=self.provider, model=self.model, system=SYSTEM, user=user,  # type: ignore[arg-type]
                             max_tokens=8000, sim_run_id=sim_run_id)
        out = []
        for i, c in enumerate(parse_json_object(r.text).get("checks", [])):
            if isinstance(c, dict) and isinstance(c.get("facts"), dict) and isinstance(c.get("expect"), dict):
                out.append(Check(id=str(c.get("id") or f"x{i}"), rule_ids=[str(x) for x in c.get("rule_ids", [])],
                                 facts=c["facts"], case_time=str(c.get("case_time") or ""), expect=c["expect"],
                                 why=str(c.get("why", ""))[:300]))
        return out

    async def write_checks(self, mold: Mold, transcript_text: str, *, sim_run_id: str | None,
                           default_time: str) -> list[Check]:
        checks: list[Check] = []
        if self.gw is not None:
            checks = await asyncio.to_thread(self._ask, mold, transcript_text, sim_run_id, [])
            missing = sorted(self.required_rules(mold) - {r for c in checks for r in c.rule_ids})
            if missing:  # one more pass for rules left without a check
                checks += await asyncio.to_thread(self._ask, mold, transcript_text, sim_run_id, missing)
        for c in checks:
            c.case_time = c.case_time or default_time
        # properties written by code, from the interface only
        p = mold.program
        assert p is not None
        checks.append(Check("prop-no-facts", sorted(self.required_rules(mold)), {}, default_time,
                            {"outcome_in": [p.escalate_outcome]}, "with nothing known, a person decides", "property"))
        self._save(mold, checks)
        return checks

    def required_rules(self, mold: Mold) -> set[str]:
        return {r.id for r in mold.rules if r.kind in CHECKABLE}

    def _save(self, mold: Mold, checks: list[Check]) -> Path:
        d = self.dir / mold.product_id / f"v{mold.version}"
        d.mkdir(parents=True, exist_ok=True)
        p = d / "checks.json"
        p.write_text(json.dumps([asdict(c) for c in checks], indent=1, default=str))
        return p

    # --- running ------------------------------------------------------------------------------------------
    def run(self, candidate: Any, mold: Mold, checks: list[Check], money_runs: int = 2) -> list[CheckResult]:
        engine: Engine = candidate.engine
        results, record = [], []
        for c in checks:
            n = money_runs if c.money else 1
            outs = [evaluate(engine, c) for _ in range(n)]
            runs = tuple(ok for ok, _ in outs)
            if len({json.dumps(a, sort_keys=True, default=str) for _, a in outs}) > 1:
                runs = runs + (False,)  # same facts, different decision: inconsistent
            results.append(CheckResult(c.id, tuple(c.rule_ids), runs, money_moving=c.money))
            record.append({**asdict(c), "actual": outs[0][1], "runs": list(runs), "passed": all(runs)})
        d = self.dir / mold.product_id / f"v{mold.version}"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"results-{getattr(candidate, 'commit', 'x')[:12]}.json").write_text(json.dumps(record, indent=1, default=str))
        return results

    def mutants(self, mold: Mold) -> list[tuple[str, Mold]]:
        """Planted bugs: each row dropped, each row's first condition flipped, amounts +10%, approval limit x10."""
        p = mold.program
        assert p is not None
        out: list[tuple[str, Mold]] = []

        def with_prog(**kw: Any) -> Mold:
            return mold.model_copy(update={"program": p.model_copy(update=kw)})
        for i, r in enumerate(p.rules):
            out.append((f"drop-row:{r.id}", with_prog(rules=[x for j, x in enumerate(p.rules) if j != i])))
            if r.when:
                c0 = r.when[0]
                flipped = r.model_copy(update={"when": [Cond(fact=c0.fact, op=FLIP[c0.op], value=c0.value), *r.when[1:]]})
                out.append((f"flip-cond:{r.id}", with_prog(rules=[flipped if j == i else x for j, x in enumerate(p.rules)])))
            if r.amount is not None:
                from vdh.mold.program import Expr
                more = r.model_copy(update={"amount": Expr(op="mul", args=[r.amount, "1.1"])})
                out.append((f"amount+10%:{r.id}", with_prog(rules=[more if j == i else x for j, x in enumerate(p.rules)])))
        if p.approval is not None:
            from vdh.mold.program import Expr
            out.append(("approval-limit-x10", with_prog(approval=p.approval.model_copy(
                update={"limit": Expr(op="mul", args=[p.approval.limit, "10"])}))))
        return out

    def mutation_report(self, mold: Mold, checks: list[Check]) -> dict[str, Any]:
        caught, survived = [], []
        for name, m in self.mutants(mold):
            eng = Engine(m)
            killed = any(not evaluate(eng, c)[0] for c in checks)
            (caught if killed else survived).append(name)
        rep = {"product_id": mold.product_id, "version": mold.version, "mutants": len(caught) + len(survived),
               "caught": caught, "survived": survived}
        d = self.dir / mold.product_id / f"v{mold.version}"
        d.mkdir(parents=True, exist_ok=True)
        (d / "mutations.json").write_text(json.dumps(rep, indent=1))
        return rep


def program_of(mold: Mold) -> Program:
    assert mold.program is not None
    return mold.program
