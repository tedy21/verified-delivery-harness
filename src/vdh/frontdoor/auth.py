"""Front-door authentication (contract FC-5): Standard Webhooks.

Official clarification from the Week 2 assignment group (replaces the brief's Bearer + X-SimHours-Signature
wording):
- every incoming Sim Hours request is a Standard Webhook with headers `webhook-id`,
  `webhook-timestamp` (Unix seconds) and `webhook-signature`;
- signed content is `{webhook-id}.{webhook-timestamp}.{raw request body}`, HMAC-SHA256;
- the registration secret is `whsec_<base64>`; the key is the base64-decoded part after the prefix;
- the signature header is `v1,<base64 HMAC>` (Standard Webhooks allows several, space-separated);
- timestamps more than 300 s from the local clock are rejected;
- a repeated `webhook-id` is rejected;
- there is NO incoming Bearer token. (Factory and app tokens are Bearer tokens on *our* outbound
  calls to the world; that is the world client's concern, not this module's.)

Signature and timestamp checks are done by the `standardwebhooks` reference library (MIT,
standardwebhooks.com) over the raw body bytes exactly as received, never re-serialised JSON. This
module adds what the library does not do: the repeated-id check (`ReplayGuard`, durable in SQLite
so it survives a restart) and the ASGI plumbing.

Still pending from the tutor (plan D1): the HTTP status Sim Hours expects for a rejected call
(we answer 401 for a bad signature and 409 for a repeated id), and whether a Sim Hours *retry* of a
deliver re-uses its webhook-id. If it does, rejecting it could cost the retry; see BLOCKERS AUTH-1.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from standardwebhooks import Webhook
from standardwebhooks.webhooks import WebhookVerificationError

from vdh.config import HmacMode

log = logging.getLogger("vdh.frontdoor.auth")

ID_HEADER = "webhook-id"
TIMESTAMP_HEADER = "webhook-timestamp"
SIGNATURE_HEADER = "webhook-signature"
TOLERANCE_S = 300  # official: reject timestamps more than 300 s from the local clock (also the library's)
SECRET_PREFIX = "whsec_"


class SecretFormatError(ValueError):
    pass


def load_webhook(secret: str) -> Webhook:
    """Build the verifier, refusing a secret that is not `whsec_<base64>` (official format)."""
    if not secret.startswith(SECRET_PREFIX):
        raise SecretFormatError("registration secret must start with whsec_")
    try:
        return Webhook(secret)
    except Exception as e:  # binascii.Error, EmptyWebhookSecretError
        raise SecretFormatError(f"registration secret is not valid base64 after whsec_ ({type(e).__name__})") from None


@dataclass(frozen=True)
class AuthResult:
    ok: bool
    reason: str  # "ok" or why it failed; never contains the secret
    webhook_id: str | None = None
    status: int = 200  # HTTP status used when rejecting


class ReplayGuard:
    """Durable record of accepted webhook-ids. `first_time(id)` is True exactly once per id.

    Ids are recorded only after the signature verifies, so a forged request cannot burn a real id.
    Ids older than 2 × tolerance are pruned: a replay that old already fails the timestamp check.
    """

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self._lock = threading.Lock()
        self._since_prune = 0

    def first_time(self, webhook_id: str, now: float | None = None) -> bool:
        now_i = int(time.time() if now is None else now)
        with self._lock:
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO webhook_ids(webhook_id, received_at) VALUES (?, ?)", (webhook_id, now_i)
            )
            self._since_prune += 1
            if self._since_prune >= 500:
                self._since_prune = 0
                self.conn.execute("DELETE FROM webhook_ids WHERE received_at < ?", (now_i - 2 * TOLERANCE_S,))
            return cur.rowcount == 1


class Authenticator:
    def __init__(self, secret: str | None, replay: ReplayGuard | None) -> None:
        self.webhook = load_webhook(secret) if secret else None
        self.replay = replay

    def check(self, headers: dict[str, str], body: bytes) -> AuthResult:
        h = {k.lower(): v for k, v in headers.items()}
        wid = h.get(ID_HEADER)
        if self.webhook is None:
            return AuthResult(False, "no registration secret configured", wid, 401)
        try:
            self.webhook.verify(body, h, json_parse=False)
        except WebhookVerificationError as e:
            return AuthResult(False, str(e), wid, 401)
        if self.replay is not None and not self.replay.first_time(wid):  # type: ignore[arg-type]
            return AuthResult(False, "repeated webhook-id", wid, 409)
        return AuthResult(True, "ok", wid)


ASGIApp = Callable[[dict, Callable[[], Awaitable[dict]], Callable[[dict], Awaitable[None]]], Awaitable[None]]


class SimHoursAuthMiddleware:
    """ASGI middleware: reads the raw body once, verifies it, then replays the same bytes to the app.

    Modes: `enforce` (default) rejects failed checks. `log` is a diagnostic opt-in that records the
    result but serves the call anyway; it must not be used in a scored run. Paths in `open_paths`
    (GET /health) are not checked; how Sim Hours health-checks the harness is still pending.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        authenticator: Authenticator,
        mode: HmacMode = HmacMode.ENFORCE,
        open_paths: frozenset[str] = frozenset({"/health"}),
        on_result: Callable[[AuthResult, dict[str, Any]], None] | None = None,
    ) -> None:
        self.app = app
        self.auth = authenticator
        self.mode = mode
        self.open_paths = open_paths
        self.on_result = on_result

    async def __call__(self, scope: dict, receive: Callable[[], Awaitable[dict]],
                       send: Callable[[dict], Awaitable[None]]) -> None:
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
        result = self.auth.check(headers, body)
        meta = {
            "method": scope.get("method"),
            "path": scope.get("path"),
            "body_len": len(body),
            "body_sha256": hashlib.sha256(body).hexdigest(),
            "webhook_id": result.webhook_id,
            "has_signature": SIGNATURE_HEADER in headers,
            "has_authorization": "authorization" in headers,  # recorded, never required
        }
        log.info("auth check", extra={"auth_ok": result.ok, "auth_reason": result.reason,
                                      "auth_mode": self.mode.value, **meta})
        if self.on_result is not None:
            self.on_result(result, meta)

        if not result.ok and self.mode is HmacMode.ENFORCE:
            payload = json.dumps({"error": "unauthorized" if result.status == 401 else "repeated webhook-id"}).encode()
            await send({"type": "http.response.start", "status": result.status,
                        "headers": [(b"content-type", b"application/json"),
                                    (b"content-length", str(len(payload)).encode())]})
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


def replay_guard_for(db_path: Path) -> ReplayGuard:
    from vdh.store.db import connect

    return ReplayGuard(connect(db_path, "harness", shared=True))
