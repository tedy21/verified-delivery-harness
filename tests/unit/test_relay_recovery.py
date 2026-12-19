"""A connection that dies while answers are waiting (18 Dec: 8 answers were late after a Wi-Fi roam). Fake sessions, no network."""
from __future__ import annotations

import asyncio
import time

from test_relay_answer_timing import Handler, Session, item

from vdh.frontdoor.relay import _poll_group, answer_item


class Hanging(Session):
    async def call_tool(self, name, args):
        self.events.append(name)
        await asyncio.sleep(3600)


def test_a_hanging_reply_moves_to_the_next_connection_before_the_deadline():
    async def go():
        dead, good, marked = Hanging(), Session(), []
        now = {"s": dead}

        async def get(peek=False):
            return now["s"]

        def lost(s):
            marked.append(s)
            now["s"] = good
        h, t = Handler(), time.monotonic()
        out = await answer_item(h, get, "m1", item(deadline_in=5), received_wall=time.time(), retry_pause_s=0,
                                send_timeout_s=0.1, lost=lost, tries=6)
        assert out == "replied" and marked == [dead] and time.monotonic() - t < 1
        assert h.calls == 1 and good.events == ["reply-start", "reply-done", "ack"]  # the work is done once, only the reply is repeated
    asyncio.run(go())


def test_more_tries_only_while_the_deadline_has_not_passed():
    async def go(deadline_in):
        s = Session(reply_fails=4)

        async def get(peek=False):
            return s
        return await answer_item(Handler(), get, "m1", item(deadline_in=deadline_in), received_wall=time.time(), retry_pause_s=0, tries=6)
    assert asyncio.run(go(5)) == "replied"
    assert asyncio.run(go(-1)) == "unsent"


def test_a_lost_connection_ends_the_polls_at_once():
    async def go():
        lost, s = asyncio.Event(), Hanging()
        task = asyncio.create_task(_poll_group(s, 2, asyncio.Event(), lambda m, i: None, lost=lost))
        await asyncio.sleep(0.05)
        lost.set()
        try:
            await asyncio.wait_for(task, 1)
        except ConnectionError:
            return s.events
        raise AssertionError("the poll group should end with an error, so that the relay reconnects")
    assert asyncio.run(go()) == ["endpoint_inbox_next"] * 2
