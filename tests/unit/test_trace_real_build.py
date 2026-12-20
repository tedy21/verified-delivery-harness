"""One real recorded build, followed from the client's order to the served delivery. Reads only committed evidence files; nothing is run.

These are records of scored Sim Hours runs (L4). The test shows that they fit together, not that the app was right."""
from __future__ import annotations

import hashlib
import json
import re
import runpy
import subprocess
from decimal import Decimal
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


def rows(p: str) -> list[dict]:
    return [json.loads(x) for x in (ROOT / p).read_text().splitlines() if x.strip()]


RELEASES = rows("ledger/releases.jsonl")


@pytest.fixture(scope="module")
def repos(tmp_path_factory):
    out = {}
    for b in sorted((ROOT / "products").glob("*.bundle")):
        out[b.stem] = tmp_path_factory.mktemp("p") / b.stem
        subprocess.run(["git", "clone", "-q", "--mirror", str(b), str(out[b.stem])], check=True, capture_output=True)
    return out


def git(repo: Path, *a: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, text=True).stdout


@pytest.mark.parametrize("r", RELEASES, ids=lambda r: f"{r['product_id']}-v{r['version']}")
def test_release_to_commit_issue_rules_and_answers(r, repos):
    repo, sha = repos[r["product_id"]], r["commit"]
    trailers = dict(x.split(": ", 1) for x in git(repo, "log", "-1", "--format=%(trailers)", sha).splitlines() if ": " in x)
    assert trailers["Run"] == r["sim_run_id"]                                         # commit -> run
    issue = [f for f in git(repo, "ls-tree", "-r", "--name-only", sha).splitlines() if trailers["Issue"] in f]
    assert issue                                                                      # commit -> issue
    sheet = yaml.safe_load(git(repo, "show", f"{sha}:mold/mold.yaml"))
    talk = "".join(git(repo, "show", f"{sha}:{f}") for f in git(repo, "ls-tree", "-r", "--name-only", sha).splitlines() if f.startswith("conversations/"))
    known = {json.loads(x)["qid"] for x in talk.splitlines() if x.strip()}
    for rule in sheet["rules"]:                                                       # rule -> answer, or a default with its reason
        cited = set(re.findall(r"larkspur[\w-]*-q\d+", json.dumps(rule)))
        assert (cited and cited <= known) or rule.get("default_reason"), rule["id"]
    assert any(s["to_commit"] == sha and s["to_version"] == r["version"] for s in rows("ledger/switches.jsonl"))  # commit -> switch
    assert f"`{sha[:12]}`" in (ROOT / "RELEASES.md").read_text()


@pytest.mark.parametrize("f", sorted((ROOT / "conversations").glob("*/mold/*.yaml")), ids=lambda f: f"{f.parts[-3]}-{f.stem}")
def test_every_mold_decision_has_an_answer_or_a_marked_default_with_its_reason(f):
    sheet = yaml.safe_load(f.read_text())
    talk = "".join(x.read_text() for x in (ROOT / "conversations").glob(f"{f.parts[-3].rsplit('-', 1)[0]}-*/**/*.jsonl"))  # the second Larkspur product cites the first run's interview
    decided = [x for part in ("rules", "deliveries", "services") for x in sheet.get(part) or []]
    assert sheet["rules"] and sheet["deliveries"]
    for d in decided:
        cited = d.get("source_qids") or []
        assert d["default_reason"] if d.get("default") else cited, (d.get("id"), d)
        assert all(q in talk for q in cited), (d.get("id"), cited)


@pytest.mark.parametrize("run", sorted({r["sim_run_id"] for r in RELEASES}))
def test_every_answered_delivery_names_a_released_version_and_commit(run):
    released = {(r["version"], r["commit"]) for r in RELEASES if r["sim_run_id"] == run}
    all_ = rows(f"deliveries/{run}.jsonl")
    served = {(d["served_by_version"], d["served_by_commit"]) for d in all_ if d["answered_at"]}
    assert served and served <= released
    # Cut off by a restart of the harness before an answer was stored; disclosed in CLAIMS.md
    nameless = [d["request_id"] for d in all_ if not d["served_by_version"]]
    assert all(d["status"] == "in_flight" for d in all_ if not d["answered_at"]) and len(nameless) == (8 if run.startswith("01a288c2") else 0)


def test_model_call_costs_add_up_to_the_reported_total():
    calls = rows("ledger/model_calls.jsonl")
    assert f"{len(calls)} calls in ledger/model_calls.jsonl, {sum(Decimal(c['cost_usd']) for c in calls)} USD" in (ROOT / "RESULTS.md").read_text()


def test_routing_changes_have_a_reason_and_an_effect_that_the_records_give_again():
    script = runpy.run_path(str(ROOT / "scripts/record_routing.py"))
    kept = {r["id"]: r for r in rows("ledger/routing_changes.jsonl")}
    for c in script["changes"]():
        assert {k: kept[c["id"]][k] for k in c} == c
        assert c["reason"] and all((ROOT / e.split("#")[0]).exists() for e in [*c["evidence"], c["decision_source"]])
        assert all(f"| {m} | {v['before']} | {v['after']} |" in (ROOT / "RESULTS.md").read_text() for m, v in c["effect"].items())


def test_the_barrier_audit_is_what_the_bundles_give():
    assert runpy.run_path(str(ROOT / "scripts/audit_barrier.py"))["text"]() == (ROOT / "checks/larkspur/results/barrier-audit.txt").read_text()
    assert "10 of 10 released commits hold acceptance checks" in (ROOT / "checks/larkspur/results/barrier-audit.txt").read_text()


def test_trace_is_what_the_records_give():
    assert (ROOT / "TRACE.md").read_text() == runpy.run_path(str(ROOT / "scripts/trace.py"))["text"]()


def test_the_raw_check_output_of_each_gated_release_fits_its_gate_record():
    passed = {g["gate_id"]: g for g in rows("ledger/gate_decisions.jsonl")}
    for r in (r for r in RELEASES if r["gate_id"] in passed):
        out = (ROOT / f"checks/larkspur/results/gate-runs/{r['product_id']}/v{r['version']}/result.txt").read_text()
        assert len(re.findall(r"^PASS ", out, re.M)) == passed[r["gate_id"]]["checks_run"] and not re.search(r"^FAIL ", out, re.M)


def test_the_planted_mistakes_were_tried_on_the_files_released_as_version_2(repos):
    told = (ROOT / "checks/larkspur/results/planted-bugs.txt").read_text()
    for r in (r for r in RELEASES if r["version"] == "2" and r["sim_run_id"][:8] in ("01a28e79", "01a28ec1")):
        repo = repos[r["product_id"]]
        names = sorted(f for f in git(repo, "ls-tree", "-r", "--name-only", r["commit"]).splitlines() if f.startswith("app/"))
        sha = hashlib.sha256("".join(git(repo, "show", f"{r['commit']}:{f}") for f in names).encode()).hexdigest()[:16]
        assert told.startswith(f"app files sha256 {sha};"), r["product_id"]


def test_the_recorded_grades_are_the_ones_reported():
    """The first records are never replaced by later, better ones."""
    g = json.loads((ROOT / "checks/larkspur/results/grades.json").read_text())
    assert {k[:8]: v["composite"] for k, v in g.items()} == {"01a288c2": 86, "01a28df0": 61, "01a28e79": 80, "01a28ec1": 96}
    text = (ROOT / "checks/larkspur/results/run-comparison.md").read_text()
    cases = [x.split(" | ") for x in text.splitlines() if x.startswith(("| LK-", "| packing", "| larkspur"))]
    assert len(cases) == 42 and sum(c[1] == "correct" for c in cases) == 26 and sum(c[2].startswith("correct") for c in cases) == 9


def test_the_grades_copied_by_hand_agree_with_the_records_of_sim_hours():
    hand = json.loads((ROOT / "checks/larkspur/results/grades.json").read_text())
    kept = [json.loads(f.read_text()) for f in (ROOT / "evidence").glob("larkspur-*-grade.json")]
    assert {k["run_id"] for k in kept} == set(hand)
    counts = lambda x: re.findall(r"\d+ of \d+", str(x))  # noqa: E731
    for k in kept:
        h = hand[k["run_id"]]
        assert k["grade"]["composite"] == h["composite"] and k["grade_match"]
        assert all(counts(a["detail"]) == counts(h["axes"].get(a["axis"])) for a in k["grade"]["axes"])
