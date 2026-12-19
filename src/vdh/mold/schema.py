"""The mold: the versioned description a product is built from (brief: "what it does, its rules, the
services it uses, the decisions taken and why, and how success is measured").

Generic by construction (plan A.2): nothing here knows about refunds, tickets or any client. A mold
is data produced by discovery; the harness only knows these shapes.

Rubric hooks (Final 3, Discovery and molds, 5/5: "every default marked and each decision carrying its
reason"): every decision-bearing element is a `Decided` — it cites the question ids (qids) that
established it, or is marked `default: true` with `default_reason`, and always carries `reason`.
The validator (validator.py) checks the qids against the logged conversations.

Money values are Decimal strings. Floats are refused at parse time, so a mold can never carry a
binary-rounded amount.
"""

from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from vdh.mold.program import Program

SCHEMA_VERSION = "mold.v1"
_ID = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$")

ParamType = Literal["money", "decimal", "percent", "int", "bool", "string", "date", "datetime", "list"]
RuleKind = Literal[
    "threshold",  # a limit that changes the outcome above/below it (e.g. needs approval)
    "window",  # a period counted in days or time
    "fee",  # a fixed amount added or deducted
    "percentage",  # a proportional adjustment
    "cap",  # an upper bound on an amount
    "guard",  # a condition that forbids an action
    "formula",  # an arithmetic rule
    "handoff",  # what goes to a person
    "identification",  # what must be known before acting
    "reply",  # how answers are written
    "operational",  # retries, idempotency, channels, test mode
    "success",  # how success is measured
    "other",
]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Decided(Strict):
    """Anything that was decided: it cites its source, or is a marked default, and has a reason."""

    source_qids: list[str] = Field(default_factory=list)
    default: bool = False
    default_reason: str | None = None
    reason: str = Field(min_length=1)

    @model_validator(mode="after")
    def _sourced_or_marked_default(self) -> "Decided":
        if self.default:
            if not self.default_reason or not self.default_reason.strip():
                raise ValueError("a default must say why it was chosen (default_reason)")
            if self.source_qids:
                raise ValueError("a default cites no qids; if someone answered, it is not a default")
        elif not self.source_qids:
            raise ValueError("not a default, so it must cite the qids that established it")
        return self


class Param(Strict):
    type: ParamType
    value: Any
    unit: str | None = None

    @field_validator("value", mode="before")
    @classmethod
    def _no_float(cls, v: Any) -> Any:
        if isinstance(v, float):
            raise ValueError("numbers are written as strings in a mold (no floats)")
        return v

    @model_validator(mode="after")
    def _value_matches_type(self) -> "Param":
        t, v = self.type, self.value
        if t in ("money", "decimal", "percent"):
            if not isinstance(v, str):
                raise ValueError(f"{t} must be a decimal string")
            try:
                d = Decimal(v)
            except InvalidOperation:
                raise ValueError(f"{t} value {v!r} is not a decimal") from None
            if not d.is_finite():
                raise ValueError(f"{t} value must be finite")
            if t == "money" and d.as_tuple().exponent < -2:  # type: ignore[operator]
                raise ValueError("money has at most 2 decimal places")
        elif t == "int":
            if isinstance(v, bool) or not isinstance(v, int):
                raise ValueError("int must be an integer")
        elif t == "bool":
            if not isinstance(v, bool):
                raise ValueError("bool must be true or false")
        elif t in ("string", "date", "datetime"):
            if not isinstance(v, str):
                raise ValueError(f"{t} must be a string")
            if t == "date":
                datetime.strptime(v, "%Y-%m-%d")
            if t == "datetime":
                datetime.fromisoformat(v.replace("Z", "+00:00"))
        elif t == "list":
            if not isinstance(v, list):
                raise ValueError("list must be a list")
        return self

    def decimal(self) -> Decimal:
        if self.type not in ("money", "decimal", "percent"):
            raise TypeError(f"{self.type} param has no decimal value")
        return Decimal(self.value)


class Rule(Decided):
    id: str
    kind: RuleKind
    text: str = Field(min_length=1)
    params: dict[str, Param] = Field(default_factory=dict)
    applies_to: list[str] = Field(default_factory=list)  # delivery kinds; empty = all
    effective_from: str | None = None  # virtual time from which the rule holds (change orders)
    supersedes: str | None = None  # id of the rule this one replaces
    checks: list[str] = Field(default_factory=list)  # filled by the examiner, never by the builder

    @field_validator("id")
    @classmethod
    def _id_shape(cls, v: str) -> str:
        if not _ID.match(v):
            raise ValueError(f"rule id {v!r} must be a short identifier")
        return v

    @field_validator("effective_from")
    @classmethod
    def _iso(cls, v: str | None) -> str | None:
        if v is not None:
            datetime.fromisoformat(v.replace("Z", "+00:00"))
        return v


class DeliveryKind(Decided):
    kind: str  # e.g. a kind the world sends to `deliver`; never assumed, learnt from discovery/brief
    handler: str  # name of the app handler that serves it
    business_id: str | None = None  # dotted path into the payload; None = the SDK's marked content-hash default


class ServiceUse(Decided):
    tool: str  # a tool name exactly as the world's tools/list gives it
    purpose: str
    writes: bool = False
    amount_field: str | None = None  # set only for tools that move money


class Rounding(Decided):
    mode: Literal["ROUND_HALF_UP", "ROUND_HALF_EVEN", "ROUND_DOWN", "ROUND_UP"] = "ROUND_HALF_UP"
    places: int = 2


class Success(Decided):
    metric: str
    target: str


class Mold(Strict):
    schema_: Literal["mold.v1"] = Field(SCHEMA_VERSION, alias="schema")
    product_id: str
    version: int = Field(ge=1)
    parent_sha256: str | None = None  # hash of version-1; None only for version 1
    order_id: str  # the order (new or change) that produced this version
    client_name: str
    request_text: str
    summary: str  # what the product does
    conversation_files: list[str]  # the logged Q/A this version was derived from
    rules: list[Rule] = Field(default_factory=list)
    deliveries: list[DeliveryKind] = Field(default_factory=list)
    services: list[ServiceUse] = Field(default_factory=list)
    rounding: Rounding | None = None
    success: list[Success] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)  # gaps we would ask the client to confirm
    # The generic decision program (Option A). None for the hand-written Halden reference app; left out of
    # serialisation when None so earlier molds keep their hashes.
    program: Program | None = None

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    @model_validator(mode="after")
    def _structure(self) -> "Mold":
        if (self.version == 1) != (self.parent_sha256 is None):
            raise ValueError("version 1 has no parent; every later version names its parent's hash")
        ids = [r.id for r in self.rules]
        dup = {i for i in ids if ids.count(i) > 1}
        if dup:
            raise ValueError(f"duplicate rule ids: {sorted(dup)}")
        known = set(ids)
        for r in self.rules:
            if r.supersedes is not None and r.supersedes not in known:
                raise ValueError(f"rule {r.id} supersedes unknown rule {r.supersedes}")
        kinds = [d.kind for d in self.deliveries]
        if len(kinds) != len(set(kinds)):
            raise ValueError("a delivery kind is listed twice")
        for r in self.rules:
            missing = [k for k in r.applies_to if k not in kinds]
            if missing:
                raise ValueError(f"rule {r.id} applies to delivery kinds with no handler: {missing}")
        if not self.conversation_files:
            raise ValueError("a mold must name the conversation it follows from")
        return self

    def decided_items(self) -> list[tuple[str, Decided]]:
        """Every decision in the mold with a stable path, for the validator and the report."""
        out: list[tuple[str, Decided]] = [(f"rules.{r.id}", r) for r in self.rules]
        out += [(f"deliveries.{d.kind}", d) for d in self.deliveries]
        out += [(f"services.{s.tool}", s) for s in self.services]
        out += [(f"success.{s.metric}", s) for s in self.success]
        if self.rounding is not None:
            out.append(("rounding", self.rounding))
        return out
