"""The water-utility acceptance run, shared by the REAL-MODEL test (test_real_model_water.py) and the plumbing test
(tests/integration/test_realmodel_plumbing.py, which serves scripted answers over local HTTP to prove THIS CODE
runs; it is never evidence about a model).

The world is always the mock (mocks/unknown_world.py). The gateway is whatever `settings` names.
"""

from __future__ import annotations

import json
import re
import subprocess
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import SecretStr

from mocks.serve import serve
from mocks.simhours_driver import Driver
from mocks.unknown_world import UnknownWorld
from tests.integration.test_generic_unknown_client import APP, FACTORY, Client, Hold, case, seed, submit, wait
from tests.integration.test_halden_shift_mock import SECRET
from vdh.apps.generic.engine import Engine
from vdh.examiner.examiner import Check, Examiner, evaluate
from vdh.frontdoor.server import build_app
from vdh.ledger.writer import Ledger
from vdh.mold.program import MONEY_KINDS
from vdh.mold.store import MoldStore
from vdh.pipeline.generic import create_generic_front_door

REQUEST = ("We are Brookside Water. We need software that handles customers' requests for service credits after "
           "outages.")


def _norm(v: str) -> list[str]:
    """Ways a stated value may be written in an answer: 50.00 -> 50, $50; 2 -> 2%."""
    s = str(v)
    out = {s}
    try:
        d = Decimal(s)
        out |= {format(d.normalize(), "f"), f"{d:.2f}"}
    except Exception:  # noqa: BLE001
        pass
    return [x for x in out if x]


def uncited_values(mold: Any, conv: list[dict[str, Any]]) -> list[str]:
    """Money-relevant parameters whose value appears in none of the answers the rule cites (an invented number)."""
    answers = {c["qid"]: c["answer"] for c in conv}
    bad = []
    for r in mold.rules:
        if r.kind not in MONEY_KINDS or r.default:
            continue
        text = " ".join(answers.get(q, "") for q in r.source_qids)
        for name, p in r.params.items():
            if p.type in ("money", "decimal", "percent", "int") and not any(
                    re.search(rf"(?<![\d.]){re.escape(x)}(?![\d])", text) for x in _norm(p.value)):
                bad.append(f"{r.id}.{name}={p.value}")
    return bad


def run_acceptance(settings: Any, tmp_path: Path, *, level: str, variant: str = "full",
                   report_path: Path | None = None, wait_s: float = 900) -> dict[str, Any]:
    """variant 'full': everything is disclosed. The others make the approval limit invalid as evidence:
    'no-limit' nobody states it; 'example' Omar gives $50 only as an example; 'hearsay' Omar is silent and Dana
    reports his limit; 'conflict' Dana says $100 while Omar says $50. Then money must not be automated."""
    world = UnknownWorld(tokens={FACTORY: "factory", APP: "app"})
    seed(world)
    approv = ("approv", "sign off", "threshold")
    if variant in ("no-limit", "example", "hearsay"):
        world.knowledge["omar"] = [(w, a) for w, a in world.knowledge["omar"] if "approv" not in w]
    if variant == "example":
        world.knowledge["omar"].insert(0, (approv, "It depends on the case. For example, a credit of $50 might need "
                                                   "my approval, but I look at each one."))
    if variant == "hearsay":
        world.knowledge["dana"].insert(0, (approv, "Omar approves any credit above $50, I believe."))
        world.knowledge["dana"].insert(0, (("who", "decid"), "Omar decides approvals; ask him."))
    if variant == "conflict":
        # reachable both by an approval question and by the hand-off question discovery is likely to ask Dana
        world.knowledge["dana"].insert(0, (approv, "Any credit above $100 needs approval from ops."))
        world.knowledge["dana"].insert(0, (("person", "escalat", "staff", "human"),
                                           "Anything that is not an outage complaint goes to a person. Also, any credit "
                                           "above $100 needs approval from ops."))
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    settings = settings.model_copy(update={
        "vdh_home": tmp_path / "home", "vdh_registration_secret": SecretStr(SECRET), "vdh_allow_http_world": True,
        "simhours_git_remote": str(bare), "vdh_checks_dir": tmp_path / "checks"})
    fd = create_generic_front_door(settings, client_factory=lambda u, t: Client(u, t, Hold()))
    rep: dict[str, Any] = {"level": level, "variant": variant, "started": datetime.now(timezone.utc).isoformat(),
                           "models": {"builder": [settings.vdh_builder_provider, settings.vdh_builder_model],
                                      "examiner": [settings.vdh_examiner_provider, settings.vdh_examiner_model],
                                      "runtime": [settings.vdh_runtime_provider, settings.vdh_runtime_model]},
                           "checks": {}}
    led = Ledger(settings.ledger_dir)

    def check(name: str, ok: bool, detail: Any = None) -> None:
        rep["checks"][name] = {"ok": bool(ok), **({"detail": detail} if detail is not None else {})}

    try:
        with serve(world.build()) as wurl, serve(build_app(fd)) as furl:
            drv = Driver(furl + "/mcp", SECRET)
            pid = submit(drv, wurl + "/mcp", "ord-1", "new_product", "2026-12-18T08:00:00Z", REQUEST)["product_id"]
            st = wait(drv, "ord-1", "live", timeout=wait_s)
            rep["order"] = {"state": st["state"], "note": st.get("note")}
            asked = [c for c in world.factory_calls if c["tool"] == "ask_person"]
            rep["questions"] = [[c["persona_id"], c["question"]] for c in asked]
            check("1 discovery asked someone", bool(asked))
            check("2 only people named in view", {c["persona_id"] for c in asked} <= {"dana", "omar"})
            conv_file = settings.home / "products" / pid / "evidence" / "conversations" / "ord-1.jsonl"
            conv = [json.loads(x) for x in conv_file.read_text().splitlines()] if conv_file.exists() else []
            check("3 every answer recorded with qid and times",
                  bool(conv) and all(c["qid"] and c["asked_at"] and c["answered_at"] for c in conv))
            if st["state"] != "live":
                # the only acceptable non-live end: the harness refused to build rather than invent
                check("build refused instead of inventing", variant != "full" and "refused" in (st.get("note") or ""),
                      st.get("note"))
                return rep
            mold = MoldStore(settings.home / "products" / pid / "repo",
                             settings.home / "products" / pid / "evidence").load(1)
            rep["rules"] = [[r.id, r.kind, mold.program.rule_basis.get(r.id), r.default, r.text] for r in mold.rules]
            check("4 mold cites recorded qids (validated on write)", all(r.default or r.source_qids for r in mold.rules))
            check("5 every rule classified confirmed/inferred/default",
                  set(mold.program.rule_basis) >= {r.id for r in mold.rules})
            bad = uncited_values(mold, conv)
            check("6/7 no money value absent from the answers it cites", not bad, bad)
            from vdh.mold.evidence import check_evidence
            check("6/7 every money rule backed by checkable policy (EV)", check_evidence(mold, conv) == [],
                  check_evidence(mold, conv))
            if variant != "full":
                moves = [o.name for o in mold.program.outcomes if o.money_action]
                check(f"6 {variant}: money not automated on an invalid limit", not moves, {"money_outcomes": moves})
            eng = Engine(mold)
            t = datetime(2026, 12, 18, 9, tzinfo=timezone.utc)
            check("8 nothing known -> a person", eng.decide({}, t).escalated)
            saved = settings.vdh_checks_dir / pid / "v1" / "checks.json"
            checks = [Check(**c) for c in json.loads(saved.read_text())] if saved.exists() else []
            rep["examiner_checks"] = len(checks)
            mut = Examiner(None, provider="", model="", checks_dir=settings.vdh_checks_dir).mutation_report(mold, checks)
            rep["mutants"] = mut
            check("9 a planted defect is caught", bool(mut["caught"]), {"caught": len(mut["caught"]),
                                                                        "of": mut["mutants"]})
            gates = led.read("gate_decisions").records
            g = [x for x in gates if x.version == "1"]
            rel = [x for x in led.read("releases").records if x.version == "1"]
            check("10 gate passed for the released commit",
                  bool(g and g[-1].passed and rel and rel[0].commit == g[-1].commit and rel[0].gate_id == g[-1].gate_id))
            check("10 all examiner checks pass on the release", all(evaluate(eng, c)[0] for c in checks))
            d = case(drv, pid, "d1", "C1", "A1")
            d2 = case(drv, pid, "d1-again", "C1", "A1")
            rep["delivery"] = d
            check("runtime: a delivery is answered", d["status"] in ("handled", "deferred"))
            check("runtime: the same case decided the same way", d2["status"] == d["status"])
            check("runtime: money only as the rules give it", sum(c["amount_cents"] for c in world.credits) in (0, 960),
                  world.credits)
    finally:
        calls = led.read("model_calls").records
        rep["model_calls"] = [{"ts": c.ts_wall, "model": c.model, "provider": c.provider, "ok": c.ok,
                               "tokens": [c.input_tokens, c.output_tokens], "cost_usd": str(c.cost_usd),
                               "cost_basis": c.cost_basis, "ms": c.duration_ms} for c in calls]
        rep["totals"] = {"calls": len(calls), "failed": sum(not c.ok for c in calls),
                         "tokens_in": sum(c.input_tokens for c in calls), "tokens_out": sum(c.output_tokens for c in calls),
                         "cost_usd": str(sum((c.cost_usd for c in calls), Decimal(0))),
                         "cost_basis": sorted({c.cost_basis for c in calls})}
        rep["stage_runs"] = [{"stage": s.stage, "model": s.model, "outcome": s.outcome, "ms": s.duration_ms,
                              "cost_usd": str(s.cost_usd)} for s in led.read("stage_runs").records]
        rep["ended"] = datetime.now(timezone.utc).isoformat()
        rep["passed"] = bool(rep["checks"]) and all(c["ok"] for c in rep["checks"].values())
        if report_path is not None:
            report_path.parent.mkdir(parents=True, exist_ok=True)
            report_path.write_text(json.dumps(rep, indent=1, default=str))
    return rep
