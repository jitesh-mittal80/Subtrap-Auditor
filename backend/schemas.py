"""Request / response models for the SubTrap Auditor HTTP + WebSocket API.

UI-facing serializers intentionally exclude runtime debug internals (retry counts,
LLM call metadata, internal worker state). They DO carry clean provenance: the
selected/executed ``engine`` and, for LLM runs, the ``model_used``.
"""
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

from src.state import ACTION_TYPES, ActionType

ModelId = Field(default=None, pattern=r"^[A-Za-z0-9._\-]{1,64}$", description="Gemini model id override.")
AuditStatus = Literal["running", "paused_for_approval", "completed", "error"]
EngineChoice = Literal["python", "llm"]


class ConfigOut(BaseModel):
    """Public server configuration (never includes secrets or the API key itself)."""

    has_server_key: bool
    default_model: str
    models: list[str]
    action_types: list[str]
    max_repair_attempts: int
    input_budget_chars: int
    gemini_enabled: bool
    engines: list[str]
    ruleset_version: str
    schema_version: str


class AuditRequest(BaseModel):
    """Start a new audit.

    ``engine`` selects the audit engine explicitly: ``"python"`` runs the fully
    deterministic rule/DOM pipeline (no Gemini calls, works while Gemini AI is
    disabled); ``"llm"`` runs the Gemini-assisted pipeline. ``force_rerun``
    bypasses the content-hash result cache.
    """

    text: str = Field(min_length=1, max_length=200_000, description="Raw policy text or HTML.")
    engine: EngineChoice = Field(default="llm", description="Audit engine: python (deterministic) or llm (Gemini-assisted).")
    model: Optional[str] = ModelId
    force_rerun: bool = Field(default=False, description="Ignore the content-hash cache and re-execute the audit.")

    @field_validator("text")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("text must not be blank")
        return v


class ApproveRequest(BaseModel):
    """Human decision resuming the paused graph."""

    selected_ids: list[str] = Field(default_factory=list, max_length=50)
    action_type: Optional[ActionType] = None
    sender_name: str = Field(default="", max_length=120)
    company_name: str = Field(default="", max_length=120)
    cancelled: bool = False
    model: Optional[str] = ModelId

    @model_validator(mode="after")
    def _require_choice_unless_cancelled(self) -> "ApproveRequest":
        if not self.cancelled and (not self.selected_ids or self.action_type is None):
            raise ValueError("selected_ids and action_type are required unless cancelled=true")
        return self


class AuditSnapshot(BaseModel):
    """Everything the UI needs to render a thread (live, cached, or after a refresh).

    Carries engine provenance (``engine``; ``model_used`` for LLM runs and
    ``cached`` for cache-served reports) but no runtime diagnostics.
    ``full_input_text`` is the raw audit input text stored per run so history
    can restore it when the user reopens a past audit.
    """

    thread_id: str
    status: AuditStatus
    engine: EngineChoice = "llm"
    is_html: bool = False
    error: Optional[str] = None
    retry_count: int = Field(default=0, description="Citation-repair passes consumed (graph state; not rendered as a runtime widget).")
    friction_score: Optional[int] = None
    risk_grade: Optional[str] = None
    severity_breakdown: dict[str, int] = Field(default_factory=dict)
    category_breakdown: dict[str, int] = Field(default_factory=dict)
    audit_plan: list[dict[str, Any]] = Field(default_factory=list)
    dom_signals: dict[str, Any] = Field(default_factory=dict)
    verified_findings: list[dict[str, Any]] = Field(default_factory=list)
    rejected_findings: list[dict[str, Any]] = Field(default_factory=list)
    rejection_log: list[dict[str, Any]] = Field(default_factory=list)
    repaired_findings: list[dict[str, Any]] = Field(default_factory=list)
    dropped_findings: list[dict[str, Any]] = Field(default_factory=list)
    approval: Optional[dict[str, Any]] = None
    drafted_notice: Optional[dict[str, Any]] = None
    pending_approval: Optional[dict[str, Any]] = None
    next_nodes: list[str] = Field(default_factory=list, description="Graph nodes still to run (non-empty while paused/stranded).")
    trace: list[dict[str, Any]] = Field(default_factory=list)
    model_used: Optional[str] = None
    cached: bool = Field(default=False, description="True when this report was served from the content-hash cache.")
    full_input_text: Optional[str] = Field(default=None, description="Raw input text submitted for this audit run; restored when reopening a history entry.")


class ApproveResponse(BaseModel):
    """Result of resuming the graph."""

    status: AuditStatus
    engine: EngineChoice = "llm"
    notice: Optional[dict[str, Any]] = None
    snapshot: AuditSnapshot


class AuditHistoryItem(BaseModel):
    """One row of the authenticated user's audit history."""

    thread_id: str
    title: str
    engine: EngineChoice = "llm"
    status: AuditStatus
    friction_score: Optional[int] = None
    risk_grade: Optional[str] = None
    model_used: Optional[str] = None
    from_cache: bool = False
    created_at: str
    updated_at: str
    severity_breakdown: dict[str, int] = Field(default_factory=dict)
    category_breakdown: dict[str, int] = Field(default_factory=dict)
    full_input_text: Optional[str] = Field(default=None, description="Raw input text stored at audit creation; restored on history selection.")


class AuditHistoryResponse(BaseModel):
    """Paginated history payload."""

    items: list[AuditHistoryItem]
    total: int
    limit: int
    offset: int


class AuditDetailResponse(BaseModel):
    """History entry plus its full persisted report."""

    item: AuditHistoryItem
    snapshot: Optional[AuditSnapshot] = None


class GeminiToggleRequest(BaseModel):
    """Enable / disable Gemini-powered functionality (server-side runtime setting)."""

    enabled: bool
