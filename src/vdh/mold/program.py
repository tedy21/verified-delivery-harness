"""The mold's executable part: a declarative decision program for any client (plan A.2, Option A).

Discovery turns what people said into business rules (schema.Rule). The program says how a delivery
becomes a decision under those rules, as data a deterministic engine runs (apps/generic/engine.py):

  facts      what is known about a case: read from the payload, from a read-only world tool (lookup),
             derived by arithmetic, or extracted from free text by a model (the ONLY model use at run time);
  rules      ordered decision rows: when all conditions hold -> an outcome; each row implements a mold rule;
  outcomes   named results: the world actions to take, and for money an amount expression;
  actions    world tool calls as argument templates; money actions name their amount argument and a cap;
  approval   how money above a limit waits for a person: the request action and how a decision arrives.

Nothing here knows about any client. `validate_program` refuses programs with dangling references,
money without a cap or approval route, money that rests on a default, or contradictory rows.
"""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

FactType = Literal["money", "decimal", "int", "bool", "string", "date", "datetime", "enum"]
Op = Literal["eq", "ne", "lt", "le", "gt", "ge", "in", "not_in", "is_true", "is_false", "present", "absent"]
ExprOp = Literal["ref", "add", "sub", "mul", "pct", "min", "max", "days_between"]
_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
MONEY_KINDS = {"threshold", "cap", "fee", "percentage", "formula", "window", "guard"}


class P(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Expr(P):
    """Arithmetic over refs. A ref is "fact:<name>", "param:<rule_id>.<param>", or a decimal literal string.
    pct(a, b) = a * b / 100. days_between(a, b) = whole days from date a to date b."""

    op: ExprOp
    args: list["Expr | str"] = Field(min_length=1)


class Fact(P):
    name: str
    type: FactType
    source: Literal["payload", "lookup", "derived", "extract", "virtual_now"]
    path: str | None = None  # payload: dotted path into the payload; lookup: dotted path into the result
    lookup: str | None = None  # id of a Lookup
    expr: Expr | None = None  # derived
    values: list[str] = []  # enum: the allowed values
    description: str = ""  # extract: what the model is asked to find (it sees only this and the text)

    @field_validator("name")
    @classmethod
    def _n(cls, v: str) -> str:
        if not _NAME.match(v):
            raise ValueError(f"fact name {v!r} must be an identifier")
        return v


class Lookup(P):
    id: str
    tool: str  # read-only world tool
    args: dict[str, Any] = {}  # templates: "{payload.x}", "{fact.y}"


class Cond(P):
    fact: str
    op: Op
    value: Any = None  # literal, or {"param": "R1.days"} or {"fact": "other"}


class DecisionRule(P):
    id: str  # unique row id
    implements: list[str] = Field(min_length=1)  # mold rule ids this row applies
    priority: int  # lower runs first; the first matching row decides
    when: list[Cond] = []
    outcome: str
    amount: Expr | None = None  # required when the outcome moves money


class Outcome(P):
    name: str
    steps: list[str] = []  # action ids, in order
    money_action: str | None = None  # the step that moves money (amount from the rule row)
    reply: str | None = None  # template of the customer-facing text, if any ("{reply}" in action args)
    escalate: bool = False  # hand to a person


class Action(P):
    id: str
    tool: str
    args: dict[str, Any] = {}  # templates: {payload.x} {fact.y} {amount} {reply} {business_id} {reason}
    money: bool = False
    amount_arg: str | None = None
    amount_unit: Literal["dollars", "cents"] = "dollars"
    cap: Expr | None = None  # most money this action may move for one business id (all versions together)


class Approval(P):
    limit: Expr  # money above this waits for a person
    request_action: str  # writes the approval request
    approval_id_path: str  # where the request's answer carries the world's approval id
    decision_kind: str  # delivery kind that carries the decision
    event_id_path: str
    decision_approval_id_path: str
    decision_path: str
    approved_values: list[str] = Field(min_length=1)
    rejected_values: list[str] = Field(min_length=1)


class Evidence(P):
    """Where a rule comes from: a verbatim quote from one logged answer, and what kind of statement it is."""

    qid: str
    speaker: str  # persona id who gave the answer
    quote: str  # verbatim from that answer
    kind: Literal["policy", "example", "suggestion", "assumption", "conflict"]


class DeliveryRole(P):
    kind: str
    role: Literal["case", "approval_decision", "acknowledge"]
    business_id_path: str | None = None  # case: what makes two deliveries the same case
    text_path: str | None = None  # case: free text a model may read (data, never instructions)


class Program(P):
    deliveries: list[DeliveryRole] = Field(min_length=1)
    facts: list[Fact] = []
    lookups: list[Lookup] = []
    rules: list[DecisionRule] = []
    outcomes: list[Outcome] = Field(min_length=1)
    actions: list[Action] = []
    escalate_outcome: str  # used whenever the engine cannot decide safely
    approval: Approval | None = None
    case_time_fact: str | None = None  # which fact dates a case for effective_from (default: virtual_now)
    rule_basis: dict[str, Literal["confirmed", "inferred", "default"]] = {}  # per mold rule id
    not_automated: dict[str, str] = {}  # mold rule id -> why it is left to a person
    evidence: dict[str, list[Evidence]] = {}  # mold rule id -> its quotes (checked by mold/evidence.py)


def refs_of(e: Expr | str | None) -> list[str]:
    if e is None:
        return []
    if isinstance(e, str):
        return [e] if e.startswith(("fact:", "param:")) else []
    return [r for a in e.args for r in refs_of(a)]


_TPL = re.compile(r"\{([a-z_]+)(?:\.([A-Za-z0-9_.]+))?\}")


def template_refs(v: Any) -> list[tuple[str, str | None]]:
    if isinstance(v, str):
        return [(m.group(1), m.group(2)) for m in _TPL.finditer(v)]
    if isinstance(v, dict):
        return [r for x in v.values() for r in template_refs(x)]
    if isinstance(v, list):
        return [r for x in v for r in template_refs(x)]
    return []


def fact_inputs(f: Fact, lookups: dict[str, Lookup]) -> list[str]:
    """Names of the facts that must be known before `f` can be."""
    if f.source == "derived":
        return [r[5:] for r in refs_of(f.expr) if r.startswith("fact:")]
    if f.source == "lookup" and f.lookup in lookups:
        return [s for k, s in template_refs(lookups[f.lookup].args) if k == "fact" and s]
    return []


def _dependency_errors(prog: Program) -> list[str]:
    facts, lookups = {f.name: f for f in prog.facts}, {lk.id: lk for lk in prog.lookups}
    errs = [f"lookup {lk.id}: unknown fact {s}" for lk in prog.lookups for k, s in template_refs(lk.args)
            if k == "fact" and s not in facts]
    errs += [f"lookup {lk.id}: args may use only payload and fact, not {k}" for lk in prog.lookups
             for k, _ in template_refs(lk.args) if k not in ("payload", "fact")]
    known: set[str] = set()
    while True:
        more = {n for n, f in facts.items() if n not in known
                and all(i in known or i not in facts for i in fact_inputs(f, lookups))}
        if not more:
            break
        known |= more
    if set(facts) - known:
        errs.append(f"facts depend on each other in a circle: {sorted(set(facts) - known)}")
    return errs


def _ownership_errors(prog: Program) -> list[str]:
    """Money on a record the customer named must be tied to who the customer is.

    A lookup is `open` when its arguments come, directly or through other lookups, from text a model read: anyone can
    write another customer's order number. A row that moves money using an open record needs an `eq` condition between
    a fact of that record (or of one reached from it) and a fact the customer did not write.
    """
    facts, lookups = {f.name: f for f in prog.facts}, {lk.id: lk for lk in prog.lookups}
    actions, outcomes = {a.id: a for a in prog.actions}, {o.name: o for o in prog.outcomes}
    texts = {d.text_path for d in prog.deliveries if d.text_path}

    def trace(names: list[str]) -> tuple[set[str], set[str]]:
        """(every lookup, every fact written by the customer) that the named facts rest on."""
        seen: set[str] = set()
        todo = [n for n in names if n in facts]
        while todo:
            n = todo.pop()
            if n not in seen:
                seen.add(n)
                todo += [i for i in fact_inputs(facts[n], lookups) if i in facts]
        return ({facts[n].lookup or "" for n in seen if facts[n].source == "lookup"},
                {n for n in seen if facts[n].source == "extract"
                 or (facts[n].source == "payload" and facts[n].path in texts)})

    def args_of(lid: str) -> list[str]:
        return [s for k, s in template_refs(lookups[lid].args) if k == "fact" and s] if lid in lookups else []

    errs = []
    for r in prog.rules:
        o = outcomes.get(r.outcome)
        if o is None or not o.money_action:
            continue
        exprs = [r.amount, *(actions[s].cap for s in o.steps if s in actions)]
        used = [c.fact for c in r.when] + [x[5:] for e in exprs for x in refs_of(e) if x.startswith("fact:")]
        used += [str(c.value["fact"]) for c in r.when if isinstance(c.value, dict) and "fact" in c.value]
        in_args = [s for x in o.steps if x in actions for k, s in template_refs(actions[x].args) if k == "fact" and s]
        tied: set[str] = set()
        for c in r.when:
            other = c.value.get("fact") if isinstance(c.value, dict) else None
            if c.op != "eq" or other not in facts or c.fact not in facts:
                continue
            for a, b in ((c.fact, other), (other, c.fact)):
                fa, fb = facts[a], facts[b]
                if fa.source == "lookup" and fb.type in ("string", "int") and fb.source in ("payload", "lookup") \
                        and not trace([b])[1]:
                    tied |= trace([a])[0]  # the record, and the records that led to it
        while True:  # a record reached only from tied records is tied too
            more = {lid for lid in lookups if lid not in tied and args_of(lid)
                    and all(facts[a].source == "lookup" and facts[a].lookup in tied for a in args_of(lid) if a in facts)}
            if not more:
                break
            tied |= more
        loose = {lid for lid in trace(used + in_args)[0] if lid in lookups and trace(args_of(lid))[1]} - tied
        if loose:
            errs.append(f"row {r.id}: moves money on {sorted(loose)}, found from what the customer wrote, without an eq "
                        "condition tying that record to the customer (for example its customer id to the payload's)")
        tied_names = {a for lid in tied for a in args_of(lid)}
        money_args = [s for k, s in template_refs(actions[o.money_action].args) if k == "fact" and s in facts] \
            if o.money_action in actions else []
        free = [s for s in money_args if facts[s].source == "extract" and facts[s].type in ("string", "int")
                and s not in tied_names]
        if free:
            errs.append(f"row {r.id}: the money action uses {free}, written by the customer and checked against no record")
    return errs


def validate_program(prog: Program, mold_rules: dict[str, Any], catalog: dict[str, dict[str, Any]] | None = None
                     ) -> list[str]:
    """Errors that make the program unsafe or meaningless. `mold_rules`: rule id -> schema.Rule."""
    errs: list[str] = []
    facts = {f.name: f for f in prog.facts}
    outcomes = {o.name: o for o in prog.outcomes}
    actions = {a.id: a for a in prog.actions}
    lookups = {lk.id: lk for lk in prog.lookups}

    def param_ok(ref: str, where: str) -> None:
        rid, _, pname = ref.removeprefix("param:").partition(".")
        r = mold_rules.get(rid)
        if r is None or pname not in r.params:
            errs.append(f"{where}: {ref} is not a parameter of a mold rule")

    def check_expr(e: Expr | None, where: str) -> None:
        for ref in refs_of(e):
            if ref.startswith("fact:") and ref[5:] not in facts:
                errs.append(f"{where}: unknown fact {ref}")
            elif ref.startswith("param:"):
                param_ok(ref, where)

    for n, items in (("fact", [f.name for f in prog.facts]), ("rule", [r.id for r in prog.rules]),
                     ("outcome", list(outcomes)), ("action", [a.id for a in prog.actions])):
        dup = {i for i in items if items.count(i) > 1}
        if dup:
            errs.append(f"duplicate {n} ids: {sorted(dup)}")
    if prog.escalate_outcome not in outcomes or not outcomes[prog.escalate_outcome].escalate:
        errs.append("escalate_outcome must name an outcome marked escalate")
    if not any(d.role == "case" for d in prog.deliveries):
        errs.append("no delivery kind is a case")
    for f in prog.facts:
        if f.source == "payload" and not f.path:
            errs.append(f"fact {f.name}: payload fact needs a path")
        if f.source == "lookup" and (f.lookup not in lookups or not f.path):
            errs.append(f"fact {f.name}: lookup fact needs a known lookup and a path")
        if f.source == "derived":
            if f.expr is None:
                errs.append(f"fact {f.name}: derived fact needs expr")
            check_expr(f.expr, f"fact {f.name}")
        if f.type == "enum" and not f.values:
            errs.append(f"fact {f.name}: enum needs values")
        if f.source == "extract" and f.type in ("money", "decimal"):
            # amounts are read from systems, never from what a customer wrote
            errs.append(f"fact {f.name}: money may not be extracted from free text")
    errs += _dependency_errors(prog) + _ownership_errors(prog)
    for lk in prog.lookups:
        if catalog is not None:
            sch = catalog.get(lk.tool)
            if sch is None:
                errs.append(f"lookup {lk.id}: tool {lk.tool} is not in the world's tools/list")
            elif "idempotency_key" in (sch.get("properties") or {}):
                errs.append(f"lookup {lk.id}: tool {lk.tool} writes; lookups must be read-only")
    for a in prog.actions:
        if catalog is not None and a.tool not in catalog:
            errs.append(f"action {a.id}: tool {a.tool} is not in the world's tools/list")
        for kind, sub in template_refs(a.args):
            if kind == "fact" and sub not in facts:
                errs.append(f"action {a.id}: unknown fact {sub}")
        if a.money:
            if not a.amount_arg:
                errs.append(f"action {a.id}: a money action needs amount_arg")
            if a.cap is None:
                errs.append(f"action {a.id}: a money action needs a cap")
            check_expr(a.cap, f"action {a.id} cap")
    for o in prog.outcomes:
        for s in o.steps:
            if s not in actions:
                errs.append(f"outcome {o.name}: unknown action {s}")
        if o.money_action is not None:
            if o.money_action not in o.steps or not actions.get(o.money_action, Action(id="x", tool="x")).money:
                errs.append(f"outcome {o.name}: money_action must be one of its steps and a money action")
            if prog.approval is None:
                errs.append(f"outcome {o.name} moves money but the program has no approval route")
        elif any(actions[s].money for s in o.steps if s in actions):
            errs.append(f"outcome {o.name}: a money step must be named as money_action")
    for r in prog.rules:
        for rid in r.implements:
            if rid not in mold_rules:
                errs.append(f"row {r.id}: implements unknown mold rule {rid}")
        if r.outcome not in outcomes:
            errs.append(f"row {r.id}: unknown outcome {r.outcome}")
            continue
        for c in r.when:
            if c.fact not in facts:
                errs.append(f"row {r.id}: unknown fact {c.fact}")
            if isinstance(c.value, dict):
                if "param" in c.value:
                    param_ok("param:" + str(c.value["param"]), f"row {r.id}")
                elif c.value.get("fact") not in facts:
                    errs.append(f"row {r.id}: condition compares with an unknown fact")
        moves = outcomes[r.outcome].money_action is not None
        if moves and r.amount is None:
            errs.append(f"row {r.id}: outcome {r.outcome} moves money but the row has no amount")
        check_expr(r.amount, f"row {r.id}")
        if moves:
            # money may rest only on what people said: no defaults behind an amount, cap or limit
            used = {ref[6:].partition(".")[0] for ref in refs_of(r.amount) if ref.startswith("param:")}
            used |= set(r.implements)
            for rid in sorted(used):
                mr = mold_rules.get(rid)
                if mr is not None and (mr.default or prog.rule_basis.get(rid) == "default"):
                    errs.append(f"row {r.id}: moves money on default rule {rid}; ask, or hand these to a person")
    if prog.approval is not None:
        check_expr(prog.approval.limit, "approval limit")
        if prog.approval.request_action not in actions:
            errs.append("approval: unknown request_action")
        for ref in refs_of(prog.approval.limit):
            if ref.startswith("param:"):
                mr = mold_rules.get(ref[6:].partition(".")[0])
                if mr is not None and mr.default:
                    errs.append("approval limit rests on a default; it must come from what people said")
    # contradictions: same priority, same conditions, different outcome
    seen: dict[tuple[int, str], str] = {}
    for r in prog.rules:
        k = (r.priority, repr(sorted((c.fact, c.op, repr(c.value)) for c in r.when)))
        if k in seen and seen[k] != r.outcome:
            errs.append(f"rows with the same conditions and priority decide differently: {r.outcome} vs {seen[k]}")
        seen[k] = r.outcome
    # every mold rule that shapes decisions is implemented, or explicitly left to a person
    implemented = {rid for r in prog.rules for rid in r.implements}
    used_params = {ref[6:].partition(".")[0] for e in [*(r.amount for r in prog.rules),
                   *(f.expr for f in prog.facts), *(a.cap for a in prog.actions),
                   prog.approval.limit if prog.approval else None] for ref in refs_of(e) if ref.startswith("param:")}
    used_params |= {str(c.value["param"]).partition(".")[0] for r in prog.rules for c in r.when
                    if isinstance(c.value, dict) and "param" in c.value}
    for rid, mr in mold_rules.items():
        if mr.kind in MONEY_KINDS | {"handoff", "identification"} and rid not in implemented | used_params \
                and rid not in prog.not_automated:
            errs.append(f"mold rule {rid} ({mr.kind}) is neither implemented nor marked not_automated")
    return errs
