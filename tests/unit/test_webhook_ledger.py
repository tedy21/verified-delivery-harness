"""Repeated webhook-id handling (BLOCKERS AUTH-1). Unit level (L0): the middleware with a stub app.

What these establish: a verified request is processed at most once per webhook-id while its claim
holds; a repeat gets the first stored response (policy `replay`) or 409 (policy `reject`); a
concurrent repeat waits for the first; an id reused with a different body is refused; a claim left by
a crashed process is reclaimed; an app failure releases the claim. What Sim Hours actually sends on a
retry is NOT established here: that needs the tutor's answer or the real contract check.
"""

import asyncio
import base64
import hashlib
import hmac
import time

import pytest

from vdh.config import HmacMode, RepeatPolicy
from vdh.frontdoor.auth import Authenticator, Claim, SimHoursAuthMiddleware, WebhookLedger
from vdh.store.db import connect

KEY = b"0123456789abcdef0123456789abcdef"
SECRET = "whsec_" + base64.b64encode(KEY).decode()


def signed(wid: str, body: bytes) -> list[tuple[bytes, bytes]]:
    ts = int(time.time())
    sig = "v1," + base64.b64encode(hmac.new(KEY, f"{wid}.{ts}.".encode() + body, hashlib.sha256).digest()).decode()
    return [(b"webhook-id", wid.encode()), (b"webhook-timestamp", str(ts).encode()),
            (b"webhook-signature", sig.encode()), (b"content-type", b"application/json")]


class App:
    """Stub app: counts calls; answers with a body that differs per call, so a replay is detectable."""

    def __init__(self, delay: float = 0.0, fail: bool = False):
        self.calls = 0
        self.delay, self.fail = delay, fail

    async def __call__(self, scope, receive, send):
        await receive()
        self.calls += 1
        n = self.calls
        await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError("app crashed before answering")
        body = f'{{"call": {n}}}'.encode()
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": body})


async def post(mw, wid: str, body: bytes):
    sent = []
    msgs = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        return msgs.pop(0) if msgs else {"type": "http.disconnect"}

    async def send(m):
        sent.append(m)

    try:
        await mw({"type": "http", "method": "POST", "path": "/mcp", "headers": signed(wid, body)}, receive, send)
    except RuntimeError:
        return None, None, {}
    start = next(m for m in sent if m["type"] == "http.response.start")
    hdrs = {k: v for k, v in start["headers"]}
    return start["status"], b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body"), hdrs


def make(tmp_path, app, policy=RepeatPolicy.REPLAY, wait_s=5.0, boot="boot-A"):
    ledger = WebhookLedger(connect(tmp_path / "h.db", "harness"), boot_id=boot)
    mw = SimHoursAuthMiddleware(app, authenticator=Authenticator(SECRET), ledger=ledger, mode=HmacMode.ENFORCE,
                                repeat_policy=policy, wait_s=wait_s)
    return mw, ledger


B = b'{"jsonrpc":"2.0","id":7,"method":"tools/call","params":{"name":"deliver","arguments":{"request_id":"r1"}}}'


async def test_repeat_after_done_replays_first_response_without_reprocessing(tmp_path):
    app = App()
    mw, ledger = make(tmp_path, app)
    s1, b1, h1 = await post(mw, "msg_1", B)
    s2, b2, h2 = await post(mw, "msg_1", B)
    assert (s1, b1) == (200, b'{"call": 1}')
    assert (s2, b2) == (200, b'{"call": 1}') and h2[b"x-vdh-replayed"] == b"1"
    assert h2[b"content-type"] == b"application/json"
    assert app.calls == 1
    assert ledger.get("msg_1")["state"] == "done"


async def test_reject_policy_refuses_repeat(tmp_path):
    app = App()
    mw, _ = make(tmp_path, app, policy=RepeatPolicy.REJECT)
    assert (await post(mw, "msg_1", B))[0] == 200
    assert (await post(mw, "msg_1", B))[0] == 409
    assert app.calls == 1


async def test_same_id_different_body_refused_and_not_processed(tmp_path):
    app = App()
    mw, _ = make(tmp_path, app)
    await post(mw, "msg_1", B)
    status, _, _ = await post(mw, "msg_1", B.replace(b"r1", b"r2"))
    assert status == 409 and app.calls == 1


async def test_concurrent_repeat_waits_for_first_and_gets_same_answer(tmp_path):
    app = App(delay=0.3)
    mw, _ = make(tmp_path, app)
    (s1, b1, _), (s2, b2, h2) = await asyncio.gather(post(mw, "msg_c", B), post(mw, "msg_c", B))
    assert s1 == s2 == 200 and b1 == b2 == b'{"call": 1}'
    assert app.calls == 1


async def test_repeat_still_in_progress_after_wait_is_503_retry_after(tmp_path):
    app = App(delay=1.0)
    mw, _ = make(tmp_path, app, wait_s=0.2)
    first = asyncio.create_task(post(mw, "msg_slow", B))
    await asyncio.sleep(0.05)
    status, _, hdrs = await post(mw, "msg_slow", B)
    assert status == 503 and hdrs[b"retry-after"] == b"1"
    assert (await first)[0] == 200 and app.calls == 1


async def test_claim_left_by_crashed_process_is_reclaimed(tmp_path):
    # Boot A claimed the id and died before answering (simulated: claim with no finish).
    dead = WebhookLedger(connect(tmp_path / "h.db", "harness"), boot_id="boot-A")
    assert dead.claim("msg_x", hashlib.sha256(B).hexdigest())[0] is Claim.NEW
    app = App()
    mw, ledger = make(tmp_path, app, boot="boot-B")  # the restarted harness
    status, body, _ = await post(mw, "msg_x", B)
    assert status == 200 and app.calls == 1 and ledger.get("msg_x")["state"] == "done"


async def test_app_failure_releases_claim_so_retry_is_processed(tmp_path):
    failing = App(fail=True)
    mw, ledger = make(tmp_path, failing)
    assert (await post(mw, "msg_f", B))[0] is None
    assert ledger.get("msg_f") is None
    ok = App()
    mw2, _ = make(tmp_path, ok)
    assert (await post(mw2, "msg_f", B))[0] == 200 and ok.calls == 1


async def test_done_response_survives_restart(tmp_path):
    app = App()
    mw, _ = make(tmp_path, app, boot="boot-A")
    await post(mw, "msg_r", B)
    app2 = App()
    mw2, _ = make(tmp_path, app2, boot="boot-B")
    status, body, _ = await post(mw2, "msg_r", B)
    assert (status, body) == (200, b'{"call": 1}') and app2.calls == 0


def test_claim_states_directly(tmp_path):
    led = WebhookLedger(connect(tmp_path / "h.db", "harness"), boot_id="A")
    h = hashlib.sha256(B).hexdigest()
    assert led.claim("m", h)[0] is Claim.NEW
    assert led.claim("m", h)[0] is Claim.IN_PROGRESS
    assert led.claim("m", "other")[0] is Claim.MISMATCH
    led.finish("m", 200, "application/json", b"{}")
    claim, stored = led.claim("m", h)
    assert claim is Claim.DONE and stored.body == b"{}" and stored.status == 200
