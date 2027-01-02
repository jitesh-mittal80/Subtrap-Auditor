"""Pydantic schemas and the LangGraph ``AuditState`` for SubTrap Auditor.

Everything that crosses a node boundary or is persisted by the SQLite
checkpointer is stored as plain ``dict`` / ``list`` / ``str`` / ``int`` / ``float``
values (via ``model_dump``) so checkpoints stay JSON/msgpack friendly.
"""
import operator
from typing import Annotated, Any, Literal, Optional, TypedDict

from pydantic import BaseModel, Field

# --------------------------------------------------------------------------- #
# Taxonomy & constants
# --------------------------------------------------------------------------- #

EngineId = Literal["python", "llm"]
ENGINE_PYTHON: str = "python"
ENGINE_LLM: str = "llm"
ENGINES: tuple[str, ...] = (ENGINE_PYTHON, ENGINE_LLM)

# Determinism / cache invalidation versions. Bump when the rule set or the
# serialized report schema changes so cached results are recomputed.
RULESET_VERSION = "rules-2025-06-precision-v2"   # bumped: tightened text-rule regexes for precision
SCHEMA_VERSION = "audit-snapshot-v3"              # bumped: full_input_text field added to snapshots

DarkPatternCategory = Literal[
    "Roach Motel",
    "Forced Continuity",
    "Hidden Costs",
    "Confirmshaming",
    "Pre-selected Add-ons",
    "Misdirection",
]
Severity = Literal["High", "Medium", "Low"]

TAXONOMY: dict[str, str] = {
    "Roach Motel": (
        "Easy to get into, hard to get out of: cancellation requires phone calls, "
        "certified mail, in-person visits, narrow time windows, long notice periods, "
        "or more steps than sign-up."
    ),
    "Forced Continuity": (
        "Free trial or term silently converts to a paid/auto-renewing plan, often "
        "with weak or no reminders, or renewal at a higher price."
    ),
    "Hidden Costs": (
        "Fees, price increases, non-refundable charges, or surcharges that are "
        "buried, disclosed late, or disclosed in obscured form (tiny / low-contrast text)."
    ),
    "Confirmshaming": (
        "Decline options worded to guilt or shame the user (e.g. 'No thanks, I "
        "don't want to save money')."
    ),
    "Pre-selected Add-ons": (
        "Paid extras, insurance, upgrades or data-sharing consents that are "
        "pre-checked / pre-selected / opted-in by default."
    ),
    "Misdirection": (
        "Design or wording that steers attention away from material terms: "
        "disclosures hidden in display:none blocks, tiny fonts, buried clauses, "
        "forced arbitration / data resale tucked into boilerplate."
    ),
}

ACTION_TYPES: tuple[str, ...] = (
    "Cancellation & Refund Demand Email",
    "GDPR/CCPA Data Opt-Out Notice",
    "Regulatory Dark-Pattern Complaint Summary",
)
ActionType = Literal[
    "Cancellation & Refund Demand Email",
    "GDPR/CCPA Data Opt-Out Notice",
    "Regulatory Dark-Pattern Complaint Summary",
]

MAX_RETRIES = 2  # hard cap on citation_repair passes per run

# --------------------------------------------------------------------------- #
# LLM structured-output schemas (kept Gemini-friendly: no dict fields)
# --------------------------------------------------------------------------- #


class AuditCheck(BaseModel):
    """One targeted check proposed by the planner."""

    name: str = Field(description="Short check name, e.g. 'Cancellation Friction / Roach Motel'.")
    focus: str = Field(description="One sentence on what to look for in THIS document.")
    priority: int = Field(description="1 = most important. Unique ascending integers.")


class AuditPlan(BaseModel):
    """Planner output: 4-6 prioritized checks tailored to the document."""

    checks: list[AuditCheck]


class Finding(BaseModel):
    """A single dark-pattern finding. ``verbatim_quote`` must be an exact substring."""

    id: str = Field(description="Unique id such as 'F1'.")
    category: DarkPatternCategory
    severity: Severity
    title: str = Field(description="Short headline (<= 12 words).")
    explanation: str = Field(description="Why this is a dark pattern / consumer risk, 1-3 sentences.")
    verbatim_quote: str = Field(
        description="EXACT contiguous substring copied from the document. No paraphrase, no ellipses."
    )
    dom_evidence: Optional[str] = Field(
        default=None,
        description="HTML/DOM evidence (e.g. 'pre-checked checkbox premium_support') if applicable.",
    )
    confidence: float = Field(default=0.8, description="0.0-1.0 confidence.")


class FindingsResult(BaseModel):
    """Investigator output."""

    findings: list[Finding]


class RepairDecision(BaseModel):
    """Citation-repair decision for one rejected finding."""

    id: str
    action: Literal["repair", "drop"]
    verbatim_quote: Optional[str] = Field(
        default=None, description="Exact quote copied from the source if action='repair'."
    )
    reason: str = Field(default="", description="Short justification.")


class RepairResult(BaseModel):
    """Citation-repair output."""

    decisions: list[RepairDecision]


class DraftedNotice(BaseModel):
    """Action-drafter output."""

    subject: str
    body: str


# --------------------------------------------------------------------------- #
# Graph state
# --------------------------------------------------------------------------- #


def merge_by_id(left: Optional[list[dict]], right: Optional[list[dict]]) -> list[dict]:
    """Reducer: merge two lists of dicts keyed by ``id`` (right wins, order kept)."""
    merged: dict[str, dict] = {}
    for item in (left or []) + (right or []):
        merged[str(item.get("id"))] = item
    return list(merged.values())


class AuditState(TypedDict, total=False):
    """Shared state flowing through the audit graph."""

    # ingest
    raw_input: str
    engine: str  # "python" (deterministic rules) | "llm" (Gemini-assisted)
    is_html: bool
    clean_text: str
    sections: list[dict[str, Any]]
    dom_signals: dict[str, Any]
    error: Optional[str]
    # planning / investigation
    audit_plan: list[dict[str, Any]]
    findings: list[dict[str, Any]]  # candidates awaiting verification
    # verification loop
    verified_findings: Annotated[list[dict[str, Any]], merge_by_id]
    rejected_findings: list[dict[str, Any]]  # currently failing: {"finding", "reason", "score"}
    rejection_log: Annotated[list[dict[str, Any]], operator.add]  # every rejection ever caught
    repaired_findings: Annotated[list[dict[str, Any]], operator.add]  # rejected, then fixed & re-verified
    dropped_findings: Annotated[list[dict[str, Any]], operator.add]  # given up on by citation_repair
    retry_count: int
    # scoring
    friction_score: int
    risk_grade: str
    severity_breakdown: dict[str, int]
    category_breakdown: dict[str, int]
    # human-in-the-loop + output
    approval: dict[str, Any]
    drafted_notice: dict[str, Any]
    # observability
    trace: Annotated[list[dict[str, Any]], operator.add]
    # persistence: full raw input text stored per run so history can restore it
    full_input_text: str
