"""MOCK world MCP server (verification level L1). Invented test material, not a copy of Sim Hours.

Its tool names and schemas are deliberately generic (`records_get`, `records_update`, ...): the real
world's tools are read from its `tools/list` at run time, and Halden-specific tools are on hold until
the updated worked example arrives (BLOCKERS CT-5). It exists to exercise the world client:

- Bearer token auth (factory and app tokens, official: "factory and app tokens are Bearer tokens");
- a write tool that takes an `idempotency_key` and remembers it (switchable off, for worst-case tests);
- HTTP-level faults: N failing responses (e.g. 503 or 429), a full outage, and a response delayed
  *after* the effect was applied, which makes the outcome ambiguous to a client that times out;
- a tool that always answers with an MCP tool error;
- a call log recording every applied effect, for exactly-once assertions.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings


@dataclass
class Faults:
    fail_next: list[int] = field(default_factory=list)  # HTTP statuses to answer with, one per request
    outage_status: int | None = None  # every request fails with this status while set
    delay_after_effect_s: float = 0.0  # applied to the next tools/call: effect first, then a slow answer
    idempotency: bool = True  # False: repeated keys apply again (a world without key memory)


@dataclass
class FakeWorld:
    tokens: dict[str, str]  # token -> kind ("factory" | "app")
    faults: Faults = field(default_factory=Faults)
    records: dict[str, int] = field(default_factory=lambda: {"rec-1": 0, "rec-2": 0})
    effects: list[dict[str, Any]] = field(default_factory=list)  # every applied write
    http_log: list[dict[str, Any]] = field(default_factory=list)  # every HTTP request seen
    # SYNTHETIC envelope modes modelled on the real Halden Run 3 shape {ok, data: {status, replayed,
    # response, tool}, error, grade}: None (plain), "ok", "text" (envelope as a JSON string),
    # "unavailable" (the next `unavailable_n` calls answer status unavailable / 503 and change nothing),
    # "refused" (ok false, error), "malformed" (ok true, no response).
    envelope: str | None = None
    unavailable_n: int = 0
    _keys: dict[str, tuple[str, dict[str, Any]]] = field(default_factory=dict)

    def wrap(self, tool: str, response: Any, replayed: bool = False) -> Any:
        mode = self.envelope
        if mode is None:
            return response
        if mode == "unavailable" and self.unavailable_n > 0:
            self.unavailable_n -= 1
            return {"ok": False, "data": {"status": "unavailable", "replayed": False,
                                          "response": {"error": "service_unavailable", "status": 503},
                                          "tool": tool}, "error": "service_unavailable", "grade": None}
        if mode == "refused":
            return {"ok": False, "data": {"status": "refused", "replayed": False,
                                          "response": {"error": "exceeds_remaining"}, "tool": tool},
                    "error": {"code": "exceeds_remaining"}, "grade": None}
        if mode == "malformed":
            return {"ok": True, "data": {"status": "ok", "tool": tool}, "error": None, "grade": None}
        env = {"ok": True, "data": {"status": "ok", "replayed": replayed, "response": response, "tool": tool},
               "error": None, "grade": None}
        return json.dumps(env) if mode == "text" else env

    def build(self) -> Any:
        mcp = FastMCP("fake-world", stateless_http=True, json_response=True, streamable_http_path="/mcp",
                      transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
        world = self

        @mcp.tool(description="FAKE: the run as it stands")
        def view() -> dict[str, Any]:
            return {"virtual_now": "2026-12-14T09:00:00Z", "brief": "FAKE brief",
                    "people": [{"persona_id": "p1", "role": "fake role"}]}

        @mcp.tool(description="FAKE: read a record")
        def records_get(record_id: str) -> Any:
            if record_id not in world.records:
                raise ValueError(f"no record {record_id}")
            return world.wrap("records_get", {"record_id": record_id, "value": world.records[record_id]})

        @mcp.tool(description="FAKE: add to a record (changes something, so it takes an idempotency_key)")
        async def records_update(record_id: str, delta: int, idempotency_key: str) -> Any:
            args = {"record_id": record_id, "delta": delta}
            if world.envelope in ("unavailable", "refused", "malformed") and (
                    world.envelope != "unavailable" or world.unavailable_n > 0):
                return world.wrap("records_update", None)  # nothing applied
            if world.faults.idempotency and idempotency_key in world._keys:
                prev_args, prev_result = world._keys[idempotency_key]
                if prev_args != args:
                    raise ValueError("idempotency_key reused with different arguments")
                return world.wrap("records_update", json.loads(prev_result), replayed=True)
            if record_id not in world.records:
                raise ValueError(f"no record {record_id}")
            world.records[record_id] += delta
            result = {"record_id": record_id, "value": world.records[record_id]}
            world.effects.append({"tool": "records_update", "key": idempotency_key, **args})
            world._keys[idempotency_key] = (args, json.dumps(result))  # type: ignore[assignment]
            if world.faults.delay_after_effect_s:
                d, world.faults.delay_after_effect_s = world.faults.delay_after_effect_s, 0.0
                await asyncio.sleep(d)
            return world.wrap("records_update", result)

        @mcp.tool(description="FAKE: always fails as a tool error")
        def always_fails() -> dict[str, Any]:
            raise ValueError("fake service refused the request")

        return _AuthAndFaults(mcp.streamable_http_app(), self)


class _AuthAndFaults:
    """ASGI wrapper: Bearer check, then injected HTTP faults, then the MCP app."""

    def __init__(self, app: Any, world: FakeWorld) -> None:
        self.app = app
        self.world = world

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
        auth = headers.get("authorization", "")
        token = auth[7:] if auth.lower().startswith("bearer ") else None
        entry = {"path": scope.get("path"), "token_kind": self.world.tokens.get(token or "")}
        self.world.http_log.append(entry)
        if entry["token_kind"] is None:
            await _status(send, 401)
            return
        f = self.world.faults
        if f.outage_status is not None:
            await _status(send, f.outage_status)
            return
        if f.fail_next:
            await _status(send, f.fail_next.pop(0))
            return
        await self.app(scope, receive, send)


async def _status(send: Any, status: int) -> None:
    body = json.dumps({"error": f"fake {status}"}).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})
