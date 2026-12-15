"""Mock adapter must not corrupt its own state when the same order is read twice."""
from __future__ import annotations

import copy

from mocks.halden_world import HaldenWorld


def test_reading_same_order_twice_keeps_shape_and_store():
    w = HaldenWorld(tokens={"f": "factory"})
    stored = {"order_id": "HO-1", "customer": "cust-1", "lines": [
        {"line_id": "L1", "paid": 5000, "list_price": 5000, "final_sale": False, "parts": []}]}
    w.orders["HO-1"] = stored
    before = copy.deepcopy(stored)
    w.build()
    get_order = w.mcp._tool_manager.get_tool("payments_get_order").fn

    first, second = get_order(order_id="HO-1"), get_order(order_id="HO-1")

    for r in (first, second):
        assert r["order"]["id"] == "HO-1"
        assert isinstance(r["order"]["lines"], dict) and "L1" in r["order"]["lines"]
    assert first == second
    assert w.orders["HO-1"] == before  # still order_id + list-based lines
