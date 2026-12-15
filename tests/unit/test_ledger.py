import json
import threading
from decimal import Decimal

import pytest

from vdh.ledger.schemas import ModelCall, QA, StageRun
from vdh.ledger.writer import Ledger, LedgerCorrupt, LedgerError


def stage_run(i=1, cost="0.0123"):
    return dict(
        id=f"sr-{i:06d}", product_id="p1", order_id="o1", sim_run_id="run-x", stage="implement",
        harness="claude-code", model="m", cost_usd=cost, cost_basis="price_table",
        started="2026-12-15T00:00:00Z", ended="2026-12-15T00:01:00Z", duration_ms=60000, outcome="ok",
    )


def test_round_trip_and_decimal_as_string(tmp_path):
    led = Ledger(tmp_path)
    rec = led.append("stage_runs", stage_run())
    assert isinstance(rec, StageRun) and rec.cost_usd == Decimal("0.0123")
    line = json.loads((tmp_path / "stage_runs.jsonl").read_text())
    assert line["cost_usd"] == "0.0123" and line["schema"] == "stage_run.v1"
    back = led.read("stage_runs")
    assert back.records == [rec] and back.torn_lines == []


def test_float_money_rejected(tmp_path):
    with pytest.raises(LedgerError):
        Ledger(tmp_path).append("stage_runs", stage_run(cost=0.1))


def test_unknown_field_and_kind_rejected(tmp_path):
    led = Ledger(tmp_path)
    with pytest.raises(LedgerError):
        led.append("stage_runs", {**stage_run(), "surprise": 1})
    with pytest.raises(LedgerError):
        led.append("nope", stage_run())
    with pytest.raises(LedgerError):
        led.append("stage_runs", ModelCall(id="m", model="x", ok=True))


def test_question_length_limit(tmp_path):
    with pytest.raises(LedgerError):
        Ledger(tmp_path).append(
            "conversations",
            dict(qid="q", order_id="o", persona_id="p", purpose="x", question="a" * 501, answer="", asked_at="t"),
        )
    Ledger(tmp_path).append(
        "conversations",
        QA(qid="q", order_id="o", persona_id="p", purpose="x", question="a" * 500, answer="", asked_at="t"),
    )


def test_no_update_or_delete_api():
    assert not any(hasattr(Ledger, n) for n in ("update", "delete", "remove", "truncate", "rewrite"))


def test_concurrent_appends_produce_whole_lines(tmp_path):
    led = Ledger(tmp_path)

    def worker(base):
        for i in range(50):
            led.append("stage_runs", stage_run(base + i))

    ts = [threading.Thread(target=worker, args=(k * 1000,)) for k in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    res = led.read("stage_runs")
    assert len(res.records) == 400 and res.torn_lines == []
    assert len({r.id for r in res.records}) == 400


def test_torn_line_reported_and_next_append_starts_clean(tmp_path):
    led = Ledger(tmp_path)
    led.append("stage_runs", stage_run(1))
    with open(tmp_path / "stage_runs.jsonl", "ab") as f:
        f.write(b'{"schema":"stage_run.v1","id":"sr-0')  # simulated crash mid-write
    assert led.read("stage_runs").torn_lines == [2]
    led.append("stage_runs", stage_run(2))
    res = led.read("stage_runs")
    assert [r.id for r in res.records] == ["sr-000001", "sr-000002"]
    assert res.torn_lines == [2]  # the fragment stays visible


def test_tampered_line_is_corruption_not_ignored(tmp_path):
    led = Ledger(tmp_path)
    led.append("stage_runs", stage_run(1))
    p = tmp_path / "stage_runs.jsonl"
    obj = json.loads(p.read_text())
    obj["cost_usd"] = 0.5  # hand-edited float
    p.write_text(json.dumps(obj) + "\n")
    with pytest.raises(LedgerCorrupt):
        led.read("stage_runs")
