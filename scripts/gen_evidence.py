"""Generate the Final 3 evidence files from the harness's own records only. Findings written by hand are
kept apart, in docs/evidence_notes/, and are appended under a heading that says so.

Sources: <home>/harness.db (orders, deliveries), <home>/ledger/*.jsonl, <home>/products/*/evidence/conversations.
Writes, at the repository root: deliveries/<sim_run_id>.jsonl, ledger/*.jsonl, conversations/<product>/...,
RELEASES.md, RESULTS.md. Each release commit is checked against git (the harness repo for the Halden reference
app, the product repo for generic products); a commit that is not found is flagged, never hidden.

    python scripts/gen_evidence.py [--home var --home var/attempt-2 --home var/attempt-4] [--out .]

Each Larkspur attempt kept its own folder; several --home are read in that order and nothing of one replaces another's. The
product repositories are copied to products/<product>.bundle, so that every release commit can be checked:
git clone products/<product>.bundle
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
    ap.add_argument("--home", action="append")
    ap.add_argument("--out", default=".")
    a = ap.parse_args(argv)
    homes, out = [Path(h) for h in a.home or ["var"]], Path(a.out)
    harness_repo = Path(__file__).resolve().parents[1]
    dbs = []
    for h in homes:
        dbs.append(sqlite3.connect(f"file:{h / 'harness.db'}?mode=ro", uri=True))
        dbs[-1].row_factory = sqlite3.Row

    def rows_of(sql: str) -> list[dict]:
        return [dict(r) for db in dbs for r in db.execute(sql)]

    def ledger(kind: str) -> list[dict]:
        return [r for h in homes for r in read_jsonl(h / "ledger" / f"{kind}.jsonl")]
    orders = rows_of("SELECT * FROM orders ORDER BY created_at")
    run_of = {}
    for o in orders:
        if o["product_id"]:
            run_of[o["product_id"]] = o["run_id"]

    # deliveries/<run>.jsonl
    ddir = out / "deliveries"
    ddir.mkdir(exist_ok=True)
    per_run: dict[str, list[dict]] = defaultdict(list)
    for d in rows_of("SELECT * FROM deliveries ORDER BY received_at"):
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
    for name in sorted({p.name for h in homes for p in (h / "ledger").glob("*.jsonl")}):
        (ldir / name).write_bytes(b"".join((h / "ledger" / name).read_bytes() for h in homes if (h / "ledger" / name).exists()))
    for conv in sorted(c for h in homes for c in (h / "products").glob("*/evidence/conversations")):
        dst = out / "conversations" / conv.parent.parent.name
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(conv, dst)
        repo = conv.parent.parent / "repo"  # the molds made from these answers, as committed; work in progress is left out
        own = (repo / ".git").exists()  # the Halden runs had mold files but no product repository
        for f in _git(repo, "ls-tree", "--name-only", "HEAD", "mold/").splitlines() if own else [f"mold/{p.name}" for p in (repo / "mold").glob("*")]:
            if Path(f).name.startswith("v") and f.endswith(".yaml"):
                (dst / "mold").mkdir(exist_ok=True)
                (dst / f).write_text(_git(repo, "show", f"HEAD:{f}") + "\n" if own else (repo / f).read_text())

    # every version each runtime registered, from the databases that are not in the repository
    (ldir / "versions.jsonl").write_text("".join(json.dumps(
        {"product_id": v["product_id"], "version": v["version"], "commit": v["commit_sha"], "registered_at": v["created_at"],
         "sim_run_id": run_of.get(v["product_id"]), "source": "table versions of harness.db, exported by scripts/gen_evidence.py"}) + "\n"
        for v in rows_of("SELECT product_id, version, commit_sha, created_at FROM versions ORDER BY created_at") if not v["product_id"].startswith("check-")))

    # RELEASES.md
    rel_rows = []
    releases = ledger("releases")
    generic = {r["product_id"] for r in releases}
    # Halden reference app: every version the runtime registered (orders.release_json misses the v1 releases of
    # runs 4 and 5, whose orders were wrongly marked failed after mark_build_complete; fixed 17 Dec)
    for v in rows_of("SELECT product_id, version, commit_sha, created_at FROM versions ORDER BY created_at"):
        if v["product_id"].startswith("check-") or v["product_id"] in generic:
            continue
        rel_rows.append((v["product_id"], v["version"], v["commit_sha"], v["created_at"], run_of.get(v["product_id"], "-"),
                         "halden reference app", "harness repo", commit_exists(harness_repo, v["commit_sha"])))
    for r in releases:
        repo = next(h / "products" / r["product_id"] / "repo" for h in homes if (h / "products" / r["product_id"]).exists())
        if (repo / ".git").exists():
            (out / "products").mkdir(exist_ok=True)
            subprocess.run(["git", "-C", str(repo), "bundle", "create", "-q", str((out / "products" / f"{r['product_id']}.bundle").resolve()), "--all"], check=True)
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
    stages, calls, routing = ledger("stage_runs"), ledger("model_calls"), ledger("routing_changes")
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
        res.append("No stage runs recorded: no scored run used a model stage, and the operator path records its stages only since 19 Dec, "
                   "after the last run. What the records do hold is the time from each order to its release:")
    came = {(o["run_id"], o["order_id"].split("@")[0]): o["created_at"] for o in orders}  # a reused order id is kept as <id>@<run>
    res += ["", "## Time from order to release", "", "| Run | Order | Version | Order received (UTC) | Released (UTC) | Minutes |", "|---|---|---|---|---|---|"]
    for r in releases:
        t0 = came.get((r["sim_run_id"], r["order_id"]))
        if t0:
            res.append(f"| {r['sim_run_id']} | {r['order_id']} | {r['version']} | {t0[:19]} | {r['time'][:19]} | {_ms({'received_at': t0, 'answered_at': r['time']}) / 60000:.1f} |")
    res += ["", "Versions 1.1 to 1.3 are repairs during the shift; their time also counts from the first order.", "", "## Model calls", ""]
    known = [c for c in calls if c.get("cost_usd") is not None]
    res.append(f"{len(calls)} calls in ledger/model_calls.jsonl, {sum((Decimal(str(c['cost_usd'])) for c in known), Decimal(0))} USD in all"
               f" ({len(calls) - len(known)} without a known cost). None of them belongs to a delivery or a scored run.")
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
    res += ["", "The answer time is the harness's own. It does not include the way to and from Sim Hours; see the notes for replies that came too late."]
    res += ["", "## Routing changes", ""]
    for r in routing:
        res += [f"### {r['id']}: {r['stage']}, {r['from']} -> {r['to']}", "", f"- Reason: {r['reason']}.",
                f"- Decided {r['decided_at']} ({r['decision_source']}); written to the ledger {r['recorded_at'][:10]}.", f"- Measured: {r['level']}.", "",
                "| Measure | Before | After |", "|---|---|---|", *(f"| {k} | {v['before']} | {v['after']} |" for k, v in r["effect"].items()), "",
                f"Not shown: {r['limits']}", ""]
    if not routing:
        res.append("None recorded.")
    (out / "RESULTS.md").write_text("\n".join(res) + "\n" + notes("RESULTS.md"))
    print(json.dumps({"runs": {k: len(v) for k, v in per_run.items()}, "releases": len(rel_rows),
                      "releases_missing_commit": len(missing), "stage_runs": len(stages)}))
    return 0


def _ms(r: dict) -> int:
    from datetime import datetime
    return int((datetime.fromisoformat(r["answered_at"]) - datetime.fromisoformat(r["received_at"])).total_seconds() * 1000)


if __name__ == "__main__":
    raise SystemExit(main())
