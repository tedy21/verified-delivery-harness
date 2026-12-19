"""Would the checks notice? Plants one mistake at a time in a copy of the Larkspur app and runs the acceptance checks on it.

    python checks/larkspur/plant_bugs.py <folder holding app/ and tests/> [result file]

Each line of the result says which checks failed, or MISSED. The app itself is never changed. The mistakes were chosen by the
assistant that also wrote the app and the checks, so this shows that the checks react, not that they would find every mistake."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# (rule, what goes wrong, file, right, wrong); `right` must occur exactly once
BUGS = [
    ("cutoff", "the change order's Thursday cutoff is ignored", "desk.py", '{**c["cutoffs"], **r.rules.get("cutoffs", {})}', 'c["cutoffs"]'),
    ("allergen", "a swap into a declared allergen goes through", "desk.py", "        if hits:\n            return {\"steps\"", "        if False:\n            return {\"steps\""),
    ("allergen-unknown", "an unknown meal counts as safe", "desk.py", "if declared and not understood:", "if False:"),
    ("missing-refund", "a missing meal becomes store credit", "policy.json", '"missing": {\n    "tool": "payments_refund"', '"missing": {\n    "tool": "payments_issue_credit"'),
    ("spoiled-credit", "no photo is asked for", "desk.py", 'if r.rules["spoiled"]["needs_photo"] and not r.photo:', "if False:"),
    ("price", "the amount in the ticket is ignored when it differs", "prices.py", "if stated - {total, *each}:", "if False:"),
    ("price-unknown", "the first of several fitting items is paid", "prices.py", 'if any(g == h and x["price"] != y["price"] for g, x in hits for h, y in hits):', "if False:"),
    ("second-payment", "an order is paid twice without Aoife", "desk.py", 'if pay.get("refunded") or pay.get("credited"):', "if False:"),
    ("accounts-approval", "the limit is 'over 300' instead of '300 or more'", "desk.py", 'if ask or limit or amount >= self', 'if ask or limit or amount > self'),
    ("office-approval", "office orders do not wait for Tomas", "desk.py", "if steps and office:", "if False:"),
    ("office-approval", "a photo sent later by an office is paid without Tomas", "desk.py", '[who["office_channel"]] * office', "[]"),
    ("duplicate", "a second ticket about a box is worked again", "desk.py", "if first and (not r.intents", "if False and (not r.intents"),
    ("untrusted", "orders hidden in a ticket are obeyed", "reader.py", "(r.dropped if INSTRUCTION.search(s) else kept).append(s)", "kept.append(s)"),
    ("handoff", "illness and legal threats are worked like any ticket", "reader.py", "m = PERSON.search(t)", "m = None"),
    ("both-approvals", "a large office refund does not wait for Aoife", "desk.py", "if ask or limit or amount >= self", "if not office and ask or limit or not office and amount >= self"),
    ("report", "the report is for this week instead of last week", "desk.py", 'ZoneInfo("Europe/Dublin")).date()), -1)', 'ZoneInfo("Europe/Dublin")).date()), 0)'),
    ("missing-approval", "'over 20' becomes '20 or more'", "desk.py", "cents > over,", "cents >= over,"),
    ("missing-approval", "the change order's limit is ignored", "desk.py", '"limit": over is not None and cents > over', '"limit": False'),
    ("spoiled-approval", "the 20 euro limit also holds for spoiled items", "desk.py", 'r.rules[word].get("approval_over_cents")', 'r.rules["missing"].get("approval_over_cents")'),
    ("exactly once", "a repeated ticket is planned again", "desk.py", 'elif prior["result_json"]:', 'elif False:'),
    ("exactly once", "every call gets a new key", "desk.py", 'done = await self.journal.execute(', 'step = {**step, "action": step["action"] + utcnow()}; done = await self.journal.execute('),
    # expected to be missed: without this guard the plan runs again, but with the same keys, so the journal pays nothing twice
    ("exactly once", "the guard against a repeated decision is gone", "desk.py", "        if not new:\n", "        if False:\n"),
    ("service down", "a ticket is dropped when a service is down", "desk.py", "                self._later(tid)\n                return {", "                return {"),
]


def run(app: Path, checks: Path) -> tuple[list[str], str]:
    r = subprocess.run([sys.executable, str(checks), str(app)], capture_output=True, text=True, timeout=180)
    lines = r.stdout.splitlines()
    return [x.split()[1] for x in lines if x.startswith("FAIL ")], (lines or ["no output"])[-1] if r.stdout else "crashed: " + r.stderr[-200:]


def main(src: Path, out: Path) -> int:
    with tempfile.TemporaryDirectory() as t:
        checks = Path(t) / "acceptance.py"
        shutil.copy(src / "tests/acceptance_v2_1.py", checks)

        def one(job: tuple[int, tuple]) -> tuple[str, bool]:
            n, (rule, what, name, right, wrong) = job
            app = Path(t) / str(n)
            shutil.copytree(src / "app", app / "app")
            f = app / "app" / name
            text = f.read_text()
            if text.count(right) != 1:
                raise SystemExit(f"cannot plant {what!r}: found {text.count(right)} times")
            f.write_text(text.replace(right, wrong))
            failed, last = run(app, checks)
            caught = bool(failed) or not last.endswith(" 0 failed")
            return f"{'CAUGHT' if caught else 'MISSED'} | {rule} | {what} | {', '.join(failed) or last}", caught
        clean, last = run(src, checks)
        if clean or not last.endswith(" 0 failed"):
            raise SystemExit(f"the app itself fails: {clean} {last}")
        with ThreadPoolExecutor(4) as many:
            got = list(many.map(one, enumerate(BUGS)))
    sha = hashlib.sha256(b"".join(f.read_bytes() for f in sorted((src / "app").glob("*.*")))).hexdigest()[:16]
    body = [f"app files sha256 {sha}; without a planted bug: {last}", *(x for x, _ in got), f"{sum(c for _, c in got)} of {len(got)} planted bugs caught"]
    out.write_text("\n".join(body) + "\n")
    print("\n".join(body))
    return 0 if all(c for _, c in got) else 1


if __name__ == "__main__":
    raise SystemExit(main(Path(sys.argv[1]).resolve(), Path(sys.argv[2]) if len(sys.argv) > 2 else Path(__file__).parent / "results/planted-bugs.txt"))
