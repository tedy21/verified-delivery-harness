"""MOCK Sim Hours driver (verification level L1). Not Sim Hours, and never evidence of compatibility.

It plays the Sim Hours side of Factory contract v1 as the brief describes it: an MCP client that
signs every call with `Authorization: Bearer <secret>` and
`X-SimHours-Signature: t=<unix>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>`, then calls
describe, submit_order, order_status and deliver.

Everything about the wire format that the brief does not state (transport, how a JSON-RPC body is
framed) is whatever the MCP Python SDK client does. The real contract-check scenario is the only
oracle for those details.

Usage:  uv run python -m mocks.simhours_driver --url http://127.0.0.1:8080/mcp --secret <s>
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
import uuid
from collections.abc import Generator
from typing import Any

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from vdh.frontdoor.auth import SIGNATURE_HEADER, sign


class SimHoursSigner(httpx.Auth):
    """Adds the contract's Bearer and signature headers to each request, over the exact body bytes."""

    requires_request_body = True

    def __init__(self, secret: str, *, clock_offset_s: int = 0, tamper: bool = False, bearer: str | None = None):
        self.secret = secret
        self.clock_offset_s = clock_offset_s
        self.tamper = tamper
        self.bearer = secret if bearer is None else bearer

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        body = request.content
        t = int(time.time()) + self.clock_offset_s
        header = sign(self.secret, body + (b" " if self.tamper else b""), t)
        request.headers["Authorization"] = f"Bearer {self.bearer}"
        request.headers[SIGNATURE_HEADER] = header
        yield request


class Driver:
    def __init__(self, url: str, secret: str, **signer_kw: Any) -> None:
        self.url = url
        self.auth = SimHoursSigner(secret, **signer_kw)

    async def call(self, tool: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        async with streamablehttp_client(self.url, auth=self.auth, timeout=70) as (r, w, _):
            async with ClientSession(r, w) as s:
                await s.initialize()
                res = await s.call_tool(tool, args or {})
        if res.isError:
            text = " ".join(getattr(c, "text", "") for c in res.content)
            raise ToolError(tool, text)
        if res.structuredContent is not None:
            sc = res.structuredContent
            return sc.get("result", sc) if set(sc) == {"result"} else sc
        return json.loads(res.content[0].text)  # type: ignore[union-attr]

    async def list_tools(self) -> list[str]:
        async with streamablehttp_client(self.url, auth=self.auth, timeout=30) as (r, w, _):
            async with ClientSession(r, w) as s:
                await s.initialize()
                return [t.name for t in (await s.list_tools()).tools]


class ToolError(Exception):
    def __init__(self, tool: str, text: str) -> None:
        super().__init__(f"{tool}: {text}")
        self.tool = tool
        self.text = text


def sample_order(kind: str = "new_product", product_id: str | None = None) -> dict[str, Any]:
    """A fabricated order for local tests. Field names from the brief; values invented."""
    order: dict[str, Any] = {
        "order_id": f"mock-order-{uuid.uuid4().hex[:8]}",
        "run_id": "mock-run",
        "kind": kind,
        "client_name": "Mock Client",
        "request_text": "MOCK: build a small app.",
        "world": {"mcp_url": "http://127.0.0.1:1/mock-world", "factory_token": "mock-factory-token-123",
                  "app_token": "mock-app-token-456", "expires_at": "2026-12-31T00:00:00Z"},
        "virtual_now": "2026-12-14T09:00:00Z",
    }
    if product_id is not None:
        order["product_id"] = product_id
    return order


async def contract_sequence(driver: Driver) -> dict[str, Any]:
    """describe → submit_order (twice) → order_status → deliver (twice). Returns what each answered."""
    out: dict[str, Any] = {"tools": sorted(await driver.list_tools())}
    out["describe"] = await driver.call("describe")
    order = sample_order()
    out["submit_order"] = await driver.call("submit_order", order)
    out["submit_order_repeat"] = await driver.call("submit_order", order)
    out["order_status"] = await driver.call("order_status", {"order_id": order["order_id"]})
    d = {"product_id": out["submit_order"]["product_id"], "request_id": f"mock-req-{uuid.uuid4().hex[:8]}",
         "kind": "ticket.created", "virtual_now": "2026-12-14T09:01:00Z", "payload": {"text": "MOCK"}}
    out["deliver"] = await driver.call("deliver", d)
    out["deliver_repeat"] = await driver.call("deliver", d)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="MOCK Sim Hours driver (L1 only)")
    ap.add_argument("--url", required=True)
    ap.add_argument("--secret", required=True)
    a = ap.parse_args(argv)
    print(json.dumps(asyncio.run(contract_sequence(Driver(a.url, a.secret))), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
