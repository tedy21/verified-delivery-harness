"""The model's findings are checked by code, and the interview never touches the order (scripted model, no network)."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from vdh.ledger.writer import Ledger
from vdh.pipeline.interview import interview, problem
from vdh.world.client import CallResult, Outcome

SAID = {"q1": "Refunds of €300.00 or more need my approval."}


@pytest.mark.parametrize("f,why", [
    ({"qid": "q1", "quote": "€300.00 or more need my approval", "statement": "R7: 300 and above needs approval"}, None),
    ({"qid": "q9", "quote": "€300.00 or more need my approval", "statement": "x"}, "does not exist"),
    ({"qid": "q1", "quote": "Refunds above €300.00 need approval", "statement": "x"}, "not in the cited answer"),
    ({"qid": "q1", "quote": "", "statement": "x"}, "not in the cited answer"),
    ({"qid": "q1", "quote": "need my approval", "statement": "Over 300 needs approval within 7 days"}, "['300', '7']"),
    ({"qid": "q1", "quote": "€300.00 or more need my approval", "statement": "x", "said_by": "bob"}, "wrong person"),
])
def test_only_quoted_findings_count(f, why):
    got = problem({"said_by": "ann", **f}, SAID, {"q1": "ann"})
    assert got is None if why is None else why in got


class Model:
    def __init__(self, findings):
        self.findings = findings

    def complete(self, *, system, user, **kw):
        if "discovery agent" in system:
            first = "Asked so far (0)" in user
            text = json.dumps({"questions": [{"persona_id": "ann", "question": "Which refunds need approval?"}] if first else [], "done": not first})
        else:
            text = self.findings
        return SimpleNamespace(text=text, served_model="m-1", truncated=False)


class People:
    tools: dict = {}

    async def call(self, tool, args=None, **kw):
        d = {"people": [{"id": "ann"}]} if tool == "view" else {"reply": SAID["q1"]}
        return CallResult(tool, Outcome.OK, d, json.dumps(d), 1)


def run(tmp_path, findings):
    return asyncio.run(interview(Model(findings), Ledger(tmp_path), People(), provider="openai", model="m", order_id="o", sim_run_id=None,
                                 request_text="x", conv_path=tmp_path / "c.jsonl"))


def test_unsupported_findings_are_kept_apart(tmp_path):
    ok = {"topic": "a", "said_by": "ann", "statement": "300.00 needs approval", "qid": "o-model-q1", "quote": "€300.00 or more need my approval"}
    res = run(tmp_path, json.dumps({"findings": [ok, {**ok, "quote": "credit within 7 days"}], "open": []}))
    assert res["findings"] == [ok] and len(res["unsupported"]) == 1 and res["questions"] == 1 and res["model"] == "m-1"
    with pytest.raises(ValueError):
        run(tmp_path, "I could not do it.")


def test_operator_orders_go_on_whatever_the_interview_does(tmp_path, monkeypatch):
    from vdh.config import Settings
    from vdh.pipeline.operator import OperatorPipeline

    row = {"product_id": "p1", "kind": "new_product", "run_id": "r", "request_json": '{"request_text": "x"}', "virtual_now": '"2026"'}

    async def go(on, fails):
        s = Settings(_env_file=None, vdh_home=tmp_path / f"{on}{fails}", vdh_model_interview=on, vdh_builder_model="m", simhours_model_api_key=None)
        p = OperatorPipeline(s, None, Ledger(tmp_path / "l"), client_factory=lambda u, t: SimpleNamespace(connect=lambda: asyncio.sleep(0)))
        if not fails:
            p._interview_gw = SimpleNamespace(available=True)

            async def fake(*a, **kw):
                return {"findings": [1], "questions": kw["max_questions"]}
            monkeypatch.setattr("vdh.pipeline.interview.interview", fake)
        p._start_interview("o1", row, {"mcp_url": "u", "factory_token": "t"})
        await asyncio.gather(*p.interviews.values())
        f = s.home / "products/p1/evidence/findings/o1.json"
        return json.loads(f.read_text()) if f.exists() else None
    assert asyncio.run(go(False, False)) is None  # off unless asked for
    assert "no model configured" in asyncio.run(go(True, True))["error"]
    assert asyncio.run(go(True, False)) == {"findings": [1], "questions": 45}


class Cut(Model):
    """Plans and findings come back cut off at first."""

    def __init__(self):
        self.users, self.n = [], 0

    def complete(self, *, system, user, **kw):
        self.users.append(user)
        q = lambda s: json.dumps({"persona_id": "ann", "question": s})  # noqa: E731
        if "discovery agent" in system:
            self.n += 1
            text, cut = {1: ('{"questions": [' + q("Who approves refunds?") + ', {"persona_id": "ann", "quest', True),
                         2: ('{"questions": [', True),  # nothing can be saved: still not the end
                         3: ('{"questions": [' + q("Who approves? And when?") + "," + q("x" * 120) + '], "done": true}', False),
                         4: ('{"questions": [' + q("When is approval needed?") + '], "done": true}', False)}.get(self.n, ('{"questions": [], "done": true}', False))
            return SimpleNamespace(text=text, served_model="m-1", truncated=cut)
        ids = [x for x in ("o-model-q1", "o-model-q2") if f"[{x}]" in user]
        if len(ids) == 2:
            return SimpleNamespace(text='{"findings": [{"topic"', served_model="m-1", truncated=True)
        f = {"topic": "a", "statement": "needs approval", "qid": ids[0], "said_by": "ann", "quote": "need my approval"}
        return SimpleNamespace(text=json.dumps({"findings": [f], "open": ids}), served_model="m-1", truncated=False)


def go(tmp_path, model, rounds):
    return asyncio.run(interview(model, Ledger(tmp_path), People(), provider="openai", model="m", order_id="o", sim_run_id=None,
                                 request_text="x", conv_path=tmp_path / "c.jsonl", rounds=rounds))


def test_a_cut_off_answer_never_ends_the_interview(tmp_path):
    m = Cut()
    res = go(tmp_path, m, 6)
    assert [(r["asked"], r["cut_off"], r["too_long"], r["done"]) for r in res["rounds"]] == [
        (1, True, 0, False), (0, True, 0, False), (0, False, 2, False), (1, False, 0, False), (0, False, 0, True)]
    assert "Split them:\nWho approves? And when?" in m.users[3] and "Split them" not in m.users[4]
    assert "answered (the same words as in o-model-q1)" in m.users[4]
    assert res["complete"] and [f["qid"] for f in res["findings"]] == ["o-model-q1", "o-model-q2"] and len(res["open"]) == 2


def test_an_interview_that_ends_on_a_cut_round_is_reported_incomplete(tmp_path):
    assert go(tmp_path, Cut(), 2)["complete"] is False


def test_the_replay_never_lends_one_persons_words_to_another():
    import importlib.util
    from pathlib import Path

    f = Path(__file__).resolve().parents[2] / "checks/interview/run.py"
    spec = importlib.util.spec_from_file_location("interview_run", f)
    run = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(run)
    talk = [{"persona_id": "ann", "question": "Approval limit for refunds?", "answer": "(ask_person failed: WorldUnavailable)"},
            {"persona_id": "bob", "question": "Approval limit for refunds?", "answer": "Boxes close on Sunday at 18:00 every single week."}]
    r = run.Replay(talk, {}, [("bob", talk[1]["answer"])], {})
    assert r.reply("ann", "Approval limit for refunds?") == run.NOTHING and r.reply("bob", "Approval limit?").startswith("Boxes close")
