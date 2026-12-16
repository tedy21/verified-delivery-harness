"""Relay poll-group lifecycle: no poll outlives its group; relay_too_many_polls waits instead of
reconnecting. A fake session stands in for the relay (mock-tested; the real poll limit is checked
only by a live relay connection)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from vdh.frontdoor.relay import _poll_group


def ok(obj):
    return SimpleNamespace(isError=False, structuredContent=obj, content=[])


def busy():
    t = '{"error": {"code": "relay_too_many_polls", "message": "at most 4 long-polls at once per endpoint"}}'
    return SimpleNamespace(isError=True, structuredContent=None, content=[SimpleNamespace(text=t)])


class FakeSession:
    """Counts polls that are open right now; `fail_on` makes the n-th poll raise."""

    def __init__(self, script=None, fail_on: int | None = None) -> None:
        self.open = 0
        self.max_open = 0
        self.polls = 0
        self.script = list(script or [])
        self.fail_on = fail_on
        self.acked: list[str] = []

    async def call_tool(self, name, args):
        if name == "endpoint_inbox_ack":
            self.acked.append(args["message_id"])
            return ok({"acked": True})
        self.polls += 1
        if self.fail_on is not None and self.polls == self.fail_on:
            raise ConnectionError("worker boom")
        if self.script:
            return self.script.pop(0)
        self.open += 1
        self.max_open = max(self.max_open, self.open)
        try:
            await asyncio.sleep(3600)  # a long-poll that only ends when cancelled
        finally:
            self.open -= 1


def test_worker_failure_cancels_and_awaits_the_others_then_reraises():
    s = FakeSession(fail_on=3)  # polls 1-2 block, poll 3 fails

    async def go():
        with pytest.raises(ConnectionError, match="worker boom"):
            await _poll_group(s, 3, asyncio.Event(), lambda m, i: None)
        return s.open
    assert asyncio.run(go()) == 0  # nothing still polling when it returns (safe to reconnect)


def test_stop_ends_every_poll_before_returning():
    s = FakeSession()

    async def go():
        stop = asyncio.Event()
        task = asyncio.create_task(_poll_group(s, 2, stop, lambda m, i: None))
        while s.open < 2:
            await asyncio.sleep(0)
        stop.set()
        await asyncio.wait_for(task, 2)
        return s.open
    assert asyncio.run(go()) == 0


def test_cancelling_the_group_cleans_up_its_polls():
    s = FakeSession()

    async def go():
        task = asyncio.create_task(_poll_group(s, 2, asyncio.Event(), lambda m, i: None))
        while s.open < 2:
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return s.open
    assert asyncio.run(go()) == 0


def test_groups_never_overlap_across_a_reconnect():
    s = FakeSession(fail_on=2)

    async def go():
        for _ in range(3):  # what run_relay does: a group ends, then the next one starts
            try:
                await asyncio.wait_for(_poll_group(s, 2, asyncio.Event(), lambda m, i: None), 1)
            except (ConnectionError, asyncio.TimeoutError):
                pass
            assert s.open == 0  # the previous group's polls are all gone before the next starts
            s.fail_on = s.polls + 2
        return s.max_open
    assert asyncio.run(go()) <= 2


def test_too_many_polls_waits_on_the_same_session_instead_of_failing():
    s = FakeSession(script=[busy(), ok({"item": {"message_id": "m1", "kind": "health"}})])
    seen = []

    async def go():
        stop = asyncio.Event()
        task = asyncio.create_task(_poll_group(s, 1, stop, lambda m, i: (seen.append(m), stop.set()),
                                               busy_retry_s=0.01))
        await asyncio.wait_for(task, 2)
    asyncio.run(go())  # no exception: busy is not a connection failure
    assert seen == ["m1"] and s.acked == []  # the ack is answer_item's, after the reply (16 Dec)


class SlowAckSession(FakeSession):
    """The ack takes `ack_s` seconds (or fails); records the order of events."""

    def __init__(self, script, ack_s=0.0, ack_fails=False):
        super().__init__(script=script)
        self.ack_s, self.ack_fails, self.events = ack_s, ack_fails, []

    async def call_tool(self, name, args):
        if name == "endpoint_inbox_ack":
            self.events.append("ack-start")
            await asyncio.sleep(self.ack_s)
            if self.ack_fails:
                raise ConnectionError("ack lost")
            self.events.append("ack-done")
            return ok({"acked": True})
        return await super().call_tool(name, args)


def test_poller_never_waits_on_an_ack_round_trip():
    """Contract check (16 Dec): a poller waiting 1-3.5 s on its ack left the next describe probe queued past
    its deadline. The poller now hands off and polls again; it sends no ack itself."""
    s = SlowAckSession([ok({"item": {"message_id": "m1", "kind": "health"}}),
                        ok({"item": {"message_id": "m2", "kind": "health"}})], ack_s=5.0)
    seen = []

    async def go():
        stop = asyncio.Event()
        task = asyncio.create_task(_poll_group(s, 1, stop, lambda m, i: seen.append(m)))
        await asyncio.sleep(0.3)
        stop.set()
        await asyncio.wait_for(task, 2)
    asyncio.run(go())
    assert seen == ["m1", "m2"] and "ack-start" not in s.events


def test_failed_ack_does_not_stop_the_worker():
    s = SlowAckSession([ok({"item": {"message_id": "m1", "kind": "call"}}),
                        ok({"item": {"message_id": "m2", "kind": "call"}})], ack_fails=True)
    seen = []

    async def go():
        stop = asyncio.Event()
        task = asyncio.create_task(_poll_group(s, 1, stop, lambda m, i: seen.append(m)))
        await asyncio.sleep(0.3)
        stop.set()
        await asyncio.wait_for(task, 2)  # no exception: a lost ack is not a connection failure
    asyncio.run(go())
    assert seen == ["m1", "m2"]
