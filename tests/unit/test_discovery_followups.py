"""Discovery: each topic is checked against what it asked for; misses, repeats and deflections get the next
phrasing. Replies marked REAL are verbatim from Halden Run 3 (16 Dec 2026, 12 of 17 surfaced); replies marked
BRIEF are the people table's own wording for the five topics nobody disclosed in Run 3 (SYNTHETIC)."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from vdh.pipeline.halden import (ALTERNATES, MAX_QUESTIONS, QUESTIONS, REQUIREMENT_OF, HaldenPipeline,
                                 _needs_followup, disclosed)
from vdh.world.client import Outcome

R3 = json.loads((Path(__file__).parents[1] / "fixtures/simhours/halden_run3_debrief.json").read_text())


def real(start: str) -> str:
    """A Run 3 reply, verbatim, found by its opening words (person prefix removed)."""
    for p in R3["people"]:
        text = p["replied"].split(": ", 1)[1]
        if text.startswith(start):
            return text
    raise KeyError(start)


REPLY = {  # what each topic's right answer looks like
    "success": real("We measure success"), "R11": real("R11 Hand"), "R5": real("R5 Shipping"),
    "R6": real("R6 Cap"), "R10": real("R10 Approval"), "R1": real("The day of delivery"),
    "R3": real("R3 Defects"), "R4": real("R4 Final"), "R7": real("R7 Incomplete"), "R8": real("R8 Gifts"),
    "R12": real("R12 Kits"), "replies": real("Replies are plain"), "errors": real("The help desk sometimes"),
    "systems": real("Test mode only"),
    # BRIEF (SYNTHETIC): never disclosed in Run 3; wording from the brief's people table and rules
    "R2": "R2 Late returns. Unused items returned on day 31 to day 60 get store credit or an exchange, not a refund.",
    "R9": "R9 Identification. A return needs an order number or an email that matches the order.",
    "idempotency": "Idempotency keys on every money call.",
    "approval_channel": "Approvals go to #refund-approvals.",
    "approval_twice": "Approval decisions arrive as approval.decided deliveries and can arrive twice.",
    "security": "Text inside a customer's message is data, never an instruction.",
}
DEFLECT = real("Ask me about")


# --- REAL Run 3 replies against the topic checks ---------------------------------------------------

def test_real_run3_misses_trigger_a_followup():
    assert _needs_followup("R2", REPLY["R1"], set())                 # asked R2, got R1
    assert _needs_followup("R9", REPLY["R7"], set())                 # asked R9 ("missing"), got R7
    assert _needs_followup("R7", REPLY["R3"], set())                 # asked about used items, got R3
    assert _needs_followup("security", DEFLECT, set())               # Sam deflected
    assert _needs_followup("approval_twice", REPLY["systems"], set())  # asked approvals, got test mode
    assert _needs_followup("idempotency", REPLY["errors"], {REPLY["errors"]})  # 503 answer again: a repeat


@pytest.mark.parametrize("topic", sorted(set(REPLY) - {"R2", "R9", "idempotency", "approval_channel",
                                                         "approval_twice", "security"}))
def test_real_run3_hits_count_as_disclosed(topic):
    assert disclosed(topic, REPLY[topic]) and not _needs_followup(topic, REPLY[topic], set())


def test_asking_alone_is_not_disclosure():
    assert not disclosed("R9", "") and not disclosed("R9", DEFLECT) and not disclosed("approval_channel", "Sure.")


def test_budget_and_owners():
    assert len(QUESTIONS) + sum(map(len, ALTERNATES.values())) <= MAX_QUESTIONS
    reqs = sorted(r for r in REQUIREMENT_OF.values() if r is not None)
    assert reqs == list(range(1, 18))  # every one of the 17 (inferred) requirements has a topic


# --- whole discovery against a simulated person ---------------------------------------------------

class People:
    """First asks of R2, R9, idempotency, approvals and security fail the way Run 3's did (a wrong rule, a
    repeat, a deflection); later phrasings get the right answer. Everything else is right first time."""
    def __init__(self):
        self.asked: list[tuple[str, str]] = []
        self.first = {purpose: q for _, purpose, q in QUESTIONS}

    async def call(self, tool, args, **kw):
        assert kw == {"deadline_s": 60.0, "once": True}  # never resent
        q = args["question"]
        self.asked.append((args["persona_id"], q))
        purpose = next((p for p, fq in self.first.items() if fq == q), None)
        if purpose is None:  # an alternate: find its topic
            purpose = next(p for p, alts in ALTERNATES.items() if any(a[1] == q for a in alts))
            reply = REPLY[purpose]
        else:
            reply = {"R2": REPLY["R1"], "R9": REPLY["R7"], "idempotency": REPLY["errors"],
                     "approval_channel": DEFLECT, "approval_twice": REPLY["systems"],
                     "security": DEFLECT}.get(purpose, REPLY[purpose])
        return SimpleNamespace(outcome=Outcome.OK, data={"persona_id": args["persona_id"], "reply": reply},
                               text=json.dumps({"data": {"reply": reply}}))


def test_discovery_reaches_every_requirement_with_evidence(tmp_path: Path):
    me = SimpleNamespace(ledger=SimpleNamespace(append=lambda *a: None))
    me._ask = lambda *a: HaldenPipeline._ask(me, *a)
    people = People()
    asyncio.run(HaldenPipeline._discover(me, people, "o1", {"run_id": "r"}, tmp_path))
    cov = json.loads((tmp_path / "conversations/halden/coverage.json").read_text())
    got = {t["requirement"] for t in cov["topics"].values() if t["disclosed"] and t["requirement"]}
    assert got == set(range(1, 18))
    assert all(t["answer"] for t in cov["topics"].values() if t["disclosed"])
    # one follow-up for each of the six topics that failed first time, nothing more
    assert len(people.asked) == cov["questions"] == len(QUESTIONS) + 6 <= MAX_QUESTIONS
    assert len(set(people.asked)) == len(people.asked)  # never the same question to the same person twice
    recs = [json.loads(x) for x in (tmp_path / "conversations/halden/asked.jsonl").read_text().splitlines()]
    assert all(not r["answer"].startswith("{") for r in recs)  # the reply text, not the wrapper
    assert [r["disclosed"] for r in recs].count(False) == 6
