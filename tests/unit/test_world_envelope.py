"""Sim Hours result envelope (Halden Run 3, 01a27eba-…, 16 Dec 2026).

Every world tool result arrived as {"ok", "data": {"status", "replayed", "response", "tool"}, "error", "grade"};
the desk read the order at the wrong level and 39 of 40 tickets went to a person.

Sections:
  REAL       - envelopes recorded in the Run 3 journal (tests/fixtures/simhours/halden_run3_envelopes.json)
               and service results recorded in the Run 3 debrief (halden_run3_debrief.json).
  RECONSTRUCTED - a real debrief result placed in the real envelope keys (the read envelopes themselves were
               not stored; their key layout was, in the Run 3 helpdesk note).
  SYNTHETIC  - refusals, malformed and replayed envelopes, never observed live; labelled as such.
  MCP        - through WorldClient.call and the Journal against the fake world (real MCP, our world).
"""
from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from mocks.fake_world import FakeWorld
from mocks.serve import serve
from vdh.apps.refund_desk import fields as F
from vdh.apps.refund_desk.app import RefundDeskApp
from vdh.sdk.journal import ActionFailed, Journal
from vdh.store.db import connect
from vdh.world.client import (EnvelopeKind, Outcome, WorldClient, WorldUnavailable, classify_envelope,
                              unwrap_envelope)

FIX = Path(__file__).parents[1] / "fixtures/simhours"
ENV = json.loads((FIX / "halden_run3_envelopes.json").read_text())
R3 = json.loads((FIX / "halden_run3_debrief.json").read_text())
R1 = json.loads((FIX / "halden_run1_all.json").read_text())


def envelope(response, tool="payments_get_order", ok=True, status="ok", replayed=False, error=None):
    return {"ok": ok, "data": {"status": status, "replayed": replayed, "response": response, "tool": tool},
            "error": error, "grade": None}


# --- REAL ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("tool", ["helpdesk_note", "helpdesk_set_status", "helpdesk_reply"])
def test_real_write_envelopes_unwrap(tool):
    env = ENV["writes"][tool]
    e = classify_envelope(env)
    assert e.kind is EnvelopeKind.OK and e.response == env["data"]["response"] and e.replayed is False


def test_real_business_answer_with_ok_and_status_keys_is_not_an_envelope():
    # The real set_status answer is {"ok": true, "status": "with_person"}: business data, not a wrapper.
    inner = ENV["writes"]["helpdesk_set_status"]["data"]["response"]
    assert set(inner) == {"ok", "status"}
    assert classify_envelope(inner).kind is EnvelopeKind.PLAIN


def test_real_read_shape_matches_the_envelope_we_unwrap():
    note = ENV["read_shape_note"]  # keys-only shape of the real payments_get_order result
    for k in ("'ok': 'bool'", "'data': {'status': 'str', 'replayed': 'bool', 'response': {'order': 'dict'}",
              "'error': 'NoneType'", "'grade': 'NoneType'"):
        assert k in note


def test_real_503_result_is_unavailable():
    (u,) = R3["unavailable"]
    assert u["result"] == {"error": "service_unavailable", "status": 503}
    for ok in (True, False):  # the envelope's own ok value for this answer was not recorded
        assert classify_envelope(envelope(u["result"], "helpdesk_get_ticket", ok=ok,
                                          status="unavailable")).kind is EnvelopeKind.UNAVAILABLE
    # even if the status were plain "ok", a 503 body must never be read as a ticket
    assert classify_envelope(envelope(u["result"], "helpdesk_get_ticket")).kind is EnvelopeKind.UNAVAILABLE


# --- RECONSTRUCTED: every real Run 3 order and ticket, through the envelope, into the desk ----------

class EnvelopedWorld:
    async def call(self, tool, args, **kw):
        order = R3["orders"].get(args.get("order_id"))
        raw = envelope(order) if order else envelope(None, ok=False, status="error", error="not_found")
        data, err, replayed, _ = unwrap_envelope(raw)
        return SimpleNamespace(outcome=Outcome.TOOL_ERROR if err else Outcome.OK, data=data, text="",
                               replayed=replayed)


@pytest.mark.parametrize("tid", sorted(R3["tickets"]))
def test_every_run3_order_reads_through_the_envelope(tid):
    t = R3["tickets"][tid]
    me = SimpleNamespace(fmap=F.load(), world=EnvelopedWorld(), _returns_customer={}, _credit_customer={}, _last_order_shape=None)
    order, _ = asyncio.run(RefundDeskApp._order(me, {"id": tid, **t}))
    if tid == "TK-106":  # no order number, email matches no order: R9 (brief E6)
        assert order is None
        return
    raw = R3["orders"][t["ticket"]["order_id"]]["order"]
    assert order is not None and order.order_id == raw["id"]
    assert {ln.line_id for ln in order.lines} | ({"SHIP"} if "SHIP" in raw["lines"] else set()) == set(raw["lines"])
    for ln in order.lines:
        assert ln.price_paid == Decimal(raw["lines"][ln.line_id]["paid"]) / 100
    assert order.open_dispute is raw["dispute_open"] and order.gift is raw["gift"]


def test_run3_orders_equal_run1_orders():
    # Same seed world: the Run 1 decisions table (test_run1_real_replay) applies to Run 3's orders.
    assert {k: v for k, v in R3["orders"].items()} == {k: R1["orders"][k] for k in R3["orders"]}


# --- SYNTHETIC -------------------------------------------------------------------------------------

@pytest.mark.parametrize("env", [
    envelope(None, ok=False, status="error", error={"code": "refused"}),
    envelope({"error": "exceeds_remaining"}, ok=False, status="refused", error={"code": "exceeds_remaining"}),
    envelope({"refund_id": "R1"}, error="over the remaining amount"),      # ok true but an error
    envelope({"refund_id": "R1"}, status="pending"),                         # unknown status: fail closed
    {"ok": False, "data": None, "error": {"code": "bad_args"}, "grade": None},
])
def test_synthetic_refusals_are_errors(env):
    e = classify_envelope(env)
    assert e.kind is EnvelopeKind.ERROR
    assert unwrap_envelope(env)[1] is True


@pytest.mark.parametrize("env", [
    {"ok": True, "data": {"status": "ok", "tool": "x"}, "error": None, "grade": None},  # no response
    {"ok": True, "data": None, "error": None, "grade": None},
])
def test_synthetic_malformed_envelopes_fail_closed(env):
    assert classify_envelope(env).kind is EnvelopeKind.MALFORMED
    assert unwrap_envelope(env)[1] is True


@pytest.mark.parametrize("plain", [
    {"note_no": 1, "ok": True}, {"order": {"id": "HO-1"}}, [1, 2], "text", None, {"ok": True},
    {"ok": "yes", "data": {"response": 1}},                 # ok is not a bool
    {"ok": True, "data": {"response": 1}, "extra": 1},      # a key outside the envelope's four
    {"response": {"ok": False}, "status": "error"},         # business data with those words, no envelope
])
def test_plain_answers_are_left_alone(plain):
    assert classify_envelope(plain).kind is EnvelopeKind.PLAIN
    assert unwrap_envelope(plain) == (plain, False, False, None)


def test_only_the_top_level_is_unwrapped():
    nested = envelope(envelope({"x": 1}))
    assert classify_envelope(nested).response == envelope({"x": 1})  # one level, never recursive


def test_replayed_flag_is_kept():
    e = classify_envelope(envelope({"refund_id": "R1"}, tool="payments_refund", replayed=True))
    assert e.kind is EnvelopeKind.OK and e.replayed is True


# --- MCP: WorldClient + Journal against the fake world ------------------------------------------------

TOKENS = {"factory-token-x": "factory"}


@pytest.fixture
def world():
    w = FakeWorld(tokens=dict(TOKENS))
    with serve(w.build()) as base:
        yield w, base + "/mcp"


def client(url, **kw):
    kw.setdefault("timeout_s", 3.0)
    kw.setdefault("max_attempts", 3)
    return WorldClient(url, "factory-token-x", **kw)


async def _call(c, *a, **kw):
    await c.connect()
    return await c.call(*a, **kw)


@pytest.mark.parametrize("mode", ["ok", "text"])
def test_mcp_structured_and_json_text_envelopes(world, mode):
    w, url = world
    w.envelope = mode
    res = asyncio.run(_call(client(url), "records_get", {"record_id": "rec-1"}))
    assert res.outcome is Outcome.OK and res.data == {"record_id": "rec-1", "value": 0}


def test_mcp_unavailable_read_is_retried_then_served(world):
    w, url = world
    w.envelope, w.unavailable_n = "unavailable", 2
    res = asyncio.run(_call(client(url), "records_get", {"record_id": "rec-1"}, deadline_s=20))
    assert res.outcome is Outcome.OK and res.data["record_id"] == "rec-1" and res.attempts == 3


def test_mcp_unavailable_until_deadline_raises(world):
    w, url = world
    w.envelope, w.unavailable_n = "unavailable", 1000
    with pytest.raises(WorldUnavailable):
        asyncio.run(_call(client(url), "records_get", {"record_id": "rec-1"}, deadline_s=2))


def test_mcp_unavailable_write_resends_same_key_and_applies_once(world, tmp_path):
    w, url = world
    w.envelope, w.unavailable_n = "unavailable", 2
    j = Journal(connect(tmp_path / "p.db", "product"), "prod-1")

    async def go():
        c = client(url)
        await c.connect()
        return await j.execute(c, "records_update", {"record_id": "rec-1", "delta": 5},
                               business_id="t", action="a", deadline_s=20)

    done = asyncio.run(go())
    assert done.response == {"record_id": "rec-1", "value": 5}
    assert [e["key"] for e in w.effects] == [done.idem_key]  # one effect, under the one key
    assert j.get(done.idem_key)["state"] == "confirmed"


def test_mcp_unavailable_write_at_deadline_stays_planned_never_confirmed(world, tmp_path):
    w, url = world
    w.envelope, w.unavailable_n = "unavailable", 1000
    j = Journal(connect(tmp_path / "p.db", "product"), "prod-1")

    async def go():
        c = client(url)
        await c.connect()
        await j.execute(c, "records_update", {"record_id": "rec-1", "delta": 5}, business_id="t", action="a",
                        deadline_s=2)

    with pytest.raises(WorldUnavailable):
        asyncio.run(go())
    assert j.get(j.key("t", "a"))["state"] == "planned" and w.effects == []


@pytest.mark.parametrize("mode", ["refused", "malformed"])
def test_mcp_refused_or_malformed_write_is_never_confirmed(world, tmp_path, mode):
    w, url = world
    w.envelope = mode
    j = Journal(connect(tmp_path / "p.db", "product"), "prod-1")

    async def go():
        c = client(url)
        await c.connect()
        await j.execute(c, "records_update", {"record_id": "rec-1", "delta": 5}, business_id="t", action="a")

    with pytest.raises(ActionFailed) as e:
        asyncio.run(go())
    row = j.get(j.key("t", "a"))
    assert row["state"] == "failed_final" and w.effects == []
    assert '"ok": false' in str(e.value) or '"ok": true' in str(e.value)  # the refusal's own words are kept


def test_mcp_replayed_write_is_reported(world):
    w, url = world
    w.envelope = "ok"

    async def go():
        c = client(url)
        await c.connect()
        first = await c.call("records_update", {"record_id": "rec-1", "delta": 1}, idempotency_key="k1")
        again = await c.call("records_update", {"record_id": "rec-1", "delta": 1}, idempotency_key="k1")
        return first, again

    first, again = asyncio.run(go())
    assert first.replayed is False and again.replayed is True and again.data == first.data
    assert len(w.effects) == 1


def test_once_never_resends_even_when_the_service_is_unavailable(world):
    # ask_person must reach a person once: no client-side resend (Run 3 repeated R6, R9 and replies).
    w, url = world
    w.envelope, w.unavailable_n = "unavailable", 1
    with pytest.raises(WorldUnavailable):
        asyncio.run(_call(client(url), "records_get", {"record_id": "rec-1"}, deadline_s=20, once=True))
    assert w.unavailable_n == 0 and sum(1 for e in w.http_log if e.get("method") == "tools/call") <= 1


# --- bare (non-enveloped) error bodies fail closed (found 16 Dec in the payment-recovery lifecycle test) ---
# SYNTHETIC shapes: the inner 503 body is the one recorded live in Run 3 (TK-122), here without its envelope.

@pytest.mark.parametrize("data", [
    {"error": "service_unavailable", "status": 503},
    {"error": "unavailable"},
    {"status": 503},
])
def test_bare_unavailable_body_is_unavailable_not_success(data):
    assert classify_envelope(data).kind is EnvelopeKind.UNAVAILABLE


@pytest.mark.parametrize("data", [
    {"error": "exceeds_remaining"},
    {"error": {"code": "refused", "message": "no"}},
    {"ok": False, "error": "refused"},  # not an envelope (no "data"), still a failure
])
def test_bare_error_body_is_an_error_not_success(data):
    assert classify_envelope(data).kind is EnvelopeKind.ERROR


@pytest.mark.parametrize("data", [
    {"ok": True, "status": "with_person"}, {"error": None, "id": "refund-1"}, {"error": "", "id": "r"},
    {"status": "solved"}, [1, 2], "text",
])
def test_business_answers_without_an_error_stay_plain(data):
    assert classify_envelope(data).kind is EnvelopeKind.PLAIN
