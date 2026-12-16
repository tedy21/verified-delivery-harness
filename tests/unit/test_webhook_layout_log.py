"""Key-only logging of relay webhook layouts (approval.decided, refund.settled): names, never values."""
from __future__ import annotations

import json
import logging

import pytest

from mocks.simhours_driver import sample_order
from vdh.frontdoor import relay as R
from tests.unit.test_relay import h, run  # noqa: F401  (fixture)

SECRETS = ["Jane Doe", "jane@example.com", "apr_9f31", "pay_77x", "TK-131", "please refund my tent",
           "v1,c2lnbmF0dXJl", "whsec_abc", "swrelay.v1.key", "HO-131", "12999"]


def _event(kind="approval.decided"):
    return {"type": kind, "timestamp": "2026-12-14T10:00:00Z",
            "data": {"approval_id": "apr_9f31", "decision": "approved", "subject": "TK-131",
                     "customer": {"name": "Jane Doe", "email": "jane@example.com"},
                     "payment": {"payment_id": "pay_77x", "amount": 12999},
                     "lines": [{"order_id": "HO-131", "note": "please refund my tent"}],
                     "by_id": {"apr_9f31": "x", "HO-131": "y"}}}


def _item(ev, wid="w1"):
    return {"message_id": "m-" + wid, "kind": "webhook", "webhook_id": wid, "product_id": "P1",
            "headers": {"webhook-signature": "v1,c2lnbmF0dXJl", "authorization": "Bearer swrelay.v1.key"},
            "body": ev}


def _layout_logs(caplog):
    return [r for r in caplog.records if r.getMessage() == "relay webhook layout"]


def _text(rec) -> str:
    return json.dumps({"kind": rec.kind, "layout": rec.layout}) + rec.getMessage()


@pytest.mark.parametrize("kind", ["approval.decided", "refund.settled"])
def test_field_names_logged_values_never(h, caplog, kind):  # noqa: F811
    handler, _, rec = h
    caplog.set_level(logging.INFO, logger="vdh.relay")
    run(handler.handle(_item(_event(kind))))
    [r] = _layout_logs(caplog)
    lay = r.layout
    assert r.kind == kind
    assert lay["envelope_keys"] == ["data", "timestamp", "type"]
    assert lay["data_keys"] == ["approval_id", "by_id", "customer", "decision", "lines", "payment", "subject"]
    assert lay["data_shape"]["customer"] == ["email", "name"]
    assert lay["data_shape"]["lines"] == ["list[dict]", "note", "order_id"]
    assert lay["data_shape"]["approval_id"] == "str" and lay["data_shape"]["by_id"] == ["<key>"]
    assert "headers" in lay["item_keys"]
    text = _text(r)
    for s in SECRETS:
        assert s not in text, s
    for s in SECRETS:  # nothing else logged by the relay carries them either
        assert all(s not in rr.getMessage() for rr in caplog.records)


def test_other_events_not_layout_logged(h, caplog):  # noqa: F811
    handler, *_ = h
    caplog.set_level(logging.INFO, logger="vdh.relay")
    run(handler.handle(_item(_event("ticket.created"))))
    assert _layout_logs(caplog) == []


@pytest.mark.parametrize("data", [None, "text", 42, [], [1, 2], {"a": [None]}, {1: "x", "ok": {}}])
def test_malformed_data_never_breaks_logging(data):
    lay = R.webhook_layout({"body": 1}, {"type": "approval.decided", "data": data})
    assert isinstance(lay, dict)


def test_logging_failure_does_not_block_handling(h, monkeypatch):  # noqa: F811
    handler, _, rec = h

    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(R, "webhook_layout", boom)
    out = run(handler.handle(_item(_event())))
    assert out["output"]["status"] == "handled" and len(rec.calls) == 1


def test_handling_unchanged_payload_and_dedupe(h):  # noqa: F811
    handler, _, rec = h
    run(handler.handle({"message_id": "m0", "kind": "call", "tool": "submit_order",
                        "arguments": sample_order(product_id=None)}))
    ev = _event()
    a = run(handler.handle(_item(ev)))
    b = run(handler.handle({**_item(ev), "message_id": "m-again"}))  # same webhook-id
    assert a == b and rec.calls == [("wh:w1", "approval.decided", ev["data"])]
