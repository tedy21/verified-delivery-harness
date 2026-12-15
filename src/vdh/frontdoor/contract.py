"""Factory contract v1 shapes, exactly as listed in the brief's table.

Only the field names, the enums and the "optional" markings the brief states are enforced.
Types of nested values the brief does not give (e.g. `payload`, `model_gateway`, `release`) are
left open. Unknown extra fields are accepted and kept (extra="allow"), so a field Sim Hours adds
does not break the front door.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import model_serializer, BaseModel, ConfigDict

CONTRACT_VERSION = "1"

OrderKind = Literal["new_product", "change"]
OrderState = Literal["queued", "discovering", "building", "testing", "deploying", "live", "failed"]
DeliverStatus = Literal["handled", "deferred", "rejected"]

# Brief: describe answers within 5 s; submit_order within 10 s; order_status within 5 s;
# deliver within the scenario's deadline (60 s unless the scenario says otherwise).
DESCRIBE_LIMIT_S = 5
SUBMIT_ORDER_LIMIT_S = 10
ORDER_STATUS_LIMIT_S = 5
DEFAULT_DELIVER_DEADLINE_S = 60


class Open(BaseModel):
    model_config = ConfigDict(extra="allow")


class World(Open):
    mcp_url: str
    factory_token: str
    app_token: str
    # Contract guide: per-run webhook secrets. webhook_secret signs world -> app webhooks;
    # inbound_url/inbound_secret are for app -> Sim Hours progress events.
    webhook_secret: str | None = None
    inbound_url: str | None = None
    inbound_secret: str | None = None
    expires_at: Any = None


class SubmitOrder(Open):
    order_id: str
    run_id: str
    kind: OrderKind
    product_id: str | None = None  # required for kind=change
    client_name: str
    request_text: str
    world: World
    virtual_now: Any
    model_gateway: dict[str, Any] | None = None


class Deliver(Open):
    product_id: str
    request_id: str
    kind: str
    virtual_now: Any
    payload: Any = None


class DescribeOut(BaseModel):
    contract_version: str = CONTRACT_VERSION
    name: str
    version: str
    repo_url: str
    harnesses: list[Any]
    models: list[Any]


class SubmitOrderOut(BaseModel):
    accepted: bool
    product_id: str | None
    message: str


class OrderStatusOut(BaseModel):
    """Contract guide: state required; stage, note, release optional strings. Absent, never null:
    the Check contract output_schema rule refused "release": null."""
    state: OrderState
    stage: str | None = None
    note: str | None = None
    release: str | None = None  # a version string, e.g. "1.0.0", not an object

    @model_serializer(mode="wrap")
    def _drop_none(self, handler: Any) -> dict[str, Any]:
        return {k: v for k, v in handler(self).items() if v is not None}


class DeliverOut(BaseModel):
    request_id: str
    status: DeliverStatus
    served_by_version: str
    summary: str
