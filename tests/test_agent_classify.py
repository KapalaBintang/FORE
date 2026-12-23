import logging
from collections.abc import Sequence
from typing import Any

import pytest
from pydantic import BaseModel

from app.agent.classify import (
    ClassifiedFinding,
    ClassifiedRegression,
    GroupClassificationOutput,
    make_assess_regressions_node,
    make_classify_node,
)
from app.agent.dedup import deduplicate_findings
from app.agent.evidence_store import EvidenceStore, StoredEvidence
from app.agent.state import AgentBudgets, initial_agent_state
from app.llm.base import ChatMessage, LLMResponse, LLMUsage
from app.report.schema import Coverage, Finding


class ScriptedLLM:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[list[ChatMessage]] = []

    def chat(
        self,
        messages: Sequence[ChatMessage | dict[str, Any]],
        *,
        tools: Sequence[dict[str, Any]] | None = None,
        response_schema: type[BaseModel] | None = None,
        temperature: float = 0.0,
    ) -> LLMResponse:
        del tools, response_schema, temperature
        normalized = [
            m if isinstance(m, ChatMessage) else ChatMessage.model_validate(m) for m in messages
        ]
        self.calls.append(normalized)
        return self._responses.pop(0)


def _llm_resp(
    payload: GroupClassificationOutput,
    *,
    tokens: int = 120,
    requests_made: int = 1,
) -> LLMResponse:
    return LLMResponse(
        text=payload.model_dump_json(),
        parsed=payload,
        usage=LLMUsage(prompt_tokens=tokens, completion_tokens=30),
        model="fake/model:free",
        latency=0.01,
        requests_made=requests_made,
    )


@pytest.mark.asyncio
async def test_classify_batches_large_group_drops_unknown_ids_and_counts_repair_retries(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = EvidenceStore()
    # Add 3 large changelog items so under a tight budget they split into batches and overflow cap=1
    for i in range(1, 4):
        store.put(
            StoredEvidence(
                evidence_id=f"ev_cl_{i}",
                source_group="changelog",
                source_type="changelog",
                url=f"https://github.com/org/pkg/blob/2.0/CHANGELOG.md#s{i}",
                title=f"Section {i}",
                snippet=f"Section {i}",
                full_text=f"Breaking change {i} details. " * 90,
            )
        )
    # Add one post-release issue and one pre-release issue
    store.put(
        StoredEvidence(
            evidence_id="ev_iss_post",
            source_group="issues",
            source_type="issue",
            url="https://github.com/org/pkg/issues/10",
            title="Issue #10",
            snippet="Crash after 2.0",
            full_text="TypeError after upgrading to 2.0.",
            metadata={"state": "open", "after_release": True},
        )
    )
    store.put(
        StoredEvidence(
            evidence_id="ev_iss_pre",
            source_group="issues",
            source_type="issue",
            url="https://github.com/org/pkg/issues/2",
            title="Issue #2",
            snippet="Old issue",
            full_text="Old pre-release issue.",
            metadata={"state": "closed", "after_release": False},
        )
    )

    llm = ScriptedLLM(
        [
            # Batch 1 of notes (simulate a repair retry -> requests_made=2!)
            _llm_resp(
                GroupClassificationOutput(
                    findings=[
                        ClassifiedFinding(
                            category="api_removed",
                            severity="high",
                            affected_symbols=["Client.proxies"],
                            evidence_ids=["ev_cl_1", "ev_hallucinated"],
                            confidence="high",
                            description="Removed proxies parameter.",
                        ),
                        ClassifiedFinding(
                            category="other",
                            severity="low",
                            affected_symbols=["phantom"],
                            evidence_ids=["ev_completely_unknown"],
                            confidence="low",
                            description="Hallucinated finding.",
                        ),
                    ]
                ),
                requests_made=2,
            ),
            # Issues group
            _llm_resp(
                GroupClassificationOutput(
                    findings=[],
                    regressions=[
                        ClassifiedRegression(
                            evidence_id="ev_iss_post",
                            summary="TypeError on upgrade to 2.0",
                            status="open",
                        ),
                        ClassifiedRegression(
                            evidence_id="ev_iss_pre",
                            summary="Should be rejected because pre-release",
                            status="closed",
                        ),
                        ClassifiedRegression(
                            evidence_id="ev_does_not_exist",
                            summary="Should be rejected because unknown id",
                            status="open",
                        ),
                    ],
                ),
                requests_made=1,
            ),
        ]
    )

    state = initial_agent_state(
        "pkg",
        "1.0.0",
        "2.0.0",
        budgets=AgentBudgets(
            max_llm_requests=8,
            max_batches_per_group=1,
            context_token_budget=1100,
        ),
    )
    state["coverage"] = Coverage(sources_found=["mapped_tags", "changelog", "issues"])

    with caplog.at_level(logging.WARNING):
        out = await make_classify_node(llm, store)(state)

    # 2 requests for notes (including repair retry) + 1 for issues = 3
    assert out["requests_used"] == 3
    assert out["tokens_used"] == 300
    # Unknown finding dropped, hallucinated id stripped from valid finding
    assert len(out["findings"]) == 1
    assert out["findings"][0].evidence_ids == ["ev_cl_1"]
    assert any(
        "ev_completely_unknown" in rec.message or "no valid evidence_id" in rec.message
        for rec in caplog.records
    )
    # Overflow from notes batch cap recorded in coverage
    assert out["coverage"].truncated is True
    assert any("exceeded 1 batch(es)" in note for note in out["coverage"].truncation_notes)

    # Only post-release valid issue regression survives
    state["regressions"] = out["regressions"]
    reg_out = await make_assess_regressions_node(store)(state)
    assert len(reg_out["regressions"]) == 1
    assert reg_out["regressions"][0].evidence_id == "ev_iss_post"


def test_deduplicate_findings_merges_overlapping_symbols_and_keeps_higher_severity() -> None:
    f1 = Finding(
        id="NOT-001",
        category="api_removed",
        severity="medium",
        description="Removed proxies kwarg from Client.",
        affected_symbols=["`Client.proxies`"],
        evidence=["https://github.com/org/pkg/releases/tag/2.0"],
        evidence_ids=["ev_rel_1"],
        confidence="medium",
    )
    f2 = Finding(
        id="PRS-002",
        category="api_removed",
        severity="high",
        description="Removed proxies parameter on Client and AsyncClient.",
        affected_symbols=["client.proxies()", "AsyncClient.proxies"],
        evidence=["https://github.com/org/pkg/pull/3301"],
        evidence_ids=["ev_pr_3301"],
        confidence="high",
    )
    f3 = Finding(
        id="NOT-003",
        category="python_support_dropped",
        severity="high",
        description="Dropped Python 3.8 support.",
        affected_symbols=["python>=3.9"],
        evidence=["https://pypi.org/project/pkg/2.0"],
        evidence_ids=["ev_pypi_2"],
        confidence="high",
    )

    deduped = deduplicate_findings([f1, f2, f3])
    assert len(deduped) == 2
    assert [f.id for f in deduped] == ["F-001", "F-002"]

    api_removed = next(f for f in deduped if f.category == "api_removed")
    assert api_removed.severity == "high"
    assert api_removed.confidence == "high"
    assert api_removed.evidence_ids == ["ev_rel_1", "ev_pr_3301"]
    assert len(api_removed.evidence) == 2
    assert len(api_removed.affected_symbols) == 2


@pytest.mark.asyncio
async def test_bare_low_confidence_file_change_findings_moved_to_dedicated_section() -> None:
    from app.agent.synthesize import build_deterministic_report
    from app.report.render import render_report_markdown

    store = EvidenceStore()
    store.put(
        StoredEvidence(
            evidence_id="ev_cmp_client",
            source_group="compare",
            source_type="compare_file",
            url="https://github.com/encode/httpx/blob/0.28.0/httpx/_client.py",
            title="httpx/_client.py",
            snippet="httpx/_client.py (modified: +120/-95, 215 changes)",
            full_text="httpx/_client.py (modified: +120/-95, 215 changes)",
            metadata={"filename": "httpx/_client.py", "status": "modified"},
        )
    )
    store.put(
        StoredEvidence(
            evidence_id="ev_cmp_models",
            source_group="compare",
            source_type="compare_file",
            url="https://github.com/encode/httpx/blob/0.28.0/httpx/_models.py",
            title="httpx/_models.py",
            snippet="httpx/_models.py (modified: +80/-60, 140 changes)",
            full_text="httpx/_models.py (modified: +80/-60, 140 changes)",
            metadata={"filename": "httpx/_models.py", "status": "modified"},
        )
    )

    store.put(
        StoredEvidence(
            evidence_id="ev_pr_retry",
            source_group="prs",
            source_type="pr",
            url="https://github.com/encode/httpx/pull/3400",
            title="PR #3400",
            snippet="Adjust timeout retry behavior in httpx/_client.py",
            full_text="Adjust timeout retry behavior in httpx/_client.py.",
        )
    )

    llm = ScriptedLLM(
        [
            _llm_resp(
                GroupClassificationOutput(
                    findings=[
                        ClassifiedFinding(
                            category="other",
                            severity="medium",
                            affected_symbols=["httpx/_client.py"],
                            evidence_ids=["ev_cmp_client"],
                            confidence="low",
                            description="Major modifications to httpx/_client.py",
                        ),
                        ClassifiedFinding(
                            category="other",
                            severity="low",
                            affected_symbols=[],
                            evidence_ids=["ev_cmp_models"],
                            confidence="low",
                            description="Significant changes in httpx/_models.py (+80/-60).",
                        ),
                    ]
                )
            ),
            _llm_resp(
                GroupClassificationOutput(
                    findings=[
                        ClassifiedFinding(
                            category="behavior_changed",
                            severity="medium",
                            affected_symbols=["httpx.Client"],
                            evidence_ids=["ev_pr_retry"],
                            confidence="low",
                            description=(
                                "May have altered timeout retry behavior in httpx/_client.py."
                            ),
                        ),
                    ]
                )
            ),
        ]
    )

    state = initial_agent_state("httpx", "0.27.0", "0.28.0")
    state["coverage"] = Coverage(sources_found=["mapped_tags", "compare"])

    out = await make_classify_node(llm, store)(state)
    # Only the concrete behavior finding remains in findings; bare file-name ones are separated.
    assert len(out["findings"]) == 1
    assert "timeout retry" in out["findings"][0].description
    assert len(out["large_file_changes"]) == 2
    assert {item.file_path for item in out["large_file_changes"]} == {
        "httpx/_client.py",
        "httpx/_models.py",
    }

    state["findings"] = out["findings"]
    state["large_file_changes"] = out["large_file_changes"]
    report = build_deterministic_report(state)
    assert len(report.findings) == 1
    assert len(report.large_file_changes) == 2

    md = render_report_markdown(report)
    assert "## Files with large changes (no specific change identified)" in md
    assert "Major modifications to httpx/_client.py" in md
    # Must NOT appear under "## Findings".
    findings_section = md.split("## Findings", 1)[1].split("## ", 1)[0]
    assert "Major modifications to httpx/_client.py" not in findings_section


def test_source_blob_only_llm_findings_move_to_large_file_changes() -> None:
    from app.agent.classify import partition_bare_file_change_findings

    # 1. High-confidence concrete LLM finding citing ONLY source-file blob URLs -> moved!
    llm_blob_only = Finding(
        id="F-BLOB",
        category="behavior_changed",
        severity="high",
        confidence="high",
        deterministic=False,
        description="Refactored internal transport pooling and retry logic.",
        affected_symbols=["httpx.Client"],
        evidence=[
            "https://github.com/encode/httpx/blob/0.28.0/httpx/_client.py",
            "https://github.com/encode/httpx/blob/0.27.0/httpx/_compat.py",
        ],
        evidence_ids=["ev_blob_1", "ev_blob_2"],
    )
    # 2. Deterministic finding citing ONLY source-file blob URL -> KEPT!
    det_blob_only = Finding(
        id="SIG-API-001",
        category="signature_changed",
        severity="high",
        confidence="high",
        deterministic=True,
        description="Removed parameter `proxies` from `httpx.Client.__init__`.",
        affected_symbols=["httpx.Client.__init__"],
        evidence=["https://github.com/encode/httpx/blob/0.28.0/httpx/_client.py"],
        evidence_ids=["ev_sig_1"],
    )
    # 3. LLM finding citing CHANGELOG.md blob URL -> KEPT!
    llm_changelog = Finding(
        id="F-CL",
        category="behavior_changed",
        severity="medium",
        confidence="high",
        deterministic=False,
        description="Compact JSON request bodies.",
        affected_symbols=["httpx.Request"],
        evidence=["https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md"],
        evidence_ids=["ev_cl"],
    )
    # 4. LLM finding citing source-file blob URL + PR URL -> KEPT!
    llm_blob_plus_pr = Finding(
        id="F-PR",
        category="behavior_changed",
        severity="medium",
        confidence="medium",
        deterministic=False,
        description="Updated URL percent-escape sets per WHATWG.",
        affected_symbols=["httpx.URL"],
        evidence=[
            "https://github.com/encode/httpx/blob/0.28.0/httpx/_urls.py",
            "https://github.com/encode/httpx/pull/3371",
        ],
        evidence_ids=["ev_urls", "ev_pr"],
    )

    kept, large_changes = partition_bare_file_change_findings(
        [llm_blob_only, det_blob_only, llm_changelog, llm_blob_plus_pr]
    )
    assert [f.id for f in kept] == ["SIG-API-001", "F-CL", "F-PR"]
    assert len(large_changes) == 1
    assert large_changes[0].file_path == "httpx/_client.py"


def test_conservative_dedup_merges_generic_llm_param_findings_and_blocks_negatives() -> None:
    det_proxies = Finding(
        id="SIG-API-001",
        category="signature_changed",
        severity="high",
        confidence="high",
        deterministic=True,
        description=(
            "Removed parameter `proxies` from 2 public symbols: "
            "`httpx.AsyncClient.__init__`, `httpx.Client.__init__`."
        ),
        affected_symbols=["httpx.AsyncClient.__init__", "httpx.Client.__init__"],
        evidence=[
            "https://github.com/encode/httpx/blob/0.28.0/httpx/_client.py#L10",
            "https://github.com/encode/httpx/blob/0.28.0/httpx/_client.py#L20",
        ],
        evidence_ids=["ev_sig_proxies"],
    )
    det_app = Finding(
        id="SIG-API-002",
        category="signature_changed",
        severity="high",
        confidence="high",
        deterministic=True,
        description="Removed parameter `app` from `httpx.Client.__init__`.",
        affected_symbols=["httpx.Client.__init__"],
        evidence=["https://github.com/encode/httpx/blob/0.28.0/httpx/_client.py"],
        evidence_ids=["ev_sig_app"],
    )
    det_cert = Finding(
        id="SIG-API-003",
        category="signature_changed",
        severity="high",
        confidence="high",
        deterministic=True,
        description="Removed parameter `cert` from `httpx.get`.",
        affected_symbols=["httpx.get"],
        evidence=["https://github.com/encode/httpx/blob/0.28.0/httpx/_api.py"],
        evidence_ids=["ev_sig_cert"],
    )

    # Positive merges:
    llm_proxies_bare = Finding(
        id="NOT-001",
        category="api_removed",
        severity="high",
        confidence="high",
        deterministic=False,
        description="The deprecated `proxies` argument was removed.",
        affected_symbols=["proxies"],
        evidence=["https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md"],
        evidence_ids=["ev_cl"],
    )
    llm_proxies_class = Finding(
        id="PRS-002",
        category="signature_changed",
        severity="high",
        confidence="high",
        deterministic=False,
        description="Removed `proxies` kwarg from Client.",
        affected_symbols=["httpx.Client"],
        evidence=["https://github.com/encode/httpx/pull/3301"],
        evidence_ids=["ev_pr_3301"],
    )
    llm_app_empty = Finding(
        id="NOT-003",
        category="signature_changed",
        severity="high",
        confidence="high",
        deterministic=False,
        description="Removed deprecated `app` shortcut argument.",
        affected_symbols=[],
        evidence=["https://github.com/encode/httpx/releases/tag/0.28.0"],
        evidence_ids=["ev_rel"],
    )

    # Negative cases (must NOT merge):
    llm_cert_deprecation = Finding(
        id="NOT-DEP",
        category="deprecation",
        severity="medium",
        confidence="high",
        deterministic=False,
        description="The `cert` argument is deprecated on Client.",
        affected_symbols=["httpx.Client"],
        evidence=["https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md"],
        evidence_ids=["ev_cl"],
    )
    llm_proxy_env_behavior = Finding(
        id="PRS-ENV",
        category="behavior_changed",
        severity="medium",
        confidence="medium",
        deterministic=False,
        description="Proxy environment variables behavior changed for `proxies`.",
        affected_symbols=[],
        evidence=["https://github.com/encode/httpx/pull/3350"],
        evidence_ids=["ev_pr_3350"],
    )
    llm_different_param = Finding(
        id="NOT-DIFF",
        category="signature_changed",
        severity="medium",
        confidence="medium",
        deterministic=False,
        description="Removed `mounts` parameter from Client.",
        affected_symbols=["httpx.Client"],
        evidence=["https://github.com/encode/httpx/pull/3399"],
        evidence_ids=["ev_pr_3399"],
    )
    llm_pair_1 = Finding(
        id="LLM-A",
        category="signature_changed",
        severity="medium",
        confidence="medium",
        deterministic=False,
        description="Changed `timeout` handling in one place.",
        affected_symbols=[],
        evidence=["https://github.com/encode/httpx/pull/1001"],
        evidence_ids=["ev_1001"],
    )
    llm_pair_2 = Finding(
        id="LLM-B",
        category="signature_changed",
        severity="medium",
        confidence="medium",
        deterministic=False,
        description="Changed `timeout` handling elsewhere.",
        affected_symbols=[],
        evidence=["https://github.com/encode/httpx/pull/1002"],
        evidence_ids=["ev_1002"],
    )

    deduped = deduplicate_findings(
        [
            det_proxies,
            det_app,
            det_cert,
            llm_proxies_bare,
            llm_proxies_class,
            llm_app_empty,
            llm_cert_deprecation,
            llm_proxy_env_behavior,
            llm_different_param,
            llm_pair_1,
            llm_pair_2,
        ]
    )

    # 3 deterministic (with 3 LLM merged in) + 5 unmerged negatives = 8 findings total.
    assert len(deduped) == 8

    merged_proxies = next(f for f in deduped if f.deterministic and "`proxies`" in f.description)
    assert set(merged_proxies.merged_from) == {"NOT-001", "PRS-002"}
    assert merged_proxies.evidence == det_proxies.evidence
    assert merged_proxies.evidence_ids == det_proxies.evidence_ids
    assert (
        "https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md"
        in merged_proxies.supporting_evidence
    )
    assert "https://github.com/encode/httpx/pull/3301" in merged_proxies.supporting_evidence

    merged_app = next(f for f in deduped if f.deterministic and "`app`" in f.description)
    assert merged_app.merged_from == ["NOT-003"]
    assert merged_app.evidence == det_app.evidence
    assert merged_app.evidence_ids == det_app.evidence_ids
    assert "https://github.com/encode/httpx/releases/tag/0.28.0" in merged_app.supporting_evidence

    # Negatives all survived untouched.
    assert any(f.category == "deprecation" and "`cert`" in f.description for f in deduped)
    assert any(f.category == "behavior_changed" and "environment" in f.description for f in deduped)
    assert any("`mounts`" in f.description for f in deduped)
    assert sum("`timeout`" in f.description for f in deduped) == 2


def test_deterministic_findings_never_merge_on_shared_evidence_only_on_structured_key() -> None:
    """Deterministic findings merge only on identical structured keys, never on evidence overlap."""
    from app.ingestion.models import SnapshotFileContent
    from app.signals.api_diff import diff_public_api

    # 1. Signals must populate structured change_kind and parameter_name on deterministic findings.
    batch = diff_public_api(
        [
            SnapshotFileContent(
                path="pkg/__init__.py",
                from_ref="1.0",
                to_ref="2.0",
                from_content=(
                    "def fn_a(x, *, app=None, proxies=None): ...\n"
                    "def fn_b(x, *, app=None, proxies=None): ...\n"
                ),
                to_content="def fn_a(x): ...\ndef fn_b(x): ...\n",
                from_url="https://github.com/org/pkg/blob/1.0/pkg/__init__.py",
                to_url="https://github.com/org/pkg/blob/2.0/pkg/__init__.py",
            )
        ],
        version_window="1.0..2.0",
    )
    by_param = {f.parameter_name: f for f in batch.findings}
    assert set(by_param) == {"app", "proxies"}
    assert by_param["app"].change_kind == "param_removed"
    assert by_param["proxies"].change_kind == "param_removed"

    # 2. Even if two distinct deterministic findings share an evidence_id, they MUST NOT merge.
    det_app = by_param["app"].model_copy(update={"evidence_ids": ["ev_app", "ev_shared_cl"]})
    det_proxies = by_param["proxies"].model_copy(
        update={"evidence_ids": ["ev_proxies", "ev_shared_cl"]}
    )
    det_reordered = Finding(
        id="SIG-REORD",
        category="signature_changed",
        severity="high",
        confidence="high",
        deterministic=True,
        change_kind="param_reordered",
        parameter_name=None,
        description="Reordered positional parameters of `pkg.fn_a`.",
        affected_symbols=["pkg.fn_a"],
        evidence=["https://github.com/org/pkg/blob/2.0/pkg/__init__.py"],
        evidence_ids=["ev_shared_cl"],
    )
    det_app_dup = det_app.model_copy(update={"id": "SIG-APP-COPY"})

    deduped = deduplicate_findings([det_app, det_proxies, det_reordered, det_app_dup])
    assert len(deduped) == 3
    params = {f.parameter_name for f in deduped}
    assert params == {"app", "proxies", None}
    kinds = {f.change_kind for f in deduped}
    assert kinds == {"param_removed", "param_reordered"}


def test_merged_llm_evidence_goes_to_capped_supporting_evidence_and_renders_also_cited() -> None:
    """Merged LLM evidence stays out of deterministic evidence and renders capped as Also cited."""
    from app.report.render import render_report_markdown
    from app.report.schema import Coverage, UpgradeReport

    det_proxies = Finding(
        id="SIG-PROX",
        category="signature_changed",
        severity="high",
        confidence="high",
        deterministic=True,
        change_kind="param_removed",
        parameter_name="proxies",
        recorded_symbols=["httpx.Client.__init__", "httpx.get"],
        description=(
            "Removed parameter `proxies` from 2 public symbols: "
            "`httpx.Client.__init__`, `httpx.get`."
        ),
        affected_symbols=["httpx.Client.__init__", "httpx.get"],
        evidence=[
            "https://github.com/encode/httpx/blob/0.28.0/httpx/_client.py#L641",
            "https://github.com/encode/httpx/blob/0.28.0/httpx/_api.py#L174",
        ],
        evidence_ids=["ev_sig_proxies"],
    )
    llm_extras = [
        Finding(
            id=f"LLM-{i}",
            category="api_removed",
            severity="high",
            confidence="high",
            deterministic=False,
            description=f"Removed `proxies` argument (source {i}).",
            affected_symbols=["proxies"],
            evidence=[f"https://github.com/encode/httpx/pull/{3300 + i}"],
            evidence_ids=[f"ev_pr_{3300 + i}"],
        )
        for i in range(8)
    ]

    deduped = deduplicate_findings([det_proxies, *llm_extras])
    assert len(deduped) == 1
    merged = deduped[0]

    # Deterministic finding's own evidence and symbols must remain unchanged.
    assert merged.evidence == det_proxies.evidence
    assert merged.evidence_ids == det_proxies.evidence_ids
    assert merged.affected_symbols == det_proxies.affected_symbols

    # Merged LLM citations live in supporting_evidence / supporting_evidence_ids and are capped.
    assert len(merged.supporting_evidence) == 5
    assert len(merged.supporting_evidence_ids) == 5
    assert merged.supporting_evidence[0] == "https://github.com/encode/httpx/pull/3300"
    assert merged.supporting_evidence_ids[0] == "ev_pr_3300"

    report = UpgradeReport(
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        mode="agent",
        verdict="high",
        summary="Breaking changes.",
        findings=deduped,
        coverage=Coverage(sources_found=["changelog", "compare", "releases", "mapped_tags"]),
    )
    md = render_report_markdown(report)
    assert "Also cited:" in md
    assert "https://github.com/encode/httpx/pull/3300" in md
    assert "https://github.com/encode/httpx/pull/3307" not in md


def test_deduplicate_findings_is_idempotent_across_synthetic_inputs() -> None:
    """deduplicate_findings(deduplicate_findings(x)) == deduplicate_findings(x) for diverse x."""
    det_app = Finding(
        id="SIG-APP",
        category="signature_changed",
        severity="high",
        confidence="high",
        deterministic=True,
        change_kind="param_removed",
        parameter_name="app",
        recorded_symbols=["httpx.AsyncClient.__init__", "httpx.Client.__init__"],
        description=(
            "Removed parameter `app` from 2 public symbols: "
            "`httpx.AsyncClient.__init__`, `httpx.Client.__init__`."
        ),
        affected_symbols=["httpx.AsyncClient.__init__", "httpx.Client.__init__"],
        evidence=["https://github.com/encode/httpx/blob/0.28.0/httpx/_client.py#L641"],
        evidence_ids=["ev_sig_app"],
    )
    det_cert = Finding(
        id="SIG-CERT",
        category="signature_changed",
        severity="high",
        confidence="high",
        deterministic=True,
        change_kind="param_removed",
        parameter_name="cert",
        recorded_symbols=["httpx.Client.__init__", "httpx.get"],
        description=(
            "Removed parameter `cert` from 2 public symbols: `httpx.Client.__init__`, `httpx.get`."
        ),
        affected_symbols=["httpx.Client.__init__", "httpx.get"],
        evidence=["https://github.com/encode/httpx/blob/0.28.0/httpx/_api.py#L174"],
        evidence_ids=["ev_sig_cert"],
    )
    det_proxies = Finding(
        id="SIG-PROX",
        category="signature_changed",
        severity="high",
        confidence="high",
        deterministic=True,
        change_kind="param_removed",
        parameter_name="proxies",
        recorded_symbols=["httpx.Client.__init__", "httpx.get"],
        description=(
            "Removed parameter `proxies` from 2 public symbols: "
            "`httpx.Client.__init__`, `httpx.get`."
        ),
        affected_symbols=["httpx.Client.__init__", "httpx.get"],
        evidence=["https://github.com/encode/httpx/blob/0.28.0/httpx/_client.py#L641"],
        evidence_ids=["ev_sig_proxies"],
    )
    llm_app = Finding(
        id="NOT-APP",
        category="api_removed",
        severity="high",
        confidence="high",
        deterministic=False,
        description="Removed deprecated `app` shortcut.",
        affected_symbols=["app"],
        evidence=["https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md"],
        evidence_ids=["ev_cl_shared"],
    )
    llm_cert = Finding(
        id="NOT-CERT",
        category="api_removed",
        severity="high",
        confidence="high",
        deterministic=False,
        description="Removed `cert` argument from convenience functions.",
        affected_symbols=["cert"],
        evidence=["https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md"],
        evidence_ids=["ev_cl_shared"],
    )
    llm_proxies = Finding(
        id="NOT-PROX",
        category="api_removed",
        severity="high",
        confidence="high",
        deterministic=False,
        description="Removed `proxies` kwarg.",
        affected_symbols=["proxies"],
        evidence=["https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md"],
        evidence_ids=["ev_cl_shared"],
    )
    llm_cert_dep = Finding(
        id="NOT-DEP",
        category="deprecation",
        severity="medium",
        confidence="high",
        deterministic=False,
        description="The `cert` argument is deprecated and raises warnings.",
        affected_symbols=["cert"],
        evidence=["https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md"],
        evidence_ids=["ev_cl_shared"],
    )
    llm_proxy_env = Finding(
        id="ISS-ENV",
        category="behavior_changed",
        severity="medium",
        confidence="high",
        deterministic=False,
        description="AsyncClient does not read proxy environment variables.",
        affected_symbols=["httpx.AsyncClient", "httpx.Client"],
        evidence=["https://github.com/encode/httpx/issues/3477"],
        evidence_ids=["ev_iss_3477"],
    )
    # Transitive symbol overlap chain: A({s1}), C({s2}), B({s1, s2}).
    llm_chain_a = Finding(
        id="LLM-A",
        category="behavior_changed",
        severity="medium",
        confidence="medium",
        deterministic=False,
        description="Client redirect handling changed.",
        affected_symbols=["httpx.Client"],
        evidence=["https://github.com/encode/httpx/pull/1"],
        evidence_ids=["ev_1"],
    )
    llm_chain_c = Finding(
        id="LLM-C",
        category="behavior_changed",
        severity="medium",
        confidence="medium",
        deterministic=False,
        description="AsyncClient redirect handling changed.",
        affected_symbols=["httpx.AsyncClient"],
        evidence=["https://github.com/encode/httpx/pull/3"],
        evidence_ids=["ev_3"],
    )
    llm_chain_b = Finding(
        id="LLM-B",
        category="behavior_changed",
        severity="high",
        confidence="high",
        deterministic=False,
        description="Client and AsyncClient redirect handling changed.",
        affected_symbols=["httpx.Client", "httpx.AsyncClient"],
        evidence=["https://github.com/encode/httpx/pull/2"],
        evidence_ids=["ev_2"],
    )

    synthetic_cases = [
        [],
        [det_app, det_cert, det_proxies],
        [
            det_app,
            det_cert,
            det_proxies,
            llm_app,
            llm_cert,
            llm_proxies,
            llm_cert_dep,
            llm_proxy_env,
        ],
        [
            llm_proxies,
            llm_cert_dep,
            llm_app,
            det_proxies,
            llm_proxy_env,
            det_app,
            llm_cert,
            det_cert,
        ],
        [det_app, det_app.model_copy(update={"id": "SIG-APP-2"}), llm_app],
        [llm_chain_a, llm_chain_c, llm_chain_b],
        [llm_chain_a, det_app, llm_chain_c, llm_app, llm_chain_b, llm_cert_dep],
    ]

    for idx, case_findings in enumerate(synthetic_cases):
        once = deduplicate_findings(case_findings)
        twice = deduplicate_findings(once)
        assert twice == once, f"Case {idx} not idempotent:\nonce={once}\ntwice={twice}"

    # Verify the full mixed case keeps all 3 deterministic params + 2 non-removal LLM findings.
    mixed_once = deduplicate_findings(synthetic_cases[2])
    assert len(mixed_once) == 5
    det_params = {f.parameter_name for f in mixed_once if f.deterministic}
    assert det_params == {"app", "cert", "proxies"}
    assert any(f.category == "deprecation" and "`cert`" in f.description for f in mixed_once)
    assert any(
        f.category == "behavior_changed" and "environment" in f.description for f in mixed_once
    )


@pytest.mark.asyncio
async def test_grouped_deterministic_consistency_guard_logs_marks_and_fails_report(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Consistency guard catches parameter or symbol mismatch on grouped deterministic findings."""
    import logging

    from app.agent.dedup import validate_grouped_deterministic_findings
    from app.agent.graph import make_finalize_node
    from app.agent.state import initial_agent_state
    from app.report.render import render_report_markdown
    from app.report.schema import Coverage, UpgradeReport

    valid = Finding(
        id="F-001",
        category="signature_changed",
        severity="high",
        confidence="high",
        deterministic=True,
        change_kind="param_removed",
        parameter_name="app",
        recorded_symbols=["httpx.AsyncClient.__init__", "httpx.Client.__init__"],
        description=(
            "Removed parameter `app` from 2 public symbols: "
            "`httpx.AsyncClient.__init__`, `httpx.Client.__init__`."
        ),
        affected_symbols=["httpx.AsyncClient.__init__", "httpx.Client.__init__"],
        evidence=["https://github.com/encode/httpx/blob/0.28.0/httpx/_client.py#L641"],
        evidence_ids=["ev_sig_app"],
    )
    checked_ok, violations_ok = validate_grouped_deterministic_findings([valid])
    assert violations_ok == []
    assert checked_ok[0].consistency_error is None

    # Violation A: affected_symbols bloated beyond recorded_symbols (shape of the dedup bug).
    corrupted_symbols = valid.model_copy(
        update={
            "id": "F-004",
            "affected_symbols": [
                "httpx.AsyncClient.__init__",
                "httpx.Client.__init__",
                "httpx.get",
                "httpx.post",
            ],
        }
    )
    # Violation B: description names `proxies` while structured parameter_name says `app`.
    corrupted_param = valid.model_copy(
        update={
            "id": "F-005",
            "description": (
                "Removed parameter `proxies` from 2 public symbols: "
                "`httpx.AsyncClient.__init__`, `httpx.Client.__init__`."
            ),
        }
    )

    with caplog.at_level(logging.ERROR):
        checked_bad, violations_bad = validate_grouped_deterministic_findings(
            [corrupted_symbols, corrupted_param]
        )

    assert len(violations_bad) == 2
    assert checked_bad[0].consistency_error is not None
    assert "affected_symbols" in checked_bad[0].consistency_error
    assert checked_bad[1].consistency_error is not None
    assert "proxies" in checked_bad[1].consistency_error
    assert any(rec.levelno >= logging.ERROR and "F-004" in rec.message for rec in caplog.records)
    assert any(rec.levelno >= logging.ERROR and "F-005" in rec.message for rec in caplog.records)

    # Finalize fails the report build (stop_reason='consistency_error', marks finding, logs error).
    state = initial_agent_state("httpx", "0.27.0", "0.28.0")
    cov = Coverage(sources_found=["mapped_tags", "releases", "changelog", "compare"])
    state["coverage"] = cov
    state["findings"] = [corrupted_symbols]
    state["report"] = UpgradeReport(
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        mode="agent",
        verdict="high",
        summary="Breaking changes.",
        findings=[corrupted_symbols],
        coverage=cov,
    )
    caplog.clear()
    with caplog.at_level(logging.ERROR):
        out = await make_finalize_node()(state)

    assert out["stop_reason"] == "consistency_error"
    final_report = out["report"]
    assert final_report.run_trace["stop_reason"] == "consistency_error"
    assert "consistency" in final_report.summary.lower()
    assert final_report.findings[0].consistency_error is not None
    assert any(item.startswith("consistency_error:") for item in final_report.not_found)
    assert any(rec.levelno >= logging.ERROR for rec in caplog.records)
    md = render_report_markdown(final_report)
    assert "Consistency error:" in md
