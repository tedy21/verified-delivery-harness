"""Where the refund desk finds things in the world's tools and deliveries. UNVERIFIED until a real run.

The brief names the tools (helpdesk_get_ticket, payments_refund, teamchat_request_approval, ...) and
what they hold ("customer email, gift flag, delivery date, shipping fee, open dispute, and lines with
price paid, final-sale flag, kit parts and amount already refunded"), but not their argument or
field names. Every name below is therefore our reading, kept in this one place, and:

- argument names are checked against the world's real tools/list (`check_catalog`) as part of the
  health check, so a version whose map disagrees with the world never goes live;
- response and payload names cannot be checked in advance: a missing field raises `FieldMissing`, and
  the app hands that ticket to a person instead of guessing.

`FIELDS_FILE` (JSON, same shape as `DEFAULT`) overrides this without a code change once the real
schemas and payloads are known (BLOCKERS D7/D8).
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any

VERIFIED = False

DEFAULT: dict[str, Any] = {
    "delivery": {
        "ticket_id": ["ticket_id"],  # payload paths tried in order (dotted)
        "ticket_inline": ["ticket"],  # a full ticket in the payload, if Sim Hours sends one
        "event_id": ["event_id"],
        "approval_id": ["approval_id"],
        "decision": ["decision", "status"],
        "approved_values": ["approved", "approve", "yes", True],
    },
    "ticket": {  # helpdesk_get_ticket response
        "id": ["ticket_id", "id"], "text": ["body", "text", "message"], "email": ["customer_email", "email"],
        "order_ref": ["order_id", "order_number"], "opened_at": ["created_at", "opened_at"],
    },
    "order": {  # payments_get_order response
        "id": ["order_id", "id"], "email": ["customer_email", "email"], "gift": ["gift", "is_gift"],
        "delivered_on": ["delivered_on", "delivery_date"], "shipping_fee": ["shipping_fee"],
        "open_dispute": ["open_dispute", "dispute_open"], "lines": ["lines"],
        "line_id": ["line_id", "id"], "line_name": ["name", "product_name"], "price_paid": ["price_paid"],
        "final_sale": ["final_sale"], "already_refunded": ["already_refunded", "amount_refunded"],
        "kit_parts": ["kit_parts"], "part_name": ["name"], "part_list_price": ["list_price"],
    },
    "find_orders_list": ["orders"],
    "returns_count": ["returns", "count"],
    "approval_id_out": ["approval_id", "id"],
    "replacement_out_of_stock": ["out_of_stock"],
    "tools": {  # tool -> {our name: world argument name}
        "helpdesk_get_ticket": {"ticket_id": "ticket_id"},
        "helpdesk_reply": {"ticket_id": "ticket_id", "text": "body"},
        "helpdesk_note": {"ticket_id": "ticket_id", "text": "body"},
        "helpdesk_set_status": {"ticket_id": "ticket_id", "status": "status"},
        "helpdesk_customer_returns": {"email": "customer_email", "days": "days"},
        "payments_get_order": {"order_id": "order_id"},
        "payments_find_orders": {"email": "customer_email"},
        "payments_refund": {"order_id": "order_id", "line_id": "line_id", "amount": "amount"},
        "payments_credit": {"order_id": "order_id", "line_id": "line_id", "amount": "amount"},
        "payments_exchange": {"order_id": "order_id", "line_id": "line_id"},
        "payments_replacement": {"order_id": "order_id", "line_id": "line_id"},
        "payments_label": {"order_id": "order_id", "free": "free"},
        "teamchat_request_approval": {"channel": "channel", "amount": "amount", "summary": "summary"},
        "teamchat_post": {"channel": "channel", "text": "text"},
    },
}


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
