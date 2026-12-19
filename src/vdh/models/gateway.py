"""Metered model gateway client (Final 2: SIMHOURS_MODEL_* ; brief: optional `model_gateway` in submit_order).

What is known: the sandbox gives SIMHOURS_MODEL_OPENAI_BASE_URL, SIMHOURS_MODEL_ANTHROPIC_BASE_URL,
SIMHOURS_MODEL_API_KEY and SIMHOURS_BUDGET_USD. What is NOT known (docs/BLOCKERS.md GW-1): whether the
base URLs include `/v1`, which model ids are offered, and whether cost is reported per call.
Assumption (unverified): the SDK conventions — the OpenAI base URL ends in `/v1` and takes
`/chat/completions`; the Anthropic base URL takes `/v1/messages`.

Every call is metered to the `model_calls` ledger. Cost uses a price table only when one is configured
(VDH_MODEL_PRICES, USD per million tokens); otherwise cost_basis is "none" and no figure is invented.
The budget is enforced before each call: once spent + reserve would pass the stop fraction, calls are
refused (BudgetExceeded) and the caller must fall back (hand to a person); serving never depends on it.

OpenRouter (recognised by its address, as the OpenAI-compatible provider) is paid from a key with its own weekly limit,
so stricter rules always apply there: only models in the price table are called, no host may charge more than that table
(`provider.max_price`), the key's remaining limit is read before every attempt and must cover the dearest outcome of the
call, a timeout counts as paid in full, and an answer without a cost stops all further calls.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx

from vdh.ledger.writer import Ledger

log = logging.getLogger("vdh.models")
Provider = Literal["anthropic", "openai"]
MILLION = Decimal(1_000_000)


class GatewayError(Exception):
    pass


class GatewayUnavailable(GatewayError):
    """No usable address or key: no network call is made."""


class BudgetExceeded(GatewayError):
    pass


class Killed(GatewayError):
    """The kill switch is on: no model call is made. Live versions keep serving; their unknown facts go to a person."""


class _Retryable(GatewayError):
    """429, 5xx or a transport failure: tried again (bounded); never for 4xx or a malformed answer."""


class _Refused(GatewayError):
    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.status = status


MAX_PROMPT_BYTES = 100_000  # OpenRouter prices some models higher above 100,000 prompt tokens; a token is at least a byte
RETRY_STATUS = {429, 500, 502, 503, 504, 529}


@dataclass(frozen=True)
class GatewayConfig:
    api_key: str
    anthropic_base_url: str | None = None
    openai_base_url: str | None = None
    budget_usd: Decimal | None = None
    models: tuple[str, ...] = ()  # ids the order itself lists, if any

    def base(self, provider: Provider) -> str:
        url = self.anthropic_base_url if provider == "anthropic" else self.openai_base_url
        if not url:
            raise GatewayUnavailable(f"no {provider} base URL configured")
        url = url.rstrip("/")
        return url.removesuffix("/v1") if provider == "anthropic" else url  # /v1 is added per call

    def __repr__(self) -> str:  # never print the key
        return (f"GatewayConfig(anthropic={self.anthropic_base_url!r}, openai={self.openai_base_url!r}, "
                f"budget={self.budget_usd}, api_key=[REDACTED])")


def config_from_env(settings: Any) -> GatewayConfig | None:
    key = settings.simhours_model_api_key.get_secret_value() if settings.simhours_model_api_key else ""
    if not key:
        return None
    return GatewayConfig(api_key=key, anthropic_base_url=settings.simhours_model_anthropic_base_url,
                         openai_base_url=settings.simhours_model_openai_base_url,
                         budget_usd=settings.simhours_budget_usd)


def _leaves(v: Any, path: tuple[str, ...] = ()) -> list[tuple[tuple[str, ...], Any]]:
    if isinstance(v, dict):
        return [x for k, y in v.items() for x in _leaves(y, (*path, str(k).lower()))]
    if isinstance(v, list):
        return [x for y in v for x in _leaves(y, path)]
    return [(path, v)]


def field_names(gw: Any) -> list[str]:
    """The layout of a gateway description, without any value."""
    return sorted({".".join(p) for p, _ in _leaves(gw)})


def config_from_order(gw: Any) -> GatewayConfig | None:
    """submit_order's `model_gateway`. Its layout is not documented (GW-1), so it is read by what each field is
    called, flat or nested: addresses (http values) and keys, per provider when a provider is named beside them.
    An address with no provider name is taken as OpenAI-compatible. Without both an address and a key: None."""
    if not isinstance(gw, dict):
        return None
    leaves = _leaves(gw)
    urls, keys, budget = {}, {}, None
    models: list[str] = []
    for path, v in leaves:
        name, full = path[-1] if path else "", ".".join(path)
        who = next((p for p in ("anthropic", "openai") if p in full), None)
        if isinstance(v, str) and v.startswith(("http://", "https://")):
            urls.setdefault(who or ("anthropic" if "anthropic" in v.lower() else "openai"), v)
        elif isinstance(v, str) and v and (name in ("key", "token", "bearer") or name.endswith(("_key", "_token", "apikey"))):
            keys.setdefault(who, v)
        elif "budget" in full and isinstance(v, (int, float, str)) and not isinstance(v, bool):
            try:
                budget = budget if budget is not None else Decimal(str(v))
            except InvalidOperation:
                pass
        elif isinstance(v, str) and "model" in full and (name in ("id", "name", "model", "models") or "models" in path):
            models.append(v)
    shared = keys.get(None)
    usable = {p: u for p, u in urls.items() if keys.get(p) or shared}
    if not usable:
        return None
    key = shared or keys[next(iter(usable))]
    usable = {p: u for p, u in usable.items() if (keys.get(p) or shared) == key}  # one key per configuration
    return GatewayConfig(api_key=key, anthropic_base_url=usable.get("anthropic"), openai_base_url=usable.get("openai"),
                         budget_usd=budget, models=tuple(dict.fromkeys(models)))


# Which of the models a gateway OFFERS fits a role, best first. Nothing is called that the gateway did not list.
_FIT = {"builder": ("sonnet", "opus", r"gpt-\d(?!.*(mini|nano))", r"gemini.*pro", "."),
        "examiner": (r"gpt-\d(?!.*(mini|nano))", r"gemini.*pro", "opus", "sonnet", "."),
        "runtime": ("haiku", r"\bmini\b", "flash", "nano", "sonnet", ".")}
_NOT_CHAT = re.compile(r"embed|audio|image|tts|whisper|moderation|realtime|transcri|rerank", re.I)


def choose_model(offered: list[tuple[Provider, str]], role: str, avoid: str | None = None) -> tuple[Provider, str] | None:
    chat = [x for x in offered if not _NOT_CHAT.search(x[1])]
    chat = [x for x in chat if x[1] != avoid] or chat  # the examiner differs from the builder when it can
    for pattern in _FIT[role]:
        hits = sorted((x for x in chat if re.search(pattern, x[1], re.I)), key=lambda x: x[1])
        if hits:
            return hits[-1]
    return None


@dataclass(frozen=True)
class Reply:
    text: str
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal
    cost_basis: str
    call_id: str
    served_model: str | None = None  # the id the service says answered
    truncated: bool = False  # cut off at max_tokens: not a complete answer


@dataclass
class Meter:
    """Spend so far in this process, per run. Thread-safe; the ledger is the durable record."""

    spent: Decimal = Decimal("0")
    guard: Decimal = Decimal("0")  # spend assumed for calls with no known price; only ever used to stop early
    calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def add(self, cost: Decimal, tin: int = 0, tout: int = 0, guard: Decimal = Decimal("0")) -> None:
        with self._lock:
            self.spent += cost
            self.guard += guard
            self.calls += 1
            self.tokens_in += tin
            self.tokens_out += tout

    def snapshot(self) -> tuple[Decimal, int, int, int]:
        with self._lock:
            return self.spent, self.calls, self.tokens_in, self.tokens_out


class ModelGateway:
    def __init__(self, config: GatewayConfig | None, ledger: Ledger, *,
                 prices: dict[str, tuple[Decimal, Decimal]] | None = None, stop_fraction: Decimal = Decimal("0.9"),
                 reserve_usd: Decimal = Decimal("0.05"), timeout_s: float = 60.0, attempts: int = 3,
                 backoff_s: float = 1.0, transport: httpx.BaseTransport | None = None,
                 guard_price: tuple[Decimal, Decimal] | None = None, kill_file: Path | None = None,
                 require_price: bool = False) -> None:
        self.require_price = require_price
        self.guard_price, self.kill_file = guard_price, kill_file
        self.timeout_s = timeout_s
        self.attempts, self.backoff_s = attempts, backoff_s
        self.config = config
        self.ledger = ledger
        self.prices = prices or {}
        self.stop_fraction = stop_fraction
        self.reserve_usd = reserve_usd
        self.meter = Meter()
        self._http = httpx.Client(timeout=timeout_s, transport=transport)
        self.openrouter = urlsplit((config.openai_base_url if config else None) or "").hostname == "openrouter.ai"
        self._key_at_start: Decimal | None = None  # what the key had left before this gateway's first call
        self._unmeasured = False  # an answer came without its cost: the budget is no longer known

    @property
    def available(self) -> bool:
        return self.config is not None

    def _check_budget(self, worst: Decimal = Decimal("0")) -> None:
        if self.kill_file is not None and self.kill_file.exists():
            raise Killed(f"kill switch is on ({self.kill_file.name} exists); no model call made")
        b = self.config.budget_usd if self.config else None
        if b is not None and self.meter.spent + self.meter.guard + max(self.reserve_usd, worst) > b * self.stop_fraction:
            raise BudgetExceeded(f"spent {self.meter.spent} (plus {self.meter.guard} assumed for unpriced calls) of {b} "
                                 f"USD (stop at {self.stop_fraction:%})")

    def key_status(self) -> dict[str, Any]:
        """OpenRouter's own account of this key (free to ask). Raises when the key is refused."""
        if self.config is None:
            raise GatewayUnavailable("no model gateway configured")
        try:
            r = self._http.get(f"{self.config.base('openai')}/key", headers={"authorization": f"Bearer {self.config.api_key}"},
                               timeout=20)
            if r.status_code in (401, 403):
                raise GatewayUnavailable(f"gateway refused the key ({r.status_code})")
            d = r.json()["data"] if r.status_code == 200 else None
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
            raise GatewayError(f"key status not readable: {type(e).__name__}") from e
        if not isinstance(d, dict):
            raise GatewayError(f"key status not readable ({r.status_code})")
        return {k: d.get(k) for k in ("limit", "limit_remaining", "limit_reset", "usage", "usage_weekly")}  # never its label

    def _check_key(self, worst: Decimal) -> None:
        """The key's remaining limit must be known and must cover the dearest outcome of the next attempt."""
        if self._unmeasured:
            raise BudgetExceeded("an earlier answer came without its cost; no further calls until a person has checked the spend")
        try:
            left = Decimal(str(self.key_status()["limit_remaining"]))
            if not left.is_finite():
                raise InvalidOperation
        except GatewayUnavailable:
            raise
        except (GatewayError, InvalidOperation) as e:
            raise BudgetExceeded("the key's remaining limit is unknown; no model call made") from e
        if self._key_at_start is None:
            self._key_at_start = left + self.meter.spent + self.meter.guard
        left = min(left, self._key_at_start - self.meter.spent - self.meter.guard)  # the service's figure may lag behind
        if worst > left:
            raise BudgetExceeded(f"the call could cost {worst:.6f} USD and the key has {left:.6f} left")

    def _cost(self, model: str, tin: int, tout: int, reported: Any = None) -> tuple[Decimal, str]:
        if isinstance(reported, (int, float, str)) and not isinstance(reported, bool):
            try:
                return Decimal(str(reported)), "gateway_reported"
            except InvalidOperation:
                pass
        p = self.prices.get(model)
        if p is None:
            return Decimal("0"), "none"
        return (Decimal(tin) * p[0] + Decimal(tout) * p[1]) / MILLION, "price_table"

    def complete(self, *, provider: Provider, model: str, system: str, user: str, max_tokens: int = 1024,
                 stage_run_id: str | None = None, request_id: str | None = None,
                 sim_run_id: str | None = None, timeout_s: float | None = None, attempts: int | None = None) -> Reply:
        """`timeout_s`: default grows with max_tokens, since a long answer takes minutes to write."""
        timeout_s = timeout_s or max(self.timeout_s, max_tokens / 40)
        if self.config is None:
            raise GatewayUnavailable("no model gateway configured (SIMHOURS_MODEL_API_KEY unset, no model_gateway)")
        if self.require_price and model not in self.prices:
            raise BudgetExceeded(f"no known price for model {model}; not called (VDH_REQUIRE_PRICE)")
        self._check_budget()
        routed = self.openrouter and provider == "openai"
        worst = Decimal("0")
        if routed:
            if model not in self.prices:
                raise BudgetExceeded(f"no known price for model {model}; not called")
            size = len((system + user).encode())
            if size > MAX_PROMPT_BYTES:
                raise BudgetExceeded(f"the prompt has {size} bytes; above {MAX_PROMPT_BYTES} its price is not certain")
            pin, pout = self.prices[model]
            worst = (Decimal(size + 200) * pin + Decimal(max_tokens) * pout) / MILLION
        base = self.config.base(provider)
        if provider == "anthropic" and urlsplit(base).hostname == "openrouter.ai":
            raise GatewayUnavailable("use OpenRouter as the openai provider: its budget rules apply only there")
        if provider == "anthropic":
            url = f"{base}/v1/messages"
            headers = {"x-api-key": self.config.api_key, "anthropic-version": "2023-06-01"}
            body: dict[str, Any] = {"model": model, "max_tokens": max_tokens, "system": system,
                                    "messages": [{"role": "user", "content": user}]}
        else:
            url = f"{base}/chat/completions"
            headers = {"authorization": f"Bearer {self.config.api_key}"}
            body = {"model": model, "max_tokens": max_tokens,
                    "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
            if routed:  # the same model at another host is fine, a higher price is not
                body["provider"] = {"max_price": {"prompt": float(pin), "completion": float(pout)}}
        last: GatewayError | None = None
        tries = attempts or self.attempts
        for attempt in range(1, tries + 1):
            self._check_budget(worst)
            if routed:
                self._check_key(worst)
            try:
                while True:
                    try:
                        return self._attempt(url, headers, body, provider, model, stage_run_id, request_id, sim_run_id, timeout_s, worst)
                    except _Refused as e:  # two known differences between OpenAI-compatible services; each tried once
                        if "max_completion_tokens" in str(e) and "max_tokens" in body:
                            body["max_completion_tokens"] = body.pop("max_tokens")
                        elif (e.status == 404 and provider == "openai" and not base.endswith("/v1")
                              and "/v1/" not in url.removeprefix(base)):
                            url = f"{base}/v1/chat/completions"
                        else:
                            raise
            except _Retryable as e:
                last = GatewayError(str(e))
                if attempt < tries:
                    time.sleep(self.backoff_s * attempt)
        assert last is not None
        raise last

    def _attempt(self, url: str, headers: dict[str, str], body: dict[str, Any], provider: Provider, model: str,
                 stage_run_id: str | None, request_id: str | None, sim_run_id: str | None, timeout_s: float,
                 worst: Decimal = Decimal("0")) -> Reply:
        """One HTTP attempt, always metered (a failed attempt is a ledger row with ok=false)."""
        call_id = f"mc-{uuid.uuid4().hex[:16]}"
        t0 = time.monotonic()
        ok, text, tin, tout, reported = False, "", 0, 0, None
        served: str | None = None
        cut = False
        refused = False  # an HTTP error status: nothing was generated, nothing is charged
        try:
            r = self._http.post(url, headers=headers, json=body, timeout=timeout_s)
            refused = r.status_code >= 400
            if r.status_code in (401, 403):
                raise GatewayUnavailable(f"gateway refused the key ({r.status_code})")
            if r.status_code in RETRY_STATUS:
                raise _Retryable(f"gateway {r.status_code}")
            if r.status_code >= 400:
                raise _Refused(f"gateway {r.status_code}: {r.text[:200]}", r.status_code)
            data = r.json()
            usage = data.get("usage") or {}
            served = data["model"] if isinstance(data.get("model"), str) else None
            reported = next((usage[k] for k in ("cost_usd", "cost", "total_cost") if usage.get(k) is not None), None)
            stop = data.get("stop_reason") or (data.get("choices") or [{}])[0].get("finish_reason")
            cut = stop in ("max_tokens", "length")
            if cut:
                log.warning("model answer was cut off at its token limit", extra={"model": model})
            if provider == "anthropic":
                text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
                u = data.get("usage", {})
                tin, tout = int(u.get("input_tokens", 0)), int(u.get("output_tokens", 0))
            else:
                text = data["choices"][0]["message"]["content"] or ""
                u = data.get("usage", {})
                tin, tout = int(u.get("prompt_tokens", 0)), int(u.get("completion_tokens", 0))
            ok = True
        except (httpx.TimeoutException, httpx.TransportError) as e:
            raise _Retryable(f"gateway unreachable: {type(e).__name__}") from e
        except httpx.HTTPError as e:
            raise GatewayError(f"gateway error: {type(e).__name__}") from e
        except (KeyError, IndexError, TypeError, AttributeError, json.JSONDecodeError, ValueError) as e:
            raise GatewayError(f"unexpected gateway answer: {type(e).__name__}") from e
        finally:
            cost, basis = self._cost(model, tin, tout, reported)
            gp = self.guard_price if basis == "none" else None
            guard = (tin * gp[0] + tout * gp[1]) / MILLION if gp else Decimal("0")
            if worst and not refused and basis != "gateway_reported":  # a timeout may still be billed
                guard = max(worst - cost, Decimal("0"))
                self._unmeasured = self._unmeasured or ok
            self.meter.add(cost, tin, tout, guard)
            self.ledger.append("model_calls", {
                "id": call_id, "stage_run_id": stage_run_id, "request_id": request_id, "sim_run_id": sim_run_id,
                "model": model, "served_model": served, "provider": provider, "input_tokens": tin, "output_tokens": tout,
                "cost_usd": cost, "cost_basis": basis, "duration_ms": int((time.monotonic() - t0) * 1000), "ok": ok})
        return Reply(text, model, tin, tout, cost, basis, call_id, served, cut)

    def offered(self) -> list[tuple[Provider, str]]:
        """Models the order names, else the gateway's own lists. Empty when neither says."""
        if self.config is None:
            return []
        bases: list[Provider] = [p for p, u in (("anthropic", self.config.anthropic_base_url),
                                                ("openai", self.config.openai_base_url)) if u]  # type: ignore[misc]
        if self.config.models:
            return [("anthropic" if "anthropic" in bases and ("claude" in m.lower() or len(bases) == 1) else
                     "openai" if "openai" in bases else bases[0], m) for m in self.config.models]
        out: list[tuple[Provider, str]] = []
        for p in bases:
            try:
                out += [(p, m) for m in self.list_models(p) if not self.openrouter or m in self.prices]  # hundreds are listed
            except (GatewayError, httpx.HTTPError) as e:
                log.warning("no model list", extra={"provider": p, "error": str(e)[:200]})
        return out

    def list_models(self, provider: Provider) -> list[str]:
        """The provider-standard model list (Anthropic GET /v1/models, OpenAI GET /models). Used to check that
        configured model ids exist; a gateway that does not offer the endpoint raises GatewayError."""
        if self.config is None:
            raise GatewayUnavailable("no model gateway configured")
        base = self.config.base(provider)
        if provider == "anthropic":
            r = self._http.get(f"{base}/v1/models", headers={"x-api-key": self.config.api_key,
                                                             "anthropic-version": "2023-06-01"})
        else:
            auth = {"authorization": f"Bearer {self.config.api_key}"}
            r = self._http.get(f"{base}/models", headers=auth)
            if r.status_code == 404 and not base.endswith("/v1"):
                r = self._http.get(f"{base}/v1/models", headers=auth)
        if r.status_code in (401, 403):
            raise GatewayUnavailable(f"gateway refused the key ({r.status_code})")
        if r.status_code >= 400:
            raise GatewayError(f"model list not offered ({r.status_code})")
        try:
            return sorted(str(m["id"]) for m in r.json().get("data", []))
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            raise GatewayError("unexpected model list") from e


def gateway_from_settings(settings: Any, ledger: Ledger, cfg: GatewayConfig | None, **kw: Any) -> ModelGateway:
    """The one way to build a gateway outside tests: ceiling, prices and kill switch always apply."""
    if cfg is not None:
        top = settings.vdh_max_budget_usd
        cfg = replace(cfg, budget_usd=top if cfg.budget_usd is None else min(cfg.budget_usd, top))
    gp = json.loads(settings.vdh_guard_price)
    return ModelGateway(cfg, ledger, prices=parse_prices(settings.vdh_model_prices), guard_price=(Decimal(gp[0]), Decimal(gp[1])),
                        kill_file=settings.home / "KILL", require_price=settings.vdh_require_price, **kw)


def parse_prices(raw: str | None) -> dict[str, tuple[Decimal, Decimal]]:
    """VDH_MODEL_PRICES='{"model-id": ["in_usd_per_mtok", "out_usd_per_mtok"]}' (strings, never floats)."""
    if not raw:
        return {}
    out = {}
    for model, (pin, pout) in json.loads(raw).items():
        if isinstance(pin, float) or isinstance(pout, float):
            raise ValueError("prices must be strings")
        out[model] = (Decimal(pin), Decimal(pout))
    return out
