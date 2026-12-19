"""Evidence validity for money (deterministic; no model). A number in a cited answer is not yet policy.

Every mold rule that money depends on (implemented by a money-moving row, or whose parameters feed an amount, a cap
or the approval limit) must carry evidence the harness can check against the logged conversation:

  EV-1  at least one item labelled `policy`;
  EV-2  each quote appears verbatim in the answer of its qid, and the speaker is the person who gave that answer;
  EV-3  every numeric parameter's value is written in a policy quote;
  EV-4  a policy quote is not an example, guess or suggestion (wording such as "for example", "maybe", "I think",
        "something like", a question) -- the builder's `policy` label is overridden;
  EV-5  the policy answer does not disclaim authority ("not my call", "ask Omar", "I don't decide");
  EV-6  a policy quote that names another person is hearsay, unless that person also gave a policy quote;
  EV-7  no evidence for the rule is labelled conflict, and the policy quotes agree on every value;
  EV-8  independent of what the builder cited: no other answer in the same order states a different amount or
        percentage on the same topic (shared content words). Answers from earlier orders are history a change
        order may supersede, so they are not scanned.

Any failure is a validation error: money may not be automated on that rule. The builder must leave it to a person
(not_automated, escalation) or the mold is refused. This errs toward a person, never toward paying.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any

from vdh.mold.program import Program, refs_of

EXAMPLE = re.compile(
    r"\b(for example|for instance|e\.g\.|let'?s say|say,|something like|roughly|around|maybe|perhaps|probably|"
    r"i think|i guess|i believe|i suppose|might|could be|would suggest|i'?d suggest|suggest|if it were up to me|"
    r"not sure|hypothetical|imagine|typically|usually|ballpark)\b|\?", re.I)
DISCLAIM = re.compile(
    r"\b(not my (call|area|decision|department)|i (don'?t|do not) (decide|set|approve|know)|"
    r"someone else (decides|sets)|that'?s for \w+ to (decide|say)|ask \w+|i'?m not the (one|person))\b", re.I)
_NUM = re.compile(r"(\$\s?\d[\d,]*(?:\.\d+)?|\d[\d,]*(?:\.\d+)?\s?%|\d[\d,]*(?:\.\d+)?)")
_STOP = {"that", "this", "with", "from", "have", "will", "your", "they", "them", "than", "then", "each", "every",
         "what", "when", "which", "there", "their", "about", "would", "should", "could", "must", "need", "needs",
         "only", "also", "more", "less", "over", "under", "above", "below", "into", "just", "like", "ever"}


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?;])\s+|\n", text) if s.strip()]


def _words(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]{4,}", s.lower()) if w not in _STOP}


def _numbers(s: str) -> list[tuple[str, Decimal]]:
    """(unit, value) with unit '$', '%' or '' for each number written in s."""
    out = []
    for m in _NUM.finditer(s):
        t = m.group(1).replace(",", "").replace(" ", "")
        unit = "$" if t.startswith("$") else "%" if t.endswith("%") else ""
        try:
            out.append((unit, Decimal(t.strip("$%"))))
        except InvalidOperation:
            continue
    return out


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip().lower()


def money_rules(prog: Program) -> set[str]:
    """Mold rule ids that money depends on."""
    outcomes = {o.name: o for o in prog.outcomes}
    out: set[str] = set()
    exprs = []
    for r in prog.rules:
        o = outcomes.get(r.outcome)
        if o is not None and o.money_action:
            out |= set(r.implements)
            exprs.append(r.amount)
            out |= {str(c.value["param"]).partition(".")[0] for c in r.when
                    if isinstance(c.value, dict) and "param" in c.value}
    exprs += [a.cap for a in prog.actions if a.money]
    if prog.approval is not None:
        exprs.append(prog.approval.limit)
    out |= {ref[6:].partition(".")[0] for e in exprs for ref in refs_of(e) if ref.startswith("param:")}
    return out


def _unit(ptype: str) -> str:
    return {"money": "$", "percent": "%"}.get(ptype, "")


def check_evidence(mold: Any, records: list[dict[str, Any]]) -> list[str]:
    prog: Program | None = mold.program
    if prog is None:
        return []
    by_qid = {r["qid"]: r for r in records if "qid" in r}
    personas = {str(r.get("persona_id", "")).lower() for r in records} - {""}
    rules = {r.id: r for r in mold.rules}
    errs: list[str] = []
    for rid in sorted(money_rules(prog)):
        rule = rules.get(rid)
        if rule is None:
            continue
        where = f"EV rule {rid}"
        items = prog.evidence.get(rid, [])
        if rule.default:
            continue  # money on defaults is already refused by validate_program
        policy = []
        for ev in items:
            rec = by_qid.get(ev.qid)
            if rec is None:
                errs.append(f"{where}: evidence cites unknown qid {ev.qid} (EV-2)")
                continue
            answer = str(rec.get("answer", ""))
            if _norm(ev.quote) not in _norm(answer) or len(ev.quote.strip()) < 8:
                errs.append(f"{where}: quote is not in the answer to {ev.qid} (EV-2)")
                continue
            if ev.speaker.lower() != str(rec.get("persona_id", "")).lower():
                errs.append(f"{where}: {ev.qid} was answered by {rec.get('persona_id')}, not {ev.speaker} (EV-2)")
                continue
            if ev.kind == "conflict":
                errs.append(f"{where}: the builder found conflicting evidence ({ev.qid}); a person must decide (EV-7)")
                continue
            if ev.kind != "policy":
                continue
            if EXAMPLE.search(ev.quote):
                errs.append(f"{where}: {ev.qid} is an example or guess, not policy: {ev.quote!r} (EV-4)")
                continue
            if DISCLAIM.search(answer):
                errs.append(f"{where}: {ev.speaker} disclaims authority in {ev.qid} (EV-5)")
                continue
            named = {p for p in personas if p != ev.speaker.lower() and re.search(rf"\b{re.escape(p)}\b", ev.quote, re.I)}
            if named:
                policy.append((ev, named))
            else:
                policy.append((ev, set()))
        speakers = {ev.speaker.lower() for ev, _ in policy}
        for ev, named in policy:
            if named and not named <= speakers:
                errs.append(f"{where}: {ev.speaker} reports {sorted(named)}'s rule second-hand in {ev.qid}; "
                            f"ask them (EV-6)")
        policy = [(ev, n) for ev, n in policy if not n or n <= speakers]
        if not policy:
            errs.append(f"{where}: money depends on this rule but no checkable policy statement backs it (EV-1)")
            continue
        for name, p in rule.params.items():
            if p.type not in ("money", "decimal", "percent", "int"):
                continue
            try:
                val = Decimal(str(p.value))
            except InvalidOperation:
                continue
            unit = _unit(p.type)
            stated = [n for ev, _ in policy for (u, n) in _numbers(ev.quote) if (u == unit or not unit or not u)]
            if val not in stated:
                errs.append(f"{where}: {name}={p.value} is not written in any policy quote (EV-3)")
            others = {n for ev, _ in policy for (u, n) in _numbers(ev.quote) if unit and u == unit} - {val}
            if others:
                errs.append(f"{where}: policy statements give different values for {name}: "
                            f"{sorted(map(str, others | {val}))} (EV-7)")
            if unit:  # EV-8: an uncited answer in the same order on the same topic with another value
                orders = {ev.qid.rsplit("-q", 1)[0] for ev, _ in policy}
                topic = set().union(*(_words(s) for ev, _ in policy for s in _sentences(ev.quote)))
                quotes = {_norm(ev.quote) for ev, _ in policy}
                for rec in records:
                    if str(rec.get("qid", "")).rsplit("-q", 1)[0] not in orders:
                        continue
                    for s in _sentences(str(rec.get("answer", ""))):
                        if _norm(s) in quotes or len(_words(s) & topic) < 2:
                            continue
                        if any(u == unit and n != val for u, n in _numbers(s)) and not EXAMPLE.search(s):
                            errs.append(f"{where}: {rec.get('persona_id')} ({rec['qid']}) states a different value "
                                        f"on the same topic: {s!r} (EV-8)")
    return errs
