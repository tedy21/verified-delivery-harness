"""FC-5: Standard Webhooks verification of incoming Sim Hours requests (official clarification)."""

import asyncio
import base64
import hashlib
import hmac
import time

import pytest

from vdh.config import HmacMode
from vdh.frontdoor.auth import Authenticator, ReplayGuard, SecretFormatError, SimHoursAuthMiddleware, load_webhook
from vdh.store.db import connect

KEY = b"0123456789abcdef0123456789abcdef"
SECRET = "whsec_" + base64.b64encode(KEY).decode()
OTHER_SECRET = "whsec_" + base64.b64encode(b"another-key-another-key-another!").decode()
BODY = b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"describe","arguments":{}}}'


def ref_sig(key: bytes, wid: str, ts: int, body: bytes) -> str:
    """Written from the official text, not via the library: v1,<base64 HMAC-SHA256("{id}.{ts}.{body}")>."""
    return "v1," + base64.b64encode(hmac.new(key, f"{wid}.{ts}.".encode() + body, hashlib.sha256).digest()).decode()


def headers(wid="msg_1", ts=None, sig=None, body=BODY, key=KEY):
    ts = int(time.time()) if ts is None else ts
    return {"webhook-id": wid, "webhook-timestamp": str(ts), "webhook-signature": sig or ref_sig(key, wid, ts, body)}


@pytest.fixture
def auth(tmp_path):
    return Authenticator(SECRET, ReplayGuard(connect(tmp_path / "h.db", "harness")))


def test_published_standard_webhooks_vector():
    # Test vector published with the Standard Webhooks / Svix libraries.
    secret = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"
    key = base64.b64decode("MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw")
    sig = ref_sig(key, "msg_p5jXN8AQM9LWM0D4loKWxJek", 1614265330, b'{"test": 2432232314}')
    assert sig == "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE="
    from datetime import datetime, timezone
    assert load_webhook(secret).sign("msg_p5jXN8AQM9LWM0D4loKWxJek",
                                     datetime.fromtimestamp(1614265330, tz=timezone.utc),
                                     b'{"test": 2432232314}') == sig


def test_valid_signature(auth):
    r = auth.check(headers(), BODY)
    assert r.ok and r.webhook_id == "msg_1"


def test_header_names_case_insensitive(auth):
    h = {k.upper(): v for k, v in headers().items()}
    assert auth.check(h, BODY).ok


def test_invalid_signature(auth):
    h = headers(sig="v1," + base64.b64encode(b"x" * 32).decode())
    r = auth.check(h, BODY)
    assert not r.ok and r.status == 401 and r.reason == "No matching signature found"


def test_modified_body_rejected(auth):
    assert not auth.check(headers(), BODY + b" ").ok
    assert not auth.check(headers(), BODY.replace(b"describe", b"deliver!")).ok


def test_reserialised_json_rejected(auth):
    # Same JSON value, different bytes: verification is over the raw bytes, so this must fail.
    reformatted = b'{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "describe", "arguments": {}}}'
    assert not auth.check(headers(), reformatted).ok


@pytest.mark.parametrize("offset,reason", [(-301, "Message timestamp too old"), (301, "Message timestamp too new")])
def test_expired_and_future_timestamps(auth, offset, reason):
    r = auth.check(headers(ts=int(time.time()) + offset), BODY)
    assert not r.ok and r.reason == reason


def test_timestamp_within_tolerance_accepted(auth):
    assert auth.check(headers(wid="a", ts=int(time.time()) - 290), BODY).ok
    assert auth.check(headers(wid="b", ts=int(time.time()) + 290), BODY).ok


def test_timestamp_is_part_of_the_mac(auth):
    ts = int(time.time())
    h = headers(ts=ts)
    h["webhook-timestamp"] = str(ts + 1)
    assert not auth.check(h, BODY).ok


def test_webhook_id_is_part_of_the_mac(auth):
    h = headers(wid="msg_1")
    h["webhook-id"] = "msg_2"
    assert not auth.check(h, BODY).ok


def test_repeated_webhook_id_rejected(auth):
    assert auth.check(headers(wid="msg_dup"), BODY).ok
    r = auth.check(headers(wid="msg_dup"), BODY)
    assert not r.ok and r.reason == "repeated webhook-id" and r.status == 409


def test_repeated_id_survives_restart(tmp_path):
    db = tmp_path / "h.db"
    assert Authenticator(SECRET, ReplayGuard(connect(db, "harness"))).check(headers(wid="m"), BODY).ok
    assert Authenticator(SECRET, ReplayGuard(connect(db, "harness"))).check(headers(wid="m"), BODY).reason == "repeated webhook-id"


def test_forged_request_does_not_burn_a_real_id(auth):
    forged = headers(wid="msg_real", sig="v1," + base64.b64encode(b"y" * 32).decode())
    assert not auth.check(forged, BODY).ok
    assert auth.check(headers(wid="msg_real"), BODY).ok


def test_incorrect_secret(tmp_path):
    other = Authenticator(OTHER_SECRET, ReplayGuard(connect(tmp_path / "h.db", "harness")))
    assert not other.check(headers(), BODY).ok


def test_multiple_signatures_space_separated(auth):
    # Standard Webhooks allows several space-separated signatures (key rotation); any one may match.
    ts = int(time.time())
    wrong = "v1," + base64.b64encode(b"z" * 32).decode()
    h = headers(wid="msg_m", ts=ts, sig=f"{wrong} {ref_sig(KEY, 'msg_m', ts, BODY)}")
    assert auth.check(h, BODY).ok
    h2 = headers(wid="msg_m2", ts=ts, sig=f"{wrong} {wrong}")
    assert not auth.check(h2, BODY).ok


def test_wrong_version_prefix_rejected(auth):
    ts = int(time.time())
    sig = ref_sig(KEY, "msg_v", ts, BODY).replace("v1,", "v2,")
    assert not auth.check(headers(wid="msg_v", ts=ts, sig=sig), BODY).ok


@pytest.mark.parametrize("missing", ["webhook-id", "webhook-timestamp", "webhook-signature"])
def test_missing_header_rejected(auth, missing):
    h = headers()
    del h[missing]
    assert auth.check(h, BODY).reason == "Missing required headers"


def test_no_bearer_required_and_bearer_alone_not_enough(auth):
    assert auth.check(headers(wid="nb"), BODY).ok  # no Authorization header at all
    assert not auth.check({"authorization": f"Bearer {SECRET}"}, BODY).ok


@pytest.mark.parametrize("bad", ["plainsecret", "whsec_", "whsec_!!!notbase64"])
def test_secret_format_enforced(bad):
    with pytest.raises(SecretFormatError):
        load_webhook(bad)


def test_no_secret_configured_rejects():
    assert Authenticator(None, None).check(headers(), BODY).reason == "no registration secret configured"


# --- middleware -------------------------------------------------------------------------------

def run_mw(mode, hdrs, body, auth, path="/mcp", split=False):
    seen, results, sent = {}, [], []

    async def inner(scope, receive, send):
        seen["body"] = (await receive())["body"]
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    mw = SimHoursAuthMiddleware(inner, authenticator=auth, mode=mode, on_result=lambda r, m: results.append((r, m)))
    parts = [body[: len(body) // 2], body[len(body) // 2 :]] if split else [body]
    msgs = [{"type": "http.request", "body": p, "more_body": i < len(parts) - 1} for i, p in enumerate(parts)]

    async def receive():
        return msgs.pop(0)

    async def send(m):
        sent.append(m)

    scope = {"type": "http", "method": "POST", "path": path,
             "headers": [(k.lower().encode(), v.encode()) for k, v in hdrs.items()]}
    asyncio.run(mw(scope, receive, send))
    return sent[0]["status"], seen.get("body"), results


def test_middleware_passes_exact_raw_bytes_from_chunks(auth):
    status, body, results = run_mw(HmacMode.ENFORCE, headers(wid="c1"), BODY, auth, split=True)
    assert status == 200 and body == BODY and results[0][0].ok


def test_middleware_enforce_rejects(auth):
    status, body, _ = run_mw(HmacMode.ENFORCE, {}, BODY, auth)
    assert status == 401 and body is None
    run_mw(HmacMode.ENFORCE, headers(wid="r1"), BODY, auth)
    status, body, _ = run_mw(HmacMode.ENFORCE, headers(wid="r1"), BODY, auth)
    assert status == 409 and body is None


def test_middleware_log_mode_records_but_serves(auth):
    status, body, results = run_mw(HmacMode.LOG, {}, BODY, auth)
    assert status == 200 and body == BODY and not results[0][0].ok


def test_middleware_meta_has_no_secret(auth):
    _, _, results = run_mw(HmacMode.ENFORCE, headers(wid="s1"), BODY, auth)
    assert SECRET not in repr(results) and base64.b64encode(KEY).decode() not in repr(results)


def test_health_open(auth):
    status, _, results = run_mw(HmacMode.ENFORCE, {}, b"", auth, path="/health")
    assert status == 200 and results == []
