"""Generic discovery for a client never met before (brief: "asks the client's people questions ... until it
knows enough to build"). Nothing here names a client, a person or a policy.

1. `view` (who can be asked, what can be done) and the order's request text are given to the builder model,
   which plans questions per person (each <= 500 chars). People it names must appear in `view`.
2. Each question is asked once with ask_person and logged (qid, persona, question, answer, times) to the
   `conversations` ledger and the product's conversations/<order>.jsonl, which the mold must cite.
3. The model reads the transcript and plans follow-ups for gaps or contradictions, in rounds, until it says
   it is done or the per-order limit (60) is reached. It is done only when it has seen every answer and has no
   question left: a plan that was cut off keeps its complete questions and never ends the interview.
4. Each question is one short question. Longer or double ones are not asked; the model is told to split them.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from vdh.apps.generic.extract import parse_json_object
from vdh.ledger.writer import Ledger
from vdh.models.gateway import ModelGateway
from vdh.store.db import utcnow
from vdh.world.client import Outcome, factory_accepted

log = logging.getLogger("vdh.discovery")
MAX_QUESTIONS = 60
MAX_CHARS = 110  # people answer one short question; a long one gets an answer to some part of it

PLAN_SYSTEM = (
    "You are the discovery agent of a software delivery harness. A client ordered an app. Find out every "
    "business rule the app needs by asking the client's people: amounts, limits, time windows, who approves "
    "what, what goes to a person, how to identify a case, how replies are written, which events arrive and "
    "what they contain, service errors and retries, and anything the request does not say. People answer only "
    "what they are asked: ask one specific thing per question, in their own terms, to the person most likely "
    "to know. A reply can be small talk, or repeat an answer to another question: then the topic is still open, so "
    "ask once more in other, shorter words. Ask also where a value is recorded, what happens when information is "
    "missing or contradictory, and what happens beyond a limit. Each question is ONE question about ONE topic, in "
    "everyday words, at most 15 words, with no list, no examples and no second part; split anything longer into "
    "separate questions. Cover every kind of request the client names. Ask at most 15 questions per round. "
    "Answer with JSON only: {\"questions\": [{\"persona_id\": ..., \"question\": ..., \"topic\": ...}], "
    "\"done\": false}. Use only persona ids that appear in the view.")


@dataclass
class Transcript:
    order_id: str
    path: Path  # conversations file (relative to the evidence dir in the mold)
    items: list[dict[str, Any]] = field(default_factory=list)
    rounds: list[dict[str, Any]] = field(default_factory=list)  # per round: questions asked, cut off or not, and how it ended

    def text(self, items: list[dict[str, Any]] | None = None) -> str:
        first: dict[tuple[str, str], str] = {}
        out = []
        for q in self.items:
            same = first.setdefault((q["persona_id"], q["answer"]), q["qid"])
            note = f" (the same words as in {same})" if same != q["qid"] else ""
            if items is None or q in items:
                out.append(f"[{q['qid']}] {q['persona_id']} was asked: {q['question']}\n  {q['persona_id']} answered{note}: {q['answer']}")
        return "\n".join(out)


def whole_objects(text: str) -> list[dict[str, Any]]:
    """The complete question objects of an answer that was cut off in the middle."""
    out = []
    for m in re.finditer(r"\{[^{}]*\}", text):
        try:
            v = json.loads(m.group(0))
        except ValueError:
            continue
        if isinstance(v, dict) and "question" in v:
            out.append(v)
    return out


def persona_ids(view: Any) -> set[str]:
    """Every string id-like value under keys that name people, found without assuming the view's layout."""
    found: set[str] = set()

    def walk(v: Any, under_people: bool) -> None:
        if isinstance(v, dict):
            for k, x in v.items():
                people = under_people or any(w in k.lower() for w in ("people", "persona", "person", "staff"))
                if people and k.lower() in ("id", "persona_id") and isinstance(x, str):
                    found.add(x)
                walk(x, people)
        elif isinstance(v, list):
            for x in v:
                if under_people and isinstance(x, str):
                    found.add(x)
                walk(x, under_people)
    walk(view, False)
    return found


class Discoverer:
    def __init__(self, gateway: ModelGateway, ledger: Ledger, *, provider: str, model: str,
                 max_questions: int = MAX_QUESTIONS, rounds: int = 3, ask_deadline_s: float = 60.0,
                 max_chars: int = MAX_CHARS) -> None:
        self.max_chars = max_chars
        self.gw, self.ledger, self.provider, self.model = gateway, ledger, provider, model
        self.max_questions, self.rounds, self.ask_deadline_s = max_questions, rounds, ask_deadline_s

    def _plan(self, context: str, transcript: Transcript, remaining: int, sim_run_id: str | None, refused: list[str]) -> dict[str, Any]:
        user = (f"{context}\n\nAsked so far ({len(transcript.items)}):\n{transcript.text() or '(nothing yet)'}\n\n"
                f"You may ask at most {remaining} more questions. Ask what is still unknown or contradictory; "
                "do not repeat a question. Set done=true, with no questions, when nothing important is left.")
        if refused:
            user += "\n\nThese were not asked, because each is too long or holds more than one question. Split them:\n" + "\n".join(refused)
        r = self.gw.complete(provider=self.provider, model=self.model, system=PLAN_SYSTEM, user=user,  # type: ignore[arg-type]
                             max_tokens=2500, sim_run_id=sim_run_id)
        plan = parse_json_object(r.text)
        cut = bool(getattr(r, "truncated", False)) or not plan
        return {"questions": plan.get("questions") or whole_objects(r.text), "done": plan.get("done") is True and not cut, "cut": cut}

    async def run(self, factory: Any, *, order_id: str, sim_run_id: str | None, request_text: str,
                  conv_path: Path, extra_context: str = "", virtual_now: str | None = None) -> Transcript:
        view_res = await factory.call("view", {})
        view = view_res.data if factory_accepted(view_res) else {}
        allowed = persona_ids(view)
        tools = getattr(factory, "tools", {}) or {}
        catalog = {n: getattr(t, "description", "") for n, t in tools.items()}
        context = (f"Client request:\n{request_text}\n\n{extra_context}\nView (who can be asked, what can be done):\n"
                   f"{json.dumps(view, default=str)[:8000]}\n\nTools of the client's systems:\n"
                   f"{json.dumps(catalog)[:4000]}")
        tr = Transcript(order_id, conv_path)
        conv_path.parent.mkdir(parents=True, exist_ok=True)
        asked: set[tuple[str, str]] = set()
        refused: list[str] = []
        for _ in range(self.rounds):
            remaining = self.max_questions - len(tr.items)
            if remaining <= 0:
                break
            plan = await asyncio.to_thread(self._plan, context, tr, remaining, sim_run_id, refused)
            qs = [q for q in plan.get("questions", []) if isinstance(q, dict)]
            new, refused = 0, []
            for q in qs:
                if new >= remaining:
                    break
                pid, text = str(q.get("persona_id", "")), str(q.get("question", "")).strip()[:500]
                if not text or (allowed and pid not in allowed) or (pid, text) in asked:
                    continue
                if len(text) > self.max_chars or text.count("?") > 1:
                    refused.append(text)
                    continue
                asked.add((pid, text))
                await self._ask(factory, tr, pid, text, str(q.get("topic", ""))[:80], sim_run_id, virtual_now)
                new += 1
            tr.rounds.append({"asked": new, "cut_off": plan["cut"], "too_long": len(refused), "done": plan["done"] and not new and not refused})
            # over only when the model had nothing more to ask; a cut plan or refused questions mean it had
            if new == 0 and not plan["cut"] and not refused:
                tr.rounds[-1]["done"] = True
                break
        return tr

    async def _ask(self, factory: Any, tr: Transcript, persona: str, question: str, topic: str,
                   sim_run_id: str | None, virtual_now: str | None) -> None:
        qid = f"{tr.order_id}-q{len(tr.items) + 1}"
        asked_at = utcnow()
        try:
            r = await factory.call("ask_person", {"persona_id": persona, "question": question},
                                   deadline_s=self.ask_deadline_s, once=True)
            data = r.data
            # a real world answers ask_person and view with {"ok": true, "data": {...}} and no inner `response`
            answer = (data["reply"] if isinstance(data, dict) and isinstance(data.get("reply"), str) and factory_accepted(r)
                      else r.text if r.outcome is Outcome.OK else f"(no answer: {r.text[:200]})")
        except Exception as e:  # noqa: BLE001 - a failed question is logged as such, never invented
            answer = f"(ask_person failed: {type(e).__name__})"
        rec = {"qid": qid, "order_id": tr.order_id, "sim_run_id": sim_run_id, "persona_id": persona,
               "purpose": topic or "discovery", "question": question, "answer": answer or "",
               "virtual_now": virtual_now, "asked_at": asked_at}
        self.ledger.append("conversations", rec)
        with tr.path.open("a") as f:
            f.write(json.dumps({**rec, "answered_at": utcnow()}) + "\n")
        tr.items.append(rec)
