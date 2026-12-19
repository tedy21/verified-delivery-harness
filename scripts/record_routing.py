"""Write the two routing changes of the discovery stage to the ledger, with effects computed from the records. No model is called.

Both decisions were made on 18 December 2026 and first written to the ledger later: `recorded_at` says when. A change already
in the ledger is never written again.

    python scripts/record_routing.py [ledger folder, default var/ledger] [--show]"""

from __future__ import annotations

import asyncio
import json
import re
import runpy
import sys
import tempfile
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vdh.ledger.writer import Ledger  # noqa: E402
from vdh.pipeline.prepared import ask  # noqa: E402
from vdh.store.db import utcnow  # noqa: E402

FIRST = "conversations/larkspur-pantry-ed7e6979/larkspur-order-1.jsonl"
LATER = {"01a28df0": "c1a52710", "01a28e79": "3a21a02a", "01a28ec1": "a0e95ca1"}


def rows(p: str) -> list[dict[str, Any]]:
    return [json.loads(x) for x in (ROOT / p).read_text().splitlines() if x.strip()]


def heard(answers: list[str]) -> list[str]:
    """The same fixed patterns that graded the model-led interview."""
    want = json.loads((ROOT / "checks/interview/expected.json").read_text())["larkspur"]
    return [k for k, (rx, _) in want.items() if any(re.search(rx, " ".join(a.split()), re.I) for a in answers)]


def prepared_on_the_replay() -> dict[str, Any]:
    """The prepared questions, asked of the same recorded people as the model was."""
    factory, _ = runpy.run_path(str(ROOT / "checks/interview/run.py"))["load"]("larkspur")
    with tempfile.TemporaryDirectory() as t:
        conv = Path(t) / "c.jsonl"
        res = asyncio.run(ask(factory, json.loads((ROOT / "checks/larkspur/questions.json").read_text()), order_id="replay", conv_path=conv))
        said = [json.loads(x) for x in conv.read_text().splitlines()]
    sure = {t["id"] for t in res["topics"] if t["status"] == "confirmed"}
    return {"asked": len(said), "found": heard([q["answer"] for q in said if q["topic"] in sure])}


def seconds(talk: list[dict[str, Any]]) -> str:
    a, b = (datetime.fromisoformat(talk[i][k]) for i, k in ((0, "asked_at"), (-1, "answered_at")))
    return f"{(b - a).total_seconds():.0f}"


def changes() -> list[dict[str, Any]]:
    model = json.loads((ROOT / "checks/interview/results/larkspur-1.json").read_text())["score"]
    calls = [c for c in rows("ledger/model_calls.jsonl") if c["sim_run_id"] == "interview-offline-test-2"]
    cost = sum(Decimal(c["cost_usd"]) for c in calls)
    assert cost == Decimal(model["cost_usd"]) and len(calls) == model["calls"]
    bank = prepared_on_the_replay()
    first, later = rows(FIRST), {r: rows(f"conversations/larkspur-pantry-{p}/larkspur-order-1-prepared.jsonl") for r, p in LATER.items()}
    grades = {k[:8]: v["axes"]["discovery"] for k, v in json.loads((ROOT / "checks/larkspur/results/grades.json").read_text()).items()}
    each = lambda f: ", ".join(f"{f(r)} ({r})" for r in LATER)  # noqa: E731
    of7 = lambda r: re.search(r"\d of \d", str(grades[r])).group(0)  # type: ignore[union-attr]  # noqa: E731
    return [
        {"id": "route-1", "stage": "discovery", "from": f"model-led interview ({calls[0]['model']})", "to": "prepared questions asked by code, no model",
         "reason": "the model-led interview missed three of seven critical requirements in its offline test, among them the EUR 300 approval limit",
         "decided_at": "2026-12-18", "decision_source": "checks/interview/results/REPORT.md", "level": "L0: offline, the same recorded people and the same scorer",
         "effect": {"requirements found, of 7": {"before": str(len(model["found"])), "after": str(len(bank["found"]))},
                    "questions asked": {"before": str(model["questions"]), "after": str(bank["asked"])},
                    "model cost (USD)": {"before": str(cost), "after": "0"},
                    "model time (s)": {"before": f"{sum(c['duration_ms'] for c in calls) / 1000:.1f}", "after": "0"}},
         "evidence": ["checks/interview/results/larkspur-1.json", *(f"ledger/model_calls.jsonl#{c['id']}" for c in calls),
                      "checks/larkspur/questions.json", FIRST],
         "limits": "The prepared questions were written with the recorded answers known. The 19 topics of 18 December found 6 of 7 on this replay; the 23 used live are measured here. One model run. The model was never the live route: it was tested for it and rejected."},
        {"id": "route-2", "stage": "discovery", "from": "operator with an AI coding assistant, question by question", "to": "prepared questions asked by code, no model",
         "reason": "the first scored run missed one of seven requirements, and the model-led interview had failed its test (route-1)",
         "decided_at": "2026-12-18", "decision_source": "checks/larkspur/launch.sh", "level": "L4: scored runs, one before and three after",
         "effect": {"requirements found, of 7": {"before": f"{of7('01a288c2')} (01a288c2)", "after": each(of7)},
                    "questions asked": {"before": str(len(first)), "after": each(lambda r: len(later[r]))},
                    "first question to last answer (s)": {"before": seconds(first), "after": each(lambda r: seconds(later[r]))},
                    "model cost in the ledger (USD)": {"before": "0", "after": "0"}},
         "evidence": [FIRST, *(f"conversations/larkspur-pantry-{p}/larkspur-order-1-prepared.jsonl" for p in LATER.values()),
                      "checks/larkspur/results/grades.json"],
         "limits": "The same client each time, so the later questions knew the first answers. The time also depends on how fast Sim Hours answered. "
                   "What the operator's assistant cost before the change was not recorded, so no saving in money is claimed."},
    ]


def main(argv: list[str]) -> int:
    got = changes()
    if "--show" in argv:
        print(json.dumps(got, indent=1))
        return 0
    led = Ledger(Path(argv[0]) if argv else ROOT / "var/ledger")
    there = {r.id for r in led.read("routing_changes").records}  # type: ignore[attr-defined]
    for c in got:
        if c["id"] not in there:
            led.append("routing_changes", {**c, "recorded_at": utcnow()})
            print("recorded", c["id"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
