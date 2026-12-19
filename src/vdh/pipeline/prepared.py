"""An interview from prepared questions (VDH_PREPARED_QUESTIONS). No model is called; nothing here names a client.

Every topic has one owner, two wordings, and the parts its answer must state. The questions are put one at a time, the second
wording only while the first has not settled the topic. Then each topic gets one status:

  confirmed    the owner stated every part, plainly, and no statement contradicts another
  conflicting  two statements give different values for the same thing
  uncertain    something was said, but not enough: a part is missing, the words are hedged, the statement is a general one that does
               not name this topic, someone other than the owner said it, or the reply is new and must be read by a person
  unanswered   nobody said anything about it: small talk, words that answer other topics, a failed call, or it was never asked

Only `confirmed` may be used as a rule. Every other topic is listed for its owner, with the replies word for word. A reply never
confirms a topic whose parts it does not state, so a refund rule says nothing about the approval limit. The file's `unknown`
entries are copied as they are: no answer can settle them here.

    python -m vdh.pipeline.prepared <questions.json> <conversation.jsonl>     judges a recorded interview again"""

from __future__ import annotations

import asyncio
import json
import random
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

from vdh.pipeline.coverage import reply_of
from vdh.store.db import utcnow
from vdh.world.client import WorldUnavailable, factory_accepted

STATUSES = ("confirmed", "conflicting", "uncertain", "unanswered")
SMALL_TALK = re.compile(r"^\s*(at \d{1,2}:\d\d\s*:|hello\b|hi\b|thanks\b)|\bask me (about|anything|something)\b|\bnot sure what you mean\b", re.I)
HEDGED = re.compile(r"\b(about|around|roughly|approximately|probably|perhaps|maybe|might|i think|i guess|i believe|not sure|don't know|do not know|"
                    r"no idea|usually|normally|often|most of the time|used to|no longer|for example|check with|up to you)\b", re.I)
WAITS_S = (1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0)  # after a 503, which means the question did not reach anybody
MAX_ASKED = 48  # Sim Hours allows 60 for an order; the rest is for the operator


def sentences(s: str) -> list[str]:
    return [x.strip() for x in re.split(r"(?<=[.!?;])\s+", " ".join(s.split())) if x.strip()]


def stated(reply: str, rx: str) -> list[str]:
    """The sentences that state it. A question states nothing; neither does small talk."""
    return [] if SMALL_TALK.search(reply) else [s for s in sentences(reply) if re.search(rx, s, re.I) and not s.endswith("?")]


def judge(topic: dict[str, Any], records: list[dict[str, Any]]) -> dict[str, Any]:
    """One topic against the whole interview. A record: qid, topic, persona_id (who answered), question, answer."""
    owner, parts = topic["owner"], topic["parts"]
    evidence: list[dict[str, Any]] = []
    plain: set[str] = set()
    values: dict[str, set[str]] = defaultdict(set)
    why: list[str] = []
    for r in records:
        reply = reply_of(r["answer"])
        for part, rx in parts.items():
            for s in stated(reply, rx):
                hedged, mine = bool(HEDGED.search(s)), r["persona_id"] == owner
                evidence.append({"part": part, "said_by": r["persona_id"], "quote": s, "qid": r["qid"], "question": r["question"]})
                if hedged:
                    why.append(f"{r['persona_id']} did not say it plainly ({r['qid']})")
                elif not mine:
                    why.append(f"{r['persona_id']} said it, but {owner} decides it ({r['qid']})")
                else:
                    plain.add(part)
                compare = topic.get("value") or {}
                for name, vx in (compare if isinstance(compare, dict) else {"": compare}).items():
                    for m in re.finditer(vx, s, re.I) if not hedged else []:
                        g = [x.lower() for x in m.groups() if x]
                        values[" ".join([name, *g[:-1]]).strip()].add(g[-1])
    out: dict[str, Any] = {"id": topic["id"], "owner": owner, "evidence": evidence}
    clash = {k: sorted(v) for k, v in values.items() if len(v) > 1}
    missing = [p for p in parts if p not in plain]
    if clash:
        return {**out, "status": "conflicting", "why": "different values were stated: " + "; ".join(f"{k} {' / '.join(v)}".strip() for k, v in clash.items())}
    if not missing:
        return {**out, "status": "confirmed", "why": ""}
    if evidence:
        return {**out, "status": "uncertain", "why": "; ".join([f"not stated: {', '.join(missing)}", *dict.fromkeys(why)])}
    for r in records if topic.get("related") else []:
        if said := stated(reply_of(r["answer"]), topic["related"]):
            return {**out, "status": "uncertain", "why": f"only a general statement, which does not name this topic: {said[0]!r} ({r['persona_id']}, {r['qid']})"}
    asked = [r for r in records if r["topic"] == topic["id"]]
    for r in asked:  # new words that fit no pattern: never dropped, never believed
        reply = reply_of(r["answer"])
        elsewhere = {x["topic"] for x in records if reply_of(x["answer"]) == reply}
        if reply.strip() and not SMALL_TALK.search(reply) and not r.get("answers") and elsewhere == {topic["id"]}:
            return {**out, "status": "uncertain", "why": f"a reply nobody has read yet: {reply!r} ({r['persona_id']}, {r['qid']})"}
    return {**out, "status": "unanswered", "why": f"{len(asked)} question(s) asked, no reply about it" if asked else "not asked"}


def report(spec: dict[str, Any], records: list[dict[str, Any]]) -> dict[str, Any]:
    topics = spec["topics"]
    for r in records:  # which topics a reply does speak about, so that it is not taken for something new elsewhere
        r["answers"] = [t["id"] for t in topics if any(stated(reply_of(r["answer"]), rx) for rx in t["parts"].values())]
    out = [judge(t, records) for t in topics]
    by_id = {t["id"]: t for t in topics}
    return {"asked": len(records), "topics": out, "unknown": spec.get("unknown", []),
            "count": {s: sum(t["status"] == s for t in out) for s in STATUSES},
            "escalate": [{"to": t["owner"], "topic": t["id"], "status": t["status"], "why": t["why"], "question": by_id[t["id"]]["ask"],
                          "until_then": by_id[t["id"]].get("until_then", "")} for t in out if t["status"] != "confirmed"]}


async def _ask_person(factory: Any, who: str, question: str) -> Any:
    """One question. Sent again only when the service said it did not serve it; after a timeout the person may have heard it."""
    for wait in (*WAITS_S, None):
        try:
            return await factory.call("ask_person", {"persona_id": who, "question": question}, deadline_s=30, once=True)
        except WorldUnavailable as e:
            if not e.refused or wait is None:
                raise
            await asyncio.sleep(wait * (1 + random.random() / 2))


async def ask(factory: Any, spec: dict[str, Any], *, order_id: str, conv_path: Path, ledger: Any = None, sim_run_id: str | None = None,
              virtual_now: str | None = None, max_asked: int = MAX_ASKED) -> dict[str, Any]:
    """Every topic once, then its second wording while the topic is not confirmed. One question at a time."""
    records: list[dict[str, Any]] = []
    conv_path.parent.mkdir(parents=True, exist_ok=True)

    async def put(t: dict[str, Any], wording: str) -> None:
        question, asked_at = t[wording], utcnow()
        who = t["owner"]
        try:
            r = await _ask_person(factory, who, question)
            d = r.data if isinstance(r.data, dict) else {}
            d = d["data"] if isinstance(d.get("data"), dict) else d
            if isinstance(d.get("reply"), str) and factory_accepted(r):
                answer, who = d["reply"], str(d.get("persona_id") or who)  # whoever the service says answered
            else:
                answer = f"(no answer: {r.text[:200]})"
        except Exception as e:  # noqa: BLE001 - recorded as it is
            answer = f"(ask_person failed: {type(e).__name__})"
        qa = {"qid": f"{order_id}-p{len(records) + 1}", "order_id": order_id, "sim_run_id": sim_run_id, "persona_id": who, "purpose": t["id"],
              "question": question, "answer": answer, "virtual_now": virtual_now, "asked_at": asked_at}
        if ledger is not None:
            ledger.append("conversations", qa)
        rec = {**qa, "topic": t["id"], "wording": wording, "asked_of": t["owner"], "source": "ask_person", "answered_at": utcnow()}
        with conv_path.open("a") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        records.append(rec)
    for t in spec["topics"]:
        for wording in ("ask", "again"):
            if len(records) < max_asked:
                await put(t, wording)
            if next(x for x in report(spec, records)["topics"] if x["id"] == t["id"])["status"] == "confirmed":
                break
    return {"order_id": order_id, **report(spec, records)}


def main(argv: list[str]) -> int:
    records = [json.loads(x) for x in Path(argv[1]).read_text().splitlines() if x.strip()]
    for r in records:
        r.setdefault("topic", None)
    res = report(json.loads(Path(argv[0]).read_text()), records)
    for t in res["topics"]:
        print(f"{t['status']:<12} {t['id']:<22} {t['owner']:<7} {t['why'][:160]}")
    for u in res["unknown"]:
        print(f"{'unknown':<12} {u['id']:<22} {'-':<7} {u['why']}")
    return int(bool(res["escalate"]))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
