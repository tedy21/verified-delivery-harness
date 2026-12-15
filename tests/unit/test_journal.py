"""Money-action journal (Phase 1). Unit level: a scripted in-process world, real SQLite."""

import asyncio
from decimal import Decimal as D

import pytest

from vdh.sdk.journal import (ActionFailed, CapExceeded, Journal, JournalError, NeedsReconciliation, Probe,
                             idem_key)
from vdh.store.db import connect
from vdh.world.client import AmbiguousOutcome, CallResult, Outcome, WorldUnavailable


class ScriptedWorld:
    """Each call pops the next behaviour: 'ok', 'error', 'ambiguous', 'unavailable'. Records calls."""

    def __init__(self, *script, journal=None):
        self.script = list(script)
        self.calls = []
        self.journal = journal
        self.state_seen = []

    async def call(self, tool, args=None, *, idempotency_key=None, deadline_s=None):
        self.calls.append((tool, dict(args or {}), idempotency_key))
        if self.journal is not None:
            self.state_seen.append(self.journal.get(idempotency_key)["state"])
        await asyncio.sleep(0)
        b = self.script.pop(0) if self.script else "ok"
        if b == "ambiguous":
            raise AmbiguousOutcome(tool, idempotency_key, "timeout after send")
        if b == "unavailable":
            raise WorldUnavailable(tool)
        if b == "error":
            return CallResult(tool, Outcome.TOOL_ERROR, None, "refused", 1)
        return CallResult(tool, Outcome.OK, {"ok": True, "n": len(self.calls)}, "", 1)


@pytest.fixture
def j(tmp_path):
    return Journal(connect(tmp_path / "p.db", "product"), "prod-1")


REFUND = ("payments_refund", {"order_id": "o1", "line_id": "l1", "amount": "172.00"})


async def pay(j, w, amount="172.00", action="refund:l1", cap="180", scope="o1:l1", args=None):
    tool, a = REFUND
    return await j.execute(w, tool, args or {**a, "amount": amount}, business_id="ticket:t1", action=action,
                           amount=D(amount), cap_scope=scope, cap=D(cap))


async def test_intent_is_durable_before_the_call_and_keys_are_stable(j):
    w = ScriptedWorld(journal=j)
    done = await pay(j, w)
    assert w.state_seen == ["sent"]  # committed as sent before the world saw it
    assert done.idem_key == idem_key("prod-1", "ticket:t1", "refund:l1") == j.key("ticket:t1", "refund:l1")
    assert w.calls[0][2] == done.idem_key and j.get(done.idem_key)["state"] == "confirmed"


async def test_repeat_is_answered_from_the_journal_without_a_second_call(j):
    w = ScriptedWorld()
    first = await pay(j, w)
    for _ in range(3):
        again = await pay(j, w)
        assert again.replayed and again.response == first.response
    assert len(w.calls) == 1


async def test_ambiguous_outcome_is_never_retried_blind(j):
    w = ScriptedWorld("ambiguous")
    with pytest.raises(NeedsReconciliation):
        await pay(j, w)
    key = j.key("ticket:t1", "refund:l1")
    assert j.get(key)["state"] == "unknown"
    for _ in range(3):
        with pytest.raises(NeedsReconciliation):
            await pay(j, w)
    assert len(w.calls) == 1  # no second send


async def test_leftover_sent_row_after_a_crash_is_not_resent(j):
    w = ScriptedWorld()
    key = j.key("ticket:t1", "refund:l1")
    j.conn.execute("INSERT INTO action_journal(idem_key,business_id,tool,args_json,amount,state,cap_scope,updated_at) "
                   "VALUES (?,?,?,?,?,'sent',?, 'x')", (key, "ticket:t1", REFUND[0],
                   '{"amount": "172.00", "line_id": "l1", "order_id": "o1"}', "172.00", "o1:l1"))
    with pytest.raises(NeedsReconciliation):
        await pay(j, w)
    assert w.calls == [] and key in [r["idem_key"] for r in j.open_rows()]


async def test_reconcile_uses_probe_and_only_then_allows_a_retry(j):
    w = ScriptedWorld("ambiguous")
    key = j.key("ticket:t1", "refund:l1")
    with pytest.raises(NeedsReconciliation):
        await pay(j, w)

    async def unknown(_):
        return Probe.UNKNOWN
    assert await j.reconcile(w, key, unknown) == "unknown"
    assert await j.reconcile(w, key, None) == "unknown"  # no probe: stays unknown

    async def not_applied(_):
        return Probe.NOT_APPLIED
    assert await j.reconcile(w, key, not_applied) == "planned"
    await pay(j, w)  # now safe: the same key is sent once more
    assert [c[2] for c in w.calls] == [key, key] and j.get(key)["state"] == "confirmed"


async def test_reconcile_with_probe_applied_confirms_without_sending(j):
    w = ScriptedWorld("ambiguous")
    key = j.key("ticket:t1", "refund:l1")
    with pytest.raises(NeedsReconciliation):
        await pay(j, w)

    async def applied(_):
        return Probe.APPLIED
    assert await j.reconcile(w, key, applied) == "confirmed"
    assert (await pay(j, w)).replayed and len(w.calls) == 1


async def test_reconcile_resends_same_key_only_when_world_idempotency_is_verified(tmp_path):
    j = Journal(connect(tmp_path / "p.db", "product"), "prod-1", world_idempotency_verified=True)
    w = ScriptedWorld("ambiguous", "ok")
    key = j.key("ticket:t1", "refund:l1")
    with pytest.raises(NeedsReconciliation):
        await pay(j, w)
    assert await j.reconcile(w, key) == "confirmed"
    assert [c[2] for c in w.calls] == [key, key]  # same key, never a new one


async def test_unavailable_before_processing_returns_to_planned_and_can_resend(j):
    w = ScriptedWorld("unavailable", "ok")
    with pytest.raises(WorldUnavailable):
        await pay(j, w)
    key = j.key("ticket:t1", "refund:l1")
    assert j.get(key)["state"] == "planned"
    await pay(j, w)
    assert j.get(key)["state"] == "confirmed" and len(w.calls) == 2


async def test_tool_error_is_final(j):
    w = ScriptedWorld("error")
    with pytest.raises(ActionFailed):
        await pay(j, w)
    with pytest.raises(ActionFailed):
        await pay(j, w)
    assert len(w.calls) == 1


async def test_cap_counts_everything_journalled_in_the_scope(j):
    w = ScriptedWorld()
    with pytest.raises(CapExceeded):
        await pay(j, w, amount="180.01", cap="180")
    await pay(j, w, amount="100.00", action="refund:a")
    with pytest.raises(CapExceeded):  # 100 already + 80.01 > 180
        await pay(j, w, amount="80.01", action="refund:b")
    await pay(j, w, amount="80.00", action="refund:b")
    assert j.committed_amount("o1:l1") == D("180.00") and len(w.calls) == 2


async def test_unknown_amounts_count_against_the_cap(j):
    with pytest.raises(NeedsReconciliation):
        await pay(j, ScriptedWorld("ambiguous"), amount="150.00", action="refund:a")
    with pytest.raises(CapExceeded):  # the unknown 150 may have moved
        await pay(j, ScriptedWorld(), amount="40.00", action="refund:b")


async def test_same_action_with_different_arguments_is_refused(j):
    w = ScriptedWorld()
    await pay(j, w)
    with pytest.raises(JournalError, match="different arguments"):
        await pay(j, w, amount="171.00")


async def test_float_and_non_positive_amounts_are_refused(j):
    with pytest.raises(TypeError):
        await j.execute(ScriptedWorld(), "payments_refund", {}, business_id="b", action="a", amount=1.5)
    with pytest.raises(JournalError):
        await j.execute(ScriptedWorld(), "payments_refund", {}, business_id="b", action="a", amount=D("0"))


async def test_concurrent_identical_actions_call_the_world_once(j):
    w = ScriptedWorld()
    results = await asyncio.gather(*[pay(j, w) for _ in range(20)], return_exceptions=True)
    assert len(w.calls) == 1
    assert all(not isinstance(r, Exception) or isinstance(r, NeedsReconciliation) for r in results)


def test_events_are_seen_once_and_approval_decisions_apply_once(j):
    assert j.first_sight("ev-1", "approval.decided") and not j.first_sight("ev-1", "approval.decided")
    assert j.record_approval("ak", "ticket:t1", D("412"), [{"x": 1}], requested_vt="v")
    assert not j.record_approval("ak", "ticket:t1", D("412"), [{"x": 1}], requested_vt="v")
    j.set_world_approval_id("ak", "appr-9")
    assert j.approval_by_world_id("appr-9")["approval_key"] == "ak"
    assert j.decide_approval("ak", True, "ev-1") == "approved"
    assert j.decide_approval("ak", True, "ev-2") == "approved"  # same decision again: no change
    j.mark_executed("ak")
    assert j.decide_approval("ak", True, "ev-3") == "executed"
    assert j.decide_approval("ak", False, "ev-4") == "conflict"  # contradicting decision recorded, not applied
