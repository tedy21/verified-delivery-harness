"""REAL-MODEL acceptance (level L2): the water-utility client through the official model gateway. No scripted answers.

Prerequisites (docs/BLOCKERS.md GW-1): SIMHOURS_MODEL_API_KEY, SIMHOURS_MODEL_ANTHROPIC_BASE_URL and/or
SIMHOURS_MODEL_OPENAI_BASE_URL, VDH_BUILDER_MODEL, VDH_EXAMINER_MODEL, VDH_RUNTIME_MODEL (and their *_PROVIDER), and
optionally VDH_MODEL_PRICES. Run `vdh probe-models` first; then:

    VDH_REAL_MODEL_TESTS=1 uv run pytest tests/realmodel -s

Costs money. The world is the mock, so this is evidence about real models inside the harness, not about Sim Hours.
Each variant writes its report (model ids, every call with tokens/cost/time, each acceptance check) to
tests/out/real_model_<variant>.json. Never used with personal credentials.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from vdh.config import load_settings

S = load_settings()
READY = (os.environ.get("VDH_REAL_MODEL_TESTS") == "1" and S.simhours_model_api_key is not None
         and bool(S.simhours_model_anthropic_base_url or S.simhours_model_openai_base_url)
         and bool(S.vdh_builder_model and S.vdh_examiner_model and S.vdh_runtime_model))
pytestmark = pytest.mark.skipif(not READY, reason="real-model tests need VDH_REAL_MODEL_TESTS=1, the official "
                                                  "SIMHOURS_MODEL_* gateway and VDH_*_MODEL ids (docs/BLOCKERS.md GW-1)")


@pytest.mark.parametrize("variant", ["full", "no-limit", "example", "hearsay", "conflict"])
def test_real_models(tmp_path, variant):
    from tests.realmodel.acceptance import run_acceptance

    rep = run_acceptance(S, tmp_path, level="L2 real model", variant=variant,
                         report_path=Path(os.environ.get("VDH_REAL_MODEL_REPORT_DIR", "tests/out"))
                         / f"real_model_{variant}.json")
    failed = {k: v for k, v in rep["checks"].items() if not v["ok"]}
    assert rep["passed"], f"real-model acceptance failed: {failed}; order: {rep.get('order')}"
