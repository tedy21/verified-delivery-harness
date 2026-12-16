"""Harness configuration, read only from environment variables (and an optional .env file).

Sim Hours sandbox names (Final 2 brief) are used as-is: PORT, SIMHOURS_MODEL_OPENAI_BASE_URL,
SIMHOURS_MODEL_ANTHROPIC_BASE_URL, SIMHOURS_MODEL_API_KEY, SIMHOURS_BUDGET_USD,
SIMHOURS_GIT_REMOTE, SIMHOURS_WORKDIR. Harness-specific settings use the VDH_ prefix.
Nothing here has a hard-coded secret or client-specific value.
"""

from __future__ import annotations

from decimal import Decimal
from enum import Enum
from pathlib import Path

from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class HmacMode(str, Enum):
    ENFORCE = "enforce"  # default: reject calls that fail Standard Webhooks verification
    LOG = "log"  # diagnostic only: record failures but serve the call; never for a scored run


class RepeatPolicy(str, Enum):
    """How a verified request with an already-seen webhook-id is answered (BLOCKERS AUTH-1)."""

    REPLAY = "replay"  # default: the stored first response; never re-processed
    REJECT = "reject"  # the tutor's literal wording: 409 for any repeated id


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- Sim Hours names (Final 2) ---
    port: int = Field(8080, validation_alias=AliasChoices("PORT"))
    simhours_model_openai_base_url: str | None = None
    simhours_model_anthropic_base_url: str | None = None
    simhours_model_api_key: SecretStr | None = None
    simhours_budget_usd: Decimal | None = None
    simhours_git_remote: str | None = None
    simhours_workdir: Path | None = None

    # --- Harness settings ---
    vdh_home: Path | None = None  # defaults to SIMHOURS_WORKDIR, else ./var
    vdh_registration_secret: SecretStr | None = Field(  # whsec_<base64>, shown once by Sim Hours
        default=None, validation_alias=AliasChoices("VDH_REGISTRATION_SECRET", "SIMHOURS_SIGNING_SECRET"))
    # Outbound secret of the run (whsec_...): verifies approval.decided / refund.settled that the run
    # sends to the app's webhook_url. Shown on the run page; never logged.
    vdh_app_webhook_secret: SecretStr | None = None
    vdh_public_url: str | None = None
    # Relay transport (no public URL): the shown-once swrelay.v1.… key and the relay MCP URL.
    vdh_relay_key: SecretStr | None = Field(default=None, validation_alias=AliasChoices("VDH_RELAY_KEY", "SIMHOURS_RELAY_KEY"))
    vdh_relay_url: str = "https://simhours.10academy.org/api/mcp/relay"
    vdh_relay_pollers: int = 2
    # Contract guide: during Check contract world.mcp_url is synthetic; only https worlds are built
    # against. Mock tests set this to allow their local http world.
    vdh_allow_http_world: bool = False  # https://<tunnel>; the app webhook URL is built from it
    vdh_hmac_mode: HmacMode = HmacMode.ENFORCE
    vdh_repeat_webhook: RepeatPolicy = RepeatPolicy.REPLAY
    vdh_deliver_deadline_s: int = 60  # brief: 60 s unless the scenario says otherwise
    vdh_deadline_fraction: Decimal = Decimal("0.75")
    vdh_checks_dir: Path | None = None  # examiner-only; never handed to builders
    vdh_log_level: str = "INFO"
    vdh_repo_url: str | None = None  # reported by describe; the public harness repository
    vdh_host: str = "127.0.0.1"  # bind address for `vdh serve`

    @field_validator("simhours_budget_usd", mode="before")
    @classmethod
    def _budget_not_float(cls, v: object) -> object:
        # Money is parsed from its string form, never through float.
        if isinstance(v, float):
            raise ValueError("budget must be given as a string, not a float")
        return v

    @field_validator("vdh_deadline_fraction")
    @classmethod
    def _fraction_range(cls, v: Decimal) -> Decimal:
        if not (Decimal("0") < v < Decimal("1")):
            raise ValueError("deadline fraction must be between 0 and 1")
        return v

    @property
    def home(self) -> Path:
        if self.vdh_home is not None:
            return self.vdh_home
        if self.simhours_workdir is not None:
            return self.simhours_workdir
        return Path("var")

    @property
    def ledger_dir(self) -> Path:
        return self.home / "ledger"

    @property
    def harness_db_path(self) -> Path:
        return self.home / "harness.db"

    def product_db_path(self, product_id: str) -> Path:
        return self.home / "products" / safe_segment(product_id) / "state.db"

    def secret_values(self) -> list[str]:
        """Every secret value currently configured, for the log redactor."""
        out = []
        for s in (self.simhours_model_api_key, self.vdh_registration_secret, self.vdh_app_webhook_secret,
                  self.vdh_relay_key):
            if s is not None and s.get_secret_value():
                out.append(s.get_secret_value())
        return out


def safe_segment(value: str) -> str:
    """Reject ids that could escape a directory when used as a path segment."""
    if not value or value in {".", ".."} or "/" in value or "\\" in value or "\x00" in value:
        raise ValueError(f"unsafe path segment: {value!r}")
    return value


def load_settings(**overrides: object) -> Settings:
    return Settings(**overrides)  # type: ignore[arg-type]
