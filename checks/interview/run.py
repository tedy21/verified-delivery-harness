"""Offline test of the model-led interview on recorded answers. Design and criteria: docs/INTERVIEW_TEST.md. Costs money; hard limit 0.044 USD for this cycle.

    python checks/interview/run.py <set> [...]      sets: larkspur halden water. Two runs each, results in checks/interview/results/"""

from __future__ import annotations

import asyncio
import collections
import dataclasses
import json
import math
import re
import sqlite3
import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from mocks.unknown_world import KNOWLEDGE  # noqa: E402
from vdh.config import load_settings  # noqa: E402
from vdh.ledger.writer import Ledger  # noqa: E402
from vdh.models.gateway import config_from_env, gateway_from_settings  # noqa: E402
from vdh.pipeline.coverage import reply_of  # noqa: E402
from vdh.pipeline.interview import interview  # noqa: E402
from vdh.world.client import CallResult, Outcome  # noqa: E402

TAG, LIMIT = "interview-offline-test-2", Decimal("0.044")
NOTHING = "(nothing is recorded for this question)"


def stems(s: str) -> set[str]:
    return {w[:5] for w in re.findall(r"[a-z0-9]{3,}", s.lower())}


def whole(cut: str, full: list[str]) -> str:
    """Early records were cut at about 200 characters: complete them from the same words recorded in full, else leave them cut."""
    for f in full if len(cut) >= 20 else []:
        if f.startswith(cut):
            return f
        for k in range(len(f), 19, -1):
            if cut.endswith(f[:k]):
                return cut + f[k:]
    return cut


class Replay:
    """Answers with what the same person was recorded saying to the most similar recorded question. Never with anything else."""

    def __init__(self, talk: list[dict[str, Any]], view: dict[str, Any], full: list[tuple[str | None, str]], tools: dict[str, Any]) -> None:
        self.talk = []
        for q in talk:
            a = reply_of(q["answer"])
            if not a:  # the call failed: this person said nothing here, and nobody else's words stand in for it
                continue
            if q["answer"].startswith("(no answer"):  # an early record: still JSON-escaped, and cut unless its closing quote is there
                a = json.loads('"' + re.sub(r"\\\\u?[0-9a-f]{0,3}$", "", a.removesuffix(")") if f'{a}"' not in q["answer"] else a) + '"')
            self.talk.append((q["persona_id"], stems(q["question"]), whole(a, [f for who, f in full if who in (None, q["persona_id"])])))
        self.view, self.tools = view, tools
        df = collections.Counter(w for _, ws, _ in self.talk for w in ws)
        self.idf = {w: math.log(1 + len(self.talk) / n) for w, n in df.items()}

    def reply(self, persona: str, question: str) -> str:
        ws = stems(question)
        norm = lambda s: math.sqrt(sum(self.idf.get(w, 1.0) ** 2 for w in s)) or 1.0  # noqa: E731
        best = max(((sum(self.idf[w] ** 2 for w in ws & q) / norm(ws) / norm(q), a) for p, q, a in self.talk if p == persona and a),
                   key=lambda x: x[0], default=(0.0, NOTHING))
        return best[1] if best[0] >= 0.2 else NOTHING

    async def call(self, tool: str, args: dict[str, Any] | None = None, **kw: Any) -> CallResult:
        d: dict[str, Any] = self.view if tool == "view" else {"reply": self.reply(args["persona_id"], args["question"])}  # type: ignore[index]
        return CallResult(tool, Outcome.OK, d, json.dumps(d), 1)


class Water(Replay):
    def __init__(self) -> None:
        self.tools = {}
        self.view = {"people": [{"id": "dana", "role": "billing lead"}, {"id": "omar", "role": "operations manager"}]}

    def reply(self, persona: str, question: str) -> str:
        return next((a for ws, a in KNOWLEDGE.get(persona, []) if any(w in question.lower() for w in ws)),
                    "I'm not sure what you mean; ask me something specific.")


def lines(p: str) -> list[dict[str, Any]]:
    return [json.loads(x) for x in (ROOT / p).read_text().splitlines() if x.strip()]


def load(name: str) -> tuple[Replay, str]:
    if name == "water":
        return Water(), "Customers write in about water outages. Build something that gives them the credit they are due. Talk to the team."
    db = sqlite3.connect(f"file:{ROOT}/var/harness.db?mode=ro", uri=True)
    oid, pid = {"larkspur": ("larkspur-order-1", "larkspur-pantry-ed7e6979"), "halden": ("halden-order-1", "halden-trail-9590e7db")}[name]
    text = json.loads(db.execute("SELECT request_json FROM orders WHERE product_id=? AND kind!='change'", (pid,)).fetchone()[0])["request_text"]
    if name == "larkspur":
        talk = lines(f"conversations/{pid}/{oid}.jsonl")
        full = [(q["persona_id"], reply_of(q["answer"])) for q in talk if not q["answer"].startswith("(")]
        w = ROOT / f"var/products/{pid}/evidence/world"
        view = json.loads((w / "view.json").read_text())
        return Replay(talk, view.get("data", view), full, {}), text
    talk = lines(f"conversations/{pid}/halden/asked.jsonl")
    full = [(None, q["answer"]) for q in lines(f"conversations/{pid}/halden/brief.jsonl")]  # the client's brief: only completes a cut answer
    return Replay(talk, {"people": [{"id": p} for p in dict.fromkeys(q["persona_id"] for q in talk)]}, full, {}), text


def misattributed(name: str, conv: list[dict[str, Any]]) -> list[str]:
    """Answers the replay gave that the raw recording does not have from that same person."""
    if name == "water":
        own = {p: {a for _, a in v} for p, v in KNOWLEDGE.items()}
        return [q["qid"] for q in conv if q["answer"] not in own.get(q["persona_id"], set()) and not q["answer"].startswith("I'm not sure")]
    path = {"larkspur": "conversations/larkspur-pantry-ed7e6979/larkspur-order-1.jsonl",
            "halden": "conversations/halden-trail-9590e7db/halden/asked.jsonl"}[name]
    said: dict[str, set[str]] = collections.defaultdict(set)
    for q in lines(path):
        said[q["persona_id"]].add(re.sub(r"[^a-z0-9]", "", re.sub(r"\\u[0-9a-f]{4}", "", reply_of(q["answer"])).lower())[:60])
    return [q["qid"] for q in conv if q["answer"] != NOTHING and re.sub(r"[^a-z0-9]", "", q["answer"].lower())[:60] not in said[q["persona_id"]]]


def score(name: str, res: dict[str, Any], expected: dict[str, Any], conv: list[dict[str, Any]]) -> dict[str, Any]:
    quotes = [" ".join(f["quote"].split()) for f in res["findings"]]
    found = {k: any(re.search(rx, q, re.I) for q in quotes) for k, (rx, _) in expected[name].items()}
    out = {"questions": res["questions"], "rounds": res["rounds"], "complete": res["complete"], "misattributed": misattributed(name, conv), "findings": len(quotes), "unsupported": res["unsupported"],
           "found": [k for k, v in found.items() if v], "missed": [k for k, v in found.items() if not v],
           "missed_critical": [k for k, v in found.items() if not v and expected[name][k][1]]}
    out["false_claims"] = [f for f in res["findings"] if name == "larkspur" and re.search(expected["larkspur_never_answered"], f["statement"], re.I)]
    out["passed"] = out["complete"] and not out["misattributed"] and not out["unsupported"] and not out["missed_critical"] and not out["false_claims"] and len(out["found"]) >= 0.9 * len(found)
    return out


async def main(names: list[str]) -> int:
    s = load_settings()
    led = Ledger(s.ledger_dir)
    before = sum((c.cost_usd for c in led.read("model_calls").records if c.sim_run_id == TAG), Decimal("0"))
    cfg = config_from_env(s)
    assert cfg is not None and s.vdh_builder_model
    gw = gateway_from_settings(s, led, dataclasses.replace(cfg, budget_usd=LIMIT - before), attempts=1, reserve_usd=Decimal("0"), stop_fraction=Decimal("1"))
    assert gw.openrouter
    expected = json.loads((ROOT / "checks/interview/expected.json").read_text())
    res_dir, work = ROOT / "checks/interview/results", ROOT / "var/evidence/interview-test/cycle-2"
    res_dir.mkdir(exist_ok=True)
    failed = []
    for name in names:
        for n in (1, 2):
            factory, text = load(name)
            spent0, calls0, tin0, tout0 = gw.meter.snapshot()
            conv = work / f"{name}-{n}.jsonl"
            conv.parent.mkdir(parents=True, exist_ok=True)
            if conv.exists():
                raise SystemExit(f"{conv} exists: a set is run once")
            res = await interview(gw, Ledger(work / "ledger"), factory, provider=s.vdh_builder_provider, model=s.vdh_builder_model,
                                  order_id=f"{name}-{n}", sim_run_id=TAG, request_text=text, conv_path=conv)
            spent, calls, tin, tout = gw.meter.snapshot()
            sc = {**score(name, res, expected, lines(str(conv.relative_to(ROOT)))), "calls": calls - calls0, "tokens_in": tin - tin0, "tokens_out": tout - tout0, "cost_usd": str(spent - spent0)}
            (res_dir / f"{name}-{n}.json").write_text(json.dumps({"score": sc, "result": res, "conversation": lines(str(conv.relative_to(ROOT)))}, indent=1, ensure_ascii=False))
            print(name, n, json.dumps(sc, ensure_ascii=False), flush=True)
            if not sc["passed"]:
                failed.append(f"{name}-{n}")
                if name == "larkspur":  # the known defects are not fixed: no money for the other sets
                    break
        if failed and name == "larkspur":
            break
    print(f"failed: {failed or 'none'}; spent in this cycle: {before + gw.meter.spent} USD")
    return int(bool(failed))


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(sys.argv[1:])))
