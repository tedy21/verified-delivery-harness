"""Model gateway metering/budget, product repos (issues, trailers, verified push), release gate."""

from __future__ import annotations

import json
import subprocess
from decimal import Decimal

import httpx
import pytest

from vdh.ledger.writer import Ledger
from vdh.models.gateway import (BudgetExceeded, GatewayConfig, GatewayError, GatewayUnavailable, ModelGateway,
                                config_from_order, parse_prices)
from vdh.release.gate import CheckResult, Gate, GateRefused
from vdh.release.product_repo import ProductRepo, RepoError, redact


# ---------------- gateway ----------------
def _transport(status=200, provider="anthropic", seen=None):
    def handler(req: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(req)
        if status != 200:
            return httpx.Response(status, text="nope")
        if provider == "anthropic":
            return httpx.Response(200, json={"content": [{"type": "text", "text": "hi"}],
                                             "usage": {"input_tokens": 1000, "output_tokens": 500}})
        return httpx.Response(200, json={"choices": [{"message": {"content": "yo"}}],
                                         "usage": {"prompt_tokens": 10, "completion_tokens": 5}})
    return httpx.MockTransport(handler)


def _cfg(**kw):
    return GatewayConfig(api_key="sk-secret", anthropic_base_url="https://gw/a", openai_base_url="https://gw/o/v1", **kw)


def test_anthropic_call_metered_with_price_table(tmp_path):
    seen: list[httpx.Request] = []
    led = Ledger(tmp_path)
    gw = ModelGateway(_cfg(), led, prices=parse_prices('{"m": ["3", "15"]}'), transport=_transport(seen=seen))
    r = gw.complete(provider="anthropic", model="m", system="s", user="u", request_id="req-1")
    assert r.text == "hi" and r.cost_usd == Decimal("0.0105") and r.cost_basis == "price_table"
    assert str(seen[0].url) == "https://gw/a/v1/messages" and seen[0].headers["x-api-key"] == "sk-secret"
    rec = led.read("model_calls").records[0]
    assert rec.request_id == "req-1" and rec.ok and rec.input_tokens == 1000
    assert "sk-secret" not in (tmp_path / "model_calls.jsonl").read_text()


def test_openai_call_and_no_invented_cost(tmp_path):
    seen: list[httpx.Request] = []
    gw = ModelGateway(_cfg(), Ledger(tmp_path), transport=_transport(provider="openai", seen=seen))
    r = gw.complete(provider="openai", model="x", system="s", user="u")
    assert r.text == "yo" and r.cost_basis == "none" and r.cost_usd == 0
    assert str(seen[0].url) == "https://gw/o/v1/chat/completions"
    assert seen[0].headers["authorization"] == "Bearer sk-secret"


def test_missing_credentials_make_no_call(tmp_path):
    gw = ModelGateway(None, Ledger(tmp_path), transport=_transport(seen=(seen := [])))
    with pytest.raises(GatewayUnavailable):
        gw.complete(provider="anthropic", model="m", system="s", user="u")
    assert seen == [] and not gw.available


def test_invalid_key_is_unavailable_and_logged_as_failed(tmp_path):
    led = Ledger(tmp_path)
    gw = ModelGateway(_cfg(), led, transport=_transport(status=401))
    with pytest.raises(GatewayUnavailable):
        gw.complete(provider="anthropic", model="m", system="s", user="u")
    assert led.read("model_calls").records[0].ok is False


def test_server_error_raises(tmp_path):
    gw = ModelGateway(_cfg(), Ledger(tmp_path), transport=_transport(status=500))
    with pytest.raises(GatewayError):
        gw.complete(provider="anthropic", model="m", system="s", user="u")


def test_budget_stops_calls_before_the_limit(tmp_path):
    gw = ModelGateway(_cfg(budget_usd=Decimal("0.03")), Ledger(tmp_path), prices={"m": (Decimal("3"), Decimal("15"))},
                      reserve_usd=Decimal("0"), transport=_transport())
    gw.complete(provider="anthropic", model="m", system="s", user="u")  # 0.0105
    gw.complete(provider="anthropic", model="m", system="s", user="u")  # 0.021 < 0.027
    gw.complete(provider="anthropic", model="m", system="s", user="u")  # 0.0315 spent
    with pytest.raises(BudgetExceeded):
        gw.complete(provider="anthropic", model="m", system="s", user="u")


def test_order_gateway_unknown_shape_is_not_guessed():
    assert config_from_order(None) is None
    assert config_from_order({"something": "else"}) is None
    c = config_from_order({"api_key": "sk-zz9", "anthropic_base_url": "https://a"})
    assert c and c.anthropic_base_url == "https://a" and "sk-zz9" not in repr(c)


def test_prices_reject_floats():
    with pytest.raises(ValueError):
        parse_prices(json.dumps({"m": [3.0, 15.0]}))


# ---------------- product repo ----------------
def _bare(tmp_path):
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    return bare


def test_repo_issue_commit_push_verified(tmp_path):
    bare = _bare(tmp_path)
    repo = ProductRepo(tmp_path / "p", "acme-1")
    repo.init()
    (repo.path / "mold.json").write_text("{}")
    issue = repo.open_issue("build v1", "from mold v1", run_id="run-9")
    assert issue == "ISSUE-0001" and repo.open_issue("x", "y", run_id=None) == "ISSUE-0002"
    sha = repo.commit("feat: v1", issue=issue, run_id="run-9")
    msg = subprocess.run(["git", "-C", str(repo.path), "log", "-1", "--format=%B%an"], capture_output=True,
                         text=True).stdout
    assert "Issue: ISSUE-0001" in msg and "Run: run-9" in msg and "vdh-harness" in msg
    res = repo.push(str(bare), "single")
    assert res.verified and res.commit == sha and res.ref == "refs/heads/product/acme-1"
    repo.close_issue(issue, "released as v1")
    assert "status: closed" in (repo.path / "issues" / "ISSUE-0001.md").read_text()


def test_commit_requires_issue_and_run(tmp_path):
    repo = ProductRepo(tmp_path / "p", "a")
    repo.init()
    with pytest.raises(RepoError):
        repo.commit("x", issue="BUG-1", run_id="r")


def test_push_failure_is_reported_not_verified(tmp_path):
    repo = ProductRepo(tmp_path / "p", "a")
    repo.init()
    repo.commit("x", issue="ISSUE-0001", run_id="r")
    res = repo.push(str(tmp_path / "missing.git"), "single", attempts=1)
    assert not res.verified and res.error


def test_base_mode_targets_one_repo_per_product(tmp_path):
    (tmp_path / "base").mkdir()
    subprocess.run(["git", "init", "-q", "--bare", str(tmp_path / "base" / "a.git")], check=True)
    repo = ProductRepo(tmp_path / "p", "a")
    repo.init()
    repo.commit("x", issue="ISSUE-0001", run_id="r")
    assert repo.push(str(tmp_path / "base"), "base").verified


def test_redact_credentials():
    assert redact("https://user:tok@host/x.git") == "https://[REDACTED]@host/x.git"


# ---------------- gate ----------------
def test_gate_passes_only_full_coverage(tmp_path):
    g = Gate(Ledger(tmp_path))
    ok = [CheckResult("c1", ("R1",), (True,)), CheckResult("c2", ("R2",), (True, True), money_moving=True)]
    d = g.decide(product_id="p", version="1", commit="abc", sim_run_id="r", rules=["R1", "R2"], results=ok)
    assert d.passed
    assert g.require_pass(d.gate_id, product_id="p", version="1", commit="abc") is d


@pytest.mark.parametrize("results,why", [
    ([CheckResult("c1", ("R1",), (True,))], "rules with no check: R2"),
    ([CheckResult("c1", ("R1", "R2"), (True, False))], "failed checks: c1"),
    ([CheckResult("c1", ("R1", "R2"), (True,), money_moving=True)], "fewer than 2"),
    ([], "no checks were run"),
])
def test_gate_refuses(tmp_path, results, why):
    g = Gate(Ledger(tmp_path))
    d = g.decide(product_id="p", version="1", commit="abc", sim_run_id=None, rules=["R1", "R2"], results=results)
    assert not d.passed and any(why in r for r in d.reasons)
    with pytest.raises(GateRefused):
        g.require_pass(d.gate_id, product_id="p", version="1", commit="abc")
    assert Ledger(tmp_path).read("gate_decisions").records[0].passed is False


def test_gate_decision_bound_to_version_and_commit(tmp_path):
    g = Gate(Ledger(tmp_path))
    d = g.decide(product_id="p", version="1", commit="abc", sim_run_id=None, rules=["R1"],
                 results=[CheckResult("c", ("R1",), (True,))])
    with pytest.raises(GateRefused):
        g.require_pass(d.gate_id, product_id="p", version="2", commit="abc")
    with pytest.raises(GateRefused):
        g.require_pass(None, product_id="p", version="1", commit="abc")


# ---------------- gateway retries, malformed answers, model list ----------------
def _seq(*responses):
    calls = []

    def handler(req):
        calls.append(req)
        r = responses[min(len(calls), len(responses)) - 1]
        if isinstance(r, Exception):
            raise r
        return r
    return httpx.MockTransport(handler), calls


OK_A = httpx.Response(200, json={"content": [{"type": "text", "text": "fine"}], "usage": {"input_tokens": 1, "output_tokens": 1}})


def test_retry_on_503_then_success_each_attempt_metered(tmp_path):
    t, calls = _seq(httpx.Response(503), OK_A)
    led = Ledger(tmp_path)
    gw = ModelGateway(_cfg(), led, transport=t, backoff_s=0)
    assert gw.complete(provider="anthropic", model="m", system="s", user="u").text == "fine"
    assert len(calls) == 2 and [r.ok for r in led.read("model_calls").records] == [False, True]


def test_client_error_is_not_retried(tmp_path):
    t, calls = _seq(httpx.Response(400, text="bad model"))
    with pytest.raises(GatewayError):
        ModelGateway(_cfg(), Ledger(tmp_path), transport=t, backoff_s=0).complete(provider="anthropic", model="m",
                                                                                  system="s", user="u")
    assert len(calls) == 1


def test_timeout_retried_then_fails_cleanly(tmp_path):
    t, calls = _seq(httpx.ReadTimeout("slow"))
    with pytest.raises(GatewayError):
        ModelGateway(_cfg(), Ledger(tmp_path), transport=t, backoff_s=0, attempts=3).complete(
            provider="anthropic", model="m", system="s", user="u")
    assert len(calls) == 3


def test_malformed_answer_is_an_error_not_retried(tmp_path):
    t, calls = _seq(httpx.Response(200, json={"unexpected": True}))
    with pytest.raises(GatewayError):
        ModelGateway(_cfg(), Ledger(tmp_path), transport=t, backoff_s=0).complete(provider="openai", model="m",
                                                                                  system="s", user="u")
    assert len(calls) == 1


def test_list_models(tmp_path):
    t, calls = _seq(httpx.Response(200, json={"data": [{"id": "b"}, {"id": "a"}]}))
    assert ModelGateway(_cfg(), Ledger(tmp_path), transport=t).list_models("openai") == ["a", "b"]
    assert str(calls[0].url) == "https://gw/o/v1/models"


def test_probe_reports_each_role_without_the_key(tmp_path):
    from vdh.models.probe import probe

    def handler(req):
        if req.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "b-model"}, {"id": "r-model"}]})
        body = json.loads(req.content)
        sys_ = body.get("system", "")
        text = '{"topic": "outage"}' if "customer message" in sys_ else '{"ok": true}'
        return httpx.Response(200, json={"content": [{"type": "text", "text": text}],
                                         "usage": {"input_tokens": 5, "output_tokens": 3}})
    gw = ModelGateway(_cfg(), Ledger(tmp_path), transport=httpx.MockTransport(handler))
    rep = probe(gw, {"builder": ("anthropic", "b-model"), "examiner": ("anthropic", None),
                     "runtime": ("anthropic", "r-model")})
    assert rep["roles"]["builder"]["ok"] and rep["roles"]["builder"]["listed"] is True
    assert rep["roles"]["runtime"]["ok"] and rep["roles"]["runtime"]["answer"] == {"topic": "outage"}
    assert "not set" in rep["roles"]["examiner"]["error"] and rep["ok"] is False
    assert "sk-secret" not in json.dumps(rep)
