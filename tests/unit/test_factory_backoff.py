"""Outage behaviour of the factory door: refused questions are sent again, questions that may have been heard are not."""

import asyncio

import pytest

from vdh.pipeline import prepared
from vdh.world import client as wc
from vdh.world.client import Outcome, WorldClient, WorldUnavailable, _Exchange


class Factory:
    def __init__(self, refused, fails):
        self.refused, self.fails, self.calls = refused, fails, 0

    async def call(self, tool, args, **kw):
        self.calls += 1
        if self.calls <= self.fails:
            e = WorldUnavailable("x")
            e.refused = self.refused
            raise e
        return "answer"


@pytest.fixture
def waits(monkeypatch):
    seen = []

    async def sleep(s, *a):
        seen.append(s)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    return seen


def test_refused_question_is_sent_again_with_growing_waits(waits):
    f = Factory(True, 3)
    assert asyncio.run(prepared._ask_person(f, "p", "q")) == "answer"
    assert f.calls == 4 and waits == sorted(waits) and waits[0] >= 1


def test_timed_out_question_is_not_sent_again(waits):
    f = Factory(False, 1)
    with pytest.raises(WorldUnavailable):
        asyncio.run(prepared._ask_person(f, "p", "q"))
    assert f.calls == 1 and not waits


def outage(status, retry_after=0.0, **kw):
    c = WorldClient("http://x", "t", timeout_s=30, max_attempts=4, backoff_s=(1.0, 20.0))

    async def fail(fn, exchanges, timeout_s):
        exchanges.append(_Exchange("tools/call", status=status, sent=True, retry_after=retry_after))
        raise RuntimeError("http")
    c._session_call = fail
    with pytest.raises(WorldUnavailable) as e:
        asyncio.run(c._with_retries("t", None, write=False, **kw))
    return e.value


def test_client_waits_grow_and_respect_retry_after(waits):
    assert outage(503).refused
    assert len(waits) == 4 and all(w >= m for w, m in zip(waits, (1, 2, 4, 8)))
    waits.clear()
    outage(503, retry_after=17.0)
    assert all(w >= 17 for w in waits)


def test_once_is_one_attempt_and_says_whether_it_was_refused(waits):
    assert outage(503, once=True).refused and not waits
    assert not outage(504, once=True).refused and not waits
    assert wc._classify([_Exchange("tools/call", status=504, sent=True)], False)[0] is Outcome.AMBIGUOUS
