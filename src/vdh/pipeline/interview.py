"""Model-led interviews for an app that a person writes (VDH_MODEL_INTERVIEW). Off by default.

A model asks the client's people questions (the same Discoverer as the generic pipeline) and then lists what they said. It
decides nothing: code checks that every finding quotes the cited answer word for word and adds no number of its own. The result is
a file the operator reads, <home>/products/<product>/evidence/findings/<order>.json. The app, its rules and its
release never depend on it, and a failed interview only leaves a note there."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from vdh.apps.generic.extract import parse_json_object
from vdh.ledger.writer import Ledger
from vdh.models.gateway import ModelGateway
from vdh.pipeline.coverage import reply_of
from vdh.pipeline.discovery import Discoverer, Transcript

FINDINGS_SYSTEM = (
    "You read an interview between a software team and a client's people and list the rules the people stated. Answer with JSON "
    "only: {\"findings\": [{\"topic\": ..., \"statement\": ..., \"qid\": ..., \"said_by\": ..., \"quote\": ...}], \"open\": "
    "[qid, ...]}. One finding per rule; split an answer that states several rules. `statement`: the rule in one plain "
    "sentence, with nothing the answer does not say. `quote`: the exact words of the answer that state it, copied character for "
    "character from one answer, including every number used in the statement. `qid`: that answer's id. `said_by`: the person who gave that answer. Use the answers only, never the "
    "questions, and never general knowledge. An estimate or an example is not a rule: leave it out. Small talk, or an answer about "
    "something other than what was asked, does not answer the question: put its id under `open`. If nobody stated a rule, do "
    "not supply one.")
NUMBER = re.compile(r"(?<![A-Za-z\d])\d+(?:[.:,]\d+)*")  # not the digit in a rule's name, such as R7


def _flat(s: str) -> str:
    return " ".join(str(s).split())


def numbers(s: str) -> set[str]:
    return {re.sub(r"\.0+$", "", n.replace(",", "")) for n in NUMBER.findall(s)}  # 300 and 300.00 are the same number


def problem(finding: dict[str, Any], answers: dict[str, str], speakers: dict[str, str]) -> str | None:
    """Why a finding is not supported by the interview, or None."""
    quote, said = _flat(finding.get("quote") or ""), answers.get(str(finding.get("qid")))
    if said is None:
        return "cites an answer that does not exist"
    if len(quote) < 8 or quote not in _flat(said):
        return "the quote is not in the cited answer"
    if finding.get("said_by") != speakers[str(finding["qid"])]:
        return "credited to the wrong person"
    extra = numbers(str(finding.get("statement") or "")) - numbers(quote)
    return f"numbers that are not in the quote: {sorted(extra)}" if extra else None


async def interview(gw: ModelGateway, ledger: Ledger, factory: Any, *, provider: str, model: str, order_id: str, sim_run_id: str | None,
                    request_text: str, conv_path: Path, virtual_now: str | None = None, max_questions: int = 45,
                    rounds: int = 4) -> dict[str, Any]:
    """Question ids carry `-model-`, so they never collide with questions the operator asks under the same order."""
    import asyncio

    tr: Transcript = await Discoverer(gw, ledger, provider=provider, model=model, max_questions=max_questions, rounds=rounds).run(
        factory, order_id=f"{order_id}-model", sim_run_id=sim_run_id, request_text=request_text, conv_path=conv_path, virtual_now=virtual_now)
    answers = {q["qid"]: reply_of(q["answer"]) for q in tr.items}
    speakers = {q["qid"]: q["persona_id"] for q in tr.items}
    names: set[str] = set()

    def read(items: list[dict[str, Any]], depth: int = 0) -> tuple[list[Any], list[Any]]:
        r = gw.complete(provider=provider, model=model, system=FINDINGS_SYSTEM, user=tr.text(items), max_tokens=4000,  # type: ignore[arg-type]
                        sim_run_id=sim_run_id, request_id=f"findings-{order_id}")
        names.add(r.served_model or model)
        if r.truncated:  # half a list is not a list: read the two halves of the interview instead
            if depth == 2 or len(items) < 2:
                raise ValueError("the list of findings is cut off even for a part of the interview")
            h = len(items) // 2
            (f1, o1), (f2, o2) = read(items[:h], depth + 1), read(items[h:], depth + 1)
            return f1 + f2, o1 + o2
        out = parse_json_object(r.text)
        if not isinstance(out.get("findings"), list):
            raise ValueError("the model's list of findings is not readable")
        return out["findings"], out["open"] if isinstance(out.get("open"), list) else []
    found, left = await asyncio.to_thread(read, tr.items)
    good, bad = [], []
    for f in (x for x in found if isinstance(x, dict)):
        why = problem(f, answers, speakers)
        (bad.append({**f, "why": why}) if why else good.append(f))
    by_id = {q["qid"]: q for q in tr.items}
    return {"order_id": order_id, "model": ", ".join(sorted(names)), "questions": len(tr.items), "rounds": tr.rounds,
            "complete": bool(tr.rounds) and (tr.rounds[-1]["done"] or (len(tr.rounds) == rounds or len(tr.items) >= max_questions)
                                             and not tr.rounds[-1]["cut_off"]),
            "findings": good, "unsupported": bad,
            "open": [{"persona_id": by_id[q]["persona_id"], "question": by_id[q]["question"]} for q in left if isinstance(q, str) and q in by_id]}
