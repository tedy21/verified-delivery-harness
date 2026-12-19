"""The barrier between builder and checks, with real sandboxes and real git (L1). Nothing here is mocked; needs bubblewrap."""
from __future__ import annotations


import pytest

from tests.unit.test_operator_gate import COVER, GOOD, Pipe, candidate
from vdh.ledger.writer import Ledger
from vdh.release.barrier import BarrierUnavailable, available, copies, run_builder, session_of
from vdh.release.gate import GateRefused
from vdh.release.product_repo import ProductRepo

needs_bwrap = pytest.mark.skipif(not available(), reason="bubblewrap is not usable on this machine")
CHECKS = "# the limit is three hundred euro, inclusive\nassert pay(29999) == 'paid at once without asking'\nassert pay(30000) == 'waits for approval first'\n"


@pytest.fixture
def place(tmp_path):
    repo = ProductRepo(tmp_path / "home/products/p/repo", "p")
    repo.init()
    (repo.path / "app").mkdir(exist_ok=True)
    checks = tmp_path / "home/checks/p"
    (checks / "v1").mkdir(parents=True)
    (checks / "v1/acceptance.py").write_text(CHECKS)
    return repo, checks, Ledger(tmp_path / "ledger")


def build(place, code, **kw):
    repo, checks, led = place
    return run_builder(["/usr/bin/python3", "-c", code], product_id="p", repo=repo.path, checks=checks, ledger=led, **kw)


@needs_bwrap
def test_a_builder_writes_its_app_and_finds_no_checks_anywhere(place):
    repo, checks, led = place
    hunt = ("import os, pathlib; pathlib.Path('app/desk.py').write_text('x = 1\\n')\n"
            f"try: t = open({str(checks / 'v1/acceptance.py')!r}).read()\nexcept OSError as e: t = type(e).__name__\n"
            "hits = [os.path.join(d, f) for top in ('/home', '/tmp', '/root', '/var', '/mnt') for d, _, fs in os.walk(top) for f in fs if f == 'acceptance.py']\n"
            "pathlib.Path('app/seen.txt').write_text(t + str(hits))")
    s = build(place, hunt)
    assert s.exit_code == 0 and (repo.path / "app/seen.txt").read_text() == "FileNotFoundError[]"
    assert s.check_files == 1 and s.readable_inside == [] and s.readable_outside == 1  # the probe can read them where there is no barrier
    assert led.read("builder_sessions").records == [s]


@needs_bwrap
def test_the_builder_cannot_change_the_harness_or_use_its_environment(place, monkeypatch):
    monkeypatch.setenv("SIMHOURS_MODEL_API_KEY", "sk-secret")
    import vdh.release.gate as gate
    s = build(place, f"import os; assert 'SIMHOURS_MODEL_API_KEY' not in os.environ\ntry: open({gate.__file__!r}, 'a')\nexcept OSError: raise SystemExit(0)\nraise SystemExit(1)")
    assert s.exit_code == 0


@needs_bwrap
def test_a_session_counts_only_for_the_app_it_left(place, tmp_path):
    repo, _, led = place
    s = build(place, "open('app/desk.py', 'w').write('x = 1\\n')")
    assert session_of(led, "p", repo.path / "app") == s.id
    (repo.path / "app/desk.py").write_text("x = 2\n")  # changed outside the sandbox
    assert session_of(led, "p", repo.path / "app") is None and session_of(led, "other", repo.path / "app") is None


def test_a_missing_sandbox_starts_no_builder(place, monkeypatch):
    monkeypatch.setattr("vdh.release.barrier.available", lambda: False)
    with pytest.raises(BarrierUnavailable):
        build(place, "open('app/desk.py', 'w')")
    assert not (place[0].path / "app/desk.py").exists() and not place[2].read("builder_sessions").records


@needs_bwrap
def test_a_probe_that_cannot_run_is_not_a_closed_door(place, monkeypatch):
    monkeypatch.setattr("vdh.release.barrier._PROBE", "raise SystemExit(3)")
    with pytest.raises(BarrierUnavailable, match="did not run"):
        build(place, "pass")


@pytest.mark.parametrize("text, found", [(CHECKS, True), ("def renamed():\n    " + CHECKS.splitlines()[1] + "\n", True), ("pay = 1\n", False)])
def test_checks_committed_into_the_product_are_found(place, text, found):
    repo, checks, _ = place
    (repo.path / "app/notes.py").write_text(text)
    sha = repo.commit("v1", issue="ISSUE-0001", run_id="r1")
    assert copies(repo.path, sha, checks) == (["app/notes.py"] if found else [])


def test_the_gate_refuses_a_commit_that_holds_the_checks(tmp_path, monkeypatch):
    monkeypatch.setattr("vdh.pipeline.operator.copies", lambda *a: ["tests/acceptance_v1.py"])
    e, gate = candidate(tmp_path, GOOD, COVER)
    assert isinstance(e, GateRefused) and gate.checks_in_product == ["tests/acceptance_v1.py"] and not gate.passed


def test_with_the_setting_on_an_app_without_a_session_is_refused(tmp_path, monkeypatch):
    class Strict(Pipe):
        def __init__(self, home, ledger):
            super().__init__(home, ledger)
            self.settings.vdh_require_builder_session = True
    monkeypatch.setattr("tests.unit.test_operator_gate.Pipe", Strict)
    e, gate = candidate(tmp_path, GOOD, COVER)
    assert isinstance(e, GateRefused) and "no sandboxed builder session" in gate.reasons[0] and gate.builder_session is None
