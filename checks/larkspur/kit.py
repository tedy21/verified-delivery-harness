"""Starts the corrected Larkspur box desk in a new run: version 1 when the order comes, version 2 when the change order comes.

It stands in for the operator's typing, not for the operator's judgement. It hands a version over only while the client says
exactly what was said in the first run; anything new stops it, names the difference and leaves the version to a person. The
harness still runs the acceptance checks on the committed app before it releases anything. No model, no service call.

    python checks/larkspur/kit.py <VDH_HOME of the new run> [--read]     --read: a person has read the new answers
The change order's rules are never part of version 1; they get the start time that the change order itself brings."""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from vdh.mold.schema import Mold
from vdh.mold.store import MoldStore, mold_sha256
from vdh.pipeline.prepared import SMALL_TALK, reply_of
from vdh.release.product_repo import ProductRepo

ROOT = Path(__file__).resolve().parents[2]
FIRST = ROOT / "var/products/larkspur-pantry-ed7e6979/repo"  # the corrected app, version 2.1
CHECKS = FIRST / "tests/acceptance_v2_1.py"
MUST = {"cutoffs", "allergen-swap", "missing-item", "spoiled-item", "refund-approval", "office-orders", "duplicate-complaints"}
CHANGED = {"cutoff", "spoiled-credit", "missing-approval", "spoiled-approval"}  # rules that only the change order brings
LATER = ("change_order_1", "spoiled_limit_after_the_change_v2")  # checks of those rules
CHG = 'CHG = "2026-03-10T13:00:00+00:00"'


class Stop(Exception):
    """A person must look first."""


def same(a: str, b: str) -> bool:
    return " ".join(a.split()) == " ".join(b.split())


def order(home: Path, kind: str) -> dict[str, Any] | None:
    db = home / "harness.db"
    if not db.exists():
        return None
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        r = c.execute("SELECT order_id, run_id, product_id, state, virtual_now, json_extract(request_json,'$.request_text') FROM orders "
                      "WHERE kind=? AND product_id LIKE 'larkspur-%' ORDER BY created_at DESC LIMIT 1", (kind,)).fetchone()
    except sqlite3.OperationalError:  # the relay is still creating it
        return None
    finally:
        c.close()
    return None if r is None else {"order_id": r[0], "run_id": r[1], "pid": r[2], "state": r[3], "now": json.loads(r[4]), "text": r[5]}


def known_replies() -> set[str]:
    out = set()
    for f in sorted((FIRST / "conversations").glob("*.jsonl")):
        out |= {" ".join(reply_of(json.loads(x)["answer"]).split()) for x in f.read_text().splitlines() if x.strip()}
    return out


def review(result: dict[str, Any], conversation: list[dict[str, Any]]) -> list[str]:
    """What a person must read before version 1: new words from the client, and rules that were not said again."""
    if result.get("error"):
        return [f"the interview failed: {result['error']}"]
    known = known_replies()
    new = {(r["persona_id"], " ".join(reply_of(r["answer"]).split()), r["question"]) for r in conversation}
    out = [f"new from {who}: {said!r} (asked: {q})" for who, said, q in sorted(new)
           if said and said not in known and not SMALL_TALK.search(said) and not said.startswith(("(no answer", "(ask_person failed"))]
    status = {t["id"]: (t["status"], t["why"]) for t in result["topics"]}
    return out + [f"not confirmed again: {t} ({': '.join(status.get(t, ('missing', '')))})" for t in sorted(MUST) if status.get(t, ("",))[0] != "confirmed"]


def rules(o: dict[str, Any], version: int, store: MoldStore) -> Mold:
    """The rule sheet of the corrected app; without the change order in version 1, with its real start time in version 2."""
    first, last = (MoldStore(FIRST, FIRST).load(v).model_dump(mode="json", by_alias=True) for v in (1, 3))
    old = {r["id"]: r for r in first["rules"]}
    sheet = []
    for r in last["rules"]:
        changed = r["id"] in CHANGED
        if version == 1 and changed:
            if r["id"] in old:
                sheet.append(old[r["id"]])
            continue
        sheet.append({**r, "effective_from": o["now"] if changed else None})
    base = first if version == 1 else last
    prev = store.load(1) if version == 2 else None
    base.update(rules=sheet, product_id=o["pid"], version=version, order_id=o["order_id"], request_text=o["text"],
                parent_sha256=mold_sha256(prev) if prev else None)
    if base.get("program") is None:
        base.pop("program", None)
    return Mold.model_validate(base)


def acceptance(version: int, start: str) -> str:
    src = CHECKS.read_text()
    if src.count(CHG) != 1 or any(src.count(f"@check\nasync def {f}()") != 1 for f in LATER):
        raise Stop("the acceptance checks are not the ones this kit was written for")
    if version == 1:  # the checks about rules that do not exist yet; they return with version 2
        for f in LATER:
            src = src.replace(f"@check\nasync def {f}()", f"async def {f}()")
        return src
    return src.replace(CHG, f"CHG = {start!r}")


def coverage(sheet: Mold, version: int) -> dict[str, Any]:
    """For the gate: every rule of this version's sheet, and the checks that prove it."""
    checks = json.loads((Path(__file__).parent / "coverage.json").read_text())["checks"]
    return {"rules": [r.id for r in sheet.rules], "checks": {c: r for c, r in checks.items() if version > 1 or c not in LATER}}


def make(home: Path, o: dict[str, Any], version: int) -> str:
    """Write, check and commit one version; hand it to the harness. Gives the commit."""
    base = home / "products" / o["pid"]
    repo = ProductRepo(base / "repo", o["pid"])
    repo.init()
    r = repo.path
    (r / "app").mkdir(exist_ok=True)
    for f in sorted((FIRST / "app").glob("*.py")):
        shutil.copy(f, r / "app" / f.name)
    policy = json.loads((FIRST / "app/policy.json").read_text())
    change = policy["changes"]
    if len(change) != 1:
        raise Stop("the first run's app should hold exactly one change order")
    policy["version"] = version
    policy["changes"] = [] if version == 1 else [{**change[0], "order": o["order_id"], "from": o["now"]}]
    (r / "app/policy.json").write_text(json.dumps(policy, indent=2) + "\n")
    (r / "tests").mkdir(exist_ok=True)
    (r / f"tests/acceptance_v{version}.py").write_text(acceptance(version, o["now"]))
    (r / "conversations").mkdir(exist_ok=True)
    for f in (FIRST / "conversations").glob("*.jsonl"):
        shutil.copy(f, r / "conversations" / f.name)
    for f in (base / "evidence/conversations").glob("*-prepared.jsonl"):
        shutil.copy(f, r / "conversations" / f.name)
    store = MoldStore(r, r)
    if len(store.versions()) < version:
        store.write(rules(o, version, store))
    (r / "README.md").write_text(README % {"run": o["run_id"], "version": version})
    checks = home / "checks" / o["pid"] / f"v{version}"
    checks.mkdir(parents=True, exist_ok=True)
    shutil.copy(r / f"tests/acceptance_v{version}.py", checks / "acceptance.py")
    (checks / "coverage.json").write_text(json.dumps(coverage(store.load(version), version), indent=1))
    run = subprocess.run([sys.executable, str(checks / "acceptance.py"), str(r)], capture_output=True, text=True, timeout=120)
    shutil.rmtree(r / "app/__pycache__", ignore_errors=True)
    if run.returncode:
        raise Stop("acceptance checks failed: " + " | ".join(x for x in run.stdout.splitlines() if x.startswith("FAIL"))[:900])
    title = "Build the Larkspur Pantry box desk" if version == 1 else "Change order 1"
    issue = repo.open_issue(title, o["text"], run_id=o["run_id"])
    repo.close_issue(issue, f"Version {version}: {run.stdout.splitlines()[-1]}.")
    sha = repo.commit(f"Box desk v{version}: {title[0].lower() + title[1:]}", issue=issue, run_id=o["run_id"])
    hand = base / "handover"
    hand.mkdir(exist_ok=True)
    tmp = hand / f".{o['order_id']}.tmp"
    tmp.write_text(json.dumps({"version": str(version), "commit": sha}))
    tmp.rename(hand / f"{o['order_id']}.json")
    return sha


README = """# Larkspur Pantry box desk

Handles Larkspur Pantry's customer tickets: skips, pauses, cancellations, swaps, address changes, missing and spoiled meals,
approvals, and the weekly packing report.

- `app/desk.py` the desk; `app/reader.py` reads ticket text with fixed rules (no model); `app/prices.py` amounts, from the order only;
  `app/weeks.py` cutoff dates; `app/policy.json` limits, channels and change orders with their start
- `mold/` every rule with the answer it came from, or marked as a default with the reason
- `conversations/` the interviews; `*-prepared.jsonl` is this run's, the others are from the first run
- `tests/` the checks run before each release; `issues/` why each change was made

This is version %(version)s in Sim Hours run `%(run)s`. The app was not written in this run: it is the box desk of an earlier run
(`01a288c2-9291-70e6-b683-1af998e31088`), corrected after it made wrong payments there. It was handed over again because the
client gave the same order and the same answers. An operator with an AI coding assistant wrote it; the harness checks, releases
and runs it. The checks need Python 3.12 and the `vdh` package from the harness repository.

The people and the customer tickets belong to a simulated client.
"""


def first_version(home: Path, o: dict[str, Any], read: bool) -> str | None:
    """None: the interview is still going on."""
    if not same(o["text"], MoldStore(FIRST, FIRST).load(1).request_text):
        raise Stop(f"the order is not the one this app was written for: {o['text']}")
    ev = home / "products" / o["pid"] / "evidence"
    f = ev / "findings" / f"{o['order_id']}-prepared.json"
    if not f.exists():
        return None
    try:
        result = json.loads(f.read_text())
    except json.JSONDecodeError:  # being written
        return None
    conv = ev / "conversations" / f"{o['order_id']}-prepared.jsonl"
    open_ = review(result, [json.loads(x) for x in conv.read_text().splitlines() if x.strip()] if conv.exists() else [])
    if open_ and not read:
        raise Stop("read these answers, change the app if they bring a rule, then start again with --read:\n  " + "\n  ".join(open_))
    return make(home, o, 1)


def second_version(home: Path, o: dict[str, Any]) -> str:
    if not same(o["text"], MoldStore(FIRST, FIRST).load(3).request_text):
        raise Stop(f"the change order is not the known one; tickets wait at most 25 minutes for version 2: {o['text']}")
    return make(home, o, 2)


def main(home: Path, read: bool, poll_s: float = 2.0) -> int:
    try:
        for kind in ("new_product", "change"):
            print(f"waiting for the {kind} order", flush=True)
            while True:
                o = order(home, kind)
                if o and o["state"] == "live":
                    break
                if o and o["state"] == "building" and not (home / "products" / o["pid"] / "handover" / f"{o['order_id']}.json").exists():
                    taken = list((home / "products" / o["pid"] / "handover").glob(f"{o['order_id']}.v*.taken"))
                    if taken:
                        raise Stop("the harness refused the version; the reason is in the order's note")
                    sha = first_version(home, o, read) if kind == "new_product" else second_version(home, o)
                    if sha:
                        print(f"handed over for {o['order_id']}: {sha}", flush=True)
                time.sleep(poll_s)
            print(f"{o['order_id']} is live", flush=True)
    except Stop as e:
        print(f"STOPPED: {e}", flush=True)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(Path(sys.argv[1]).resolve(), "--read" in sys.argv))
