"""Frozen shared Pydantic v2 data contracts for Kenari Electronics Planner (§11)."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal, Union

from pydantic import BaseModel, ConfigDict, Field


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


StationId = Literal["S1", "S2", "S3", "S4", "S5", "S6"]
SupplierId = Literal["KLTRADE", "PACIFIC-ASIA"]
FactType = Literal[
    "new_order",
    "order_change",
    "cancellation",
    "breakdown",
    "repair_update",
    "ecn",
    "supplier_delay",
    "quality_hold",
    "yield_drop",
    "other",
]
FactStatus = Literal["pending", "confirmed", "superseded", "rejected"]


class Message(BaseModel):
    run_id: str
    msg_id: str
    day: int
    sender: str
    channel: str
    text: str
    received_at: datetime = Field(default_factory=utc_now)
    text_hash: str = ""


class BreakdownFact(BaseModel):
    model_config = ConfigDict(extra="forbid")

    station: StationId
    start_day: int
    loss_min_per_day: dict[int, int] = Field(default_factory=dict)
    loss_range_days: tuple[float, float] | None = None
    retrospective: bool = False
    already_fixed: bool = False


class EcnFact(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ecn_id: str | None = None
    product: str
    effective_day: int | None = None
    remove_material: str
    add_material: str
    add_qty: float | None = None
    add_station: StationId | None = None
    inferred_fields: list[str] = Field(default_factory=list)


class SupplierDelayFact(BaseModel):
    model_config = ConfigDict(extra="forbid")

    supplier: SupplierId
    arrival_from: int
    arrival_to: int | None = None
    delay_days: int
    approximate: bool = False


class QualityHoldFact(BaseModel):
    model_config = ConfigDict(extra="forbid")

    material: str
    qty: int
    day: int
    replacement_promised: bool = False
    replacement_day: int | None = None


class YieldDropFact(BaseModel):
    model_config = ConfigDict(extra="forbid")

    station: StationId
    product: str | None = None
    scrap: float
    days: list[int] = Field(default_factory=list)


class OrderChangeFact(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: str
    new_qty: int | None = None
    new_due: int | None = None
    cancel: bool = False


class NewOrderFact(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: str | None = None
    product: str
    qty: int
    due: int
    rush: bool = False


class OtherFact(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: str
    category: str = "informational"


FactPayload = Union[
    NewOrderFact,
    OrderChangeFact,
    BreakdownFact,
    EcnFact,
    SupplierDelayFact,
    QualityHoldFact,
    YieldDropFact,
    OtherFact,
]


class ExtractedFactCandidate(BaseModel):
    """Strict schema expected from LLM extraction output before code validation."""

    model_config = ConfigDict(extra="forbid")

    type: FactType
    evidence: str
    confidence: float = Field(ge=0.0, le=1.0)
    uncertainty: str | None = None
    payload: FactPayload


class ExtractionEnvelope(BaseModel):
    """Top-level structured output envelope returned by the LLM."""

    model_config = ConfigDict(extra="forbid")

    facts: list[ExtractedFactCandidate] = Field(default_factory=list)
    hostile_detected: bool = False
    hostile_reason: str | None = None


class Fact(BaseModel):
    fact_id: str
    run_id: str
    source_msg_id: str
    day: int = 1
    type: FactType
    evidence: str
    status: FactStatus = "confirmed"
    confidence: float = Field(ge=0.0, le=1.0, default=1.0)
    uncertainty: str | None = None
    extractor_version: str = "1.0"
    prompt_version: str = "extract_v1"
    schema_version: str = "1.0"
    corrected_by: str | None = None
    reconciled_with: str | None = None
    superseded_by: str | None = None
    payload: FactPayload


class SecurityFlag(BaseModel):
    flag_id: str
    run_id: str
    msg_id: str
    day: int
    reason: str
    matched_pattern: str
    excerpt: str
    created_at: datetime = Field(default_factory=utc_now)


class PoEta(BaseModel):
    po_id: str
    material: str
    supplier: str
    qty: int
    ordered_day: int = 0
    promised_day: int
    estimated_day: int
    applied_delay_fact_ids: list[str] = Field(default_factory=list)
    risk_buffer_days: float = 0.0


class MaterialProjectionRow(BaseModel):
    material: str
    day: int
    opening: float
    receipts: float
    holds: float
    firm_demand: float
    forecast_demand: float
    closing: float
    demand_by_order: dict[str, float] = Field(default_factory=dict)


class Reason(BaseModel):
    target: str
    text: str
    fact_ids: list[str] = Field(default_factory=list)
    numbers: dict[str, Any] = Field(default_factory=dict)


class ApprovalItem(BaseModel):
    item_id: str
    kind: Literal[
        "expedite",
        "overtime",
        "ecn_unresolved",
        "high_penalty_risk",
        "low_confidence_fact",
        "large_purchase",
    ]
    cost_rm: float
    with_action: str
    without_action: str
    deadline: str


class Approval(BaseModel):
    draft_id: str
    item_id: str
    decision: Literal["approve", "reject"]
    actor: str
    at: datetime = Field(default_factory=utc_now)


class DraftDiff(BaseModel):
    prev_draft_id: str | None = None
    new_runs: list[dict[str, Any]] = Field(default_factory=list)
    removed_runs: list[dict[str, Any]] = Field(default_factory=list)
    changed_runs: list[dict[str, Any]] = Field(default_factory=list)
    overtime_changes: dict[str, dict[str, int]] = Field(default_factory=dict)
    purchase_changes: list[dict[str, Any]] = Field(default_factory=list)
    predicted_late_delta: int = 0
    predicted_cost_delta_rm: float = 0.0
    triggers: list[str] = Field(default_factory=list)


class SnapshotDiff(BaseModel):
    run_id: str
    day: int
    new_orders: list[dict[str, Any]] = Field(default_factory=list)
    changed_orders: list[dict[str, Any]] = Field(default_factory=list)
    completed_orders: list[str] = Field(default_factory=list)
    cancelled_orders: list[str] = Field(default_factory=list)
    new_pos: list[dict[str, Any]] = Field(default_factory=list)
    received_pos: list[dict[str, Any]] = Field(default_factory=list)
    station_changes: dict[str, dict[str, str]] = Field(default_factory=dict)
    stock_deltas: dict[str, float] = Field(default_factory=dict)


class PlanDraft(BaseModel):
    draft_id: str
    run_id: str
    day: int
    version: int
    input_revision: str
    payload: dict[str, Any]
    preview: dict[str, Any] | None = None
    predicted_kpis: dict[str, Any] = Field(default_factory=dict)
    reasons: list[Reason] = Field(default_factory=list)
    approvals_needed: list[ApprovalItem] = Field(default_factory=list)
    diff: DraftDiff | None = None
    timings_ms: dict[str, float] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)
    status: Literal["draft", "approved", "submitted", "superseded", "failed"] = "draft"
    ai_status: Literal["OK", "Degraded", "Fallback"] = "OK"


class Submission(BaseModel):
    run_id: str
    day: int
    draft_id: str
    payload_sha256: str
    sent_at: datetime = Field(default_factory=utc_now)
    response: dict[str, Any] | None = None
    status: Literal["sent", "accepted", "executed", "ambiguous", "failed"] = "sent"


class Trace(BaseModel):
    trace_id: str
    run_id: str
    day: int
    kind: str
    prompt_version: str | None = None
    model: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    duration_ms: float = 0.0
    validation: str = "ok"
    retries: int = 0
    fallback_used: bool = False
    error: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
