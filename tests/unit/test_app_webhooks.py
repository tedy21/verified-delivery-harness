"""Money units (practice page: cents) and the app webhook endpoint (outbound secret, retries keep id)."""

import base64
import json
import time
from decimal import Decimal as D

import pytest
from datetime import datetime, timezone
from starlette.testclient import TestClient

from vdh.apps.refund_desk import fields as F
from vdh.config import Settings
from vdh.frontdoor.auth import load_webhook
from vdh.frontdoor.server import build_app, create_front_door

OUT = "whsec_" + base64.b64encode(b"mock-outbound-key-0123456789abcd").decode()
REG = "whsec_" + base64.b64encode(b"mock-registration-key-0123456789").decode()


def test_cents_round_trip_and_refusals():
    fm = {"money_unit": "cents"}
    assert F.from_world(fm, 17200) == D("172") and F.to_world(fm, D("43.43")) == 4343
    with pytest.raises(ValueError):
        F.to_world(fm, D("0.005"))
    with pytest.raises(TypeError):
        F.from_world(fm, 1.5)


class Recorder:
    def __init__(self):
        self.calls = []

    def resolve(self, product_id):
        from vdh.traffic.deliver import LiveVersion
        return LiveVersion("1", "abc")

    async def dispatch(self, live, d):
        self.calls.append((d.request_id, d.kind, d.payload))
        return {"status": "handled", "summary": "ok"}


def _post(client, secret, wid, body):
    raw = json.dumps(body).encode()
    ts = int(time.time())
    sig = load_webhook(secret).sign(wid, datetime.fromtimestamp(ts, tz=timezone.utc), raw)
    return client.post("/app/P1/webhooks", content=raw, headers={
        "webhook-id": wid, "webhook-timestamp": str(ts), "webhook-signature": sig, "content-type": "application/json"})


def test_app_webhook_verified_with_outbound_secret_and_deduped(tmp_path):
    s = Settings(vdh_home=tmp_path, vdh_registration_secret=REG, vdh_app_webhook_secret=OUT)
    rec = Recorder()
    fd = create_front_door(s, dispatcher=rec)
    with TestClient(build_app(fd)) as c:
        ev = {"type": "approval.decided", "data": {"approval_id": "a1", "decision": "approved"}}
        r1 = _post(c, OUT, "msg_1", ev)
        assert r1.status_code == 200 and r1.json()["status"] == "handled"
        r2 = _post(c, OUT, "msg_1", ev)  # a retry keeps its webhook-id
        assert r2.status_code == 200 and r2.json() == r1.json()
        assert len(rec.calls) == 1 and rec.calls[0][0] == "wh:msg_1"
        assert _post(c, REG, "msg_2", ev).status_code == 401  # registration secret is not the outbound one
        assert len(rec.calls) == 1
