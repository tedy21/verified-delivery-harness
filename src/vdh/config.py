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
from urllib.parse import urlsplit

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
    vdh_require_builder_session: bool = False  # true: the operator gate refuses an app no sandboxed `vdh builder` session made
    vdh_log_level: str = "INFO"
    vdh_repo_url: str | None = None  # reported by describe; the public harness repository
    vdh_host: str = "127.0.0.1"  # bind address for `vdh serve`

    # --- Generic pipeline (Option A). Model ids are not guessed: unset -> the order fails with a clear note. ---
    vdh_pipeline: str = "generic"  # generic (default) | operator (hand-written app) | halden (the Wednesday reference app, regression fixture)
    vdh_builder_provider: str = "anthropic"
    vdh_builder_model: str | None = None
    vdh_examiner_provider: str = "openai"  # a different family from the builder where the gateway offers one
    vdh_examiner_model: str | None = None
    vdh_runtime_provider: str = "anthropic"
    vdh_runtime_model: str | None = None
    vdh_max_budget_usd: Decimal = Decimal("3")  # ceiling per run; a smaller budget in the order or sandbox wins
    vdh_model_interview: bool = False  # keep off: failed both offline tests (checks/interview)
    vdh_prepared_questions: Path | None = None  # operator pipeline: ask these on a new order, no model (pipeline/prepared.py)
    vdh_interview_budget_usd: Decimal = Decimal("0.05")  # most one process spends on such interviews
    vdh_keep_run_secrets: bool = False  # keep an open run's tokens in <home>/run_secrets (0600) across a restart
    vdh_relay_stop_after_run: bool = True  # `vdh relay` ends when the run it served is over (token expired or refused)
    vdh_model_wait_s: int = 0  # how long a new order waits for model access, rereading the settings, before it fails
    vdh_require_price: bool = False  # true: a model with no price in VDH_MODEL_PRICES is never called
    vdh_guard_price: str = '["5", "25"]'  # USD per Mtok assumed for models with no known price: only to stop in time
    vdh_model_prices: str | None = None  # JSON: {"model": ["usd_in_per_mtok", "usd_out_per_mtok"]}
    vdh_git_remote_mode: str = "single"  # single | base (docs/BLOCKERS.md D17)

    # --- GitHub App for product repositories (release/github_app.py). Off by default; SIMHOURS_GIT_REMOTE wins. ---
    vdh_github_app_enabled: bool = False
    vdh_github_org: str | None = None
    vdh_github_app_client_id: str | None = None
    vdh_github_installation_id: str | None = None
    vdh_github_private_key_path: Path | None = None  # the key stays in a file (mode 600) outside the repository
    vdh_github_repo_private: bool = True  # visibility of the repositories it creates
    vdh_github_issues_mirror: bool = False  # copy issues/*.md to GitHub Issues after a release; never blocks one

    @field_validator("simhours_budget_usd", "vdh_max_budget_usd", "vdh_interview_budget_usd", mode="before")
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
        password = urlsplit(self.simhours_git_remote or "").password
        return out + ([password] if password else [])


def safe_segment(value: str) -> str:
    """Reject ids that could escape a directory when used as a path segment."""
    if not value or value in {".", ".."} or "/" in value or "\\" in value or "\x00" in value:
        raise ValueError(f"unsafe path segment: {value!r}")
    return value


def load_settings(**overrides: object) -> Settings:
    return Settings(**overrides)  # type: ignore[arg-type]
