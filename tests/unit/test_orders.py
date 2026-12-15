import asyncio
import json
import time

import pytest

from mocks.simhours_driver import sample_order
from vdh.frontdoor.contract import SubmitOrder
from vdh.logs import SECRETS
from vdh.orders.service import OrderError, OrderService
from vdh.store.db import connect


def svc(tmp_path, runner=None):
    return OrderService(connect(tmp_path / "h.db", "harness"), runner=runner)


def test_same_order_id_is_one_order(tmp_path):
    s = svc(tmp_path)
    o = SubmitOrder(**sample_order())
    a, b = s.submit(o), s.submit(o)
    assert a == b and a.accepted
    assert s.conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1
    assert s.conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 1


def test_product_id_deterministic_and_path_safe(tmp_path):
    o = sample_order()
    a = svc(tmp_path / "a").submit(SubmitOrder(**o))
    b = svc(tmp_path / "b").submit(SubmitOrder(**o))
    assert a.product_id == b.product_id
    assert "/" not in a.product_id and a.product_id.startswith("mock-client-")


def test_tokens_never_stored_in_db_and_registered_for_redaction(tmp_path):
    s = svc(tmp_path)
    o = sample_order()
    o["model_gateway"] = {"openai_base_url": "http://gw", "api_key": "gw-key-abcdef", "budget_usd": "5"}
    s.submit(SubmitOrder(**o))
    stored = s.conn.execute("SELECT request_json FROM orders").fetchone()[0]
    for secret in ("mock-factory-token-123", "mock-app-token-456", "gw-key-abcdef"):
        assert secret not in stored
        assert secret in SECRETS.snapshot()
    assert json.loads(stored)["model_gateway"]["openai_base_url"] == "http://gw"
    assert s.secrets.get(o["order_id"])["world"]["app_token"] == "mock-app-token-456"


def test_change_order_rules(tmp_path):
    s = svc(tmp_path)
    assert not s.submit(SubmitOrder(**sample_order("change"))).accepted  # no product_id
    unknown = s.submit(SubmitOrder(**sample_order("change", "nope")))
    assert not unknown.accepted and "unknown product_id" in unknown.message
    first = s.submit(SubmitOrder(**sample_order()))
    ch = s.submit(SubmitOrder(**sample_order("change", first.product_id)))
    assert ch.accepted and ch.product_id == first.product_id


def test_invalid_kind_rejected():
    with pytest.raises(Exception):
        SubmitOrder(**{**sample_order(), "kind": "other"})


def test_unknown_extra_fields_kept(tmp_path):
    s = svc(tmp_path)
    s.submit(SubmitOrder(**{**sample_order(), "new_field": {"x": 1}}))
    assert json.loads(s.conn.execute("SELECT request_json FROM orders").fetchone()[0])["new_field"] == {"x": 1}


def test_status_and_transitions(tmp_path):
    s = svc(tmp_path)
    o = sample_order()
    s.submit(SubmitOrder(**o))
    st = s.status(o["order_id"])
    assert st.state == "queued" and "not implemented" in st.note and st.release is None
    s.set_state(o["order_id"], "discovering", stage="discovery")
    with pytest.raises(OrderError):
        s.set_state(o["order_id"], "live")
    with pytest.raises(OrderError):
        s.status("missing")


async def test_submit_returns_before_slow_pipeline(tmp_path):
    started = asyncio.Event()

    async def slow(order_id):
        started.set()
        await asyncio.sleep(5)

    s = svc(tmp_path, runner=slow)
    t0 = time.monotonic()
    out = s.submit(SubmitOrder(**sample_order()))
    assert out.accepted and time.monotonic() - t0 < 1.0
    await asyncio.wait_for(started.wait(), 1)
    for t in list(s._tasks):
        t.cancel()


async def test_pipeline_crash_marks_failed_not_front_door(tmp_path):
    async def boom(order_id):
        raise RuntimeError("x")

    s = svc(tmp_path, runner=boom)
    o = sample_order()
    s.submit(SubmitOrder(**o))
    await s.drain()
    st = s.status(o["order_id"])
    assert st.state == "failed" and "RuntimeError" in st.note
