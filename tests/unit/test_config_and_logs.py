import io
import json
import logging
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from vdh.config import HmacMode, Settings, safe_segment
from vdh.logs import REDACTED, SECRETS, configure_logging, redact


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    for k in list(__import__("os").environ):
        if k.startswith(("SIMHOURS_", "VDH_")) or k == "PORT":
            monkeypatch.delenv(k, raising=False)
    monkeypatch.chdir(tmp_path)  # no stray .env


def test_reads_simhours_names_from_env(monkeypatch):
    monkeypatch.setenv("PORT", "9123")
    monkeypatch.setenv("SIMHOURS_BUDGET_USD", "12.50")
    monkeypatch.setenv("SIMHOURS_WORKDIR", "/work")
    monkeypatch.setenv("SIMHOURS_GIT_REMOTE", "https://git.example/remote")
    monkeypatch.setenv("SIMHOURS_MODEL_API_KEY", "abc-secret-value")
    s = Settings()
    assert s.port == 9123
    assert s.simhours_budget_usd == Decimal("12.50") and isinstance(s.simhours_budget_usd, Decimal)
    assert s.home == Path("/work")  # VDH_HOME unset -> SIMHOURS_WORKDIR
    assert s.simhours_git_remote == "https://git.example/remote"
    assert "abc-secret-value" not in repr(s)
    assert s.secret_values() == ["abc-secret-value"]


def test_defaults_are_safe():
    s = Settings()
    assert s.vdh_hmac_mode is HmacMode.ENFORCE  # official: reject unverified calls by default
    assert s.vdh_deliver_deadline_s == 60
    assert s.home == Path("var")


def test_budget_float_rejected():
    with pytest.raises(ValidationError):
        Settings(simhours_budget_usd=1.1)


def test_deadline_fraction_bounds(monkeypatch):
    monkeypatch.setenv("VDH_DEADLINE_FRACTION", "1.5")
    with pytest.raises(ValidationError):
        Settings()


@pytest.mark.parametrize("bad", ["", ".", "..", "a/b", "a\\b", "x\x00"])
def test_safe_segment_rejects_traversal(bad):
    with pytest.raises(ValueError):
        safe_segment(bad)


def test_product_db_path_rejects_traversal():
    with pytest.raises(ValueError):
        Settings().product_db_path("../../etc")


def test_redact_structure_and_patterns():
    secrets = ["registration-secret-xyz"]
    out = redact(
        {
            "authorization": "Bearer abcdefghijkl",
            "world": {"factory_token": "ft-123456", "mcp_url": "https://w"},
            "note": "key sk-ant-abcdefghijklmnop and registration-secret-xyz and v1=" + "a" * 64,
            "amount": Decimal("12.30"),
            "empty_token": "",
        },
        secrets,
    )
    assert out["authorization"] == REDACTED
    assert out["world"]["factory_token"] == REDACTED
    assert out["world"]["mcp_url"] == "https://w"
    assert "sk-ant" not in out["note"] and "registration-secret-xyz" not in out["note"]
    assert "v1=aaaa" not in out["note"]
    assert out["amount"] == "12.30"
    assert out["empty_token"] == ""


def test_json_logger_redacts_messages_and_extras():
    buf = io.StringIO()
    configure_logging("INFO", ["literal-secret-777"], stream=buf)
    log = logging.getLogger("t")
    log.info("got literal-secret-777", extra={"app_token": "tok-abcdef", "request_id": "r1"})
    try:
        raise RuntimeError("boom Bearer zzzzzzzzzzzz")
    except RuntimeError:
        log.exception("failed")
    lines = [json.loads(line) for line in buf.getvalue().splitlines()]
    assert lines[0]["msg"] == f"got {REDACTED}"
    assert lines[0]["app_token"] == REDACTED and lines[0]["request_id"] == "r1"
    assert "zzzzzzzzzzzz" not in lines[1]["exc"]
    assert "literal-secret-777" not in buf.getvalue()
    assert "literal-secret-777" in SECRETS.snapshot()
