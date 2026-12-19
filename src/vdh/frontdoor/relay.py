"""Relay transport (Factory contract v1 guide, "Relay transport (behind NAT)").

The harness connects out to Sim Hours' relay MCP server with `Authorization: Bearer <swrelay.v1.…>`
and loops: endpoint_inbox_next -> handle (started) + endpoint_inbox_ack -> endpoint_reply. Nothing is Standard
Webhooks signed over the relay; the relay key is the authentication.

Stated by the guide: the four relay tools and their arguments, item kinds (call, health, webhook,
probe), message_id, sent_wall_ms, re-offer after 30 s with the same message_id, output <= 64 KiB,
error as {"code": ...}, max 4 concurrent polls.
NOT stated (BLOCKERS RELAY-1): the field names inside an item beyond those. The parser below accepts
the plausible spellings and logs each kind's shape (keys and types, never values) on first sight, so
the first real run shows the true layout. An item it cannot read is answered with an error, never
guessed at.

Exactly-once: each item is claimed in the durable webhook ledger (key: its webhook_id when it carries
one, else its message_id) before it is handled; a re-offered or repeated item gets the first answer.
The tools below are idempotent on order_id / request_id as well.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from vdh.frontdoor.auth import Claim, WebhookLedger, webhook_ledger_for
from vdh.frontdoor.contract import Deliver
from vdh.traffic.deliver import CALLER_DEADLINE, NOT_STARTED

log = logging.getLogger("vdh.relay")

# Webhook types whose layout has never been observed live; their key names (never values) are logged.
LAYOUT_LOGGED = frozenset({"approval.decided", "refund.settled"})
_SAFE_KEY = re.compile(r"[A-Za-z_][A-Za-z_.-]{0,39}")  # no digits: a key that looks like an id is not shown


def _keys(obj: Any) -> list[str]:
    """Sorted key names of a dict, at most 40. A key that is not a plain field name (digits, odd
    characters, long) could itself be data, e.g. a dict keyed by id, so it is shown as "<key>"."""
    if not isinstance(obj, dict):
        return []
    return sorted({k if isinstance(k, str) and _SAFE_KEY.fullmatch(k) else "<key>" for k in list(obj)[:40]})


def _shape(v: Any) -> Any:
    """One level deeper: a dict's key names, a list's element type; else the type name. Never a value."""
    if isinstance(v, dict):
        return _keys(v)
    if isinstance(v, list):
        return [f"list[{type(v[0]).__name__}]", *(_keys(v[0]) if v and isinstance(v[0], dict) else [])]
    return type(v).__name__


def webhook_layout(item: Any, body: Any) -> dict[str, Any]:
    """Key names and value types of a relay webhook item, its envelope and its data. No values."""
    data = body.get("data") if isinstance(body, dict) else None
    return {"item_keys": _keys(item), "envelope_keys": _keys(body), "data_keys": _keys(data),
            "data_shape": {k: _shape(data[k]) for k in _keys(data) if k in data} if isinstance(data, dict) else
            type(data).__name__}


def _log_layout(item: Any, body: Any) -> None:
    """Never raises: logging must not change or block webhook handling."""
    try:
        kind = body.get("type") if isinstance(body, dict) else None
        if kind in LAYOUT_LOGGED:
            log.info("relay webhook layout", extra={"kind": kind, "layout": webhook_layout(item, body)})
    except Exception:
        log.warning("relay webhook layout not logged")

MAX_OUTPUT = 64 * 1024
TOOLS = ("describe", "submit_order", "order_status", "deliver")
LATE_WORK_S = 35.0  # a delivery that came too late is worked anyway, after the time in which Sim Hours offers it again
REPLY_MARGIN_S = 2.0  # time kept back for endpoint_reply to reach Sim Hours


def time_left(item: dict[str, Any], now: datetime | None = None) -> float | None:
    """Seconds until the item's own absolute `deadline` (observed on real items, 16 Dec). None when
    the item has no readable deadline: then only the configured deadline applies (documented
    default: 60 s, scenario max 300 s)."""
    raw = item.get("deadline")
    if not isinstance(raw, str):
        return None
    try:
        dl = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dl.tzinfo is None:
        dl = dl.replace(tzinfo=timezone.utc)
    return (dl - (now or datetime.now(timezone.utc))).total_seconds()


def seconds_left(item: dict[str, Any], now: datetime | None = None) -> float | None:
    """Time for the work itself: time_left less REPLY_MARGIN_S, which is kept for endpoint_reply."""
    left = time_left(item, now)
    return None if left is None else left - REPLY_MARGIN_S


def shape_of(v: Any, depth: int = 0) -> Any:
    """Keys and types only (never values): safe to log."""
    if isinstance(v, dict) and depth < 4:
        return {k: shape_of(x, depth + 1) for k, x in list(v.items())[:30]}
    if isinstance(v, list):
        return [shape_of(v[0], depth + 1)] if v and depth < 4 else []
    return type(v).__name__


def _as_obj(v: Any) -> Any:
    if isinstance(v, (str, bytes)):
        try:
            return json.loads(v)
        except ValueError:
            return v
    return v


def _first(d: dict[str, Any], *keys: str) -> Any:
    for k in keys:
        if isinstance(d, dict) and d.get(k) not in (None, ""):
            return d[k]
    return None


class RelayItemError(ValueError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail


def parse_call(item: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """(tool name, arguments) from a `call` item, accepting a direct or JSON-RPC tools/call layout."""
    body = _as_obj(_first(item, "call", "body", "payload", "request", "message", "data")) or item
    if not isinstance(body, dict):
        raise RelayItemError("unreadable_item", "call body is not an object")
    params = _as_obj(body.get("params")) if isinstance(body.get("params"), (dict, str)) else None
    if isinstance(params, dict) and (body.get("method") in (None, "tools/call")):
        name, args = _first(params, "name", "tool"), _first(params, "arguments", "args", "input")
    else:
        name = _first(body, "tool", "name", "tool_name")
        if name is None and body.get("method") not in (None, "tools/call"):
            name = body.get("method")
        args = _first(body, "arguments", "args", "input", "params")
    args = _as_obj(args) if args is not None else {}
    if not isinstance(name, str) or not isinstance(args, dict):
        raise RelayItemError("unreadable_item", "no tool name / arguments object")
    return name, args


def _dump(model: Any) -> dict[str, Any]:
    out = model.model_dump(mode="json") if hasattr(model, "model_dump") else dict(model)
    return {k: v for k, v in out.items() if v is not None}  # contract: optional fields absent, never null


class RelayHandler:
    """Turns one relay item into its reply. Transport-free, so it is unit-tested directly."""

    def __init__(self, fd: Any, mcp: Any, ledger: WebhookLedger, wait_s: float = 60.0) -> None:
        self.fd, self.mcp, self.ledger, self.wait_s = fd, mcp, ledger, wait_s
        self._seen_kinds: set[str] = set()
        self._late: set[asyncio.Task[None]] = set()
        self.last_item = time.monotonic()  # when anything last came in (run_watch)

    async def handle(self, item: dict[str, Any]) -> dict[str, Any]:
        """{"output": {...}} or {"error": {"code": ...}} for endpoint_reply."""
        kind = str(item.get("kind") or "")
        if kind not in self._seen_kinds:
            self._seen_kinds.add(kind)
            log.info("relay item shape (first of its kind)", extra={"kind": kind, "shape": shape_of(item)})
        if kind in ("health", "probe"):
            return {"output": _dump(self.fd.describe())}  # read-only: no dedupe needed
        if kind not in ("call", "webhook"):
            return {"error": {"code": "unsupported_kind"}}

        mid = str(_first(item, "message_id", "id") or "")
        args = _as_obj(item.get("args")) if isinstance(item.get("args"), (dict, str)) else {}
        args = args if isinstance(args, dict) else {}
        hdrs = _as_obj(item.get("headers") or args.get("headers")) or {}
        dedupe = (_first(item, "webhook_id") or _first(args, "webhook_id")
                  or (_first(hdrs, "webhook-id", "webhook_id") if isinstance(hdrs, dict) else None) or mid)
        if not dedupe:
            return {"error": {"code": "unreadable_item"}}
        body_sha = hashlib.sha256(json.dumps(
            {k: v for k, v in item.items() if k not in TRANSPORT_FIELDS},
            sort_keys=True, default=str).encode()).hexdigest()
        key = f"relay:{dedupe}"
        claim, stored = self.ledger.claim(key, body_sha)
        t0 = time.monotonic()
        work_left = seconds_left(item)
        wait_s = self.wait_s if work_left is None else max(0.0, min(self.wait_s, work_left))
        while claim is Claim.IN_PROGRESS and time.monotonic() - t0 < wait_s:
            await asyncio.sleep(0.2)
            claim, stored = self.ledger.claim(key, body_sha)
        if claim is Claim.DONE and stored is not None:
            log.info("relay repeat answered with the first result", extra={"kind": kind, "dedupe_id": dedupe})
            return json.loads(stored.body)
        if claim is Claim.MISMATCH:
            return {"error": {"code": "duplicate_id_different_body"}}
        if claim is Claim.IN_PROGRESS:
            return {"error": {"code": "in_progress"}}

        work_left = seconds_left(item)
        token = CALLER_DEADLINE.set(None if work_left is None else time.monotonic() + work_left)
        try:
            reply = await (self._call(item) if kind == "call" else self._webhook(item, str(dedupe)))
        except RelayItemError as e:
            self.ledger.release(key)
            log.warning("relay item not readable", extra={"kind": kind, "error": str(e), "shape": shape_of(item)})
            return {"error": {"code": e.code}}
        except Exception as e:  # noqa: BLE001 - a tool failure is answered, never left hanging
            self.ledger.release(key)
            log.exception("relay item failed", extra={"kind": kind})
            return {"error": {"code": "tool_error", "message": str(e)[:300]}}
        finally:
            CALLER_DEADLINE.reset(token)
        if (reply.get("output") or {}).get("summary") == NOT_STARTED:
            self.ledger.release(key)  # nothing was done: a re-offer or retry must be processed, not replayed
            t = asyncio.get_running_loop().create_task(self._work_late(item, str(dedupe)))
            self._late.add(t)
            t.add_done_callback(self._late.discard)
            return reply
        raw = json.dumps(reply).encode()
        if len(raw) > MAX_OUTPUT:
            reply = {"error": {"code": "output_too_large"}}
            raw = json.dumps(reply).encode()
        self.ledger.finish(key, 200, "application/json", raw)
        return reply

    async def _work_late(self, item: dict[str, Any], dedupe: str) -> None:
        """The caller no longer waits, but the customer does: 19 Dec, ten tickets that came too late were never worked.
        The delivery store answers one request_id once, so an offer that came again in the meantime is not worked twice."""
        await asyncio.sleep(LATE_WORK_S)
        try:
            await (self._call(item) if item.get("kind") == "call" else self._webhook(item, dedupe))
            log.warning("a delivery that came too late was worked", extra={"request_id": (item.get("args") or {}).get("request_id")})
        except Exception:  # noqa: BLE001
            log.exception("late delivery not worked")

    async def _call(self, item: dict[str, Any]) -> dict[str, Any]:
        name, args = parse_call(item)
        if name not in TOOLS:
            raise RelayItemError("unknown_tool", name)
        t0 = time.monotonic()
        run_id = _first(item, "run_id")
        if name == "order_status" and run_id and isinstance(args.get("order_id"), str):
            # Sim Hours reuses order ids across runs (Run 2/3, 16 Dec): answer for this item's run only.
            out: Any = self.fd.orders.status(args["order_id"], run_id=str(run_id))
        else:
            out = await self.mcp._tool_manager.call_tool(name, args, convert_result=False)
        log.info("relay call answered", extra={"tool": name, "latency_ms": int((time.monotonic() - t0) * 1000)})
        return {"output": _dump(out)}

    async def _webhook(self, item: dict[str, Any], webhook_id: str) -> dict[str, Any]:
        """World -> app webhook over the relay (guide: "sent as kind: webhook over relay")."""
        # Accepted layouts, and why: `args` (where real relay call items carry their content, observed
        # 16 Dec), `body` = the documented envelope {type, timestamp, data}, and {headers, body} (the
        # documented Standard Webhooks HTTP shape) inside either. Nothing else is guessed at.
        body = _as_obj(_first(item, "args", "body")) or item
        if isinstance(body, dict) and "type" not in body:
            inner = _as_obj(body.get("body"))
            if isinstance(inner, dict):
                body = inner
        if not isinstance(body, dict) or not isinstance(body.get("type"), str):
            raise RelayItemError("unreadable_item", "webhook without {type, data}")
        _log_layout(item, body)
        product = _first(item, "product_id") or _first(body, "product_id") or self._product_for(
            _first(item, "run_id") or _first(body, "run_id"))
        if not product:
            raise RelayItemError("unknown_product", "no product for this webhook")
        out = await self.fd.deliveries.deliver(Deliver(
            product_id=str(product), request_id=f"wh:{webhook_id}", kind=body["type"],
            virtual_now=body.get("timestamp"), payload=body.get("data") or {}))
        log.info("relay webhook answered", extra={"product_id": product, "kind": body["type"], "status": out.status})
        return {"output": _dump(out)}

    def _product_for(self, run_id: Any) -> str | None:
        conn = self.fd.orders.conn
        row = None
        if run_id:
            row = conn.execute("SELECT product_id FROM orders WHERE run_id=? ORDER BY created_at DESC LIMIT 1",
                               (str(run_id),)).fetchone()
        if row is None:  # one open run per endpoint (max_open_runs: 1): the latest product is this run's
            row = conn.execute("SELECT product_id FROM orders ORDER BY created_at DESC LIMIT 1").fetchone()
        return row["product_id"] if row else None


def _result_obj(res: Any) -> dict[str, Any]:
    if getattr(res, "isError", False):
        text = " ".join(getattr(c, "text", "") for c in res.content or [])
        raise RuntimeError(f"relay tool error: {text[:300]}")
    if isinstance(res.structuredContent, dict):
        return res.structuredContent
    for c in res.content or []:
        obj = _as_obj(getattr(c, "text", None))
        if isinstance(obj, dict):
            return obj
    return {}


async def _drain(tasks: set[asyncio.Task[Any]], timeout_s: float) -> None:
    """Give started replies a bounded chance to finish; cancel and report what is left."""
    if not tasks:
        return
    done, pending = await asyncio.wait(list(tasks), timeout=timeout_s)
    for t in pending:
        t.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
        log.warning("relay stopped with unfinished replies; cancelled", extra={"cancelled": len(pending),
                                                                              "finished": len(done)})
    for t in done:
        if not t.cancelled() and t.exception() is not None:
            log.error("relay reply task failed", extra={"error": repr(t.exception())[:300]})


def late_replies_path(settings: Any) -> Path:
    return Path(settings.home) / "relay" / "late_replies.jsonl"


def _ms(a: float, b: float) -> int:
    return int(round((b - a) * 1000))


def transport_lag_ms(item: dict[str, Any], received_wall: float) -> int | None:
    """Sent (Sim Hours' sent_at) to received by us, in ms; None when sent_at is unreadable."""
    raw = item.get("sent_at")
    if not isinstance(raw, str):
        return None
    try:
        sent = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if sent.tzinfo is None:
        sent = sent.replace(tzinfo=timezone.utc)
    return int(round((received_wall - sent.timestamp()) * 1000))


async def answer_item(handler: Any, get_session: Any, mid: str, item: dict[str, Any], *,
                      received_wall: float, stop: asyncio.Event | None = None,
                      reconnect_wait_s: float = 10.0, retry_pause_s: float = 1.0,
                      late_log: Path | None = None, send_timeout_s: float = 8.0, lost: Any = None, tries: int = 2) -> str:
    """Handle one relay item, send its reply, and only then ack it. Returns "replied" (reply accepted, then
    ack attempted) or "unsent" (no reply got through, no ack: Sim Hours re-offers it and the durable ledger
    answers with the first result, never a second action). `get_session` waits for and returns the session.

    A send without an answer after `send_timeout_s` is not given up: a second one starts beside it, and the first
    answer of any of them counts (endpoint_reply is repeat-safe: a repeat is answered `duplicate`). 19 Dec: sends cut
    off after 8 s had reached Sim Hours all the same, and each cut took the connection down for everybody else.

    A reply past its deadline is still sent (the answer is never dropped; the work is already in the
    ledger), logged as an ERROR, and appended to `late_log` (JSON lines), which preflight reports."""
    t0 = time.monotonic()
    lag = transport_lag_ms(item, received_wall)
    reply = await handler.handle(item)
    t1 = time.monotonic()
    timing: dict[str, Any] = {"kind": item.get("kind"), "tool": item.get("tool"), "transport_lag_ms": lag,
                              "process_ms": _ms(t0, t1)}
    args = item.get("args") if isinstance(item.get("args"), dict) else {}
    if args.get("request_id"):
        timing["request_id"] = args["request_id"]
    sends: dict[asyncio.Task[Any], float] = {}  # running sends and when they began

    async def send(s: Any) -> dict[str, Any]:
        return _result_obj(await s.call_tool("endpoint_reply", {"message_id": mid, **reply}))

    async def answered(wait_s: float) -> dict[str, Any] | None:
        """The first answer of any running send; None when none came in time. Raises when a send failed."""
        done, _ = await asyncio.wait(sends, timeout=wait_s, return_when=asyncio.FIRST_COMPLETED)
        good = next((t for t in done if t.exception() is None), None)
        if good is not None:
            timing["reply_ms"] = _ms(sends[good], time.monotonic())
            return good.result()  # type: ignore[no-any-return]
        for t in done:
            del sends[t]
        if done:
            raise next(iter(done)).exception()  # type: ignore[misc]
        return None

    attempt, silent, res = 0, 0, None
    left = time_left(item)
    try:
        while res is None:
            more = attempt < 2 or ((time_left(item) or 0) > 0 and attempt < tries)  # in time, an answer is worth more tries
            if not more and not sends:
                break
            left = time_left(item)
            if left is not None and left <= 0 and "late_s" not in timing:
                timing["late_s"] = round(-left, 3)
                log.error("relay reply past its deadline; sending it anyway", extra=timing)
            if stop is not None and stop.is_set() and await get_session(peek=True) is None:
                log.warning("relay stopped before the reply could be sent", extra=timing)
                return "unsent"
            s = None
            try:
                if more:
                    attempt += 1
                    s = await asyncio.wait_for(get_session(), timeout=reconnect_wait_s)
                    sends[asyncio.create_task(send(s))] = time.monotonic()
                res = await answered(send_timeout_s)
                if res is None:
                    silent += 1
                    log.warning("relay reply has no answer yet", extra={**timing, "attempt": attempt})
                    if silent >= 2 and lost is not None:
                        lost(s)  # two silent sends: perhaps a dead connection; run_relay decides (other calls may work)
                    if not more:
                        break
            except Exception as e:  # noqa: BLE001 - another try on the (re)connected session
                log.warning("relay reply failed", extra={**timing, "attempt": attempt, "error": repr(e)[:300]})
                if lost is not None and not isinstance(e, RuntimeError):  # RuntimeError: the relay answered, with an error
                    lost(s)
                await asyncio.sleep(retry_pause_s)
    finally:
        for t in sends:
            t.cancel()
        await asyncio.gather(*sends, return_exceptions=True)
    if res is None:
        log.warning("relay reply not delivered; not acked, so the item is re-offered", extra=timing)
        return "unsent"
    timing.update(left_at_reply_s=None if left is None else round(left, 3), relay_status=res.get("status"),
                  error=(reply.get("error") or {}).get("code"))
    if res.get("status") == "expired" or "late_s" in timing:
        log.error("relay reply arrived after the deadline", extra=timing)
        _record_late(late_log, mid, item, timing)
    else:
        log.info("relay reply sent", extra=timing)
    await _ack(get_session, mid, timing, reconnect_wait_s)
    return "replied"


def _record_late(path: Path | None, mid: str, item: dict[str, Any], timing: dict[str, Any]) -> None:
    """Durable trace of a late answer (no secrets: ids, kinds and timings only)."""
    if path is None:
        return
    args = item.get("args") if isinstance(item.get("args"), dict) else {}
    row = {"at": datetime.now(timezone.utc).isoformat(), "message_id": mid, "run_id": item.get("run_id"),
           "request_id": args.get("request_id"), **{k: v for k, v in timing.items() if k != "error"}}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as f:
            f.write(json.dumps(row, default=str) + "\n")
    except OSError as e:
        log.error("could not record a late relay reply", extra={"error": str(e)})


async def _ack(get_session: Any, mid: str, timing: dict[str, Any], wait_s: float) -> None:
    t = time.monotonic()
    try:
        s = await asyncio.wait_for(get_session(), timeout=wait_s)
        await asyncio.wait_for(s.call_tool("endpoint_inbox_ack", {"message_id": mid}), 15)
        timing["ack_ms"] = _ms(t, time.monotonic())
        log.info("relay item acked", extra={"kind": timing.get("kind"), "ack_ms": timing["ack_ms"]})
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001 - safe: re-offered items get their first answer from the ledger
        log.warning("relay ack failed; the item may be re-offered and will get its first answer",
                    extra={"error": repr(e)[:200]})


POLL_WAIT_S = 10  # endpoint_inbox_next wait (guide: 0-25). A poll we abandon stays open on the server
                 # up to this long, so a shorter wait also clears stale polls sooner.
BUSY_RETRY_S = POLL_WAIT_S + 2  # after relay_too_many_polls: wait for stale server-side polls to expire


POLL_SLACK_S = 20  # a poll may be this much slower than its wait before it counts as failed (30 s in all, as Sim Hours advises)
POLL_FAILS = 3  # consecutive polls without an answer before the connection is given up
LIFE_S = 20.0  # a connection that answered anything within this time is not dead


class RelayBusy(RuntimeError):
    """The relay refused a poll: too many long-polls open for this endpoint (relay_too_many_polls)."""


def _only_this_call_failed(e: BaseException) -> bool:
    """A call that timed out, or that the relay answered with an error: the connection itself may be fine."""
    from mcp import McpError

    return isinstance(e, (RuntimeError, TimeoutError)) or (isinstance(e, McpError) and "Timed out" in str(e))


def _http_status(e: BaseException) -> int | None:
    """The HTTP status inside (nested) exception groups, if there is one."""
    for x in getattr(e, "exceptions", ()):
        if (st := _http_status(x)) is not None:
            return st
    return getattr(getattr(e, "response", None), "status_code", None)


class _Patient(httpx.AsyncBaseTransport):
    """Sends a request again after 429, 502 or 503, with growing random waits and respect for Retry-After. Without this, one
    such answer ends the whole MCP connection. Every relay call may be repeated: polls, acks and replies are repeat-safe."""

    def __init__(self, inner: httpx.AsyncBaseTransport | None = None, waits: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0)) -> None:
        self.inner, self.waits = inner or httpx.AsyncHTTPTransport(), waits

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        for wait in (*self.waits, None):
            resp = await self.inner.handle_async_request(request)
            if resp.status_code not in (429, 502, 503) or wait is None:
                return resp
            try:
                asked = min(float(resp.headers.get("retry-after", 0)), 30.0)
            except ValueError:
                asked = 0.0
            await resp.aclose()
            log.warning("relay refused a request; sending it again", extra={"status": resp.status_code})
            await asyncio.sleep(max(wait * (1 + random.random() / 2), asked))
        raise AssertionError("unreachable")

    async def aclose(self) -> None:
        await self.inner.aclose()


def _patient_client(headers: dict[str, str] | None = None, timeout: httpx.Timeout | None = None,
                    auth: httpx.Auth | None = None) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=_Patient(), headers=headers, timeout=timeout or httpx.Timeout(30.0), auth=auth)


class _Noted:
    """The session, noting when it last answered anything."""

    def __init__(self, s: Any) -> None:
        self.s, self.ok = s, time.monotonic()

    async def call_tool(self, name: str, args: dict[str, Any]) -> Any:
        res = await self.s.call_tool(name, args)
        self.ok = time.monotonic()
        return res


def _check_busy(e: BaseException) -> None:
    if "relay_too_many_polls" in str(e):
        raise RelayBusy(str(e)) from e


# Per-offer transport metadata: a re-offer of the same message carries new values (Run 4 evidence),
# so they are not part of the body that decides "same message, different body".
TRANSPORT_FIELDS = frozenset({"message_id", "sent_wall_ms", "attempt", "deadline_ms", "sent_at", "deadline", "delivery"})


def claim_inflight(inflight: set[str], mid: str) -> bool:
    """True if this message is not already being answered (and marks it); a re-offer while the first
    offer is still in progress must not produce a second, competing reply (Run 4: Sim Hours re-offers
    an unacked item after ~30 s and accepts whichever reply arrives first)."""
    if not mid or mid in inflight:
        return not mid
    inflight.add(mid)
    return True


async def _poll_group(s: Any, pollers: int, stop: asyncio.Event, on_item: Any, *,
                      wait_s: float = POLL_WAIT_S, busy_retry_s: float = BUSY_RETRY_S,
                      lost: asyncio.Event | None = None, retry_unit_s: float = 1.0) -> None:
    """Run `pollers` long-poll workers on session `s` until `stop` is set or one fails.

    Every worker (and the stopper) is cancelled AND awaited before this returns, so the caller never
    closes the session or starts a new group while a poll from this one is still running here. A
    worker's own error is re-raised after cleanup. relay_too_many_polls is not a connection failure:
    polls this client abandoned earlier stay open on the server until their wait ends, so the worker
    waits for them to expire and polls again on the same session, instead of reconnecting (which
    would add more polls).
    """
    async def poll() -> None:
        fails = 0
        while not stop.is_set():
            try:
                try:
                    got = _result_obj(await s.call_tool("endpoint_inbox_next", {"wait_s": wait_s}))
                    fails = 0
                except RuntimeError as e:
                    _check_busy(e)
                    raise
            except RelayBusy:
                log.warning("relay busy: too many open polls for this endpoint; waiting for them to expire",
                            extra={"retry_s": busy_retry_s})
                try:
                    await asyncio.wait_for(stop.wait(), timeout=busy_retry_s)
                except asyncio.TimeoutError:
                    pass
                continue
            except Exception as e:
                # 19 Dec: one poll slower than 18 s ended the connection, and with it the other poll and every reply on its way.
                fails += 1
                if fails >= POLL_FAILS or not _only_this_call_failed(e):
                    raise
                log.warning("relay poll without an answer; polling again", extra={"fails": fails, "error": repr(e)[:200]})
                try:
                    await asyncio.wait_for(stop.wait(), timeout=min(2.0 ** (fails - 1), 8.0) * (1 + random.random() / 2) * retry_unit_s)
                except asyncio.TimeoutError:
                    pass
                continue
            item = got.get("item")
            if not isinstance(item, dict):
                continue
            mid = str(item.get("message_id") or "")
            if not mid:
                log.warning("relay item without message_id", extra={"shape": shape_of(item)})
                continue
            # Hand off and poll again at once. The ack is sent by answer_item AFTER the reply was accepted
            # (16 Dec: each relay round trip takes 1-3.5 s; a poller waiting on its ack left a new describe
            # probe queued until its deadline passed: contract check "deadline" endpoint_timeout).
            on_item(mid, item)

    workers = [asyncio.create_task(poll()) for _ in range(pollers)]
    stopper = asyncio.create_task(stop.wait())
    dead = asyncio.create_task((lost or asyncio.Event()).wait())
    err: BaseException | None = None
    try:
        done, _ = await asyncio.wait([*workers, stopper, dead], return_when=asyncio.FIRST_COMPLETED)
        if dead in done and not stop.is_set():
            err = ConnectionError("a reply could not be sent on this connection")
        for t in done:
            if t not in (stopper, dead) and not t.cancelled() and t.exception() is not None:
                err = t.exception()
                log.warning("relay poll worker failed", extra={"error": repr(err)[:300]})
                break
    finally:  # also when this coroutine itself is cancelled
        for t in [*workers, stopper, dead]:
            t.cancel()
        await asyncio.gather(*workers, stopper, dead, return_exceptions=True)
    if err is not None:
        raise err


async def run_relay(fd: Any, url: str, key: str, *, pollers: int = 2, stop: asyncio.Event | None = None,
                    shutdown_timeout_s: float = 15.0, watch_run: bool = False) -> None:
    """Connect, poll and answer until `stop` is set; reconnect with backoff on any failure."""
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    from vdh.frontdoor.server import build_mcp

    handler = RelayHandler(fd, build_mcp(fd), webhook_ledger_for(fd.settings.harness_db_path),
                           wait_s=float(fd.settings.vdh_deliver_deadline_s))
    stop = stop or asyncio.Event()
    # Guide: at most 4 long-polls at once. Stay at <= 2 so polls abandoned by a reconnect (still open on
    # the server for up to POLL_WAIT_S) plus a new group never reach 4. Handling runs in its own task,
    # so 2 pollers do not limit throughput.
    pollers = max(1, min(int(pollers), 2))
    backoff = 1.0
    tasks: set[asyncio.Task[Any]] = set()
    if watch_run:
        from vdh.frontdoor.run_watch import watch

        watching = asyncio.create_task(watch(fd.orders.secrets, stop, last_item=lambda: handler.last_item))  # noqa: F841 - kept alive
    current: dict[str, Any] = {}  # the live session; replies use whichever session is up
    connected = asyncio.Event()

    async def get_session(peek: bool = False) -> Any:
        if peek:
            return current.get("s") if connected.is_set() else None
        await connected.wait()
        return current["s"]

    inflight: set[str] = set()

    async def answer(mid: str, item: dict[str, Any], received_wall: float) -> None:
        await answer_item(handler, get_session, mid, item, received_wall=received_wall, stop=stop,
                          late_log=late_replies_path(fd.settings), lost=mark_lost, tries=6)

    def mark_lost(s: Any) -> None:
        if s is not None and s is current.get("s") and connected.is_set() and time.monotonic() - s.ok > LIFE_S:
            connected.clear()  # later replies wait for the next connection instead of using this one
            current["lost"].set()

    while not stop.is_set():
        began, polled = time.monotonic(), False
        try:
            async with streamablehttp_client(url, headers={"Authorization": f"Bearer {key}"}, timeout=POLL_WAIT_S + POLL_SLACK_S + 20,
                                             httpx_client_factory=_patient_client) as (r, w, _):
                async with ClientSession(r, w, read_timeout_seconds=timedelta(seconds=POLL_WAIT_S + POLL_SLACK_S)) as raw:
                    s = _Noted(raw)
                    await raw.initialize()
                    tools = await raw.list_tools()
                    current["s"], current["lost"] = s, asyncio.Event()
                    connected.set()
                    backoff, polled = 1.0, True  # safe: a reconnect after polls still waits at least POLL_WAIT_S
                    log.info("relay connected", extra={"tools": [t.name for t in tools.tools], "pollers": pollers})

                    def on_item(mid: str, item: dict[str, Any]) -> None:
                        handler.last_item = time.monotonic()
                        if not claim_inflight(inflight, mid):
                            log.info("relay re-offer of an item still being answered; ignored",
                                     extra={"message_id": mid, "delivery": item.get("delivery")})
                            return
                        t = asyncio.create_task(answer(mid, item, time.time()))
                        t.add_done_callback(lambda _t, m=mid: inflight.discard(m))
                        tasks.add(t)
                        t.add_done_callback(tasks.discard)

                    try:
                        await _poll_group(s, pollers, stop, on_item, lost=current["lost"])  # all its polls end before it returns
                    finally:
                        if stop.is_set():  # no new work is polled now; finish started replies on this session
                            await _drain(tasks, shutdown_timeout_s)
                        connected.clear()  # only after the pollers have terminated
        except asyncio.CancelledError:
            connected.clear()
            raise
        except BaseException as e:  # noqa: BLE001 - keep the relay up; log and reconnect
            connected.clear()
            if stop.is_set():
                break
            if _http_status(e) == 401:
                log.error("relay key refused; the relay stops instead of asking again")
                stop.set()
                break
            # Wait at least one poll wait: polls of the old session may still be open on the server.
            # A connection that had worked for a while is replaced at once: 2 old + 2 new polls are the 4 the guide allows.
            delay = 1.0 if time.monotonic() - began > 3 * POLL_WAIT_S else max(
                backoff, float(POLL_WAIT_S) if polled else 0.0)  # without a poll of ours at the server there is nothing to wait for
            delay += random.uniform(0, delay / 2)  # many harnesses come back after an outage; not all at once
            log.warning("relay connection lost; reconnecting", extra={"error": repr(e)[:300], "delay_s": delay})
            try:
                await asyncio.wait_for(stop.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
            backoff = min(backoff * 2, 30.0)
    await _drain(tasks, 0 if not connected.is_set() else shutdown_timeout_s)  # nothing left running
