"""The front door: an MCP server exposing the four Factory contract v1 tools, plus GET /health.

Transport: MCP Streamable HTTP (official clarification) at /mcp. Stateless with JSON responses is our
choice, matching what the Sim Hours reference states for its own MCP servers; to be confirmed by the
real contract check.

The MCP SDK's DNS-rebinding Host check is turned off: behind a tunnel the Host header is the public
name, and the front door is protected by Standard Webhooks verification instead.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse

from vdh import __version__
from vdh.config import Settings
from vdh.frontdoor.auth import Authenticator, AuthResult, SimHoursAuthMiddleware, replay_guard_for
from vdh.frontdoor.contract import Deliver, DescribeOut, SubmitOrder
from vdh.orders.service import OrderService
from vdh.traffic.deliver import DeliverService

log = logging.getLogger("vdh.frontdoor")


@dataclass
class FrontDoor:
    settings: Settings
    orders: OrderService
    deliveries: DeliverService
    harnesses: list[Any] = field(default_factory=list)  # only what is actually registered
    models: list[Any] = field(default_factory=list)
    auth_results: list[tuple[AuthResult, dict[str, Any]]] = field(default_factory=list)

    def describe(self) -> DescribeOut:
        return DescribeOut(name="verified-delivery-harness", version=__version__,
                           repo_url=self.settings.vdh_repo_url or "", harnesses=self.harnesses, models=self.models)


def build_mcp(fd: FrontDoor) -> FastMCP:
    mcp = FastMCP(
        "verified-delivery-harness",
        stateless_http=True,
        json_response=True,
        streamable_http_path="/mcp",
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    @mcp.tool(description="Factory contract v1: describe this harness.")
    def describe() -> dict[str, Any]:
        return fd.describe().model_dump()

    @mcp.tool(description="Factory contract v1: place an order (new_product or change). Idempotent on order_id.")
    async def submit_order(
        order_id: str, run_id: str, kind: str, client_name: str, request_text: str,
        world: dict[str, Any], virtual_now: Any, product_id: str | None = None,
        model_gateway: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        order = SubmitOrder(order_id=order_id, run_id=run_id, kind=kind, product_id=product_id,
                            client_name=client_name, request_text=request_text, world=world,
                            virtual_now=virtual_now, model_gateway=model_gateway)
        return fd.orders.submit(order).model_dump()

    @mcp.tool(description="Factory contract v1: the state of an order.")
    def order_status(order_id: str) -> dict[str, Any]:
        return fd.orders.status(order_id).model_dump()

    @mcp.tool(description="Factory contract v1: one live request or event for a product. Idempotent on request_id.")
    async def deliver(product_id: str, request_id: str, kind: str, virtual_now: Any,
                      payload: Any = None) -> dict[str, Any]:
        t0 = time.monotonic()
        out = await fd.deliveries.deliver(Deliver(product_id=product_id, request_id=request_id, kind=kind,
                                                  virtual_now=virtual_now, payload=payload))
        log.info("delivery answered", extra={"product_id": product_id, "request_id": request_id, "kind": kind,
                                             "status": out.status, "served_by_version": out.served_by_version,
                                             "latency_ms": int((time.monotonic() - t0) * 1000)})
        return out.model_dump()

    return mcp


def build_app(fd: FrontDoor) -> Any:
    """ASGI app: POST /mcp (the four tools, Standard Webhooks-verified) and GET /health (open)."""
    mcp = build_mcp(fd)

    @mcp.custom_route("/health", methods=["GET"])
    async def health(request: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "version": __version__})

    app = mcp.streamable_http_app()  # carries the session-manager lifespan
    secret = fd.settings.vdh_registration_secret
    authenticator = Authenticator(secret.get_secret_value() if secret else None,
                                  replay_guard_for(fd.settings.harness_db_path))
    return SimHoursAuthMiddleware(
        app,
        authenticator=authenticator,
        mode=fd.settings.vdh_hmac_mode,
        on_result=lambda r, m: fd.auth_results.append((r, m)) if len(fd.auth_results) < 10000 else None,
    )


def create_front_door(settings: Settings, dispatcher: Any = None, runner: Any = None) -> FrontDoor:
    """Wire the services to the harness database. The defaults have no live versions and no pipeline."""
    from vdh.store.db import connect
    from vdh.traffic.deliver import NoLiveVersions
    from vdh.traffic.delivery_store import DeliveryStore

    # One connection per service, shared across threads under each service's lock.
    orders = OrderService(connect(settings.harness_db_path, "harness", shared=True), runner=runner)
    deliveries = DeliverService(DeliveryStore(connect(settings.harness_db_path, "harness", shared=True)),
                                dispatcher or NoLiveVersions(),
                                deadline_s=settings.vdh_deliver_deadline_s, fraction=settings.vdh_deadline_fraction)
    return FrontDoor(settings=settings, orders=orders, deliveries=deliveries)
