"""Read models only: emitted envelopes and labelled canonical receipt projections."""
from datetime import datetime
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field
from app.core.event_contracts import EventEnvelope


class TimelineModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RunSnapshot(TimelineModel):
    id: str
    user_id: str
    conversation_id: str
    diagnostic_correlation_id: str | None
    origin_request_id: str | None
    origin_instance_id: str | None
    status: Literal["queued", "running", "completed", "failed", "stopped", "interrupted"]
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    provider: str | None
    model: str | None
    error_code: str | None


class SourceInfo(TimelineModel):
    state: Literal["available", "partial", "missing", "unavailable"] = "available"
    truncated: bool = False
    records_read: int = Field(default=0, ge=0)
    invalid_records: int = Field(default=0, ge=0)
    legacy_records: int = Field(default=0, ge=0)
    bytes_read: int = Field(default=0, ge=0)
    files_read: int = Field(default=0, ge=0)


class TimelineEntry(TimelineModel):
    id: str
    kind: Literal["event", "usage_receipt"]
    sources: list[Literal["activity", "ai_usage", "jsonl"]]
    link: Literal["direct_run", "operation_root"]
    event: EventEnvelope
    ordering_evidence: list[Literal["parent_event_id", "local_sequence"]] = Field(default_factory=list)


Reason = Literal["best_effort", "run_active", "origin_unknown", "ambiguous_root", "source_unavailable",
                 "read_limit", "invalid_records", "legacy_records", "missing_parent", "event_conflict", "parent_cycle"]


class Completeness(TimelineModel):
    state: Literal["unknown", "partial"]
    confirmed_event_loss: bool | None = None
    reasons: list[Reason]


class TimelineResponse(TimelineModel):
    run: RunSnapshot
    entries: list[TimelineEntry]
    sources: dict[Literal["activity", "ai_usage", "jsonl"], SourceInfo]
    completeness: Completeness
    snapshot_at: datetime
    view_id: str
    next_cursor: str | None
    has_more: bool
    causal_order: bool
