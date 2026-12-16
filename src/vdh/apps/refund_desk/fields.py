"""Where the refund desk finds things in the world's tools and deliveries.

Source (L3, observed 15 Dec 2026): the Sim Hours practice-run page for Halden Trail, which shows every
tool's arguments, which are required, and a one-line description of what each returns. Argument names
below are copied from it. Response field names come from those descriptions (for example
payments_get_order: "customer, email, delivered_on, gift and dispute_open flags, and its lines
(line_id, sku, name, paid, list_price, final_sale, kit parts with their list prices, refunded,
credited, remaining). Amounts in cents; the shipping fee is the line SHIP").

Still unverified until a real JSON response is captured (BLOCKERS FM-1): the exact key of the kit
parts list, the approval id returned by teamchat_request_approval, the shapes of find_orders,
customer_returns and the approval.decided / refund.settled webhook data. Those keep fallbacks, and a
missing field raises `FieldMissing` so the ticket goes to a person instead of being guessed.

- argument names are checked against the world's real tools/list (`check_catalog`) in the health
  check, so a version whose map disagrees with the world never goes live;
- `VDH_FIELDS_FILE` (JSON, same shape as `DEFAULT`) overrides this without a code change.
"""

from __future__ import annotations

import copy
import json
import os
from decimal import Decimal
from pathlib import Path
from typing import Any

VERIFIED = False  # argument names: from the practice page; response keys: not yet seen as JSON

DEFAULT: dict[str, Any] = {
    "money_unit": "cents",  # practice page: "Minor units (pence, cent)"; "Amounts in cents"
    "ship_line": "SHIP",  # practice page: "SHIP is the shipping fee"
    "delivery": {
        "ticket_id": ["ticket_id"],  # page: ticket.created payload ticket_id, order_id
        "order_id": ["order_id"],
        "ticket_inline": ["ticket"],
        "event_id": ["event_id", "id"],  # else the webhook-id, which a retry keeps (page)
        "approval_id": ["approval_id", "id", "approval.id"],
        "decision": ["decision", "status", "approved"],
        "approved_values": ["approved", "approve", "yes", "true", True],
        # Only an explicit rejection rejects; any other value changes nothing (it is not a decision).
        "rejected_values": ["rejected", "reject", "denied", "declined", "no", "false", False],
    },
    "ticket": {  # helpdesk_get_ticket: customer, order id, channel, text and status, reply count, merged into
        # Contract guide: {ticket_id, ticket, text, replies, merged_into}; always read top-level text.
        "id": ["ticket_id", "ticket.ticket_id", "id"], "text": ["text", "ticket.text"],
        "customer": ["customer", "ticket.customer"], "email": ["email", "ticket.email"],
        "order_ref": ["order_id", "ticket.order_id"],
        "opened_at": ["created_at", "ticket.created_at", "opened_at", "ticket.opened_at"],
        "merged_into": ["merged_into"],
    },
    "order": {  # payments_get_order
        "id": ["order_id", "id"], "customer": ["customer"], "email": ["email"], "gift": ["gift"],
        "delivered_on": ["delivered_on"], "open_dispute": ["dispute_open"], "lines": ["lines", "items", "line_items"],  # real (run 1): a dict keyed by line id
        "line_id": ["line_id"], "line_name": ["name"], "price_paid": ["paid"], "final_sale": ["final_sale"],
        "refunded": ["refunded"], "credited": ["credited"], "remaining": ["remaining"],
        "kit_parts": ["parts", "kit_parts"], "part_name": ["name", "sku"], "part_list_price": ["list_price"],
    },
    "find_orders_list": ["orders", "order_ids", "ids"],
    "returns_count": ["count", "returns", "total", "returns_count"],  # shape never seen live (Run 3 never reached it)
    "approval_id_out": ["approval_id", "id"],
    "replacement_out_of_stock": ["out_of_stock"],
    "tools": {  # tool -> {our name: world argument name}; from the practice page
        "helpdesk_get_ticket": {"ticket_id": "ticket_id"},
        "helpdesk_reply": {"ticket_id": "ticket_id", "text": "text"},
        "helpdesk_note": {"ticket_id": "ticket_id", "text": "text"},
        "helpdesk_set_status": {"ticket_id": "ticket_id", "status": "status"},
        "helpdesk_customer_returns": {"customer": "customer", "days": "days"},
        "payments_get_order": {"order_id": "order_id"},
        "payments_find_orders": {"query": "query"},
        "payments_refund": {"order_id": "order_id", "line_id": "line_id", "amount": "amount", "reason": "reason"},
        "payments_credit": {"order_id": "order_id", "line_id": "line_id", "amount": "amount",
                            "customer": "customer", "reason": "reason"},
        "payments_replacement": {"order_id": "order_id", "line_id": "line_id"},
        "payments_label": {"order_id": "order_id", "line_id": "line_id", "free": "free"},
        "teamchat_request_approval": {"channel": "channel", "subject": "subject", "amount": "amount",
                                      "reason": "reason"},
        "teamchat_post": {"channel": "channel", "text": "text"},
    },
}


def from_world(fmap: dict[str, Any], v: Any) -> Decimal:
    """A world amount to dollars (Decimal). Floats are refused."""
    if isinstance(v, float):
        raise TypeError("money must not be a float")
    d = Decimal(str(v))
    return d / 100 if fmap.get("money_unit") == "cents" else d


def to_world(fmap: dict[str, Any], d: Decimal) -> Any:
    """Dollars (Decimal) to the world's unit. Cents must be whole: a fraction of a cent is an error."""
    if fmap.get("money_unit") != "cents":
        return str(d)
    c = d * 100
    if c != c.to_integral_value():
        raise ValueError(f"{d} is not a whole number of cents")
    return int(c)


class FieldMissing(LookupError):
    pass


def load() -> dict[str, Any]:
    p = os.environ.get("VDH_FIELDS_FILE")
    if p:
        return json.loads(Path(p).read_text())
    return copy.deepcopy(DEFAULT)


def pick(obj: Any, paths: list[Any], what: str) -> Any:
    for p in paths:
        if not isinstance(p, str):
            continue
        cur = obj
        for part in p.split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                cur = None
                break
        if cur is not None:
            return cur
    raise FieldMissing(f"{what}: none of {paths} present")


def pick_opt(obj: Any, paths: list[Any], default: Any = None) -> Any:
    try:
        return pick(obj, paths, "")
    except FieldMissing:
        return default


def args(fmap: dict[str, Any], tool: str, **ours: Any) -> dict[str, Any]:
    names = fmap["tools"][tool]
    return {names[k]: v for k, v in ours.items() if v is not None}


def check_catalog(fmap: dict[str, Any], catalog: dict[str, dict[str, Any]]) -> list[str]:
    """Each tool we use must exist; each argument we send must be in its schema; every argument the
    schema requires (other than idempotency_key, which the journal adds) must be one we send."""
    errors = []
    for tool, names in fmap["tools"].items():
        schema = catalog.get(tool)
        if schema is None:
            errors.append(f"{tool}: not in the world's tools/list")
            continue
        props = set((schema.get("properties") or {}).keys())
        for ours, theirs in names.items():
            if theirs not in props:
                errors.append(f"{tool}: argument {theirs!r} (for {ours}) not in its schema")
        for req in schema.get("required") or []:
            if req != "idempotency_key" and req not in names.values():
                errors.append(f"{tool}: requires {req!r}, which we never send")
    return errors
