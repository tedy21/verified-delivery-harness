"""The EUR 300 approval rule on the apps that were released in the best run, taken from their commits in products/.

Uses the fake services of the product's own acceptance checks; made on 20 Dec, after the runs. It is not part of any gate record."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PRODUCT = "larkspur-pantry-a0e95ca1"
COMMITS = {r["version"]: r["commit"] for r in map(json.loads, (ROOT / "ledger/releases.jsonl").read_text().splitlines()) if r["product_id"] == PRODUCT}
BEFORE, AFTER = "2026-03-09T09:00:00+00:00", "2026-03-10T18:00:00+00:00"  # the change order counts from 10 March, 13:00
DRIVER = """
import json, sys
src = open(sys.argv[2]).read().split('async def main():')[0]
exec(src)
async def go(price, at, decisions):
    w = World(); w.add(1, f"The catering tray (€{price}) was missing.", total=90000, lines=[line("catering tray", price), MEAL])
    a = new(w); r = await send(a, 1, at); first = [x[1]["amount"] for x in w.did("payments_refund")]
    for n, d in enumerate(decisions):
        await a.handle(f"wh:{n}", "approval.decided", at, {"approval_id": "ap_1", **d})
    print(json.dumps([first, [x["channel"] for x in w.approvals.values()], [x[1]["amount"] for x in w.did("payments_refund")]]))
asyncio.run(go(*json.loads(sys.argv[3])))
"""


@pytest.fixture(scope="module")
def apps(tmp_path_factory):
    base = tmp_path_factory.mktemp("apps")
    subprocess.run(["git", "clone", "-q", "--mirror", str(ROOT / f"products/{PRODUCT}.bundle"), str(base / "repo")], check=True)
    for v, sha in COMMITS.items():
        (base / v).mkdir()
        tar = subprocess.run(["git", "-C", str(base / "repo"), "archive", sha, "app", "tests"], check=True, capture_output=True).stdout
        subprocess.run(["tar", "-x", "-C", str(base / v)], input=tar, check=True)
    return base


def ticket(folder: Path, version: str, price: str, at: str = BEFORE, decisions=()):
    """One missing item: (refunded at once, channels asked for approval, refunded in the end), in cents."""
    r = subprocess.run([sys.executable, "-c", DRIVER, str(folder), str(folder / f"tests/acceptance_v{version}.py"), json.dumps([price, at, list(decisions)])],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr[-1500:]
    return json.loads(r.stdout.splitlines()[-1])


YES, NO = {"decision": "approved", "by": "aoife"}, {"decision": "rejected", "by": "aoife"}


@pytest.mark.parametrize("version", sorted(COMMITS))
@pytest.mark.parametrize("price, decisions, want", [
    ("299.99", [], [[29999], [], [29999]]),             # below the limit: paid at once
    ("300.00", [], [[], ["accounts"], []]),             # on the limit: nothing moves before the approval
    ("300.00", [YES, YES], [[], ["accounts"], [30000]]),  # the approval arrives twice: one payment
    ("300.00", [NO], [[], ["accounts"], []]),           # refused: no payment
])
def test_the_limit_before_the_change_order(apps, version, price, decisions, want):
    assert ticket(apps / version, version, price, decisions=decisions) == want


@pytest.mark.parametrize("price, want", [("20.00", [[2000], [], [2000]]), ("20.01", [[], ["accounts"], []]), ("299.99", [[], ["accounts"], []])])
def test_after_the_change_order_a_missing_item_over_20_waits(apps, price, want):
    assert ticket(apps / "2", "2", price, AFTER) == want


def test_over_300_instead_of_300_or_more_pays_without_approval(apps, tmp_path):
    """The planted mistake: this is what the check at 300.00 stands against."""
    subprocess.run(["cp", "-r", f"{apps / '1'}/.", str(tmp_path)], check=True)
    desk = tmp_path / "app/desk.py"
    right = "if ask or limit or amount >= self"
    assert desk.read_text().count(right) == 1
    desk.write_text(desk.read_text().replace(right, right.replace(">=", ">")))
    assert ticket(tmp_path, "1", "300.00") == [[30000], [], [30000]]


@pytest.mark.parametrize("who", [{"by": "declan"}, {}])
def test_known_gap_the_app_does_not_look_at_who_approved(apps, who):
    """Not wanted behaviour: a record of a limit. The desk trusts the chat service to let only Aoife decide in #accounts."""
    assert ticket(apps / "2", "2", "300.00", decisions=[{"decision": "approved", **who}]) == [[], ["accounts"], [30000]]
