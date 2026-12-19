"""Ledger record schemas (plan J.2). Every record carries `schema` and `ts_wall`.

Money and cost fields are Decimal and serialise as strings. Floats are rejected for them.
Unknown fields are rejected (extra="forbid") so a typo cannot silently drop evidence.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, PlainSerializer


def _no_float(v: object) -> object:
    if isinstance(v, float):
        raise ValueError("money/cost values must be strings or Decimal, never float")
    return v


Money = Annotated[Decimal, BeforeValidator(_no_float), PlainSerializer(lambda d: str(d), return_type=str)]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)
    ts_wall: str = Field(default_factory=_now)


class StageRun(Record):
    schema_: Literal["stage_run.v1"] = Field("stage_run.v1", alias="schema")
    id: str
    product_id: str
    order_id: str
    sim_run_id: str | None
    stage: str
    attempt: int = 1
    harness: str
    model: str | None
    routing_rule: str | None = None
    reason: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: Money = Decimal("0")
    cost_basis: Literal["gateway_reported", "price_table", "none"] = "none"
    started: str
    ended: str
    duration_ms: int
    outcome: Literal["ok", "fail", "timeout", "killed"]
    issue: str | None = None
    commit: str | None = None
    model_call_ids: list[str] = []


class ModelCall(Record):
    schema_: Literal["model_call.v1"] = Field("model_call.v1", alias="schema")
    id: str
    stage_run_id: str | None = None
    request_id: str | None = None
    sim_run_id: str | None = None
    model: str
    served_model: str | None = None  # the id the service says answered; None when it says nothing
    provider: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cost_usd: Money = Decimal("0")
    cost_basis: Literal["gateway_reported", "price_table", "none"] = "none"
    duration_ms: int = 0
    ok: bool


class QA(Record):
    schema_: Literal["qa.v1"] = Field("qa.v1", alias="schema")
    qid: str
    order_id: str
    sim_run_id: str | None = None
    persona_id: str
    purpose: str
    question: str = Field(max_length=500)  # brief: question up to 500 characters
    answer: str
    virtual_now: str | None = None
    asked_at: str
    informs: list[str] = []
    requirement: int | None = None  # inferred Sim Hours requirement number (pipeline/halden.py TOPICS)
    disclosed: bool | None = None  # the reply stated what the question targeted (not merely asked)


class Delivery(Record):
    schema_: Literal["delivery.v1"] = Field("delivery.v1", alias="schema")
    sim_run_id: str | None
    product_id: str
    request_id: str
    kind: str
    business_id: str | None = None
    virtual_now: str | None = None
    received_at: str
    answered_at: str
    latency_ms: int
    status: Literal["handled", "deferred", "rejected"]
    served_by_version: str
    served_by_commit: str
    duplicate_of: str | None = None
    rule_ids: list[str] = []
    actions: list[str] = []
    summary: str = ""


class Release(Record):
    schema_: Literal["release.v1"] = Field("release.v1", alias="schema")
    product_id: str
    version: str
    commit: str
    order_id: str
    kind: Literal["new", "change"]
    sim_run_id: str | None
    gate_id: str
    pushed_remote: str
    pushed_verified: bool
    time: str
    reported: Literal["mark_build_complete", "report_change_live"] | None = None
    reported_at: str | None = None
    client_name: str | None = None
    mold_version: int | None = None
    mold_sha256: str | None = None
    commit_author: str | None = None  # who wrote the commit
    pushed_as: str | None = None  # what authenticated the push; a different thing from the author


class Switch(Record):
    schema_: Literal["switch.v1"] = Field("switch.v1", alias="schema")
    product_id: str
    sim_run_id: str | None
    from_version: str | None
    to_version: str
    to_commit: str
    order_id: str | None = None
    switched_at: str


class RoutingChange(Record):
    schema_: Literal["routing_change.v1"] = Field("routing_change.v1", alias="schema")
    id: str
    stage: str
    from_: str = Field(alias="from")
    to: str
    reason: str
    before_stage_runs: list[str] = []
    after_stage_runs: list[str] = []
    decided_at: str | None = None
    recorded_at: str | None = None  # later than decided_at when the decision was written down afterwards
    decision_source: str | None = None  # the file in which the decision was made
    level: str | None = None  # how the effect was measured: scored runs (L4) or an offline replay (L0)
    effect: dict[str, dict[str, str]] = {}  # measure -> {"before": ..., "after": ...}
    evidence: list[str] = []
    limits: str | None = None  # what the comparison does not show


class GateDecision(Record):
    schema_: Literal["gate_decision.v1"] = Field("gate_decision.v1", alias="schema")
    gate_id: str
    product_id: str
    version: str
    commit: str
    sim_run_id: str | None
    passed: bool
    reasons: list[str] = []
    rules: list[str] = []
    uncovered_rules: list[str] = []
    checks_run: int = 0
    checks_failed: list[str] = []
    examiner_model: str | None = None
    builder_model: str | None = None
    checks_in_product: list[str] = []  # files of the commit that hold the checks: always refused
    builder_session: str | None = None  # the sandboxed session (builder_sessions) that left exactly this app; null: none did


class BuilderSession(Record):
    schema_: Literal["builder_session.v1"] = Field("builder_session.v1", alias="schema")
    id: str
    product_id: str
    command: str
    network: bool
    started: str
    ended: str
    exit_code: int
    app_sha256: str
    check_files: int
    readable_inside: list[str]
    readable_outside: int


# kind -> (file stem, model). One JSONL file per kind under ledger/.
KINDS: dict[str, type[Record]] = {
    "stage_runs": StageRun,
    "model_calls": ModelCall,
    "deliveries": Delivery,
    "releases": Release,
    "switches": Switch,
    "routing_changes": RoutingChange,
    "conversations": QA,
    "gate_decisions": GateDecision,
    "builder_sessions": BuilderSession,
}
