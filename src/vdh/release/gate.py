"""Release gate (Final 3 "Checks and gate"): no version is released without a passing, recorded decision.

The gate does not run checks; it judges the examiner's results against the mold's rules:
  - every rule in the mold has at least one check (else: blocked, rule listed as uncovered);
  - every check passed on every run;
  - the commit holds no copy of the checks, and (when asked for) the app was made in a recorded builder session;
  - every money-moving check ran at least `money_runs` times (rubric: "money-moving checks run more than once").
Each decision is appended to the `gate_decisions` ledger before it is returned, and `require_pass` is what
a release path calls: it raises unless the decision id it is given passed for that exact version and commit.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from vdh.ledger.schemas import GateDecision
from vdh.ledger.writer import Ledger


class GateRefused(Exception):
    pass


@dataclass(frozen=True)
class CheckResult:
    check_id: str
    rule_ids: tuple[str, ...]
    runs: tuple[bool, ...]  # one bool per execution
    money_moving: bool = False

    @property
    def passed(self) -> bool:
        return bool(self.runs) and all(self.runs)


@dataclass
class Gate:
    ledger: Ledger
    money_runs: int = 2
    _issued: dict[str, GateDecision] = field(default_factory=dict)

    def decide(self, *, product_id: str, version: str, commit: str, sim_run_id: str | None, rules: list[str],
               results: list[CheckResult], examiner_model: str | None = None,
               builder_model: str | None = None, checks_in_product: list[str] | None = None,
               builder_session: str | None = None, require_session: bool = False) -> GateDecision:
        reasons: list[str] = []
        covered = {r for c in results for r in c.rule_ids}
        uncovered = sorted(set(rules) - covered)
        failed = sorted(c.check_id for c in results if not c.passed)
        thin = sorted(c.check_id for c in results if c.money_moving and len(c.runs) < self.money_runs)
        if not rules:
            reasons.append("the mold has no rules to check")
        if not results:
            reasons.append("no checks were run")
        if uncovered:
            reasons.append(f"rules with no check: {', '.join(uncovered)}")
        if failed:
            reasons.append(f"failed checks: {', '.join(failed)}")
        if thin:
            reasons.append(f"money-moving checks run fewer than {self.money_runs} times: {', '.join(thin)}")
        if checks_in_product:
            reasons.append(f"the builder can read the checks, the commit holds them: {', '.join(checks_in_product)}")
        if require_session and not builder_session:
            reasons.append("no sandboxed builder session left this app behind")
        rec = self.ledger.append("gate_decisions", {
            "gate_id": f"gate-{uuid.uuid4().hex[:12]}", "product_id": product_id, "version": version,
            "commit": commit, "sim_run_id": sim_run_id, "passed": not reasons, "reasons": reasons,
            "rules": sorted(rules), "uncovered_rules": uncovered, "checks_run": sum(len(c.runs) for c in results),
            "checks_failed": failed, "examiner_model": examiner_model, "builder_model": builder_model,
            "checks_in_product": checks_in_product or [], "builder_session": builder_session})
        assert isinstance(rec, GateDecision)
        self._issued[rec.gate_id] = rec
        return rec

    def require_pass(self, gate_id: str | None, *, product_id: str, version: str, commit: str) -> GateDecision:
        d = self._issued.get(gate_id or "")
        if d is None:
            raise GateRefused("no gate decision for this release")
        if (d.product_id, d.version, d.commit) != (product_id, version, commit):
            raise GateRefused("the gate decision is for a different product, version or commit")
        if not d.passed:
            raise GateRefused("gate refused: " + "; ".join(d.reasons))
        return d
