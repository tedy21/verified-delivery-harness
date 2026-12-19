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
from vdh.frontdoor.auth import Authenticator, AuthResult, SimHoursAuthMiddleware, webhook_ledger_for
from vdh.frontdoor.contract import Deliver, DeliverOut, DescribeOut, OrderStatusOut, SubmitOrder, SubmitOrderOut
from vdh.orders.service import OrderSecrets, OrderService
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
    def describe() -> DescribeOut:
        return fd.describe()

    @mcp.tool(description="Factory contract v1: place an order (new_product or change). Idempotent on order_id.")
    async def submit_order(
        order_id: str, run_id: str, kind: str, client_name: str, request_text: str,
        world: dict[str, Any], virtual_now: Any, product_id: str | None = None,
        model_gateway: dict[str, Any] | None = None,
    ) -> SubmitOrderOut:
        order = SubmitOrder(order_id=order_id, run_id=run_id, kind=kind, product_id=product_id,
                            client_name=client_name, request_text=request_text, world=world,
                            virtual_now=virtual_now, model_gateway=model_gateway)
        return fd.orders.submit(order)

    @mcp.tool(description="Factory contract v1: the state of an order.")
    def order_status(order_id: str) -> OrderStatusOut:
        return fd.orders.status(order_id)

    @mcp.tool(description="Factory contract v1: one live request or event for a product. Idempotent on request_id.")
    async def deliver(product_id: str, request_id: str, kind: str, virtual_now: Any,
                      payload: Any = None) -> DeliverOut:
        t0 = time.monotonic()
        out = await fd.deliveries.deliver(Deliver(product_id=product_id, request_id=request_id, kind=kind,
                                                  virtual_now=virtual_now, payload=payload))
        log.info("delivery answered", extra={"product_id": product_id, "request_id": request_id, "kind": kind,
                                             "status": out.status, "served_by_version": out.served_by_version,
                                             "latency_ms": int((time.monotonic() - t0) * 1000)})
        return out

    return mcp


def build_app(fd: FrontDoor) -> Any:
    """ASGI app: POST /mcp (the four tools, Standard Webhooks-verified) and GET /health (open)."""
    mcp = build_mcp(fd)

    @mcp.custom_route("/health", methods=["GET"])
    async def health(request: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "version": __version__})

    app = mcp.streamable_http_app()  # carries the session-manager lifespan
    secret = fd.settings.vdh_registration_secret
    front = SimHoursAuthMiddleware(
        app,
        authenticator=Authenticator(secret.get_secret_value() if secret else None),
        ledger=webhook_ledger_for(fd.settings.harness_db_path),
        mode=fd.settings.vdh_hmac_mode,
        repeat_policy=fd.settings.vdh_repeat_webhook,
        # A repeat waits for the first request at most as long as a delivery may take.
        wait_s=float(fd.settings.vdh_deliver_deadline_s),
        on_result=lambda r, m: fd.auth_results.append((r, m)) if len(fd.auth_results) < 10000 else None,
    )
    hooks: dict[str, Any] = {}

    async def router(scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] == "http" and scope["path"].startswith("/app/"):
            # Contract guide: world -> app webhooks are signed with that run's world.webhook_secret.
            product = scope["path"].strip("/").split("/")[1] if scope["path"].count("/") >= 2 else ""
            secret = fd.orders.secrets.webhook_secret(product) or (
                fd.settings.vdh_app_webhook_secret.get_secret_value() if fd.settings.vdh_app_webhook_secret else None)
            key = f"{product}:{secret}"
            if key not in hooks:
                hooks[key] = app_webhooks(fd, secret)
            await hooks[key](scope, receive, send)
        else:
            await front(scope, receive, send)  # includes lifespan
    return router


def app_webhooks(fd: FrontDoor, secret: str | None) -> Any:
    """POST /app/{product_id}/webhooks: approval.decided and refund.settled from the run.

    Practice page: the run POSTs signed Standard Webhooks to the URL the release record names, verified
    with the run's *outbound* secret; a retried webhook keeps its webhook-id. Body {type, data} is our
    reading of "JSON {type, data}" on the same page (stated for the opposite direction; to confirm).
    The webhook-id becomes the request_id, so the delivery store answers a retry with the first result.
    """
    import json as _json

    async def endpoint(scope: dict, receive: Any, send: Any) -> None:
        body = b""
        while True:
            m = await receive()
            body += m.get("body", b"")
            if not m.get("more_body"):
                break
        parts = scope["path"].strip("/").split("/")
        hdrs = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}

        async def reply(status: int, obj: dict[str, Any]) -> None:
            raw = _json.dumps(obj).encode()
            await send({"type": "http.response.start", "status": status,
                        "headers": [(b"content-type", b"application/json")]})
            await send({"type": "http.response.body", "body": raw})

        if scope["method"] != "POST" or len(parts) != 3 or parts[2] != "webhooks":
            return await reply(404, {"error": "not found"})
        try:
            ev = _json.loads(body)
            kind, data = ev["type"], ev.get("data") or {}
        except (ValueError, KeyError, TypeError):
            return await reply(400, {"error": "expected JSON {type, data}"})
        out = await fd.deliveries.deliver(Deliver(
            product_id=parts[1], request_id=f"wh:{hdrs.get('webhook-id', '')}", kind=kind,
            virtual_now=ev.get("timestamp"), payload=data))
        log.info("app webhook answered", extra={"product_id": parts[1], "kind": kind, "status": out.status})
        await reply(200, out.model_dump())

    return SimHoursAuthMiddleware(
        endpoint,
        authenticator=Authenticator(secret),
        ledger=webhook_ledger_for(fd.settings.harness_db_path),
        mode=fd.settings.vdh_hmac_mode,
        repeat_policy=fd.settings.vdh_repeat_webhook,
        wait_s=float(fd.settings.vdh_deliver_deadline_s),
    )


def create_front_door(settings: Settings, dispatcher: Any = None, runner: Any = None) -> FrontDoor:
    """Wire the services to the harness database. The defaults have no live versions and no pipeline."""
    from vdh.store.db import connect
    from vdh.traffic.deliver import NoLiveVersions
    from vdh.traffic.delivery_store import DeliveryStore

    # One connection per service, shared across threads under each service's lock.
    orders = OrderService(connect(settings.harness_db_path, "harness", shared=True), runner=runner,
                          secrets=OrderSecrets(keep_dir=settings.home / "run_secrets" if settings.vdh_keep_run_secrets
                                               else None))
    deliveries = DeliverService(DeliveryStore(connect(settings.harness_db_path, "harness", shared=True)),
                                dispatcher or NoLiveVersions(),
                                deadline_s=settings.vdh_deliver_deadline_s, fraction=settings.vdh_deadline_fraction)
    return FrontDoor(settings=settings, orders=orders, deliveries=deliveries)
