"""Which released commits hold their own acceptance checks? Writes checks/larkspur/results/barrier-audit.txt from the committed bundles.

A builder who can read the product repository can read these files, so every line below is a release whose builder could read its checks.
    python scripts/audit_barrier.py [--check]"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "checks/larkspur/results/barrier-audit.txt"


def text() -> str:
    rel = [json.loads(x) for x in (ROOT / "ledger/releases.jsonl").read_text().splitlines() if x.strip()]
    lines, held = [], 0
    with tempfile.TemporaryDirectory() as t:
        for r in rel:
            repo = Path(t) / r["product_id"]
            if not repo.exists():
                subprocess.run(["git", "clone", "-q", "--mirror", str(ROOT / f"products/{r['product_id']}.bundle"), str(repo)], check=True)
            files = subprocess.run(["git", "-C", str(repo), "ls-tree", "-r", "--name-only", r["commit"]], check=True, capture_output=True,
                                   text=True).stdout.splitlines()
            mine = [f for f in files if f.startswith("tests/acceptance_")]
            held += bool(mine)
            lines.append(f"{r['product_id']} v{r['version']} {r['commit'][:12]} run {r['sim_run_id'][:8]}: " + (f"holds {', '.join(mine)}" if mine else "holds no checks"))
    return "\n".join([*lines, f"{held} of {len(rel)} released commits hold acceptance checks, so their builder could read them.",
                      "The Halden releases are commits of the harness repository and have no separate checks."]) + "\n"


if __name__ == "__main__":
    if "--check" in sys.argv:
        raise SystemExit(int(OUT.read_text() != text()))
    OUT.write_text(text())
