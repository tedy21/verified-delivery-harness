"""Front-door authentication (contract FC-5): Standard Webhooks.

Official clarification from the Week 2 assignment group (replaces the brief's Bearer + X-SimHours-Signature
wording):
- every incoming Sim Hours request is a Standard Webhook with headers `webhook-id`,
  `webhook-timestamp` (Unix seconds) and `webhook-signature`;
- signed content is `{webhook-id}.{webhook-timestamp}.{raw request body}`, HMAC-SHA256;
- the registration secret is `whsec_<base64>`; the key is the base64-decoded part after the prefix;
- the signature header is `v1,<base64 HMAC>` (Standard Webhooks allows several, space-separated);
- timestamps more than 300 s from the local clock are rejected;
- a repeated `webhook-id` is rejected (tutor's wording). How a *retry* should be answered is pending
  (AUTH-1); by default we never re-process a repeated id but answer it with the stored first response;
- there is NO incoming Bearer token. (Factory and app tokens are Bearer tokens on *our* outbound
  calls to the world; that is the world client's concern, not this module's.)

Signature and timestamp checks are done by the `standardwebhooks` reference library (MIT,
standardwebhooks.com) over the raw body bytes exactly as received, never re-serialised JSON. This
module adds what the library does not do: durable per-id processing state (`WebhookLedger`) and
the ASGI plumbing.

Pending from the tutor (BLOCKERS AUTH-1): the HTTP status expected for rejected calls, and whether a
Sim Hours retry re-uses its webhook-id. Under the Standard Webhooks convention a retry keeps its id;
rejecting it would turn the brief's "retried once with the same request_id" into a miss, which is why
the default policy replays the first response. VDH_REPEAT_WEBHOOK=reject applies the literal rule.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
import threading
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from standardwebhooks import Webhook
from standardwebhooks.webhooks import WebhookVerificationError

from vdh.config import HmacMode, RepeatPolicy
from vdh.store.db import transaction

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


class Claim(str, Enum):
    NEW = "new"                # first sight of this id: process it
    DONE = "done"              # processed before: the stored first response is the answer
    IN_PROGRESS = "in_progress"  # another request with this id is being processed right now
    MISMATCH = "mismatch"      # same id, different body: never processed, never replayed
    ABANDONED = "abandoned"    # left 'processing' by a process that has since died: reclaimed


@dataclass(frozen=True)
class Stored:
    status: int
    content_type: str | None
    body: bytes


BOOT_ID = uuid.uuid4().hex  # one per harness process; tells a crashed process's rows from live ones


class WebhookLedger:
    """Durable processing state per accepted webhook-id (plan FC-5, BLOCKERS AUTH-1).

    Ids are claimed only after the signature verifies, so a forged request cannot burn a real id.
    Rows older than 2 × tolerance are pruned: a replay that old already fails the timestamp check.
    The tool layer below is idempotent too (order_id, request_id, business id), so even a reclaimed
    ABANDONED id cannot cause a second side effect; this ledger stops a second *dispatch*.
    """

    def __init__(self, conn: sqlite3.Connection, boot_id: str = BOOT_ID) -> None:
        self.conn = conn
        self.boot_id = boot_id
        self._lock = threading.Lock()
        self._since_prune = 0

    def claim(self, webhook_id: str, body_sha256: str, now: float | None = None) -> tuple[Claim, Stored | None]:
        now_i = int(time.time() if now is None else now)
        with self._lock, transaction(self.conn):
            self._maybe_prune(now_i)
            row = self.conn.execute(
                "SELECT body_sha256, state, boot_id, response_status, response_content_type, response_body "
                "FROM webhook_ids WHERE webhook_id=?", (webhook_id,)).fetchone()
            if row is None:
                self.conn.execute(
                    "INSERT INTO webhook_ids(webhook_id, received_at, body_sha256, state, boot_id, updated_at) "
                    "VALUES (?,?,?, 'processing', ?, ?)", (webhook_id, now_i, body_sha256, self.boot_id, now_i))
                return Claim.NEW, None
            if row["body_sha256"] is not None and row["body_sha256"] != body_sha256:
                return Claim.MISMATCH, None
            if row["state"] == "done":
                return Claim.DONE, Stored(row["response_status"], row["response_content_type"],
                                          bytes(row["response_body"] or b""))
            if row["boot_id"] != self.boot_id:
                self.conn.execute("UPDATE webhook_ids SET boot_id=?, updated_at=? WHERE webhook_id=?",
                                  (self.boot_id, now_i, webhook_id))
                return Claim.ABANDONED, None
            return Claim.IN_PROGRESS, None

    def finish(self, webhook_id: str, status: int, content_type: str | None, body: bytes) -> None:
        with self._lock, transaction(self.conn):
            self.conn.execute(
                "UPDATE webhook_ids SET state='done', response_status=?, response_content_type=?, response_body=?, "
                "updated_at=? WHERE webhook_id=? AND state='processing'",
                (status, content_type, body, int(time.time()), webhook_id))

    def release(self, webhook_id: str) -> None:
        """The app failed without answering: forget the claim so a retry is processed (idempotently)."""
        with self._lock, transaction(self.conn):
            self.conn.execute("DELETE FROM webhook_ids WHERE webhook_id=? AND state='processing'", (webhook_id,))

    def get(self, webhook_id: str) -> sqlite3.Row | None:
        with self._lock:
            return self.conn.execute("SELECT * FROM webhook_ids WHERE webhook_id=?", (webhook_id,)).fetchone()

    def _maybe_prune(self, now_i: int) -> None:
        self._since_prune += 1
        if self._since_prune >= 500:
            self._since_prune = 0
            self.conn.execute("DELETE FROM webhook_ids WHERE received_at < ? AND state='done'",
                              (now_i - 2 * TOLERANCE_S,))


class Authenticator:
    """Signature and timestamp check only. Repeat handling is the middleware's, via WebhookLedger."""

    def __init__(self, secret: str | None) -> None:
        self.webhook = load_webhook(secret) if secret else None

    def check(self, headers: dict[str, str], body: bytes) -> AuthResult:
        h = {k.lower(): v for k, v in headers.items()}
        wid = h.get(ID_HEADER)
        if self.webhook is None:
            return AuthResult(False, "no registration secret configured", wid, 401)
        try:
            self.webhook.verify(body, h, json_parse=False)
        except WebhookVerificationError as e:
            return AuthResult(False, str(e), wid, 401)
        return AuthResult(True, "ok", wid)


ASGIApp = Callable[[dict, Callable[[], Awaitable[dict]], Callable[[dict], Awaitable[None]]], Awaitable[None]]


class SimHoursAuthMiddleware:
    """ASGI middleware: verify, claim the webhook-id, process once, store the response.

    Per request:
    1. Read the raw body; verify it as a Standard Webhook (401 on failure).
    2. Claim the webhook-id in the durable WebhookLedger:
       NEW / ABANDONED -> pass the exact raw bytes to the app; store its response as the first result.
       DONE            -> REPLAY: send the stored response (header x-vdh-replayed: 1). REJECT: 409.
       IN_PROGRESS     -> wait up to `wait_s` for the first request to finish, then as DONE;
                          still running -> 503 with Retry-After (the sender may retry).
       MISMATCH        -> 409: the same id with a different body is never processed or replayed.
    3. If the app fails without answering, release the claim so a retry is processed.

    Modes: `enforce` (default) applies the above. `log` is a diagnostic opt-in that records failed
    signature checks but serves the call; it must not be used in a scored run.
    Paths in `open_paths` (GET /health) are not checked; how Sim Hours health-checks is pending (CT-4).
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        authenticator: Authenticator,
        ledger: WebhookLedger | None,
        mode: HmacMode = HmacMode.ENFORCE,
        repeat_policy: RepeatPolicy = RepeatPolicy.REPLAY,
        wait_s: float = 60.0,
        open_paths: frozenset[str] = frozenset({"/health"}),
        on_result: Callable[[AuthResult, dict[str, Any]], None] | None = None,
    ) -> None:
        self.app = app
        self.auth = authenticator
        self.ledger = ledger
        self.mode = mode
        self.repeat_policy = repeat_policy
        self.wait_s = wait_s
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
        body_sha = hashlib.sha256(body).hexdigest()

        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        result = self.auth.check(headers, body)
        meta: dict[str, Any] = {
            "method": scope.get("method"), "path": scope.get("path"), "body_len": len(body),
            "body_sha256": body_sha, "webhook_id": result.webhook_id,
            "has_signature": SIGNATURE_HEADER in headers,
            "has_authorization": "authorization" in headers,  # recorded, never required
        }

        if not result.ok and self.mode is HmacMode.ENFORCE:
            self._record(result, meta, "rejected")
            await _send_json(send, 401, {"error": "unauthorized"})
            return

        claim: Claim | None = None
        if result.ok and self.ledger is not None:
            claim, stored = self.ledger.claim(result.webhook_id, body_sha)  # type: ignore[arg-type]
            if claim is Claim.IN_PROGRESS:
                claim, stored = await self._wait(result.webhook_id, body_sha)  # type: ignore[arg-type]
            if claim is Claim.MISMATCH:
                self._record(result, meta, "mismatch")
                await _send_json(send, 409, {"error": "webhook-id reused with a different body"})
                return
            if claim is Claim.DONE:
                if self.repeat_policy is RepeatPolicy.REJECT:
                    self._record(result, meta, "repeat_rejected")
                    await _send_json(send, 409, {"error": "repeated webhook-id"})
                    return
                self._record(result, meta, "repeat_replayed")
                await _send_stored(send, stored)  # type: ignore[arg-type]
                return
            if claim is Claim.IN_PROGRESS:
                self._record(result, meta, "repeat_in_progress")
                await _send_json(send, 503, {"error": "first delivery of this webhook-id still processing"},
                                 retry_after=1)
                return

        self._record(result, meta, "processed" if claim is not Claim.ABANDONED else "reclaimed")
        await self._process(scope, receive, send, body, result.webhook_id if claim is not None else None)

    async def _wait(self, webhook_id: str, body_sha: str) -> tuple[Claim, Stored | None]:
        deadline = time.monotonic() + self.wait_s
        while time.monotonic() < deadline:
            await asyncio.sleep(0.05)
            claim, stored = self.ledger.claim(webhook_id, body_sha)  # type: ignore[union-attr]
            if claim is not Claim.IN_PROGRESS:
                return claim, stored
        return Claim.IN_PROGRESS, None

    async def _process(self, scope: dict, receive: Callable[[], Awaitable[dict]],
                       send: Callable[[dict], Awaitable[None]], body: bytes, webhook_id: str | None) -> None:
        replayed = False

        async def replay() -> dict:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        status = 0
        ctype: str | None = None
        out: list[bytes] = []
        complete = False

        async def capture(message: dict) -> None:
            nonlocal status, ctype, complete
            if message["type"] == "http.response.start":
                status = message["status"]
                for k, v in message.get("headers", []):
                    if k.lower() == b"content-type":
                        ctype = v.decode("latin-1")
            elif message["type"] == "http.response.body":
                out.append(message.get("body", b""))
                if not message.get("more_body", False):
                    complete = True
            await send(message)

        try:
            await self.app(scope, replay, capture)
        finally:
            if webhook_id is not None and self.ledger is not None:
                if complete:
                    self.ledger.finish(webhook_id, status, ctype, b"".join(out))
                else:
                    self.ledger.release(webhook_id)

    def _record(self, result: AuthResult, meta: dict[str, Any], outcome: str) -> None:
        meta = {**meta, "outcome": outcome}
        log.info("inbound call", extra={"auth_ok": result.ok, "auth_reason": result.reason,
                                        "auth_mode": self.mode.value, **meta})
        if self.on_result is not None:
            self.on_result(result, meta)


async def _send_json(send: Callable[[dict], Awaitable[None]], status: int, obj: dict[str, Any],
                     retry_after: int | None = None) -> None:
    payload = json.dumps(obj).encode()
    hdrs = [(b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode())]
    if retry_after is not None:
        hdrs.append((b"retry-after", str(retry_after).encode()))
    await send({"type": "http.response.start", "status": status, "headers": hdrs})
    await send({"type": "http.response.body", "body": payload})


async def _send_stored(send: Callable[[dict], Awaitable[None]], stored: Stored) -> None:
    hdrs = [(b"content-length", str(len(stored.body)).encode()), (b"x-vdh-replayed", b"1")]
    if stored.content_type:
        hdrs.append((b"content-type", stored.content_type.encode("latin-1")))
    await send({"type": "http.response.start", "status": stored.status, "headers": hdrs})
    await send({"type": "http.response.body", "body": stored.body})


def webhook_ledger_for(db_path: Path) -> WebhookLedger:
    from vdh.store.db import connect

    return WebhookLedger(connect(db_path, "harness", shared=True))
