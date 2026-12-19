"""The release gate of a hand-written app: what the recorded decision says for a good, a bad, a silent and a hanging check run."""
from __future__ import annotations

import asyncio
import json
import subprocess
from types import SimpleNamespace

import pytest

from vdh.config import Settings
from vdh.ledger.writer import Ledger
from vdh.pipeline import operator
from vdh.pipeline.operator import OperatorPipeline
from vdh.release.gate import GateRefused
from vdh.release.product_repo import ProductRepo

GOOD = "print('PASS pays_once'); print('PASS asks_first'); print('2 passed, 0 failed')"
COVER = {"rules": ["refund", "approval"], "checks": {"pays_once": ["refund"], "asks_first": ["approval"]}}


class Pipe(OperatorPipeline):
    """Only what comes before the app is loaded; the world is not needed for it."""

    def __init__(self, home, ledger):
        super().__init__(Settings(_env_file=None, vdh_home=home), SimpleNamespace(), ledger)
        self.orders = SimpleNamespace(set_state=lambda *a, **k: None)
        self.poll_s = 0.01

    def _row(self, order_id):
        return {"order_id": order_id, "run_id": "r1"}

    async def _live(self, pid, world):
        raise LookupError("released")  # reached only after the gate


def candidate(tmp_path, checks: str, cover=None, commit=None):
    home, pid = tmp_path / "home", "p"
    repo = ProductRepo(home / "products" / pid / "repo", pid)
    repo.init()
    (repo.path / "app").mkdir(exist_ok=True)
    (repo.path / "app/desk.py").write_text("x = 1\n")
    sha = commit or repo.commit("v1", issue="ISSUE-0001", run_id="r1")
    d = home / "checks" / pid / "v1"
    d.mkdir(parents=True)
    (d / "acceptance.py").write_text(checks)
    if cover:
        (d / "coverage.json").write_text(json.dumps(cover))
    (home / "products" / pid / "handover").mkdir()
    (home / "products" / pid / "handover" / "o.json").write_text(json.dumps({"version": 1, "commit": sha}))
    led = Ledger(tmp_path / "ledger")
    with pytest.raises(Exception) as e:
        asyncio.run(Pipe(home, led)._candidate("o", pid, {}, False, None))
    (gate,) = led.read("gate_decisions").records
    stages = led.read("stage_runs").records
    assert [s.stage for s in stages] == ["interview and app (operator)", "acceptance checks"] and stages[0].ended <= stages[1].started
    assert stages[1].outcome == ("ok" if gate.passed else "fail") and gate.commit == sha
    return e.value, gate


def test_a_good_candidate_passes_with_every_check_run_twice(tmp_path):
    e, gate = candidate(tmp_path, GOOD, COVER)
    assert isinstance(e, LookupError) and gate.passed and gate.checks_run == 4 and gate.rules == ["approval", "refund"]


@pytest.mark.parametrize("checks, cover, why", [
    ("print('PASS pays_once'); print('FAIL asks_first no'); print('1 passed, 1 failed'); raise SystemExit(1)", COVER, "FAIL asks_first"),
    ("", None, "incomplete"),                                                      # says nothing
    ("print('0 passed, 0 failed')", None, "incomplete"),                            # checked nothing
    ("print('PASS pays_once'); raise SystemExit(0)", COVER, "incomplete"),          # ended early
    ("print('PASS pays_once'); print('2 passed, 0 failed')", COVER, "incomplete"),  # the numbers disagree
    ("print('PASS pays_once'); print('1 passed, 0 failed')", COVER, "asks_first did not run"),
    ("import os, pathlib, sys; p = pathlib.Path(__file__).with_name('seen')\n"
     "try: p.mkdir(); print('1 passed, 0 failed')\nexcept FileExistsError: print('FAIL flaky'); sys.exit(1)", None, "FAIL flaky"),  # good once, bad once
])
def test_bad_silent_and_unsteady_checks_are_refused(tmp_path, checks, cover, why):
    e, gate = candidate(tmp_path, checks, cover)
    assert why in str(e) and not gate.passed and gate.reasons


def test_a_rule_without_a_check_is_refused(tmp_path):
    e, gate = candidate(tmp_path, GOOD, {**COVER, "rules": ["refund", "approval", "allergen"]})
    assert isinstance(e, GateRefused) and gate.uncovered_rules == ["allergen"]


def test_checks_that_hang_are_refused(tmp_path, monkeypatch):
    real = subprocess.run
    monkeypatch.setattr(operator.subprocess, "run", lambda cmd, **kw: real(cmd, **{**kw, "timeout": 1.0 if "acceptance.py" in str(cmd) else kw.get("timeout")}))
    e, gate = candidate(tmp_path, "import time; time.sleep(30)")
    assert "did not finish" in str(e) and not gate.passed and gate.reasons == ["no checks were run"] or "no checks were run" in gate.reasons


def test_a_commit_that_does_not_exist_is_refused(tmp_path):
    e, gate = candidate(tmp_path, GOOD, COVER, commit="0" * 40)
    assert not gate.passed and "no checks were run" in gate.reasons
