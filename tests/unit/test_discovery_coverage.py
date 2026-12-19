"""Open interview topics are found from the record alone, on the real interview of 18 Dec."""
from __future__ import annotations

import json
import re
from pathlib import Path

from vdh.pipeline.coverage import main, open_topics, reply_of

ROOT = Path(__file__).resolve().parents[2]
TOPICS = json.loads((ROOT / "checks/larkspur/topics.json").read_text())["topics"]
TALK = ROOT / "conversations/larkspur-pantry-ed7e6979/larkspur-order-1.jsonl"


def records() -> list[dict]:
    return [json.loads(x) for x in TALK.read_text().splitlines()]


def test_the_recorded_interview_leaves_topics_open():
    left = {t["id"] for t in open_topics(TOPICS, records())}
    answered = {t["id"] for t in TOPICS} - left
    assert answered == {"cutoffs", "allergen-swap", "missing-item", "spoiled-item", "refund-approval", "office-orders",
                        "duplicate-complaints", "address-cutoff"}
    assert {"price-source", "complaint-window", "more-than-left", "illness", "packing-report"} <= left  # asked, never answered
    assert main([str(ROOT / "checks/larkspur/topics.json"), str(TALK)]) == 1


def test_small_talk_and_failed_calls_are_not_answers():
    t = [{"id": "x", "answer": r"approval", "persona": "p", "ask": "?"}]
    for a in ("At 09:00: Refunds went up this month.", "(ask_person failed: WorldUnavailable)", '(no answer: {"error": "needs approval"})', ""):
        assert open_topics(t, [{"qid": "q1", "answer": a}]) == t, a
    assert open_topics(t, [{"qid": "q1", "answer": "Over 300 needs my approval."}]) == []
    assert reply_of('(no answer: {"ok": true, "data": {"reply": "Cut \\"off\\" at') == 'Cut \\"off\\" at'


def test_questions_fit_the_limit_and_patterns_compile():
    assert all(re.compile(t["answer"]) and len(t["ask"]) <= 500 and t["persona"] in {"aoife", "declan", "roisin", "tomas"} for t in TOPICS)
    assert len({t["id"] for t in TOPICS}) == len(TOPICS)
