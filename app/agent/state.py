from typing import Annotated, Any, Literal, TypedDict

from pydantic import BaseModel, Field

from app.agent.evidence_store import SourceGroup
from app.agent.trace import AgentRunTrace, NodeTraceEntry
from app.mcp_server.models import clip_text_to_tokens
from app.report.schema import Coverage, Finding, LargeFileChange, Regression, UpgradeReport

PlanSource = Literal["releases", "changelog", "compare", "prs", "issues", "context"]

MAX_EVIDENCE_EXCERPT_TOKENS = 350


class CollectionCaps(BaseModel):
    max_pages_per_source: int = Field(default=3, ge=1)
    max_items_per_source: int = Field(default=40, ge=1)


class AgentBudgets(BaseModel):
    max_steps: int = Field(default=30, ge=1)
    max_llm_requests: int = Field(default=8, ge=1)
    max_tokens: int = Field(default=24_000, ge=500)
    max_wall_seconds: float = Field(default=120.0, gt=0.0)
    max_replan_loops: int = Field(default=1, ge=0)
    max_batches_per_group: int = Field(default=2, ge=1)
    max_followup_symbols: int = Field(default=4, ge=1)
    max_followup_queries: int = Field(default=3, ge=1)
    context_token_budget: int = Field(default=5500, ge=500)
    collection_caps: CollectionCaps = Field(default_factory=CollectionCaps)


class ResolvedMeta(BaseModel):
    repo_full_name: str | None = None
    repo_url: str | None = None
    from_tag: str | None = None
    from_tag_confidence: str = "none"
    to_tag: str | None = None
    to_tag_confidence: str = "none"
    tags_mapped: bool = False
    from_requires_python: str | None = None
    to_requires_python: str | None = None
    dependency_changes: list[dict[str, str]] = Field(default_factory=list)
    source_mode: str = "db"
    notes: list[str] = Field(default_factory=list)
    error_code: str | None = None
    error_message: str | None = None


class CollectionTask(BaseModel):
    source: PlanSource
    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    rationale: str = ""


class EvidenceRecord(BaseModel):
    """Bounded evidence record stored in graph state (never raw multi-MB tool output)."""

    evidence_id: str
    source_group: SourceGroup
    source_type: str
    url: str
    title: str | None = None
    snippet: str
    excerpt: str = ""
    untrusted: bool = True
    metadata: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def bounded(
        cls,
        *,
        evidence_id: str,
        source_group: SourceGroup,
        source_type: str,
        url: str,
        snippet: str,
        raw_text: str = "",
        title: str | None = None,
        untrusted: bool = True,
        metadata: dict[str, Any] | None = None,
        max_excerpt_tokens: int = MAX_EVIDENCE_EXCERPT_TOKENS,
    ) -> "EvidenceRecord":
        excerpt, _ = clip_text_to_tokens(raw_text, max_excerpt_tokens) if raw_text else ("", False)
        return cls(
            evidence_id=evidence_id,
            source_group=source_group,
            source_type=source_type,
            url=url,
            title=title,
            snippet=snippet,
            excerpt=excerpt,
            untrusted=untrusted,
            metadata=dict(metadata or {}),
        )


class SourceOutcome(BaseModel):
    source: PlanSource
    tool_name: str
    ok: bool
    item_count: int = Field(default=0, ge=0)
    available_count: int | None = Field(default=None, ge=0)
    pages_fetched: int = Field(default=0, ge=0)
    truncated: bool = False
    truncation_note: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    retried: bool = False


def merge_evidence(
    left: list[EvidenceRecord],
    right: list[EvidenceRecord],
) -> list[EvidenceRecord]:
    """Append evidence records and de-duplicate strictly by evidence_id."""
    merged: list[EvidenceRecord] = list(left)
    index_by_id: dict[str, int] = {rec.evidence_id: idx for idx, rec in enumerate(merged)}

    for incoming in right:
        existing_idx = index_by_id.get(incoming.evidence_id)
        if existing_idx is None:
            index_by_id[incoming.evidence_id] = len(merged)
            merged.append(incoming)
        elif not merged[existing_idx].excerpt and incoming.excerpt:
            merged[existing_idx] = merged[existing_idx].model_copy(
                update={"excerpt": incoming.excerpt}
            )
    return merged


def append_outcomes(
    left: list[SourceOutcome],
    right: list[SourceOutcome],
) -> list[SourceOutcome]:
    return [*left, *right]


def append_trace_entries(
    left: list[NodeTraceEntry],
    right: list[NodeTraceEntry],
) -> list[NodeTraceEntry]:
    return [*left, *right]


def add_int(left: int, right: int) -> int:
    return left + right


class AgentState(TypedDict, total=False):
    package: str
    from_version: str
    to_version: str
    repo_override: str | None
    signals_enabled: bool
    budgets: AgentBudgets
    started_at: float
    resolved: ResolvedMeta | None
    plan: list[CollectionTask]
    evidence: Annotated[list[EvidenceRecord], merge_evidence]
    source_outcomes: Annotated[list[SourceOutcome], append_outcomes]
    findings: list[Finding]
    large_file_changes: list[LargeFileChange]
    public_api_symbols: list[str]
    public_api_params: dict[str, list[str]]
    uncaptured_api_symbols: list[str]
    signals_seen: int
    signals_total: int
    signals_capped: bool
    signals_unavailable_reason: str | None
    regressions: list[Regression]
    coverage: Coverage | None
    unclassified_notes: list[str]
    unsupported_finding_ids: list[str]
    followup_queries: list[str]
    steps_used: Annotated[int, add_int]
    requests_used: Annotated[int, add_int]
    tokens_used: Annotated[int, add_int]
    replan_count: int
    revision_count: int
    failure_reason: str | None
    stop_reason: str | None
    thread_id: str | None
    node_traces: Annotated[list[NodeTraceEntry], append_trace_entries]
    trace: AgentRunTrace | None
    report: UpgradeReport | None


class CollectTaskInput(TypedDict):
    task: CollectionTask
    package: str
    from_version: str
    to_version: str
    repo_override: str | None
    collection_caps: CollectionCaps


def initial_agent_state(
    package: str,
    from_version: str,
    to_version: str,
    *,
    repo_override: str | None = None,
    signals_enabled: bool = True,
    budgets: AgentBudgets | None = None,
    started_at: float = 0.0,
    thread_id: str | None = None,
) -> AgentState:
    return AgentState(
        package=package,
        from_version=from_version,
        to_version=to_version,
        repo_override=repo_override,
        signals_enabled=signals_enabled,
        budgets=budgets or AgentBudgets(),
        started_at=started_at,
        resolved=None,
        plan=[],
        evidence=[],
        source_outcomes=[],
        findings=[],
        large_file_changes=[],
        public_api_symbols=[],
        public_api_params={},
        uncaptured_api_symbols=[],
        signals_seen=0,
        signals_total=0,
        signals_capped=False,
        signals_unavailable_reason=None,
        regressions=[],
        coverage=None,
        unclassified_notes=[],
        unsupported_finding_ids=[],
        followup_queries=[],
        steps_used=0,
        requests_used=0,
        tokens_used=0,
        replan_count=0,
        revision_count=0,
        failure_reason=None,
        stop_reason=None,
        thread_id=thread_id,
        node_traces=[],
        trace=None,
        report=None,
    )
