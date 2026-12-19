"""OpenRouter through the one model gateway: the key's weekly limit, price caps, and what a lost answer may cost (L0, no network)."""
from __future__ import annotations

import json
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest

from vdh import cli
from vdh.ledger.writer import Ledger
from vdh.models.gateway import BudgetExceeded, GatewayConfig, GatewayError, GatewayUnavailable, ModelGateway
from vdh.models.probe import probe

M = "vendor/small"
OK = {"model": "vendor/small-20261001", "choices": [{"message": {"content": '{"ok": true}'}, "finish_reason": "stop"}],
      "usage": {"prompt_tokens": 20, "completion_tokens": 5, "cost": 0.0000045}}


class Router:
    def __init__(self, *answers, left=3.0, key_status=200):
        self.answers, self.left, self.status, self.paid, self.asked = list(answers), left, key_status, [], 0

    def __call__(self, req: httpx.Request) -> httpx.Response:
        assert req.headers["authorization"] == "Bearer sk-or-test"
        if req.url.path == "/api/v1/key":
            self.asked += 1
            return httpx.Response(self.status, json={"data": {"label": "sk-or-...", "limit": 3, "limit_remaining": self.left,
                                                              "limit_reset": "weekly", "usage_weekly": 0}})
        if req.url.path == "/api/v1/models":
            return httpx.Response(200, json={"data": [{"id": M}, {"id": "vendor/huge-opus"}]})
        self.paid.append(json.loads(req.content))
        a = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(a, Exception):
            raise a
        return httpx.Response(a, text="no") if isinstance(a, int) else httpx.Response(200, json=a)


def gw(tmp_path, router, **kw):
    cfg = GatewayConfig(api_key="sk-or-test", openai_base_url="https://openrouter.ai/api/v1", budget_usd=Decimal("3"))
    return ModelGateway(cfg, Ledger(tmp_path), prices={M: (Decimal("0.10"), Decimal("0.50"))}, backoff_s=0,
                        transport=httpx.MockTransport(router), **kw)


def ask(g, model=M, user="u", **kw):
    return g.complete(provider="openai", model=model, system="s", user=user, max_tokens=50, **kw)


def test_a_call_records_the_real_cost_and_the_model_that_answered(tmp_path):
    r = Router(OK)
    rep = ask(gw(tmp_path, r))
    assert rep.served_model == "vendor/small-20261001" and rep.cost_usd == Decimal("0.0000045") and rep.cost_basis == "gateway_reported"
    (row,) = Ledger(tmp_path).read("model_calls").records
    assert row.served_model == rep.served_model and row.model == M and row.ok
    assert r.paid[0]["model"] == M and r.paid[0]["provider"] == {"max_price": {"prompt": 0.1, "completion": 0.5}}
    assert "sk-or" not in (tmp_path / "model_calls.jsonl").read_text()


@pytest.mark.parametrize("left", [None, 0, 0.00001, "?", "NaN"])
def test_an_unknown_or_too_small_limit_means_no_call(tmp_path, left):
    r = Router(OK, left=left)
    with pytest.raises(BudgetExceeded):
        ask(gw(tmp_path, r))
    assert r.paid == []


def test_key_refused_or_status_down_means_no_call(tmp_path):
    for status, err in ((401, GatewayUnavailable), (500, BudgetExceeded)):
        r = Router(OK, key_status=status)
        with pytest.raises(err):
            ask(gw(tmp_path, r))
        assert r.paid == []


def test_unpriced_models_and_very_long_prompts_are_not_called(tmp_path):
    r = Router(OK)
    g = gw(tmp_path, r)
    for kw in ({"model": "openrouter/auto"}, {"user": "x" * 100_001}):
        with pytest.raises(BudgetExceeded):
            ask(g, **kw)
    assert r.paid == [] and r.asked == 0 and g.offered() == [("openai", M)]


def test_the_anthropic_route_cannot_bypass_the_rules(tmp_path):
    g = ModelGateway(GatewayConfig(api_key="sk-or-test", anthropic_base_url="https://openrouter.ai/api"), Ledger(tmp_path),
                     transport=httpx.MockTransport(lambda r: pytest.fail("called")))
    with pytest.raises(GatewayUnavailable):
        g.complete(provider="anthropic", model=M, system="s", user="u")


@pytest.mark.parametrize("fault,tries", [(429, 3), (503, 3), (httpx.ReadTimeout("t"), 3), (400, 1), (402, 1), (401, 1), (403, 1)])
def test_failures_are_tried_a_bounded_number_of_times(tmp_path, fault, tries):
    r = Router(fault)
    g = gw(tmp_path, r)
    with pytest.raises(GatewayError):
        ask(g)
    assert len(r.paid) == r.asked == tries  # and the limit is read again before every one
    worst = (Decimal(202) * Decimal("0.10") + 50 * Decimal("0.50")) / 1_000_000
    assert g.meter.guard == (3 * worst if isinstance(fault, Exception) else 0) and g.meter.spent == 0


def test_timeouts_use_up_the_limit_even_if_the_service_does_not_show_it_yet(tmp_path):
    r = Router(httpx.ReadTimeout("t"), left=0.0001)  # room for two calls at their dearest
    with pytest.raises(BudgetExceeded):
        ask(gw(tmp_path, r, attempts=10))
    assert len(r.paid) == 2


def test_an_answer_without_its_cost_stops_further_calls(tmp_path):
    r = Router({**OK, "usage": {"prompt_tokens": 20, "completion_tokens": 5}})
    g = gw(tmp_path, r)
    assert ask(g).text
    with pytest.raises(BudgetExceeded, match="without its cost"):
        ask(g)
    assert len(r.paid) == 1


def test_probe_of_one_role_is_one_paid_call(tmp_path, monkeypatch, capsys):
    r = Router(OK)
    rep = probe(gw(tmp_path, r, attempts=1), {"builder": ("openai", M)})
    assert rep["ok"] and len(r.paid) == 1 and rep["key_before"]["limit_remaining"] == 3.0 and "label" not in rep["key_before"]
    assert rep["roles"]["builder"]["served_model"] == "vendor/small-20261001" and "sk-or" not in json.dumps(rep)
    r = Router(503)
    assert not probe(gw(tmp_path, r, attempts=1), {"builder": ("openai", M)})["ok"] and len(r.paid) == 1
    r = Router(OK)
    assert not probe(gw(tmp_path, r), {"builder": ("openai", "vendor/unknown")})["ok"] and r.paid == []

    seen = SimpleNamespace(kw=None, roles=None)
    monkeypatch.setattr("vdh.models.gateway.gateway_from_settings", lambda s, led, cfg, **kw: setattr(seen, "kw", kw) or SimpleNamespace(available=True))
    monkeypatch.setattr("vdh.models.probe.probe", lambda g, roles: setattr(seen, "roles", roles) or {"ok": True})
    monkeypatch.setenv("VDH_HOME", str(tmp_path))
    assert cli.main(["probe-models", "--role", "builder"]) == 0
    assert seen.kw == {"attempts": 1} and list(seen.roles) == ["builder"]
