import asyncio
import hashlib
import hmac

import pytest

from vdh.config import HmacMode
from vdh.frontdoor.auth import SimHoursAuthMiddleware, parse_signature, sign, verify

SECRET = "reg-secret-for-tests"
BODY = b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"describe","arguments":{}}}'
T = 1_765_800_000


def independent_sig(secret: str, t: int, body: bytes) -> str:
    # Written straight from the brief, not via vdh's sign(): HMAC-SHA256 of "<t>.<raw body>", hex.
    return hmac.new(secret.encode(), str(t).encode() + b"." + body, hashlib.sha256).hexdigest()


def test_sign_matches_brief_definition():
    assert sign(SECRET, BODY, T) == f"t={T},v1={independent_sig(SECRET, T, BODY)}"


def test_valid_call():
    hdr = f"t={T},v1={independent_sig(SECRET, T, BODY)}"
    r = verify(SECRET, f"Bearer {SECRET}", hdr, BODY, now=T + 5)
    assert r.ok and r.reason == "ok" and r.skew_s == 5


@pytest.mark.parametrize(
    "auth,hdr,body,now,reason",
    [
        (f"Bearer {SECRET}", None, BODY, T, "missing signature header"),
        (f"Bearer {SECRET}", "garbage", BODY, T, "malformed signature header"),
        (f"Bearer {SECRET}", f"t=abc,v1=00", BODY, T, "malformed signature header"),
        (f"Bearer {SECRET}", f"t={T},t={T},v1=00", BODY, T, "malformed signature header"),
        (f"Bearer {SECRET}", f"t={T},v1={independent_sig(SECRET, T, BODY)}", BODY + b" ", T, "signature mismatch"),
        (f"Bearer {SECRET}", f"t={T},v1={independent_sig('other', T, BODY)}", BODY, T, "signature mismatch"),
        (f"Bearer {SECRET}", f"t={T},v1={independent_sig(SECRET, T, BODY)}", BODY, T + 301, "stale or future timestamp"),
        (f"Bearer {SECRET}", f"t={T},v1={independent_sig(SECRET, T, BODY)}", BODY, T - 301, "stale or future timestamp"),
        ("Bearer wrong", f"t={T},v1={independent_sig(SECRET, T, BODY)}", BODY, T, "bearer token missing or wrong"),
        (None, f"t={T},v1={independent_sig(SECRET, T, BODY)}", BODY, T, "bearer token missing or wrong"),
    ],
)
def test_rejections(auth, hdr, body, now, reason):
    r = verify(SECRET, auth, hdr, body, now=now)
    assert not r.ok and r.reason == reason


def test_signature_of_different_timestamp_fails():
    # Replaying a signature with a new t must fail: t is inside the MAC.
    hdr = f"t={T + 10},v1={independent_sig(SECRET, T, BODY)}"
    assert verify(SECRET, f"Bearer {SECRET}", hdr, BODY, now=T + 10).reason == "signature mismatch"


def test_no_secret_configured_never_ok():
    hdr = f"t={T},v1={independent_sig(SECRET, T, BODY)}"
    assert verify(None, f"Bearer {SECRET}", hdr, BODY, now=T).reason == "no registration secret configured"


def test_empty_body_signed_as_empty():
    hdr = f"t={T},v1={independent_sig(SECRET, T, b'')}"
    assert verify(SECRET, f"Bearer {SECRET}", hdr, b"", now=T).ok


def test_parse_multiple_v1_any_match():
    good = independent_sig(SECRET, T, BODY)
    assert parse_signature(f"t={T},v1=deadbeef,v1={good}") == (T, ["deadbeef", good])
    assert verify(SECRET, f"Bearer {SECRET}", f"t={T},v1=deadbeef,v1={good}", BODY, now=T).ok


# --- middleware -------------------------------------------------------------------------------

def run_mw(mode: HmacMode, headers: dict[str, str], body: bytes, path: str = "/mcp", chunks: int = 1):
    seen = {}
    results = []

    async def inner(scope, receive, send):
        msg = await receive()
        seen["body"] = msg["body"]
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    mw = SimHoursAuthMiddleware(inner, secret=lambda: SECRET, mode=mode, on_result=lambda r, m: results.append(r))
    parts = [body[i::chunks] for i in range(1)] if chunks == 1 else [body[: len(body) // 2], body[len(body) // 2 :]]
    msgs = [{"type": "http.request", "body": p, "more_body": i < len(parts) - 1} for i, p in enumerate(parts)]
    sent = []

    async def receive():
        return msgs.pop(0)

    async def send(m):
        sent.append(m)

    scope = {"type": "http", "method": "POST", "path": path,
             "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()]}
    asyncio.run(mw(scope, receive, send))
    return sent[0]["status"], seen.get("body"), results


def good_headers(body=BODY):
    import time
    t = int(time.time())
    return {"Authorization": f"Bearer {SECRET}", "X-SimHours-Signature": f"t={t},v1={independent_sig(SECRET, t, body)}"}


def test_enforce_accepts_good_and_replays_exact_body_from_chunks():
    status, body, results = run_mw(HmacMode.ENFORCE, good_headers(), BODY, chunks=2)
    assert status == 200 and body == BODY and results[0].ok


def test_enforce_rejects_bad():
    status, body, results = run_mw(HmacMode.ENFORCE, {"Authorization": f"Bearer {SECRET}"}, BODY)
    assert status == 401 and body is None and not results[0].ok


def test_log_mode_records_but_accepts_bad():
    status, body, results = run_mw(HmacMode.LOG, {}, BODY)
    assert status == 200 and body == BODY and results[0].reason == "missing signature header"


def test_health_is_open_even_in_enforce():
    status, _, results = run_mw(HmacMode.ENFORCE, {}, b"", path="/health")
    assert status == 200 and results == []
