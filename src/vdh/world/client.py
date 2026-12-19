"""World client: our outbound MCP calls to a Sim Hours world (plan C.2 #3, checklist 3.1).

Official (tutor): the world is MCP over Streamable HTTP; the factory and app tokens are Bearer tokens
on our outbound calls; tool argument schemas come from the world's `tools/list`. The brief: every
call that changes something takes an `idempotency_key`.

So this client invents no tool names or schemas:
- `connect()` reads `tools/list`; the catalog (name -> inputSchema) is the only source of truth, and is
  saved to `world/catalog/<run>.json` as evidence;
- a call to a tool not in the catalog, or with arguments its inputSchema rejects, fails *before*
  anything is sent (`WorldContractError`);
- a tool whose inputSchema has an `idempotency_key` property is a write: the caller must supply a key,
  and every retry re-sends that same key.

Failure classification (plan G.8-1/2). The MCP SDK reports transport failures only indirectly, so a
recording httpx transport notes what happened to each HTTP exchange and the call is classified from
that record:
- NOT_SENT     connection failed before the request was sent              -> safe to retry
- REFUSED      HTTP 429 or 503: the server answered that it did not serve  -> retry, same key
- AUTH         HTTP 401 or 403                                            -> never retried
- AMBIGUOUS    timeout after sending, 502/504, connection lost mid-call   -> reads: retry.
               writes: NOT retried (raises AmbiguousOutcome) unless the world's repeated-key
               semantics are verified (D13); the caller must reconcile by reading.
- TOOL_ERROR   the tool answered with an MCP error (isError)              -> returned, not retried:
               what a tool error means is the client's rule to discover, not ours to guess (GAP-5).
Whether a world service outage surfaces as HTTP 503 or as a tool error is not known yet (D8/D13);
both paths are handled.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import time
from dataclasses import dataclass, field
from datetime import timedelta
from enum import Enum
from pathlib import Path
from typing import Any

import httpx
import jsonschema
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from vdh.world.health import HEALTH

log = logging.getLogger("vdh.world")
REFUSED_TOKENS: set[str] = set()  # fingerprints of tokens the world answered with 401: the run ended or the token expired


def fingerprint(url: str, token: str) -> str:
    return hashlib.sha256(f"{url} {token}".encode()).hexdigest()[:16]

IDEMPOTENCY_FIELD = "idempotency_key"


class Outcome(str, Enum):
    OK = "ok"
    TOOL_ERROR = "tool_error"
    NOT_SENT = "not_sent"
    REFUSED = "refused"
    AUTH = "auth"
    AMBIGUOUS = "ambiguous"


class WorldError(Exception):
    pass


class WorldContractError(WorldError):
    """The call does not match the world's own tools/list. Nothing was sent."""


class WorldAuthError(WorldError):
    pass


class WorldUnavailable(WorldError):
    """Retries exhausted on NOT_SENT / REFUSED (or AMBIGUOUS for a read). Nothing is known to have happened."""

    refused = False  # True: the last answer said that the call was not served, so sending it again repeats nothing


class AmbiguousOutcome(WorldError):
    """A write was sent and its outcome is unknown. Do not resend with a new key; reconcile by reading."""

    def __init__(self, tool: str, idempotency_key: str, detail: str) -> None:
        super().__init__(f"{tool}: outcome unknown ({detail}); idempotency_key={idempotency_key}")
        self.tool = tool
        self.idempotency_key = idempotency_key


@dataclass(frozen=True)
class ToolInfo:
    name: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] | None = None  # from tools/list when the world declares one
    description: str = ""

    @property
    def is_write(self) -> bool:
        return IDEMPOTENCY_FIELD in (self.input_schema.get("properties") or {})


@dataclass(frozen=True)
class CallResult:
    tool: str
    outcome: Outcome  # OK or TOOL_ERROR
    data: Any  # structured content, else parsed JSON text, else text (Sim Hours envelope removed)
    text: str
    attempts: int
    replayed: bool = False  # the world said this write was a replay of an earlier one (envelope flag)


_ENVELOPE_KEYS = {"ok", "data", "error", "grade"}
_UNAVAILABLE = {"unavailable", "service_unavailable"}


class EnvelopeKind(str, Enum):
    PLAIN = "plain"            # not a Sim Hours envelope: the world's own answer, used as is
    OK = "ok"                  # envelope, status ok: `response` is the answer
    ERROR = "error"            # envelope refused or failed: a tool error, never a success
    UNAVAILABLE = "unavailable"  # envelope says the service did not serve it (503): safe to resend, same key
    MALFORMED = "malformed"    # looks like an envelope but is not a complete one: fail closed


@dataclass(frozen=True)
class Envelope:
    kind: EnvelopeKind
    response: Any
    replayed: bool = False
    status: str | None = None


def classify_envelope(data: Any) -> Envelope:
    """Sim Hours wraps world tool results (Halden Run 3, 16 Dec, recorded in the run's journal):
        {"ok": bool, "data": {"status", "replayed", "response", "tool"}, "error", "grade"}
    Only that exact top level is treated as an envelope: a dict whose keys include "ok" (a bool) and "data"
    and are all among ok/data/error/grade. Business answers that merely contain "ok", "status" or
    "response" keys (e.g. {"ok": true, "status": "with_person"}) are PLAIN. Nothing is searched recursively.
    The help-desk outage in Run 3 came back with status "unavailable" and the response
    {"error": "service_unavailable", "status": 503}."""
    if not (isinstance(data, dict) and {"ok", "data"} <= set(data) <= _ENVELOPE_KEYS
            and isinstance(data["ok"], bool)):
        # Not enveloped. Fail closed on a bare error body (found 16 Dec: a bare
        # {"error": "service_unavailable", "status": 503} was read as a successful payment).
        if isinstance(data, dict) and _says_unavailable(None, data):
            return Envelope(EnvelopeKind.UNAVAILABLE, data)
        if isinstance(data, dict) and data.get("error"):
            return Envelope(EnvelopeKind.ERROR, data)
        return Envelope(EnvelopeKind.PLAIN, data)
    inner, err = data["data"], data.get("error")
    if not isinstance(inner, dict) or "response" not in inner:
        if _says_unavailable(err, None):
            return Envelope(EnvelopeKind.UNAVAILABLE, inner)
        # ok:false / an error with no response is a refusal; ok:true without a response is not an answer.
        return Envelope(EnvelopeKind.ERROR if (data["ok"] is False or err) else EnvelopeKind.MALFORMED, inner)
    status = inner.get("status")
    status = str(status).lower() if status is not None else None
    response, replayed = inner["response"], inner.get("replayed") is True
    if status in _UNAVAILABLE or _says_unavailable(err, response):
        return Envelope(EnvelopeKind.UNAVAILABLE, response, replayed, status)
    if data["ok"] is True and not err and status in ("ok", None):
        return Envelope(EnvelopeKind.OK, response, replayed, status)
    # ok:false, an error, or any status other than ok: fail closed (a refused payment is never confirmed).
    return Envelope(EnvelopeKind.ERROR, response, replayed, status)


def factory_accepted(res: "CallResult") -> bool:
    """mark_build_complete / report_change_live: Sim Hours answers these with a control envelope
    {"ok": true, "data": {order_id, version, seq, ...}, "error": null} that has no `response`. The money-path
    classifier rightly calls that malformed (fail closed); for these two calls it is the acceptance.
    Runs 4 and 5 (16 Dec) marked live orders failed because of this. Never used for world writes."""
    if res.outcome is Outcome.OK:
        return True
    try:
        data = json.loads(res.text)
    except (TypeError, ValueError):
        return False
    return (isinstance(data, dict) and data.get("ok") is True and not data.get("error")
            and isinstance(data.get("data"), dict))


def _says_unavailable(err: Any, response: Any) -> bool:
    for v in (err, response):
        if isinstance(v, dict):
            if str(v.get("error", "")).lower() in _UNAVAILABLE or v.get("status") == 503 or v.get("code") == 503:
                return True
        elif isinstance(v, str) and v.lower() in _UNAVAILABLE:
            return True
    return False


def unwrap_envelope(data: Any) -> tuple[Any, bool, bool, str | None]:
    """(response, is_error, replayed, status). An unavailable or malformed envelope counts as an error here;
    WorldClient.call retries the unavailable case itself before it ever returns."""
    e = classify_envelope(data)
    return e.response, e.kind not in (EnvelopeKind.PLAIN, EnvelopeKind.OK), e.replayed, e.status


@dataclass
class _Exchange:
    method: str | None
    status: int | None = None
    error: str | None = None
    sent: bool = False
    retry_after: float = 0.0


class _RecordingTransport(httpx.AsyncBaseTransport):
    def __init__(self, log_: list[_Exchange]) -> None:
        self.inner = httpx.AsyncHTTPTransport()
        self.log = log_

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        method = None
        try:
            method = json.loads(request.content or b"{}").get("method")
        except (ValueError, AttributeError):
            pass
        # Conservative: once the exchange starts, the request may have reached the server. It counts
        # as not sent only on an explicit connection failure. A cancellation (our own timeout) is a
        # BaseException and must still leave `sent=True`, or a timed-out write would look safe to retry.
        ex = _Exchange(method, sent=True)
        self.log.append(ex)
        try:
            resp = await self.inner.handle_async_request(request)
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            ex.sent, ex.error = False, type(e).__name__
            raise
        except BaseException as e:
            ex.error = type(e).__name__
            raise
        ex.status = resp.status_code
        try:  # seconds only; the date form is not used here
            ex.retry_after = max(0.0, min(float(resp.headers.get("retry-after", 0)), 60.0))
        except ValueError:
            pass
        return resp

    async def aclose(self) -> None:
        await self.inner.aclose()


def _classify(exchanges: list[_Exchange], timed_out: bool) -> tuple[Outcome, str]:
    call = next((e for e in reversed(exchanges) if e.method == "tools/call"), None)
    target = call or (exchanges[-1] if exchanges else None)
    if target is None:
        return Outcome.NOT_SENT, "no request made"
    detail = f"{target.method or 'request'}: status={target.status} error={target.error}"
    if target.status in (401, 403):
        return Outcome.AUTH, detail
    if target.status in (429, 503):
        return Outcome.REFUSED, detail
    if not target.sent:
        return Outcome.NOT_SENT, detail
    if call is None:
        # Failed during the handshake, before the tool call was sent.
        return Outcome.NOT_SENT, detail
    return Outcome.AMBIGUOUS, detail + (" timeout" if timed_out else "")


class WorldClient:
    def __init__(
        self,
        mcp_url: str,
        token: str,
        *,
        timeout_s: float = 20.0,
        max_attempts: int = 4,
        world_idempotency_verified: bool = False,
        catalog_path: Path | None = None,
        backoff_s: tuple[float, float] = (0.2, 2.0),  # first and longest wait between attempts, before jitter
    ) -> None:
        self.backoff_s = backoff_s
        self.mcp_url = mcp_url
        self._token = token
        self.timeout_s = timeout_s
        self.max_attempts = max_attempts
        self.world_idempotency_verified = world_idempotency_verified
        self.catalog_path = catalog_path
        self.tools: dict[str, ToolInfo] = {}

    # -- session ------------------------------------------------------------------------------

    async def _session_call(self, fn: Any, exchanges: list[_Exchange], timeout_s: float) -> Any:
        def factory(headers: dict[str, str] | None = None, timeout: httpx.Timeout | None = None,
                    auth: httpx.Auth | None = None) -> httpx.AsyncClient:
            return httpx.AsyncClient(transport=_RecordingTransport(exchanges), headers=headers,
                                     timeout=timeout or httpx.Timeout(timeout_s), auth=auth, follow_redirects=False)

        async with asyncio.timeout(timeout_s):
            async with streamablehttp_client(self.mcp_url, headers={"Authorization": f"Bearer {self._token}"},
                                             timeout=timeout_s, httpx_client_factory=factory) as (r, w, _):
                async with ClientSession(r, w, read_timeout_seconds=timedelta(seconds=timeout_s)) as s:
                    await s.initialize()
                    return await fn(s)

    async def connect(self) -> dict[str, ToolInfo]:
        """Read tools/list (retrying only failures that are safe to retry) and save the catalog."""
        res = await self._with_retries("tools/list", lambda s: s.list_tools(), write=False)
        self.tools = {t.name: ToolInfo(t.name, t.inputSchema or {}, getattr(t, "outputSchema", None),
                                       getattr(t, "description", None) or "") for t in res.tools}
        if self.catalog_path is not None:
            # Evidence of the world's real contract (schemas and descriptions only; no URL, no token).
            self.catalog_path.parent.mkdir(parents=True, exist_ok=True)
            self.catalog_path.write_text(json.dumps(
                {"fetched_at": time.time(),
                 "tools": [{"name": t.name, "description": t.description, "inputSchema": t.input_schema,
                            "outputSchema": t.output_schema} for t in self.tools.values()]},
                indent=2, sort_keys=True))
        return self.tools

    # -- calls --------------------------------------------------------------------------------

    def _prepare(self, tool: str, args: dict[str, Any], idempotency_key: str | None) -> tuple[ToolInfo, dict[str, Any]]:
        if not self.tools:
            raise WorldContractError("connect() first: the tool catalog comes from the world's tools/list")
        info = self.tools.get(tool)
        if info is None:
            raise WorldContractError(f"tool {tool!r} is not in the world's tools/list")
        args = dict(args)
        if info.is_write:
            if not idempotency_key:
                raise WorldContractError(f"{tool} changes something: an idempotency_key is required")
            if args.get(IDEMPOTENCY_FIELD) not in (None, idempotency_key):
                raise WorldContractError(f"{tool}: conflicting idempotency_key in arguments")
            args[IDEMPOTENCY_FIELD] = idempotency_key
        elif idempotency_key is not None:
            raise WorldContractError(f"{tool} takes no idempotency_key according to its schema")
        try:
            jsonschema.validate(args, info.input_schema)
        except jsonschema.ValidationError as e:
            raise WorldContractError(f"{tool}: arguments do not match the world's schema: {e.message}") from None
        return info, args

    async def call(self, tool: str, args: dict[str, Any] | None = None, *,
                   idempotency_key: str | None = None, deadline_s: float | None = None,
                   once: bool = False) -> CallResult:
        """`once`: a single attempt that may use the whole deadline, never resent (ask_person: a resent
        question reaches the person again; Run 3 asked R6 twice and R9 three times this way)."""
        info, full_args = self._prepare(tool, args or {}, idempotency_key)
        end = time.monotonic() + (deadline_s if deadline_s is not None else self.timeout_s * self.max_attempts)
        attempts, delay = 0, 0.5
        while True:
            res, n = await self._with_retries(
                tool, lambda s: s.call_tool(tool, full_args), write=info.is_write,
                idempotency_key=idempotency_key, deadline_s=max(0.1, end - time.monotonic()), count=True,
                once=once)
            attempts += n
            text, data = self._parse(res)
            env = classify_envelope(data)
            if env.kind is not EnvelopeKind.UNAVAILABLE:
                break
            # The service said it did not serve this call (brief and Sam: "the help desk sometimes returns
            # 503, so retry ... repeat the same call with the same idempotency key"). Nothing happened, so the
            # same call with the same key is resent; on a deadline it is reported as unavailable.
            log.warning("world service unavailable", extra={"tool": tool, "attempt": attempts,
                                                            "status": env.status})
            wait = min(delay * (1 + random.random()), 4.0)
            if once or time.monotonic() + wait >= end or attempts >= self.max_attempts * 3:
                err = WorldUnavailable(f"{tool}: service unavailable (503) until the deadline; "
                                       f"last answer {json.dumps(data, default=str)[:300]}")
                err.refused = True
                raise err
            await asyncio.sleep(wait)
            delay = min(delay * 2, 4.0)
        ok = env.kind in (EnvelopeKind.PLAIN, EnvelopeKind.OK) and not res.isError
        if not ok and env.kind is not EnvelopeKind.PLAIN:
            text = json.dumps(data, default=str)  # keep the whole refusal (status, error, response) for diagnosis
        outcome = Outcome.OK if ok else Outcome.TOOL_ERROR
        log.info("world call", extra={"tool": tool, "outcome": outcome.value, "attempts": attempts,
                                      "write": info.is_write, "idempotency_key": idempotency_key,
                                      "envelope": env.kind.value, "envelope_status": env.status,
                                      "replayed": env.replayed})
        return CallResult(tool, outcome, env.response, text, attempts, env.replayed)

    @staticmethod
    def _parse(res: Any) -> tuple[str, Any]:
        """Structured MCP content if present, else the JSON text, else the plain text."""
        text = " ".join(getattr(c, "text", "") for c in (res.content or []))
        data: Any = res.structuredContent
        if isinstance(data, dict) and set(data) == {"result"}:
            data = data["result"]
        if data is None or isinstance(data, str):
            raw = text if data is None else data
            try:
                parsed = json.loads(raw)
                data = parsed if isinstance(parsed, (dict, list)) or data is None else raw
            except ValueError:
                data = raw
        return text, data

    async def _with_retries(self, label: str, fn: Any, *, write: bool, idempotency_key: str | None = None,
                            deadline_s: float | None = None, count: bool = False, once: bool = False) -> Any:
        end = time.monotonic() + (deadline_s if deadline_s is not None else self.timeout_s * self.max_attempts)
        if fingerprint(self.mcp_url, self._token) in REFUSED_TOKENS:  # nothing is sent again with a token that was refused
            raise WorldAuthError(f"{label}: this token was refused before (the run has ended or the token expired)")
        delay, longest = self.backoff_s
        outcome = None
        for attempt in range(1, (1 if once else self.max_attempts) + 1):
            remaining = end - time.monotonic()
            if remaining <= 0:
                break
            exchanges: list[_Exchange] = []
            timed_out = False
            try:
                res = await self._session_call(fn, exchanges, remaining if once else min(self.timeout_s, remaining))
                HEALTH.record(True)
                return (res, attempt) if count else res
            except TimeoutError:
                timed_out = True
            except Exception as e:  # SDK and httpx errors; classified from the exchange record
                log.debug("world call raised", extra={"tool": label, "error": type(e).__name__})
            outcome, detail = _classify(exchanges, timed_out)
            log.warning("world call failed", extra={"tool": label, "attempt": attempt, "outcome": outcome.value,
                                                    "detail": detail})
            if outcome is Outcome.AUTH:
                if any(e.status == 401 for e in exchanges):
                    REFUSED_TOKENS.add(fingerprint(self.mcp_url, self._token))
                raise WorldAuthError(f"{label}: {detail}")
            HEALTH.record(False)
            if outcome is Outcome.AMBIGUOUS and write and not self.world_idempotency_verified:
                raise AmbiguousOutcome(label, idempotency_key or "", detail)
            if once:
                break
            wait = max(delay * (1 + random.random()), *(e.retry_after for e in exchanges), 0.0)
            await asyncio.sleep(min(wait, max(0.0, end - time.monotonic())))
            delay = min(delay * 2, longest)
        err = WorldUnavailable(f"{label}: no answer within {self.max_attempts} attempts or the deadline")
        err.refused = outcome is Outcome.REFUSED
        raise err
