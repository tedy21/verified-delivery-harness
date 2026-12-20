"""Write TRACE.md: every release from order to served deliveries, and chosen rules from the person's words to the check.

Reads only files committed in this repository. A link that is missing is printed as missing.

    python scripts/trace.py [--check]        --check: fail when TRACE.md is not what the records give"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
BEST = "larkspur-pantry-a0e95ca1"
FIRST_TALK = "conversations/larkspur-pantry-ed7e6979/larkspur-order-1.jsonl"
RULES = [  # (product whose mold is read, mold version, part of the mold, id, code, tests or checks)
    ("halden-trail-9590e7db", 1, "deliveries", "approval.decided", "src/vdh/apps/refund_desk/app.py `on_approval`; src/vdh/sdk/journal.py `first_sight`, `decide_approval`",
     "tests/unit/test_approval_lifecycle.py"),
    (BEST, 2, "rules", "accounts-approval", "app/desk.py in products/" + BEST + ".bundle", "`approval_from_300_euro_q30`"),
    (BEST, 2, "rules", "allergen", "app/desk.py, same bundle", "`swaps_and_allergens_q11`"),
    (BEST, 2, "rules", "second-payment", "app/desk.py, same bundle", "`the_price_on_the_order_counts_v1_3`"),
]


def rows(p: str) -> list[dict[str, Any]]:
    return [json.loads(x) for x in (ROOT / p).read_text().splitlines() if x.strip()]


def said(answer: str) -> str:
    """The person's words; early records kept the whole service answer, sometimes cut, sometimes labelled 'no answer'."""
    m = re.search(r'"reply\\?": \\?"(.*?)(?:\\?"\}|$)', answer)
    return (m.group(1) if m else answer).replace("|", "/")


def releases() -> list[str]:
    out = ["| Run | Product, version | Order | Issue | Commit | Commit made by | Gate record | Switched live (UTC) | Deliveries answered by it |", "|---|---|---|---|---|---|---|---|---|"]
    reported = {(r["product_id"], r["version"]): r for r in rows("ledger/releases.jsonl")}
    gates, switches = {g["gate_id"] for g in rows("ledger/gate_decisions.jsonl")}, rows("ledger/switches.jsonl")
    with tempfile.TemporaryDirectory() as t:
        for v in rows("ledger/versions.jsonl"):
            pid, ver, sha = v["product_id"], v["version"], v["commit"]
            r = reported.get((pid, ver))
            sw = next((s for s in switches if (s["product_id"], s["to_version"], s["to_commit"]) == (pid, ver, sha)), None)
            if sw is None:  # registered, never live
                continue
            issue, who = "none: the app is the harness's own code", "a person"
            if (ROOT / f"products/{pid}.bundle").exists():
                repo = Path(t) / pid
                if not repo.exists():
                    subprocess.run(["git", "clone", "-q", "--mirror", str(ROOT / f"products/{pid}.bundle"), str(repo)], check=True)
                who, trailers = subprocess.run(["git", "-C", str(repo), "log", "-1", "--format=%an%x00%(trailers)", sha], check=True,
                                               capture_output=True, text=True).stdout.split("\0")
                issue = re.search(r"Issue: (\S+)", trailers).group(1)  # type: ignore[union-attr]
                assert re.search(r"Run: (\S+)", trailers).group(1) == v["sim_run_id"]  # type: ignore[union-attr]
            n = sum(d["served_by_version"] == ver and d["served_by_commit"] == sha and bool(d["answered_at"]) for d in rows(f"deliveries/{v['sim_run_id']}.jsonl"))
            gate = f"`{r['gate_id']}`" if r and r["gate_id"] in gates else "**none**" + (", check run only" if r else "")
            out.append(f"| {v['sim_run_id'][:8]} | {pid} v{ver} | {sw['order_id']} | {issue} | `{sha[:12]}` | {who} | {gate} | {sw['switched_at'][:19]} | {n} |")
    return out


def rule(pid: str, ver: int, part: str, rid: str, code: str, proof: str) -> list[str]:
    f = f"conversations/{pid}/mold/v{ver}.yaml"
    sheet = yaml.safe_load((ROOT / f).read_text())
    d = next(x for x in sheet[part] if rid in (x.get("id"), x.get("kind")))
    out = [f"### {rid} ({pid}, mold v{ver})", "", f"- Mold entry: `{f}`, `{part}`, " + (f"\"{' '.join(d['text'].split())}\"" if d.get("text") else f"handler `{d['handler']}`, repeats recognised by `{d['business_id']}`"),
           f"- Reason in the mold: {d['reason']}"]
    if d.get("default"):
        out.append(f"- **Default, nobody said it.** Why: {d['default_reason']}")
    family = pid.rsplit("-", 1)[0]
    files = sorted((ROOT / "conversations").glob(f"{family}-*/**/*.jsonl"), key=lambda p: (pid not in str(p), str(p)))
    for q in d.get("source_qids") or []:
        p, rec = next((p, x) for p in files for x in map(json.loads, p.read_text().splitlines()) if x["qid"] == q)
        asked = f"asked {rec['persona_id']}: \"{rec['question']}\"" if rec.get("question") else "read from the client's written brief, not asked"
        out.append(f"- `{q}` in `{p.relative_to(ROOT)}`, {asked} Answer: \"{said(rec['answer'])}\"")
    return [*out, f"- Code: {code}", f"- Proof: {proof}", ""]


def line(path: str, needle: str) -> int:
    return next(i for i, x in enumerate((ROOT / path).read_text().splitlines(), 1) if needle in x)


def issues() -> list[str]:
    """What each Larkspur issue asked for, from the issue files inside the product bundles."""
    out = ["| Product | Issue | Title | What it says | Run |", "|---|---|---|---|---|"]
    with tempfile.TemporaryDirectory() as t:
        for b in sorted((ROOT / "products").glob("*.bundle")):
            repo = Path(t) / b.stem
            subprocess.run(["git", "clone", "-q", str(b), str(repo)], check=True)
            for f in sorted((repo / "issues").glob("ISSUE-*.md")):
                head, _, rest = f.read_text().partition("\n\n")
                body = rest.split("\n\n")[1].replace("\n", " ") if "status:" in rest else rest.split("\n\n")[0]
                run = re.search(r"run: (\S+)", rest.split("\n\n")[0]).group(1)[:8]  # type: ignore[union-attr]
                out.append(f"| {b.stem} | {f.stem} | {head.lstrip('# ').split(': ', 1)[1]} | {body[:170]} | {run} |")
    return out


def creation() -> list[str]:
    k, r = "checks/larkspur/kit.py", "src/vdh/release/product_repo.py"
    return [f"- `{k}:{line(k, 'def make')}` `make()` builds one version for an order.",
            f"- `{k}:{line(k, 'repo = ProductRepo(')}` creates the repository object under the run's home; `{k}:{line(k, 'repo.init()')}` runs `ProductRepo.init` (`{r}:{line(r, 'def init')}`).",
            f"- `{k}:{line(k, 'repo.open_issue(')}` opens the issue from the order text, so the issue file is the client's request (`{r}:{line(r, 'def open_issue')}`).",
            f"- `{k}:{line(k, 'sha = repo.commit(')}` commits with `vdh-harness` as author (`{r}:{line(r, 'def commit')}`). `{r}:{line(r, 'a commit must name its issue')}` refuses a commit without `Issue:` and `Run:` trailers.",
            "- The first Larkspur product (ed7e6979) was made before the kit existed. Its commits carry the same identity and trailers, but the record does not show which program made the repository."]


def defaults() -> list[str]:
    """The conversation-backed rule and the default handoff beside it, so they are never mixed up."""
    sheet = yaml.safe_load((ROOT / f"conversations/{BEST}/mold/v2.yaml").read_text())
    by = {r["id"]: r for r in sheet["rules"]}
    q43 = next(x for x in rows(FIRST_TALK) if x["qid"] == "larkspur-order-1-q43")
    a, u = by["allergen"], by["allergen-unknown"]
    return ["| | `allergen` | `allergen-unknown` |", "|---|---|---|",
            f"| Text | {a['text']} | {u['text']} |",
            f"| Conversation entries | {', '.join(a['source_qids'])} | **none**: `source_qids` is empty |",
            f"| Default | {a['default']} | **{u['default']}**: {u['default_reason']} |",
            f"| Reason in the mold | {a['reason']} | {u['reason']} |",
            "| Check (`coverage.json`) | `swaps_and_allergens_q11` | the same check. The q11 in its name refers to the answer that backs `allergen`, not to this default |", "",
            f"`allergen-unknown` has no answer behind it. I asked for ingredients in `{q43['qid']}` (to {q43['persona_id']}: \"{q43['question']}\") and got only the swap rule back: \"{said(q43['answer'])}\". That answer backs `allergen`, not `allergen-unknown`. The default is awaiting the client's confirmation."]


def cell(x: Any) -> str:
    return " ".join(str(x).split()).replace("|", "/")


def raw_runs(pid: str, ver: str) -> list[list[str]]:
    """The checks that passed, one list per run, from the raw output kept beside the gate record."""
    out = (ROOT / f"checks/larkspur/results/gate-runs/{pid}/v{ver}/result.txt").read_text()
    return [re.findall(r"^PASS (\S+)", part, re.M) for part in out.split("--- run ")[1:]]


def one_release(pid: str = BEST, ver: str = "2") -> list[str]:
    """One release with every link read from its own record, the routing choice included."""
    def pick(f: str, **want: str) -> dict[str, Any]:
        (found,) = [r for r in rows(f"ledger/{f}.jsonl") if all(r[k] == v for k, v in want.items())]
        return found
    r = pick("releases", product_id=pid, version=ver)
    g, sw = pick("gate_decisions", gate_id=r["gate_id"]), pick("switches", product_id=pid, to_version=ver)
    stages = [x for x in rows("ledger/stage_runs.jsonl") if x["commit"] == r["commit"]]
    runs = raw_runs(pid, ver)
    assert g["commit"] == sw["to_commit"] == r["commit"] and {x["sim_run_id"] for x in stages} == {r["sim_run_id"]} == {g["sim_run_id"]}
    assert len(runs) == 2 and runs[0] == runs[1] and sum(map(len, runs)) == g["checks_run"]
    # what the list of missing links below says; if a record ever holds one of them, this must be written again
    assert not any(x["issue"] or x["routing_rule"] or x["model"] for x in stages) and r["mold_sha256"] is None and sw["sim_run_id"] is None
    with tempfile.TemporaryDirectory() as t:
        subprocess.run(["git", "clone", "-q", "--mirror", str(ROOT / f"products/{pid}.bundle"), t], check=True)
        author, committer, trailers = subprocess.run(["git", "-C", t, "log", "-1", "--format=%an <%ae>%x00%cn <%ce>%x00%(trailers)", r["commit"]],
                                                     check=True, capture_output=True, text=True).stdout.split("\0")
        issue = re.search(r"Issue: (\S+)", trailers).group(1)  # type: ignore[union-attr]
        asked = subprocess.run(["git", "-C", t, "show", f"{r['commit']}:issues/{issue}.md"], check=True, capture_output=True, text=True).stdout.split("\n\n")[2]
    assert author == committer == r["commit_author"] and r["sim_run_id"] in trailers
    n = sum(d["served_by_commit"] == r["commit"] and bool(d["answered_at"]) for d in rows(f"deliveries/{r['sim_run_id']}.jsonl"))
    return ["| Link | Recorded value | Read from |", "|---|---|---|",
            f"| Client request | `{r['order_id']}`: \"{cell(asked)}\" | the issue file in the commit |",
            f"| Issue | `{issue}` | trailer `Issue:` of the commit |",
            f"| Commit | `{r['commit']}` | ledger/releases.jsonl |",
            f"| Product repository | products/{pid}.bundle, not pushed to a server | the bundle; `pushed_verified` is {str(r['pushed_verified']).lower()} |",
            f"| Run | `{r['sim_run_id']}` | trailer `Run:`, and the release, gate and stage records |",
            f"| Identity | `{author}`, author and committer | the commit |",
            *(f"| Routing choice, stage \"{x['stage']}\" | `{x['id']}`: harness `{x['harness']}`, model **none**; reason \"{x['reason']}\" | ledger/stage_runs.jsonl |" for x in stages),
            f"| Checks | {len(runs[0])} different checks, each run {len(runs)} times = **{g['checks_run']} executions** | gate record `checks_run`; checks/larkspur/results/gate-runs/{pid}/v{ver}/result.txt |",
            f"| Gate | `{g['gate_id']}`: passed, {len(g['rules'])} rules, {len(g['uncovered_rules'])} uncovered, {len(g['checks_failed'])} failed | ledger/gate_decisions.jsonl |",
            f"| Switch | version {sw['from_version']} to {sw['to_version']}, {sw['switched_at'][:19]} UTC | ledger/switches.jsonl |",
            f"| Release | {r['reported']}, {r['reported_at'][:19]} UTC, names the same gate record | ledger/releases.jsonl |",
            f"| Deliveries | {n} answered by this commit | deliveries/{r['sim_run_id']}.jsonl |", "",
            "**Links that are not recorded directly:**", "",
            "- The stage records leave `issue` empty. Stage and issue meet through the commit: the stage record names the commit, and the commit names the issue.",
            "- `routing_rule` is empty and no model is named. The routing record holds a reason, not a choice between models.",
            "- The release record leaves the mold version and hash empty. The mold is in the commit itself (`mold/v2.yaml`, `mold/HASHES`).",
            "- The switch record leaves the run empty. It is joined by product, version and commit.",
            "- The gate record holds how many checks ran, not their names. The names are in the raw output, `result.txt`."]


def gate_counts() -> list[str]:
    """`checks_run` counts executions. A version offered again has one record per offer."""
    used = {r["gate_id"] for r in rows("ledger/releases.jsonl")}
    out = ["| Gate record | Product, version | Decided (UTC) | Rules | Different checks | Executions (`checks_run`) | Released with it |", "|---|---|---|---|---|---|---|"]
    for g in rows("ledger/gate_decisions.jsonl"):
        live = g["gate_id"] in used
        names = str(len(raw_runs(g["product_id"], g["version"])[0])) if live else "not kept"
        out.append(f"| `{g['gate_id']}` | {g['product_id']} v{g['version']} | {g['ts_wall'][:19]} | {len(g['rules'])} | {names} | {g['checks_run']} | {'yes' if live else '**no**, passed, but the release was blocked'} |")
    return [*out, "", "`checks_run` counts executions, not checks: every check runs twice, so 24 checks give 48 and 26 checks give 52. Version 2 has two more checks than version 1 "
            "because the change order brought two rules. Version 1 of the best run has four records because it was offered four times while Sim Hours did not answer; "
            "only the last one belongs to the release. The raw output of the first three was overwritten by the next offer."]


def provenance() -> list[str]:
    """How many decisions cite an answer. The source belongs to the decision, not to each field in it."""
    out = ["| Mold | Part | Decisions | Cite an answer | Marked default |", "|---|---|---|---|---|"]
    for ver in (1, 2):
        sheet = yaml.safe_load((ROOT / f"conversations/{BEST}/mold/v{ver}.yaml").read_text())
        for part in ("rules", "deliveries", "services", "success"):
            d = sheet[part]
            out.append(f"| v{ver} | {part} | {len(d)} | {sum(bool(x['source_qids']) for x in d)} | {sum(x['default'] for x in d)} |")
    told = [r["id"] for r in sheet["rules"] if r["default_reason"] == "written in the change order itself"]
    again = next(x for x in rows(f"conversations/{BEST}/larkspur-order-1-prepared.jsonl") if x["qid"] == "larkspur-order-1-p13")
    return [*out, "",
            "**What this proves, and what it does not:**", "",
            "- **Decision level.** Each entry cites the answers it came from, or is a default with a reason. The schema (`src/vdh/mold/schema.py`, `Decided`) refuses anything else, and refuses a default that cites an answer.",
            "- **Not field level.** The source covers the whole entry. `accounts-approval` cites q30 once; its `limit` (value, type, unit), its wording and its kind have no source of their own. The same holds for a tool's `writes` or `amount_field`.",
            f"- **{', '.join(f'`{x}`' for x in told)}** are marked default in v2, although the client wrote them in the change order: the mold can cite an answer, not an order text. They are the client's words, not our guess. "
            "One part is our reading: \"over EUR 20\" as more than 20.00, so that exactly 20.00 needs no approval. The question about it got no useful answer (`larkspur-change-1-q1`, first run).",
            f"- **Asked again.** The mold cites the first run's interview. In the best run the limit was asked again and the answer was the same (`{again['qid']}`, {again['persona_id']}: \"{said(again['answer'])}\"), but the mold does not cite it.",
            "- **History.** v2 stores the SHA-256 of v1 (`parent_sha256`, `mold/HASHES`). The Larkspur change reused the rule ids `cutoff` and `spoiled-credit`, with `supersedes` empty, so the older wording is only in v1.",
            f"- **Unresolved.** The mold lists {len(sheet['open_questions'])} open questions: {' '.join(sheet['open_questions'])}"]


def check_trace() -> list[str]:
    cov = json.loads((ROOT / "checks/larkspur/coverage.json").read_text())["checks"]
    names = [c for c, rules in cov.items() if "accounts-approval" in rules]
    planted = [x for x in (ROOT / "checks/larkspur/results/planted-bugs.txt").read_text().splitlines() if "| accounts-approval |" in x]
    q30 = next(x for x in rows(FIRST_TALK) if x["qid"] == "larkspur-order-1-q30")
    def result(ver: str) -> str:
        (gid,) = [r["gate_id"] for r in rows("ledger/releases.jsonl") if (r["product_id"], r["version"]) == (BEST, ver)]
        n = sum("approval_from_300_euro_q30" in run for run in raw_runs(BEST, ver))
        return f"passed {n} of 2 runs for version {ver}, then `{gid}` passed"
    return [f"- **Rule `accounts-approval`**, mold v2: \"Refunds of EUR 300.00 or more need Aoife's approval in #accounts before money moves.\" Limit 300.00.",
            f"- **Words behind it:** `{q30['qid']}`, {q30['persona_id']}: \"{said(q30['answer'])}\"",
            f"- **Checks that cover it** (`checks/larkspur/coverage.json`): {', '.join(f'`{n}`' for n in names)}.",
            "- **What the main one does:**", "",
            "| Step in `approval_from_300_euro_q30` | Must happen | A mistake it catches |", "|---|---|---|",
            "| A missing item of 299.99 | refunded at once, no approval | a limit that is too low |",
            "| A missing item of 300.00 | no refund; an approval for 300.00 is asked in #accounts | 'over 300' in place of '300 or more' |",
            "| Aoife's approval arrives twice | exactly one refund | a second payment for the same approval |", "",
            f"- **Observed:** {result('1')}; {result('2')}. The check prints PASS for all three steps together, not a line for each.",
            "- **These tickets are dated before the change order.** From 2026-03-10T13:00 a missing item over 20.00 needs approval, so 299.99 then waits too (check `change_order_1`). The 300.00 limit stays for spoiled items (`spoiled_limit_after_the_change_v2`).",
            f"- **Proof that it reacts:** {planted[0].split(' | ', 2)[2]}",
            "- **The gate:** it does not run this check. `pipeline/operator.py` `_accept` runs `acceptance.py` twice, each in its own process, on the exported commit. `release/gate.py` `decide` judges the results: every rule covered, nothing failed, money checks run twice. `require_pass` accepts only a decision for that exact product, version and commit.",
            "- **What it misses:** it uses a fake of the client's services, not a real one. **It does not check who approved:** the app pays when the decision says approved and never reads the approver's name; it relies on the client's chat service to let only Aoife decide in #accounts (tests/integration/test_300_euro_rule.py shows it). A refused approval at 300.00 is in that test, not in this check. The doubled approval is stopped twice, by the desk and by the payment journal; with the desk's guard removed the check still passes, which is the one planted bug that was missed. The assistant that wrote the app also wrote the check, so a shared misreading of the rule passes. The mapping in `coverage.json` says a check covers a rule; the planted bugs (22 of 23 caught) are the test of that. Builders could read the check: it is committed in every Larkspur release (checks/larkspur/results/barrier-audit.txt)."]


def text() -> str:
    q = {x["qid"]: x for x in rows("conversations/halden-trail-9590e7db/halden/asked.jsonl")}
    decisions = sum(d["kind"] == "approval.decided" for d in rows("deliveries/01a28025-c4af-7576-819c-e1decfe0a9c6.jsonl"))
    asked = [f"| `halden-order-1-q{n}` | {q[f'halden-order-1-q{n}']['question']} | {said(q[f'halden-order-1-q{n}']['answer'])} |" for n in (37, 42, 43, 44)]
    return "\n".join([
        "# TRACE", "", "Generated by scripts/trace.py from files in this repository; `python scripts/trace.py --check` compares it with them.", "",
        "## Every release, from order to deliveries", "", *releases(), "",
        "Sources: ledger/versions.jsonl, releases.jsonl, gate_decisions.jsonl, switches.jsonl, deliveries/, and the commits in products/*.bundle. "
        "Routing choice, time and cost of each stage are not in this table: they are in ledger/stage_runs.jsonl, under the same run and commit, for the two gated products only. The next section shows them for one release.", "",
        "## One release, every link", "", *one_release(), "",
        "## How many checks ran", "", *gate_counts(), "",
        "## Who made the repositories", "",
        "- **Harness repository:** a person, with an AI coding assistant.",
        "- **Halden Trail:** it has no product repository. Its releases are commits of the harness repository, made by a person.",
        "- **Larkspur Pantry, all four:** every commit has `vdh-harness` as author and committer. For the last three, checks/larkspur/kit.py "
        "made repository, issue and commit by calling src/vdh/release/product_repo.py when the order came. For the first (ed7e6979) the record shows the "
        "identity, not which program made the repository. The app code in all four was written by an operator with an AI coding assistant.", "",
        "## Chosen rules, from the person's words to the check", "",
        *(x for r in RULES for x in rule(*r)),
        "## What each Larkspur issue asked for", "", *issues(), "",
        "## Where the repository, issue and commit are created", "", *creation(), "",
        "## A rule with conversation behind it, and a default beside it", "", *defaults(), "",
        "## What a mold's sources prove", "", *provenance(), "",
        "## One check, the rule it covers, and what it misses", "", *check_trace(), "",
        "## The repeated approval webhook, in detail", "",
        "The rule: an approval decision can arrive twice and must be acted on once. In Halden Run 5 the harness asked Sam four times. Only the first of these drew the rule; "
        "the other three answers were about the channel.", "",
        "| Question id | Asked of Sam | Answer |", "|---|---|---|", *asked, "",
        "The mold does not cite `halden-order-1-q37`, although it holds the clearest wording. It cites the brief (`brief.sam`), which says the same. "
        "The records label all four \"no answer\", because the harness then misread the service's envelope; the words are there.", "",
        "What the code does with a decision, in this order:", "",
        "1. It looks up the approval. An unknown approval id is rejected and the event id is not used up.",
        "2. It stores the `event_id`, once (`first_sight`). An event without one uses the delivery's request id.",
        "3. First sight: the approval moves from requested to approved or rejected, once (`decide_approval`).",
        "4. Same `event_id` again: nothing changes, except that an approved payment that has not gone through is tried again, with the same idempotency key.",
        "5. Another `event_id` for the same approval: the same decision changes nothing; the opposite one is marked as a conflict and goes to a person.", "",
        "So there are two guards: one per event, and one per approval, which is what Sam asked for. A repeated `request_id` is a third, separate guard: the front door returns the stored answer.", "",
        f"Run 5 received {decisions} `approval.decided` deliveries and scored 48 of 48 exactly once (evidence/halden-run5-grade.json).", ""])


def main(argv: list[str]) -> int:
    f, want = ROOT / "TRACE.md", text()
    if "--check" in argv:
        return int(not f.exists() or f.read_text() != want)
    f.write_text(want)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
