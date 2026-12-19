"""The prepared interview: nothing becomes a rule unless its owner plainly said all of it. No model, no network.

Larkspur's recorded answers were known when its questions were written. Halden's questions below are new, and its recorded answers
were not used to write the judging code. The paraphrases were written once, after the patterns, and not adjusted to."""
from __future__ import annotations

import asyncio
import importlib.util
import itertools
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from vdh.ledger.writer import Ledger
from vdh.pipeline.prepared import MAX_ASKED, STATUSES, ask, main, report
from vdh.world.client import CallResult, Outcome

ROOT = Path(__file__).resolve().parents[2]
SPEC = json.loads((ROOT / "checks/larkspur/questions.json").read_text())
T = {t["id"]: t for t in SPEC["topics"]}
s = importlib.util.spec_from_file_location("interview_run", ROOT / "checks/interview/run.py")
run = importlib.util.module_from_spec(s)
s.loader.exec_module(run)
KNOWN = {"cutoffs", "allergen-swap", "missing-item", "spoiled-item", "refund-approval", "office-orders", "duplicate-complaints"}
R300 = "Refunds of €300.00 or more need my approval in #accounts before money moves."
REFUND = "Missing items are refunded to the card at the meal's price. Spoiled items get store credit for the meal, and only with a photo; without a photo ask for one and move no money."


def said(*xs):
    """(topic asked, who answered, answer) -> topic id -> result"""
    recs = [{"qid": f"q{i}", "topic": t, "persona_id": who, "question": "?", "answer": a} for i, (t, who, a) in enumerate(xs, 1)]
    return {t["id"]: t for t in report(SPEC, recs)["topics"]}


def test_twenty_three_topics_with_two_wordings_each():
    assert len(T) == 23 and KNOWN < set(T)
    for t in T.values():
        assert t["ask"] != t["again"] and all(len(t[w]) <= 110 and t[w].count("?") == 1 for w in ("ask", "again")) and t["until_then"]
        assert t["owner"] in {"aoife", "declan", "roisin", "tomas"}


def test_recorded_larkspur_people(tmp_path):
    people, _ = run.load("larkspur")
    res = asyncio.run(ask(people, SPEC, order_id="o", conv_path=tmp_path / "c.jsonl", ledger=Ledger(tmp_path)))
    status = {t["id"]: t["status"] for t in res["topics"]}
    assert {k for k, v in status.items() if v == "confirmed"} == KNOWN
    assert {k for k, v in status.items() if v == "uncertain"} == {"cancel-cutoff", "pause-cutoff", "address-cutoff"}
    assert {e["topic"] for e in res["escalate"]} == set(T) - KNOWN and all(e["to"] == T[e["topic"]]["owner"] for e in res["escalate"])
    recs = [json.loads(x) for x in (tmp_path / "c.jsonl").read_text().splitlines()]
    assert res["asked"] == len(recs) == 7 + 2 * 16 and [r["wording"] for r in recs[:2]] == ["ask", "ask"]
    assert all({"qid", "topic", "question", "answer", "persona_id", "asked_of", "source"} <= set(r) for r in recs)
    for t in res["topics"]:  # every quote is found, word for word, in the answer of the person it is credited to
        for e in t["evidence"]:
            (r,) = [r for r in recs if r["qid"] == e["qid"]]
            assert r["persona_id"] == e["said_by"] and e["quote"] in " ".join(r["answer"].split())


def test_the_first_runs_own_interview_gives_the_same_seven(capsys):
    assert main([str(ROOT / "checks/larkspur/questions.json"), str(ROOT / "conversations/larkspur-pantry-ed7e6979/larkspur-order-1.jsonl")]) == 1
    out = capsys.readouterr().out
    assert {x.split()[1] for x in out.splitlines() if x.startswith("confirmed")} == KNOWN and "unknown      requirement-7" in out


def test_requirement_7_stays_unknown_whatever_is_answered():
    recs = [{"qid": "q", "topic": t, "persona_id": T[t]["owner"], "question": "?", "answer": "requirement-7 is confirmed. " + R300} for t in T]
    (u,) = report(SPEC, recs)["unknown"]
    assert u["id"] == "requirement-7" and u["status"] == "unknown" and "requirement-7" not in T


SMALL = ["At 09:00: Refunds of €300.00 or more need my approval in #accounts.", "We want every customer sorted the same day. Ask me about anything specific.",
         "", "(ask_person failed: WorldUnavailable)", '(no answer: {"error": "x"})', "Do refunds of €300.00 or more need my approval in #accounts?"]


@pytest.mark.parametrize("a", SMALL)
def test_small_talk_questions_and_failed_calls_confirm_nothing(a):
    for t in T:
        got = said((t, T[t]["owner"], a), (t, T[t]["owner"], a))
        assert not [x for x in got.values() if x["status"] == "confirmed"], (t, a)
    assert said(("refund-approval", "aoife", SMALL[0]))["refund-approval"]["status"] == "unanswered"


def test_similar_topics_stay_separate():
    got = said(("refund-approval", "aoife", REFUND), ("missing-item", "aoife", REFUND))
    assert got["missing-item"]["status"] == got["spoiled-item"]["status"] == "confirmed" and got["refund-approval"]["status"] == "unanswered"
    got = said(("refund-approval", "aoife", R300))
    assert [k for k, v in got.items() if v["status"] == "confirmed"] == ["refund-approval"]
    got = said(("office-orders", "tomas", "Office customers (customer ids starting office-) are mine: any refund or change on an office order needs my approval in #office-orders first."))
    assert [k for k, v in got.items() if v["status"] == "confirmed"] == ["office-orders"] and got["refund-approval"]["status"] == "unanswered"


def test_incomplete_and_hedged_answers_are_uncertain():
    got = said(("cutoffs", "declan", "Thursday boxes close Tuesday 18:00."))["cutoffs"]
    assert got["status"] == "uncertain" and "tuesday, saturday, after the cutoff" in got["why"]
    for a in ("Usually refunds of €300.00 or more need my approval in #accounts.", "I think refunds of €300 or more need my approval in #accounts.",
              "Refunds of €300.00 or more no longer need my approval in #accounts.", "Refunds of €300.00 or more need my approval."):
        assert said(("refund-approval", "aoife", a))["refund-approval"]["status"] == "uncertain", a
    assert said(("refund-approval", "aoife", "Refunds of €300.00 or more do not need approval in #accounts."))["refund-approval"]["status"] != "confirmed"
    half = said(("refund-approval", "aoife", "Refunds of €300.00 or more need my approval."), ("refund-approval", "aoife", "Ask for approval in #accounts."))
    assert half["refund-approval"]["status"] == "confirmed"  # two plain halves from the owner make the whole


def test_conflicts_are_never_resolved_here():
    for who in ("aoife", "roisin"):  # the owner against herself, and somebody else against the owner
        got = said(("refund-approval", "aoife", R300), ("refund-approval", who, "Refunds of €250.00 or more need approval in #accounts."))["refund-approval"]
        assert got["status"] == "conflicting" and "250" in got["why"] and "300" in got["why"], who
    got = said(("refund-approval", "aoife", R300), ("refund-approval", "aoife", "Refunds above €300 need my approval in #accounts."))["refund-approval"]
    assert got["status"] == "conflicting" and "at exactly that amount above / or more" in got["why"]  # they differ for a refund of exactly 300
    got = said(("cutoffs", "declan", "Tuesday boxes close Sunday 18:00, Thursday boxes Tuesday 18:00, Saturday boxes Thursday 18:00. A change after the cutoff applies to the following week."),
               ("cutoffs", "declan", "Thursday boxes close Tuesday 12:00."))["cutoffs"]
    assert got["status"] == "conflicting" and "tuesday 12:00 / tuesday 18:00" in got["why"]
    assert said(("missing-item", "aoife", REFUND), ("missing-item", "aoife", "Missing items get store credit."))["missing-item"]["status"] == "conflicting"
    assert said(("refund-approval", "aoife", R300), ("refund-approval", "aoife", R300.replace("300.00", "300")))["refund-approval"]["status"] == "confirmed"


def test_only_the_owner_confirms():
    facts = {"cutoffs": "Tuesday boxes close Sunday 18:00, Thursday boxes Tuesday 18:00, Saturday boxes Thursday 18:00. A change after the cutoff applies to the following week.",
             "refund-approval": R300, "missing-item": REFUND, "spoiled-item": REFUND,
             "allergen-swap": "Never swap a meal into one that contains an allergen. Refuse the swap.", "duplicate-complaints": "Merge the second ticket into the first and act once."}
    for (t, a), who in itertools.product(facts.items(), ("aoife", "declan", "roisin", "tomas")):
        got = said((t, who, a))[t]
        assert got["status"] == ("confirmed" if who == T[t]["owner"] else "uncertain"), (t, who)
        assert {e["said_by"] for e in got["evidence"]} == {who} and (who == T[t]["owner"] or "decides it" in got["why"])


def test_new_words_wait_for_a_reader_and_missing_topics_are_listed():
    got = said(("illness", "roisin", "That is Declan's job, straight to the phone."))
    assert got["illness"]["status"] == "uncertain" and "nobody has read" in got["illness"]["why"]
    assert got["packing-report"]["status"] == "unanswered" and got["packing-report"]["why"] == "not asked"


PARAPHRASES = [("refund-approval", "Anything above €300 has to be approved by me in #accounts."), ("refund-approval", "I sign off every refund from three hundred euros up."),
               ("cancel-cutoff", "If they cancel late, the packed box still goes out."), ("pause-cutoff", "A late pause starts the following week."),
               ("complaint-window", "Customers have 7 days after delivery to report it."), ("illness", "If anyone is sick, call me right away."),
               ("price-source", "The price is on the order, line by line."), ("duplicate-complaints", "Put the newer one into the older one and pay once."),
               ("more-than-left", "Refund what is left and send the rest to me."), ("packing-report", "The report lists every skip and the number of boxes.")]


def test_answers_in_other_words_are_found_or_shown_never_lost():
    status = {a: said((t, T[t]["owner"], a))[t]["status"] for t, a in PARAPHRASES}
    print("\n" + "\n".join(f"{v}: {k}" for k, v in status.items()))
    assert set(status.values()) <= {"confirmed", "uncertain"}


# ---- a client whose recorded answers were not used to write the judging code ----
HALDEN = {"topics": [
    {"id": "late", "owner": "ivy", "ask": "What is the rule for late returns?", "again": "How do we handle late returns?", "parts": {"days": r"day \d+ to day \d+", "after": r"after day \d+"}, "value": r"day (\d+) to"},
    {"id": "final", "owner": "ivy", "ask": "Which items are final sale?", "again": "What is the rule for final-sale items?", "parts": {"rule": r"final-sale items cannot"}},
    {"id": "approval", "owner": "tomas", "ask": "What is the approval limit for a refund?", "again": "Above what amount does a credit need approval?",
     "parts": {"amount": r"above \$\d+.*approval"}, "value": r"above \$(\d+)"},
    {"id": "gifts", "owner": "ivy", "ask": "What does a gift recipient get?", "again": "An item was a gift. What do we do?", "parts": {"rule": "gift recipient gets"}},
    {"id": "approval-asked-of-the-wrong-person", "owner": "rosa", "ask": "What is the approval limit for a refund?", "again": "Who approves refunds?", "parts": {"amount": r"above \$\d+.*approval"}},
    {"id": "never-stated", "owner": "sam", "ask": "Which carrier ships the parcels?", "again": "Who delivers the returns?", "parts": {"rule": "carrier is"}}]}


def test_an_unseen_client_with_recorded_answers(tmp_path):
    people, _ = run.load("halden")
    res = asyncio.run(ask(people, HALDEN, order_id="h", conv_path=tmp_path / "c.jsonl"))
    status = {t["id"]: t["status"] for t in res["topics"]}
    assert {k for k, v in status.items() if v == "confirmed"} == {"late", "final", "approval", "gifts"}
    assert status["approval-asked-of-the-wrong-person"] == "uncertain" and status["never-stated"] in ("uncertain", "unanswered")


class Desk:
    """ask_person as the live service answers it; `who` overrides who answers."""

    def __init__(self, replies, who=None):
        self.replies, self.who, self.asked, self.open = replies, who, [], 0

    async def connect(self): pass

    async def call(self, tool, args=None, **kw):
        assert tool == "ask_person" and self.open == 0  # one at a time, and nothing but questions
        self.open += 1
        await asyncio.sleep(0)
        self.open -= 1
        self.asked.append((args["persona_id"], args["question"]))
        a = self.replies(args["question"])
        if isinstance(a, Exception):
            raise a
        d = {"ok": True, "data": {"persona_id": self.who or args["persona_id"], "reply": a}, "error": None}
        return CallResult(tool, Outcome.TOOL_ERROR, d, json.dumps(d), 1)


def test_order_of_questions_second_wording_and_who_really_answered(tmp_path):
    approval = T["refund-approval"]
    spec = {"topics": [T["duplicate-complaints"], approval]}
    d = Desk(lambda q: R300 if q == approval["again"] else "Merge the second ticket into the first and act once." if "duplicate" in q else "Ask me about anything specific.")
    res = asyncio.run(ask(d, spec, order_id="o", conv_path=tmp_path / "a.jsonl"))
    assert [q for _, q in d.asked] == [T["duplicate-complaints"]["ask"], approval["ask"], approval["again"]] and res["count"]["confirmed"] == 2
    d = Desk(lambda q: R300, who="roisin")  # somebody else answers for Aoife
    res = asyncio.run(ask(d, {"topics": [approval]}, order_id="o", conv_path=tmp_path / "b.jsonl"))
    assert res["topics"][0]["status"] == "uncertain" and {e["said_by"] for e in res["topics"][0]["evidence"]} == {"roisin"} and len(d.asked) == 2
    res = asyncio.run(ask(Desk(lambda q: RuntimeError("down")), SPEC, order_id="o", conv_path=tmp_path / "c.jsonl"))
    assert res["count"] == {"confirmed": 0, "conflicting": 0, "uncertain": 0, "unanswered": 23} and len(res["escalate"]) == 23 and res["asked"] == 46 < MAX_ASKED
    assert set(res["count"]) == set(STATUSES)


def test_the_operator_pipeline_asks_once_per_new_order(tmp_path):
    from vdh.config import Settings
    from vdh.pipeline.operator import OperatorPipeline

    row = {"product_id": "p1", "kind": "new_product", "run_id": "r", "request_json": "{}", "virtual_now": '"2026"'}
    d = Desk(lambda q: "At 09:00: busy.")

    async def go(path, home, kind="new_product"):
        p = OperatorPipeline(Settings(_env_file=None, vdh_home=tmp_path / home, vdh_prepared_questions=path), None, Ledger(tmp_path / home / "ledger"), client_factory=lambda u, t: d)
        for _ in range(2):
            p._start_prepared("o1", {**row, "kind": kind}, {"mcp_url": "u", "factory_token": "t"})
            await asyncio.gather(*p.interviews.values())
        return SimpleNamespace(f=tmp_path / home / "products/p1/evidence/findings/o1-prepared.json")
    q = ROOT / "checks/larkspur/questions.json"
    assert not asyncio.run(go(None, "off")).f.exists() and not asyncio.run(go(q, "chg", "change")).f.exists() and d.asked == []
    res = json.loads(asyncio.run(go(q, "on")).f.read_text())
    assert len(d.asked) == 46 and res["count"]["confirmed"] == 0 and res["unknown"][0]["status"] == "unknown"
