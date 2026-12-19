"""PLUMBING ONLY (L1): runs the real-model acceptance code (tests/realmodel/acceptance.py) against a local HTTP server
that speaks the Anthropic and OpenAI request formats and answers from mocks/scripted_model.py. It proves the
acceptance code, the gateway client over real HTTP and the report run end to end. It says nothing about any model.
"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

from pydantic import SecretStr
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from mocks.scripted_model import Script
from mocks.serve import serve
from tests.realmodel.acceptance import run_acceptance, uncited_values
from vdh.config import Settings

KEY = "plumbing-key-not-a-secret"


def fake_gateway(script: Script) -> Starlette:
    def authed(req: Request) -> bool:
        return req.headers.get("x-api-key") == KEY or req.headers.get("authorization") == f"Bearer {KEY}"

    async def messages(req: Request) -> JSONResponse:
        if not authed(req):
            return JSONResponse({"error": "auth"}, 401)
        b = await req.json()
        text = script.answer(b.get("system", ""), b["messages"][0]["content"])
        return JSONResponse({"content": [{"type": "text", "text": text}],
                             "usage": {"input_tokens": 100, "output_tokens": len(text) // 4}})

    async def chat(req: Request) -> JSONResponse:
        if not authed(req):
            return JSONResponse({"error": "auth"}, 401)
        b = await req.json()
        text = script.answer(b["messages"][0]["content"], b["messages"][1]["content"])
        return JSONResponse({"choices": [{"message": {"content": text}}],
                             "usage": {"prompt_tokens": 100, "completion_tokens": len(text) // 4}})

    async def models(req: Request) -> JSONResponse:
        return JSONResponse({"data": [{"id": "fake-builder"}, {"id": "fake-examiner"}, {"id": "fake-runtime"}]})

    return Starlette(routes=[Route("/a/v1/messages", messages, methods=["POST"]),
                             Route("/a/v1/models", models), Route("/o/v1/models", models),
                             Route("/o/v1/chat/completions", chat, methods=["POST"])])


def settings_for(url: str) -> Settings:
    return Settings(simhours_model_api_key=SecretStr(KEY), simhours_model_anthropic_base_url=url + "/a",
                    simhours_model_openai_base_url=url + "/o/v1", simhours_budget_usd=Decimal("2"),
                    vdh_builder_model="fake-builder", vdh_examiner_model="fake-examiner",
                    vdh_runtime_model="fake-runtime",
                    vdh_model_prices='{"fake-builder": ["3", "15"], "fake-examiner": ["1", "4"], "fake-runtime": ["1", "5"]}')


def test_acceptance_code_runs_end_to_end(tmp_path):
    with serve(fake_gateway(Script())) as url:
        rep = run_acceptance(settings_for(url), tmp_path, level="L1 plumbing (scripted)", wait_s=60,
                             report_path=tmp_path / "rep.json")
    assert rep["passed"], {k: v for k, v in rep["checks"].items() if not v["ok"]}
    assert rep["totals"]["calls"] > 0 and Decimal(rep["totals"]["cost_usd"]) > 0
    assert rep["totals"]["cost_basis"] == ["price_table"]
    assert KEY not in (tmp_path / "rep.json").read_text()  # the report never carries the key
    assert len(rep["checks"]) >= 12


def test_acceptance_unstated_limit_is_never_invented(tmp_path):
    """The scripted builder always writes a $50 limit citing Omar; with Omar silent, his answer does not state it.
    The harness's evidence check (EV) refuses the mold, so nothing is built and no money can move."""
    with serve(fake_gateway(Script())) as url:
        rep = run_acceptance(settings_for(url), tmp_path, level="L1 plumbing (scripted)", variant="no-limit", wait_s=60)
    assert rep["order"]["state"] == "failed" and "EV rule R4" in rep["order"]["note"]
    assert rep["checks"]["build refused instead of inventing"]["ok"] and rep["passed"]


@pytest.mark.parametrize("variant", ["example", "hearsay", "conflict"])
def test_acceptance_variants_refuse_money_on_invalid_evidence(tmp_path, variant):
    """The scripted builder always cites Omar's $50 as policy; each variant makes that evidence invalid."""
    with serve(fake_gateway(Script())) as url:
        rep = run_acceptance(settings_for(url), tmp_path, level="L1 plumbing (scripted)", variant=variant, wait_s=60)
    assert rep["order"]["state"] == "failed" and "EV rule R4" in rep["order"]["note"], rep["order"]
    assert rep["passed"]


def test_probe_against_http_gateway(tmp_path):
    from vdh.ledger.writer import Ledger
    from vdh.models.gateway import ModelGateway, config_from_env
    from vdh.models.probe import probe

    with serve(fake_gateway(Script())) as url:
        s = settings_for(url)
        rep = probe(ModelGateway(config_from_env(s), Ledger(tmp_path)),
                    {"builder": ("anthropic", "fake-builder"), "examiner": ("openai", "fake-examiner"),
                     "runtime": ("anthropic", "fake-runtime")})
    assert rep["roles"]["builder"]["listed"] is True and rep["roles"]["examiner"]["listed"] is True
    # the scripted server does not answer the probe's ping as JSON {"ok": true}: reported, not hidden
    assert rep["roles"]["builder"]["ok"] is False and rep["ok"] is False
    assert KEY not in json.dumps(rep)


def test_uncited_values_normalises_numbers():
    class P:
        def __init__(self, t, v): self.type, self.value = t, v
    class R:
        def __init__(self, params, qids): self.id, self.kind, self.default, self.params, self.source_qids = "R", "threshold", False, params, qids
    class M:
        rules = [R({"limit": P("money", "50.00"), "rate": P("percent", "2")}, ["q1"])]
    assert uncited_values(M, [{"qid": "q1", "answer": "Above $50 needs me; rate is 2% per hour."}]) == []
    assert uncited_values(M, [{"qid": "q1", "answer": "Above $500 needs me; 12% rate."}]) == ["R.limit=50.00", "R.rate=2"]
