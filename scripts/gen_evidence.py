"""Generate the Final 3 evidence files from the harness's own records only. Findings written by hand are
kept apart, in docs/evidence_notes/, and are appended under a heading that says so.

Sources: <home>/harness.db (orders, deliveries), <home>/ledger/*.jsonl, <home>/products/*/evidence/conversations.
Writes, at the repository root: deliveries/<sim_run_id>.jsonl, ledger/*.jsonl, conversations/<product>/...,
RELEASES.md, RESULTS.md. Each release commit is checked against git (the harness repo for the Halden reference
app, the product repo for generic products); a commit that is not found is flagged, never hidden.

    python scripts/gen_evidence.py [--home var] [--out .]
"""

from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import subprocess
from collections import defaultdict
from decimal import Decimal
from pathlib import Path


def _git(repo: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else ""


def commit_exists(repo: Path, sha: str) -> bool | str:
    """True: reachable from a branch or tag. A string: the object exists but no ref reaches it (says which
    referenced commit has the same tree). False: not found."""
    if not sha or not ((repo / ".git").exists() or (repo / "HEAD").exists()):
        return False
    if not _git(repo, "cat-file", "-t", sha):
        return False
    if _git(repo, "branch", "-a", "--contains", sha) or _git(repo, "tag", "--contains", sha):
        return True
    tree = _git(repo, "rev-parse", f"{sha}^{{tree}}")
    twin = next((c for c in _git(repo, "log", "--all", "--format=%H %T").splitlines()
                 if c.split()[1] == tree and c.split()[0] != sha), "")
    return "no branch or tag reaches it" + (f"; identical tree to {twin.split()[0][:12]} (history rewritten)" if twin else "")


def read_jsonl(p: Path) -> list[dict]:
    if not p.exists():
        return []
    out = []
    for line in p.read_text().splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            pass  # torn line: reported by the ledger reader
    return out


def notes(name: str) -> str:
    p = Path(__file__).resolve().parents[1] / "docs" / "evidence_notes" / name
    return f"\n# Notes written by hand\n\n{p.read_text()}" if p.exists() else ""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--home", default="var")
    ap.add_argument("--out", default=".")
    a = ap.parse_args(argv)
    home, out = Path(a.home), Path(a.out)
    harness_repo = Path(__file__).resolve().parents[1]
    db = sqlite3.connect(f"file:{home / 'harness.db'}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    orders = [dict(r) for r in db.execute("SELECT * FROM orders ORDER BY created_at")]
    run_of = {}
    for o in orders:
        if o["product_id"]:
            run_of[o["product_id"]] = o["run_id"]

    # deliveries/<run>.jsonl
    ddir = out / "deliveries"
    ddir.mkdir(exist_ok=True)
    per_run: dict[str, list[dict]] = defaultdict(list)
    for d in db.execute("SELECT * FROM deliveries ORDER BY received_at"):
        run = run_of.get(d["product_id"])
        if not run or d["product_id"].startswith("check-"):
            continue
        res = json.loads(d["result_json"] or "{}")
        per_run[run].append({"request_id": d["request_id"], "product_id": d["product_id"], "kind": d["kind"],
                             "served_by_version": d["served_by_version"], "served_by_commit": d["served_by_commit"],
                             "status": res.get("status", d["state"]), "virtual_now": d["virtual_now"],
                             "received_at": d["received_at"], "answered_at": d["answered_at"]})
    for run, rows in per_run.items():
        (ddir / f"{run}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))

    # ledger/ and conversations/
    ldir = out / "ledger"
    ldir.mkdir(exist_ok=True)
    for p in sorted((home / "ledger").glob("*.jsonl")):
        shutil.copyfile(p, ldir / p.name)
    for conv in sorted((home / "products").glob("*/evidence/conversations")):
        dst = out / "conversations" / conv.parent.parent.name
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(conv, dst)

    # RELEASES.md
    rel_rows = []
    generic = {r["product_id"] for r in read_jsonl(home / "ledger" / "releases.jsonl")}
    # Halden reference app: every version the runtime registered (orders.release_json misses the v1 releases of
    # runs 4 and 5, whose orders were wrongly marked failed after mark_build_complete; fixed 17 Dec)
    for v in db.execute("SELECT product_id, version, commit_sha, created_at FROM versions ORDER BY created_at"):
        if v["product_id"].startswith("check-") or v["product_id"] in generic:
            continue
        rel_rows.append((v["product_id"], v["version"], v["commit_sha"], v["created_at"], run_of.get(v["product_id"], "-"),
                         "halden reference app", "harness repo", commit_exists(harness_repo, v["commit_sha"])))
    for r in read_jsonl(home / "ledger" / "releases.jsonl"):
        repo = home / "products" / r["product_id"] / "repo"
        rel_rows.append((r["product_id"], r["version"], r["commit"], r["time"], r["sim_run_id"] or "-",
                         f"gate {r['gate_id']}", "product repo" + (" (pushed, verified)" if r["pushed_verified"] else ""),
                         commit_exists(repo, r["commit"])))
    lines = ["# RELEASES", "", "Generated by scripts/gen_evidence.py from harness.db and ledger/releases.jsonl.", "",
             "| Product | Version | Commit | Time (UTC) | Sim Hours run | Gate / app | Commit lives in | Commit found |",
             "|---|---|---|---|---|---|---|---|"]
    for p, v, c, t, run, g, where, found in rel_rows:
        shown = "yes" if found is True else ("**NO**" if found is False else f"**unreferenced**: {found}")
        lines.append(f"| {p} | {v} | `{c[:12]}` | {t} | {run} | {g} | {where} | {shown} |")
    missing = [r for r in rel_rows if r[-1] is not True]
    if missing:
        lines += ["", f"**{len(missing)} release record(s) name a commit no branch or tag reaches.** See CLAIMS.md, "
                  "known gaps."]
    (out / "RELEASES.md").write_text("\n".join(lines) + "\n" + notes("RELEASES.md"))

    # RESULTS.md
    stages = read_jsonl(home / "ledger" / "stage_runs.jsonl")
    calls = read_jsonl(home / "ledger" / "model_calls.jsonl")
    routing = read_jsonl(home / "ledger" / "routing_changes.jsonl")
    agg: dict[tuple, list] = defaultdict(lambda: [0, Decimal(0), 0, 0, 0])
    for s in stages:
        k = (s["product_id"], s["order_id"], s["stage"])
        agg[k][0] += 1
        agg[k][1] += Decimal(s["cost_usd"])
        agg[k][2] += s["duration_ms"]
        agg[k][3] += s["input_tokens"]
        agg[k][4] += s["output_tokens"]
    res = ["# RESULTS", "", "Generated by scripts/gen_evidence.py from ledger/stage_runs.jsonl, ledger/model_calls.jsonl, "
           "ledger/routing_changes.jsonl and deliveries/.", "", "## Cost and time per stage", ""]
    if agg:
        res += ["| Product | Order | Stage | Runs | Cost (USD) | Time (s) | Tokens in/out |", "|---|---|---|---|---|---|---|"]
        for (p, o, st), (n, c, ms, ti, to) in agg.items():
            res.append(f"| {p} | {o} | {st} | {n} | {c} | {ms / 1000:.1f} | {ti}/{to} |")
    else:
        res.append("No stage runs recorded: the Halden reference app was stood up without model stages.")
    per_req: dict[str, Decimal] = defaultdict(Decimal)
    for c in calls:
        if c.get("request_id"):
            per_req[c["request_id"]] += Decimal(c["cost_usd"])
    res += ["", "## Per delivery", ""]
    for run, rows in per_run.items():
        lat = sorted(_ms(r) for r in rows if r["answered_at"])
        cost = sum((per_req.get(r["request_id"], Decimal(0)) for r in rows), Decimal(0))
        res.append(f"- run {run}: {len(rows)} deliveries; median answer {lat[len(lat) // 2] if lat else '-'} ms; "
                   f"model cost {cost} USD ({'no model calls' if not cost else 'from model_calls'}).")
    res += ["", "## Routing changes", ""]
    res += [f"- {r['stage']}: {r['from']} -> {r['to']}. Reason: {r['reason']}" for r in routing] or ["None recorded."]
    (out / "RESULTS.md").write_text("\n".join(res) + "\n" + notes("RESULTS.md"))
    print(json.dumps({"runs": {k: len(v) for k, v in per_run.items()}, "releases": len(rel_rows),
                      "releases_missing_commit": len(missing), "stage_runs": len(stages)}))
    return 0


def _ms(r: dict) -> int:
    from datetime import datetime
    return int((datetime.fromisoformat(r["answered_at"]) - datetime.fromisoformat(r["received_at"])).total_seconds() * 1000)


if __name__ == "__main__":
    raise SystemExit(main())
