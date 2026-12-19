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


def text() -> str:
    q = {x["qid"]: x for x in rows("conversations/halden-trail-9590e7db/halden/asked.jsonl")}
    decisions = sum(d["kind"] == "approval.decided" for d in rows("deliveries/01a28025-c4af-7576-819c-e1decfe0a9c6.jsonl"))
    asked = [f"| `halden-order-1-q{n}` | {q[f'halden-order-1-q{n}']['question']} | {said(q[f'halden-order-1-q{n}']['answer'])} |" for n in (37, 42, 43, 44)]
    return "\n".join([
        "# TRACE", "", "Generated by scripts/trace.py from files in this repository; `python scripts/trace.py --check` compares it with them.", "",
        "## Every release, from order to deliveries", "", *releases(), "",
        "Sources: ledger/versions.jsonl, releases.jsonl, gate_decisions.jsonl, switches.jsonl, deliveries/, and the commits in products/*.bundle. "
        "Stage times and costs of the two gated products are in ledger/stage_runs.jsonl, under the same run and commit.", "",
        "## Who made the repositories", "",
        "- **Harness repository:** a person, with an AI coding assistant.",
        "- **Halden Trail:** it has no product repository. Its releases are commits of the harness repository, made by a person.",
        "- **Larkspur Pantry, all four:** every commit has `vdh-harness` as author and committer. For the last three, checks/larkspur/kit.py "
        "made repository, issue and commit by calling src/vdh/release/product_repo.py when the order came. For the first (ed7e6979) the record shows the "
        "identity, not which program made the repository. The app code in all four was written by an operator with an AI coding assistant.", "",
        "## Chosen rules, from the person's words to the check", "",
        *(x for r in RULES for x in rule(*r)),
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
