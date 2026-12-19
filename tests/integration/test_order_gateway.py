"""A run whose model service arrives inside the order (level L1: mock world, scripted model behind a fake gateway)."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
from decimal import Decimal

import httpx
import pytest

from mocks.briefs import APPOINTMENT, INVENTORY, BriefScript, BriefWorld
from mocks.scripted_model import transport
from mocks.serve import serve
from mocks.simhours_driver import Driver
from vdh.config import Settings
from vdh.frontdoor.server import build_app
from vdh.ledger.writer import Ledger
from vdh.models import gateway as gwmod
from vdh.models.gateway import GatewayConfig, Killed, BudgetExceeded, ModelGateway, choose_model, config_from_order
from vdh.pipeline.generic import create_generic_front_door
from vdh.world.client import WorldClient

from tests.integration.test_generic_unknown_client import APP, FACTORY, SECRET, run, wait

KEY = "order-gateway-key-0001"
SHAPES = {
    "flat": {"anthropic_base_url": "https://gw.invalid/a", "openai_base_url": "https://gw.invalid/o/v1", "api_key": KEY,
             "budget_usd": 2.5},
    "nested": {"anthropic": {"base_url": "https://gw.invalid/a/v1"}, "openai": {"base_url": "https://gw.invalid/o/v1"},
               "auth": {"api_key": KEY}, "budget": {"usd": "2.5"}},
    "one address": {"url": "https://gw.invalid/o/v1", "token": KEY, "budget_usd": "2.5",
                    "models": ["gpt-5.4", "gpt-5.4-mini", "text-embedding-3"]},
}


@pytest.mark.parametrize("shape", list(SHAPES))
def test_the_orders_gateway_is_used_and_its_key_stays_secret(tmp_path, monkeypatch, shape):
    script, seen = transport(BriefScript(APPOINTMENT)), []

    def handler(req: httpx.Request) -> httpx.Response:
        assert KEY in (req.headers.get("x-api-key"), req.headers.get("authorization", "").removeprefix("Bearer "))
        if req.method == "GET":
            ids = ["claude-haiku-9", "claude-sonnet-9"] if "/a/" in req.url.path else ["gpt-9", "gpt-9-mini", "tts-1"]
            return httpx.Response(200, json={"data": [{"id": i} for i in ids]})
        seen.append((req.url.path, json.loads(req.content)["model"]))
        return script.handler(req)
    real = httpx.Client
    monkeypatch.setattr(gwmod.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler)))
    world = BriefWorld(APPOINTMENT, {FACTORY: "factory", APP: "app"})
    s = Settings(_env_file=None, vdh_home=tmp_path / "home", vdh_registration_secret=SECRET, vdh_allow_http_world=True)
    fd = create_generic_front_door(s, client_factory=lambda u, t: WorldClient(u, t, timeout_s=2, max_attempts=2))
    with serve(world.build()) as wurl, serve(build_app(fd)) as furl:
        drv = Driver(furl + "/mcp", SECRET)
        out = run(drv.call("submit_order", {
            "order_id": "ord-1", "run_id": "r1", "kind": "new_product", "client_name": "Northside Dental",
            "request_text": "x", "virtual_now": "2026-12-18T08:00:00Z", "model_gateway": SHAPES[shape],
            "world": {"mcp_url": wurl + "/mcp", "factory_token": FACTORY, "app_token": APP, "expires_at": None}}))
        st = wait(drv, "ord-1", "live")
        assert st["state"] == "live", st
    used = {m for _, m in seen}
    assert used == ({"gpt-5.4", "gpt-5.4-mini"} if shape == "one address" else {"claude-sonnet-9", "gpt-9"})
    gw = fd.pipeline._gateways["r1"]
    assert gw.config.budget_usd == Decimal("2.5") and gw.meter.guard > 0 and gw.meter.spent == 0  # nothing invented
    assert not any(KEY.encode() in p.read_bytes() for p in (tmp_path / "home").rglob("*") if p.is_file())

    # the product repository can reproduce a decision with its own copy of the engine
    repo = tmp_path / "home" / "products" / out["product_id"] / "repo"
    (tmp_path / "f.json").write_text(json.dumps(APPOINTMENT.checks[0]["facts"]))
    d = subprocess.run([sys.executable, str(repo / "app" / "decide.py"), str(tmp_path / "f.json")], capture_output=True, text=True)
    assert json.loads(d.stdout)["outcome"] == "booked", d.stderr


def test_an_order_waits_for_a_model_and_a_price_then_builds(tmp_path, monkeypatch):
    script, called = transport(BriefScript(APPOINTMENT)), []

    def handler(req: httpx.Request) -> httpx.Response:
        called.append(json.loads(req.content)["model"])
        return script.handler(req)
    real = httpx.Client
    monkeypatch.setattr(gwmod.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr("vdh.pipeline.generic.MODEL_POLL_S", 0.05)
    base = dict(_env_file=None, vdh_home=tmp_path, vdh_registration_secret=SECRET, vdh_allow_http_world=True,
                vdh_model_wait_s=60, vdh_require_price=True)
    access = dict(simhours_model_api_key="late-key-000001", simhours_model_anthropic_base_url="https://gw.invalid",
                  simhours_model_openai_base_url="https://gw.invalid/v1", vdh_builder_model="b", vdh_examiner_model="e",
                  vdh_runtime_model="r")
    prices = json.dumps({m: ["1", "1"] for m in "ber"})
    now = {"s": Settings(**base)}
    world = BriefWorld(APPOINTMENT, {FACTORY: "factory", APP: "app"})
    fd = create_generic_front_door(now["s"], client_factory=lambda u, t: WorldClient(u, t, timeout_s=2, max_attempts=2))
    fd.pipeline._reload_settings = lambda: now["s"]

    async def note(drv, text):
        for _ in range(200):
            st = await drv.call("order_status", {"order_id": "ord-1"})
            assert st["state"] != "failed", st
            if text in (st.get("note") or ""):
                return
            await asyncio.sleep(0.05)
        raise AssertionError(st)
    with serve(world.build()) as wurl, serve(build_app(fd)) as furl:
        drv = Driver(furl + "/mcp", SECRET)
        run(drv.call("submit_order", {
            "order_id": "ord-1", "run_id": "r1", "kind": "new_product", "client_name": "N", "request_text": "x",
            "virtual_now": "2026-12-18T08:00:00Z",
            "world": {"mcp_url": wurl + "/mcp", "factory_token": FACTORY, "app_token": APP, "expires_at": None}}))
        run(note(drv, "no model gateway"))
        now["s"] = Settings(**base, **access)
        run(note(drv, "no price"))
        now["s"] = Settings(**base, **access, vdh_model_prices='{"b": oops')
        time.sleep(0.3)
        run(note(drv, "no price"))  # a typo is ignored, not fatal
        assert called == []  # access without a price spends nothing
        now["s"] = Settings(**base, **access, vdh_model_prices=prices)
        assert wait(drv, "ord-1", "live")["state"] == "live"
    assert called and fd.pipeline._gateways["r1"].meter.spent > 0


def test_an_order_without_a_gateway_still_records_the_client(tmp_path):
    world = BriefWorld(INVENTORY, {FACTORY: "factory", APP: "app"})
    s = Settings(_env_file=None, vdh_home=tmp_path, vdh_registration_secret=SECRET, vdh_allow_http_world=True)
    fd = create_generic_front_door(s, client_factory=lambda u, t: WorldClient(u, t, timeout_s=2, max_attempts=2))
    with serve(world.build()) as wurl, serve(build_app(fd)) as furl:
        drv = Driver(furl + "/mcp", SECRET)
        out = run(drv.call("submit_order", {
            "order_id": "ord-1", "run_id": "r1", "kind": "new_product", "client_name": "H", "request_text": "x",
            "virtual_now": "2026-12-18T08:00:00Z",
            "world": {"mcp_url": wurl + "/mcp", "factory_token": FACTORY, "app_token": APP, "expires_at": None}}))
        assert "no model gateway" in wait(drv, "ord-1", "live")["note"]
    seen = tmp_path / "products" / out["product_id"] / "evidence" / "world"
    assert {p["id"] for p in json.loads((seen / "view.json").read_text())["people"]} == {"ravi", "lena"}
    assert "purchase_create" in (seen / "catalog_factory.json").read_text()


def _gw(tmp_path, reply, **kw):
    cfg = GatewayConfig(api_key="k", openai_base_url="https://gw.invalid", budget_usd=Decimal("1"))
    return ModelGateway(cfg, Ledger(tmp_path), transport=httpx.MockTransport(reply), backoff_s=0, **kw)


def ask(gw):
    return gw.complete(provider="openai", model="m", system="s", user="u")


def answer(**usage):
    return httpx.Response(200, json={"choices": [{"message": {"content": "hi"}}], "usage": usage})


def test_unpriced_calls_still_stop_at_the_budget_and_are_not_recorded_as_cost(tmp_path):
    gw = _gw(tmp_path, lambda r: answer(prompt_tokens=100_000, completion_tokens=10_000),
             guard_price=(Decimal(5), Decimal(25)))
    ask(gw)  # assumed $0.75 of $1
    with pytest.raises(BudgetExceeded):
        for _ in range(2):
            ask(gw)
    assert all(c.cost_usd == 0 and c.cost_basis == "none" for c in Ledger(tmp_path).read("model_calls").records)


def test_a_model_without_a_price_is_not_called_when_prices_are_required(tmp_path):
    gw = _gw(tmp_path, lambda r: pytest.fail("called"), require_price=True)
    with pytest.raises(BudgetExceeded, match="no known price"):
        ask(gw)


def test_the_run_ceiling_wins_over_a_larger_budget_in_the_order(tmp_path):
    s = Settings(_env_file=None, vdh_home=tmp_path, vdh_registration_secret=SECRET)
    p = create_generic_front_door(s).pipeline
    p.orders.secrets.put("o", {}, model_gateway={"base_url": "https://x.invalid/v1", "api_key": "k-long-enough", "budget_usd": 50})
    assert p.gateway({"run_id": "r"}, "o").config.budget_usd == 3


def test_run_tokens_and_webhook_secrets_are_not_in_the_stored_order():
    from vdh.frontdoor.contract import SubmitOrder
    from vdh.orders.service import _public_request
    secret = {k: f"secret-{k}" for k in ("factory_token", "app_token", "webhook_secret", "inbound_secret")}
    o = SubmitOrder(order_id="o", run_id="r", kind="new_product", client_name="c", request_text="t", virtual_now="x",
                    world={"mcp_url": "https://w.invalid", **secret})
    assert not any(v in json.dumps(_public_request(o)) for v in secret.values())


def test_run_secrets_survive_a_restart_only_when_asked(tmp_path):
    from vdh.orders.service import OrderSecrets
    OrderSecrets().put("o", {"factory_token": "t"}, None)
    OrderSecrets(keep_dir=tmp_path / "s").put("o", {"factory_token": "t"}, None)
    (f,) = (tmp_path / "s").iterdir()
    assert f.stat().st_mode & 0o777 == 0o600 and f.parent.stat().st_mode & 0o777 == 0o700
    assert OrderSecrets(keep_dir=tmp_path / "s").get("o")["world"]["factory_token"] == "t"


def test_reported_cost_is_recorded(tmp_path):
    r = ask(_gw(tmp_path, lambda r: answer(prompt_tokens=1, completion_tokens=1, cost=0.25)))
    assert r.cost_usd == Decimal("0.25") and r.cost_basis == "gateway_reported"


def test_kill_switch_stops_model_calls(tmp_path):
    gw = _gw(tmp_path, lambda r: pytest.fail("called"), kill_file=tmp_path / "KILL")
    (tmp_path / "KILL").touch()
    with pytest.raises(Killed):
        ask(gw)


def test_known_openai_differences_are_handled(tmp_path):
    def reply(req):
        if not req.url.path.startswith("/v1/"):
            return httpx.Response(404, json={})
        if "max_tokens" in json.loads(req.content):
            return httpx.Response(400, json={"error": "use max_completion_tokens"})
        return answer(prompt_tokens=1, completion_tokens=1)
    gw = _gw(tmp_path, reply)
    assert ask(gw).text == "hi"


def test_choices_come_only_from_the_offer():
    offer = [("openai", "text-embedding-3"), ("openai", "gpt-5.4")]
    assert choose_model(offer, "builder") == choose_model(offer, "examiner", avoid="gpt-5.4") == ("openai", "gpt-5.4")
    assert choose_model([("openai", "gemini-3-pro"), ("openai", "gemini-3-flash")], "runtime")[1] == "gemini-3-flash"
    assert choose_model([("openai", "text-embedding-3")], "builder") is None
    assert config_from_order({"base_url": "https://x/v1"}) is None and config_from_order({"api_key": "k"}) is None
