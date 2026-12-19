"""Structured JSON logging with a secret redactor.

Redaction happens in the formatter, so every handler gets redacted output. Three layers:
1. exact configured secret values (registration secret, model key, world tokens registered at runtime);
2. values under sensitive key names in structured fields (token, secret, authorization, api_key, ...);
3. regex patterns for common credential shapes (Bearer ..., sk-..., ghp_..., PEM blocks, HMAC v1=...).
"""

from __future__ import annotations

import json
import logging
import re
import sys
import threading
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

REDACTED = "[REDACTED]"

_SENSITIVE_KEY = re.compile(
    r"(token|secret|password|passwd|authorization|api[_-]?key|private[_-]?key|signature|cookie|credential)",
    re.IGNORECASE,
)
_PATTERNS = [
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}"),
    # classic 40-character tokens and the stateless form ghs_<app id>_<jwt>, which contains "_", "-" and "."
    re.compile(r"(?<![A-Za-z0-9])gh[pousr]_[A-Za-z0-9._-]{20,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),  # any signed JWT
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\bv1=[0-9a-fA-F]{32,}"),
]
_MIN_SECRET_LEN = 6  # shorter values would redact ordinary words


class SecretRegistry:
    """Process-wide set of literal secret values to scrub (thread-safe)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._values: set[str] = set()

    def add(self, value: str | None) -> None:
        if value and len(value) >= _MIN_SECRET_LEN:
            with self._lock:
                self._values.add(value)

    def snapshot(self) -> list[str]:
        with self._lock:
            return sorted(self._values, key=len, reverse=True)  # longest first


SECRETS = SecretRegistry()


def redact_text(text: str, secrets: list[str] | None = None) -> str:
    for s in secrets if secrets is not None else SECRETS.snapshot():
        text = text.replace(s, REDACTED)
    for p in _PATTERNS:
        text = p.sub(REDACTED, text)
    return text


def redact(value: Any, secrets: list[str] | None = None, _key: str | None = None) -> Any:
    """Recursively redact a structure. Values under sensitive key names are replaced whole."""
    if secrets is None:
        secrets = SECRETS.snapshot()
    if _key is not None and _SENSITIVE_KEY.search(_key) and value not in (None, "", [], {}):
        return REDACTED
    if isinstance(value, dict):
        return {k: redact(v, secrets, str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v, secrets) for v in value]
    if isinstance(value, str):
        return redact_text(value, secrets)
    if isinstance(value, Decimal):
        return str(value)
    return value


_STD_ATTRS = set(vars(logging.LogRecord("", 0, "", 0, "", None, None))) | {"message", "asctime"}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        secrets = SECRETS.snapshot()
        out: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for k, v in record.__dict__.items():
            if k not in _STD_ATTRS and not k.startswith("_"):
                out[k] = v
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        return json.dumps(redact(out, secrets), default=str, ensure_ascii=False)


def configure_logging(level: str = "INFO", extra_secrets: list[str] | None = None, stream: Any = None) -> None:
    for s in extra_secrets or []:
        SECRETS.add(s)
    handler = logging.StreamHandler(stream or sys.stderr)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level.upper())
