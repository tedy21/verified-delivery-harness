"""Front-door authentication (contract FC-5).

From the brief, Factory contract v1: "Sim Hours sends every call with
Authorization: Bearer <registration secret> and
X-SimHours-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256 of "<t>.<raw body>">,
keyed with the same secret (RFC 2104), so your harness can check that a call came from
Sim Hours and is fresh."

What is NOT stated, and so is not assumed here (plan D1):
- the freshness window (ours: VDH_HMAC_MAX_SKEW_S, default 300 s);
- how a request with an empty body (e.g. an MCP GET stream) is signed: we hash whatever raw
  bytes arrive, which is b"" for an empty body;
- whether the header ever carries more than one v1 value: we require exactly one t and at least
  one v1, and accept if any v1 matches.

Modes: `log` verifies and records every result but lets the call through (until the real
contract check proves the format); `enforce` rejects with 401. In both modes the outcome of
every check is passed to `on_result` and logged, secrets redacted.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from vdh.config import HmacMode

log = logging.getLogger("vdh.frontdoor.auth")

SIGNATURE_HEADER = "x-simhours-signature"


@dataclass(frozen=True)
class AuthResult:
    ok: bool
    reason: str  # "ok" or why it failed; never contains the secret
    bearer_ok: bool | None = None
    signature_ok: bool | None = None
    skew_s: int | None = None


def sign(secret: str, body: bytes, t: int) -> str:
    """The header value Sim Hours would send (used by our mock driver and tests)."""
    mac = hmac.new(secret.encode("utf-8"), f"{t}.".encode("ascii") + body, hashlib.sha256).hexdigest()
    return f"t={t},v1={mac}"


def parse_signature(header: str) -> tuple[int, list[str]] | None:
    t: int | None = None
    v1: list[str] = []
    for part in header.split(","):
        key, sep, value = part.strip().partition("=")
        if not sep:
            return None
        if key == "t":
            if t is not None or not value.isdigit():
                return None
            t = int(value)
        elif key == "v1":
            v1.append(value.strip().lower())
    if t is None or not v1:
        return None
    return t, v1


def verify(
    secret: str | None,
    authorization: str | None,
    signature_header: str | None,
    body: bytes,
    *,
    now: float | None = None,
    max_skew_s: int = 300,
) -> AuthResult:
    if not secret:
        return AuthResult(False, "no registration secret configured")
    bearer_ok = False
    if authorization:
        scheme, _, token = authorization.partition(" ")
        bearer_ok = scheme.lower() == "bearer" and hmac.compare_digest(token.strip().encode(), secret.encode())
    if not signature_header:
        return AuthResult(False, "missing signature header", bearer_ok, False)
    parsed = parse_signature(signature_header)
    if parsed is None:
        return AuthResult(False, "malformed signature header", bearer_ok, False)
    t, candidates = parsed
    expected = sign(secret, body, t).split("v1=", 1)[1]
    sig_ok = any(hmac.compare_digest(expected, c) for c in candidates)
    skew = int((time.time() if now is None else now) - t)
    if not sig_ok:
        return AuthResult(False, "signature mismatch", bearer_ok, False, skew)
    if abs(skew) > max_skew_s:
        return AuthResult(False, "stale or future timestamp", bearer_ok, True, skew)
    if not bearer_ok:
        return AuthResult(False, "bearer token missing or wrong", False, True, skew)
    return AuthResult(True, "ok", True, True, skew)


ASGIApp = Callable[[dict, Callable[[], Awaitable[dict]], Callable[[dict], Awaitable[None]]], Awaitable[None]]


class SimHoursAuthMiddleware:
    """ASGI middleware: reads the raw body once, verifies it, then replays it to the inner app.

    Paths in `open_paths` (e.g. /health) are not checked.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        secret: Callable[[], str | None],
        mode: HmacMode,
        max_skew_s: int = 300,
        open_paths: frozenset[str] = frozenset({"/health"}),
        on_result: Callable[[AuthResult, dict[str, Any]], None] | None = None,
    ) -> None:
        self.app = app
        self.secret = secret
        self.mode = mode
        self.max_skew_s = max_skew_s
        self.open_paths = open_paths
        self.on_result = on_result

    async def __call__(self, scope: dict, receive: Callable[[], Awaitable[dict]], send: Callable[[dict], Awaitable[None]]) -> None:
        if scope["type"] != "http" or scope.get("path") in self.open_paths:
            await self.app(scope, receive, send)
            return

        chunks: list[bytes] = []
        more = True
        while more:
            msg = await receive()
            if msg["type"] == "http.disconnect":
                return
            chunks.append(msg.get("body", b""))
            more = msg.get("more_body", False)
        body = b"".join(chunks)

        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        result = verify(
            self.secret(),
            headers.get("authorization"),
            headers.get(SIGNATURE_HEADER),
            body,
            max_skew_s=self.max_skew_s,
        )
        meta = {
            "method": scope.get("method"),
            "path": scope.get("path"),
            "body_len": len(body),
            "body_sha256": hashlib.sha256(body).hexdigest(),
            "has_signature": SIGNATURE_HEADER in headers,
            "content_type": headers.get("content-type"),
        }
        log.info(
            "auth check",
            extra={"auth_ok": result.ok, "auth_reason": result.reason, "auth_mode": self.mode.value,
                   "skew_s": result.skew_s, **meta},
        )
        if self.on_result is not None:
            self.on_result(result, meta)

        if not result.ok and self.mode is HmacMode.ENFORCE:
            payload = json.dumps({"error": "unauthorized"}).encode()
            await send({"type": "http.response.start", "status": 401,
                        "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode())]})
            await send({"type": "http.response.body", "body": payload})
            return

        replayed = False

        async def replay() -> dict:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay, send)
