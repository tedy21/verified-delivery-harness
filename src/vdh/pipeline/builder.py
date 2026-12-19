"""The Builder: turns a logged discovery conversation into a validated, versioned mold with its program.

The builder model writes the mold body (rules with their evidence, deliveries, services, program). The
harness then checks it, without a model: schema (every decision cites qids or is a marked default with a
reason), MOLD-1 (cited qids exist in the logged conversation), CAT-1 (tools exist; writes take idempotency
keys), and the program's safety rules (no money on defaults, caps, approval route, no contradictions,
every money rule implemented or left to a person). Errors go back to the model; after `attempts` failures
nothing is built. The builder never sees the examiner's checks.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from vdh.apps.generic.extract import parse_json_object
from vdh.models.gateway import ModelGateway
from vdh.mold import program as program_module
from vdh.mold.schema import Mold
from vdh.mold.store import MoldError, MoldStore, mold_sha256

log = logging.getLogger("vdh.builder")

SPEC = """Return ONE JSON object with keys: summary, rules, deliveries, services, rounding (or null), success,
open_questions, program.
Every rule/delivery/service/success item carries EITHER "source_qids": [qids from the transcript that state it]
OR "default": true with "default_reason"; and always "reason". Never invent a value nobody stated: leave it as a
marked default and list it in open_questions. Money and numbers are strings ("12.50"), never floats.
rule: {id, kind (threshold|window|fee|percentage|cap|guard|formula|handoff|identification|reply|operational|
 success|other), text, params: {name: {type: money|decimal|percent|int|bool|string|date|datetime|list, value}},
 applies_to: [delivery kinds], effective_from: null|ISO time, supersedes: null|rule id, source_qids|default, reason}
delivery: {kind, handler: "generic", business_id: dotted payload path|null, source_qids|default, reason}
service: {tool (exact name from the tool list), purpose, writes (true iff its schema has idempotency_key),
 amount_field|null, source_qids|default, reason}
program: {
 deliveries: [{kind, role: case|approval_decision|acknowledge, business_id_path, text_path}],
 facts: [{name, type: money|decimal|int|bool|string|date|datetime|enum, source: payload|lookup|derived|extract|
   virtual_now, path, lookup, expr, values, description}]  (amounts come from payload or lookups, NEVER extract;
   extract only what must be read from a customer's free text, such as an order number, a requested date or a topic),
 lookups: [{id, tool (read-only), args: {name: "{payload.x}"|"{fact.y}"|literal}}],
   A lookup may use any other fact: one extracted from the text, or one from another lookup (order -> its customer).
   If an argument is unknown the lookup is not made. When money moves on a record found from what the customer wrote,
   that row needs an eq condition tying the record to the customer, e.g. {fact: order_customer, op: eq, value:
   {"fact": "customer_id"}} with customer_id from the payload; otherwise it is refused.
 rules: [{id, implements: [mold rule ids], priority (lower first; first match decides), when: [{fact, op:
   eq|ne|lt|le|gt|ge|in|not_in|is_true|is_false|present|absent, value: literal|{"param": "RULEID.param"}|
   {"fact": name}}], outcome, amount: expr (required when the outcome moves money)}],
 outcomes: [{name, steps: [action ids], money_action: action id|null, reply: text template|null, escalate}],
 actions: [{id, tool, args: {name: template}, money, amount_arg, amount_unit: dollars|cents, cap: expr}],
   templates: {payload.x} {fact.y} {amount} {reply} {business_id} {reason}. Steps run in order and stop at the first
   that fails, so put the work before the message that reports it.
 escalate_outcome: name of the outcome (escalate=true) used whenever a case cannot be decided safely,
 approval: null | {limit: expr, request_action, approval_id_path (in the request's answer), decision_kind,
   event_id_path, decision_approval_id_path, decision_path, approved_values, rejected_values},
 case_time_fact: fact name dating a case for effective_from, or null,
 rule_basis: {mold rule id: confirmed|inferred|default}, not_automated: {mold rule id: why a person decides},
 evidence: {mold rule id: [{qid, speaker (persona id), quote (VERBATIM sentence from that answer), kind:
   policy|example|suggestion|assumption|conflict}]}}
Evidence is checked mechanically. A rule that money depends on needs a `policy` quote stating its values, said by
the person who decides it (not an example, a guess, a suggestion, or someone reporting another person's rule), and
no other person may have given a different value. Label examples, guesses and second-hand reports honestly; if the
people disagree or nobody with authority stated a value, do NOT move money on that rule: put it in not_automated
and route those cases to the escalate outcome, and list it in open_questions.
expr: {"op": ref|add|sub|mul|pct|min|max|days_between, "args": [expr | "fact:name" | "param:RULEID.param" | "12.5"]}
Money may only move on rules people stated (not defaults); every money action has a cap; money above the
approval limit waits for approval. When unsure, decide 'escalate' rather than move money."""

SYSTEM = ("You are the builder of a delivery harness. From the client's request, the logged conversation with "
          "its people and the tool list, write the product's mold as specified. Use only what the conversation "
          "says; cite the qids. Output JSON only.\n\n" + SPEC)


_DECIDE = '''"""Decide one case with this repository's mold: python app/decide.py facts.json [case time]. No world, no model."""
import json
import sys
from pathlib import Path

import yaml

from vdh.apps.generic.engine import Engine, coerce, parse_dt
from vdh.mold.schema import Mold

mold = Mold.model_validate(yaml.safe_load((Path(__file__).parents[1] / "mold" / "mold.yaml").read_text()))
engine, given = Engine(mold), json.loads(Path(sys.argv[1]).read_text())
facts = {f.name: coerce(f.type, given.get(f.name), f.values) for f in engine.prog.facts if f.name in given}
d = engine.decide(facts, parse_dt(sys.argv[2] if len(sys.argv) > 2 else "2026-01-01"))
print(json.dumps({**d.key(), "rules": d.rules, "mold_version": mold.version, "trace": d.trace}))
'''


class BuildFailed(Exception):
    pass


def catalog_text(tools: dict[str, Any]) -> str:
    return json.dumps({n: {"description": getattr(t, "description", ""), "input": getattr(t, "input_schema", {}),
                           **({"output": t.output_schema} if getattr(t, "output_schema", None) else {})}
                       for n, t in tools.items()}, default=str)[:40000]


class Builder:
    def __init__(self, gateway: ModelGateway, *, provider: str, model: str, attempts: int = 3) -> None:
        self.gw, self.provider, self.model, self.attempts = gateway, provider, model, attempts

    def _ask(self, user: str, sim_run_id: str | None) -> dict[str, Any]:
        r = self.gw.complete(provider=self.provider, model=self.model, system=SYSTEM, user=user,  # type: ignore[arg-type]
                             max_tokens=16000, sim_run_id=sim_run_id)
        return parse_json_object(r.text)

    async def build(self, store: MoldStore, *, product_id: str, order_id: str, client_name: str, request_text: str,
                    transcript_text: str, conversation_files: list[str], tools: dict[str, Any],
                    catalog: dict[str, dict[str, Any]], sim_run_id: str | None, previous: Mold | None = None,
                    effective_from: str | None = None) -> tuple[Mold, str, list[str]]:
        """Write and return the next mold version, its hash and the defaults it marks."""
        base = (f"Client: {client_name}\nRequest:\n{request_text}\n\nConversation (cite these qids):\n{transcript_text}"
                f"\n\nTools:\n{catalog_text(tools)}")
        if previous is not None:
            base += (f"\n\nThis is a CHANGE ORDER. Current mold (version {previous.version}):\n"
                     f"{json.dumps(previous.model_dump(mode='json', by_alias=True), default=str)[:20000]}\n\n"
                     f"Return the whole next version. Keep unchanged rules as they are. For each rule the change "
                     f"replaces, ADD a new rule with a new id, supersedes=<old id>, effective_from=\"{effective_from}\", "
                     f"and point program rows at the new id; keep the old rule and its rows so earlier cases keep it.")
        # A version whose release was blocked stays in the history, so the next number and parent come from the
        # store, while the content is built from `previous`, the version that is live.
        try:
            tip = store.recover().molds[-1] if previous is not None else None
        except MoldError as e:
            raise BuildFailed(f"the mold history cannot be used: {e}") from e
        errors: list[str] = []
        for attempt in range(1, self.attempts + 1):
            user = base + (f"\n\nYour previous answer was refused:\n- " + "\n- ".join(errors[:30]) if errors else "")
            body = await asyncio.to_thread(self._ask, user, sim_run_id)
            for k in ("schema", "product_id", "version", "parent_sha256", "order_id", "client_name", "request_text",
                      "conversation_files"):
                body.pop(k, None)
            version = 1 if tip is None else tip.version + 1
            try:
                mold = Mold.model_validate({
                    "product_id": product_id, "version": version,
                    "parent_sha256": None if tip is None else mold_sha256(tip), "order_id": order_id,
                    "client_name": client_name, "request_text": request_text,
                    "conversation_files": conversation_files, **body})
                sha, report = store.write(mold, catalog=catalog, live=previous)
                log.info("mold written", extra={"product_id": product_id, "version": version, "attempt": attempt,
                                                "defaults": report.defaults})
                return mold, sha, report.defaults
            except ValidationError as e:
                errors = [f"{'.'.join(str(x) for x in er['loc'])}: {er['msg']}" for er in e.errors()]
            except MoldError as e:
                errors = e.report.errors if e.report else [str(e)]
            log.warning("mold refused", extra={"attempt": attempt, "errors": errors[:10]})
        raise BuildFailed("the builder's mold was refused: " + "; ".join(errors[:10]))


def write_product_files(repo: Path, mold: Mold, runtime_commit: str) -> None:
    """The product's own files besides the mold: what it is, and the decision code that runs it.

    app/ is a copy of the harness's engine, not code an agent wrote: what is specific to the client is the mold. The
    copy makes the repository able to reproduce any decision without the harness."""
    app, src = repo / "app", Path(program_module.__file__).parents[1]
    for rel in ("mold/program.py", "mold/schema.py", "apps/generic/engine.py"):
        dst = app / "vdh" / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text((src / rel).read_text())
    for pkg in ("", "mold", "apps", "apps/generic"):
        (app / "vdh" / pkg / "__init__.py").write_text("")
    (app / "decide.py").write_text(_DECIDE)
    (app / "requirements.txt").write_text("pydantic>=2.7\npyyaml>=6.0.5\n")
    (repo / "PRODUCT.md").write_text(
        f"# {mold.client_name}: {mold.product_id}\n\n{mold.summary}\n\nMold: mold/v{mold.version}.yaml. "
        f"Run by the VDH generic runtime at harness commit {runtime_commit}; the mold's program is the product's "
        f"decision logic.\n\n`app/` holds the decision engine copied from the harness (shared by all products, not "
        f"written for this one). Reproduce a decision: `python app/decide.py facts.json 2026-12-18T09:00:00Z`.\n\n"
        f"Defaults to confirm with the client:\n" +
        "".join(f"- {q}\n" for q in mold.open_questions))
