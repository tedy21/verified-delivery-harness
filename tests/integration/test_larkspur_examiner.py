"""The separate-process examiner catches a wrong app (level L1: recorded records, no live service)."""
from __future__ import annotations

import ast
import importlib.util
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
REPO = ROOT / "var/products/larkspur-pantry-ed7e6979/repo"
spec = importlib.util.spec_from_file_location("larkspur_examine", ROOT / "checks/larkspur/examine.py")
assert spec and spec.loader
ex = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ex)

APP = '''
class BoxDesk:
    def __init__(self, *, version, commit, world, product_id, conn): self.world = world
    async def handle(self, rid, kind, vt, p):
        if kind != "ticket.created":
            return {"status": "handled", "summary": ""}
        t, o = p["ticket_id"], p["order_id"]
        %s
        await self.world.call("helpdesk_reply", {"ticket_id": t, "text": "x"}, idempotency_key="reply" + t)
        return {"status": "handled", "summary": ""}
'''
PAY = 'await self.world.call("payments_refund", {"order_id": o, "amount": %s}, idempotency_key=%s)'


@pytest.mark.parametrize("body,again,fault", [
    (PAY % ("1250", '"pay" + t'), True, None),
    (PAY % ("1200", '"pay" + t'), False, "refund [1200] instead of [1250]"),
    (PAY % ("1250", '"pay" + rid'), True, "refund [1250, 1250] instead of [1250]"),      # a new key per delivery pays twice
    (PAY % ("999999", '"pay" + t'), False, "a refused change was attempted"),             # more than is left on the order
    ('raise ValueError("boom")', False, "crashed"),
])
def test_planted_faults_are_caught(tmp_path, body, again, fault):
    (tmp_path / "app").mkdir()
    (tmp_path / "app/desk.py").write_text(APP % body)
    try:
        wrong = "; ".join(ex.judge("LK-1", ex.play(tmp_path, "0", ["LK-1"], again=again)))
    except AssertionError as e:
        wrong = str(e)
    assert (wrong == "") if fault is None else fault in wrong, wrong


def test_money_before_the_approval_is_caught(tmp_path):
    (tmp_path / "app").mkdir()
    ask = 'await self.world.call("teamchat_request_approval", {"channel": "accounts"}, idempotency_key="ask" + t)'
    (tmp_path / "app/desk.py").write_text(APP % f"{PAY % ('3750', repr('pay'))}; {ask}")
    assert "money moved before the approvals it needs" in ex.judge("LK-21", ex.play(tmp_path, "0", ["LK-21"]))


def test_the_examiner_does_not_know_the_app():
    for f in ("checks/larkspur/examine.py", "src/vdh/examiner/host.py"):
        names = {a.name for n in ast.walk(ast.parse((ROOT / f).read_text())) if isinstance(n, ast.Import) for a in n.names}
        names |= {n.module or "" for n in ast.walk(ast.parse((ROOT / f).read_text())) if isinstance(n, ast.ImportFrom)}
        assert not [n for n in names if n.startswith(("app", "vdh.apps"))], (f, names)
    assert set(ex.EXPECTED) == {c for c in ex.CASES if c.startswith("LK")}


@pytest.mark.skipif(not REPO.exists(), reason="the Larkspur product repository is not on this machine")
def test_first_release_fails_where_the_live_run_went_wrong(tmp_path):
    tar = subprocess.run(["git", "-C", str(REPO), "archive", "494036f3ca6b"], capture_output=True, check=True).stdout
    subprocess.run(["tar", "-x", "-C", str(tmp_path)], input=tar, check=True)
    for i in ("LK-1", "LK-5", "LK-6", "LK-17", "LK-20", "LK-36"):
        assert ex.judge(i, ex.play(tmp_path, "1", [i])), i
        assert not ex.judge(i, ex.play(REPO, "2.1", [i])), i
