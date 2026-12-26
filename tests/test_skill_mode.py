from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from app.agent.gateway import InProcessToolGateway
from app.agent.skill_mode import load_skill_instructions, run_skill_mode_agent
from app.ingestion.models import SnapshotFileContent
from app.ingestion.snapshot import export_snapshot
from app.llm.base import ChatMessage, LLMResponse, LLMUsage
from app.mcp_server.data_source import EvidenceDataSource
from app.mcp_server.server import MCPServerContext
from app.report.schema import Finding, LLMReportDraft
from evals.report_metrics import (
    BatchedCitationCheckResult,
    BatchedFindingMatchResult,
    CitationVerdict,
    GoldMatchDecision,
    ReportedFindingDecision,
)
from evals.runner import make_default_case_loader, run_report_eval
from evals.schema import EvalCase, GoldFinding
from tests.test_mcp_tools import make_fixture_case, populate_memory_store


class _FakeSkillLLM:
    """Deterministic fake LLM for testing skill mode and eval wiring with zero network calls."""

    def __init__(self, draft: LLMReportDraft) -> None:
        self._draft = draft
        self.seen_messages: list[Sequence[ChatMessage | dict[str, Any]]] = []

    def chat(
        self,
        messages: Sequence[ChatMessage | dict[str, Any]],
        *,
        tools: Sequence[dict[str, Any]] | None = None,
        response_schema: type[BaseModel] | None = None,
        temperature: float = 0.0,
    ) -> LLMResponse:
        _ = (tools, temperature)
        self.seen_messages.append(messages)
        parsed: Any
        if response_schema is None or response_schema is LLMReportDraft:
            parsed = self._draft
        elif response_schema is BatchedFindingMatchResult:
            first_id = self._draft.findings[0].id if self._draft.findings else None
            parsed = BatchedFindingMatchResult(
                gold_matches=[
                    GoldMatchDecision(
                        gold_index=0,
                        matched=first_id is not None,
                        matched_finding_id=first_id,
                        justification="fake match",
                    )
                ],
                reported_matches=[
                    ReportedFindingDecision(
                        finding_id=f.id,
                        matched=(idx == 0),
                        matched_gold_index=0 if idx == 0 else None,
                        justification="fake reported match",
                    )
                    for idx, f in enumerate(self._draft.findings)
                ],
            )
        elif response_schema is BatchedCitationCheckResult:
            verdicts = [
                CitationVerdict(
                    finding_id=f.id,
                    supported=True,
                    justification="fake supported",
                )
                for f in self._draft.findings
            ]
            parsed = BatchedCitationCheckResult(results=verdicts)
        else:
            raise AssertionError(f"Unexpected schema requested in fake LLM: {response_schema}")
        return LLMResponse(
            text=parsed.model_dump_json(),
            usage=LLMUsage(prompt_tokens=120, completion_tokens=60),
            model="fake/skill-model:free",
            latency=0.01,
            parsed=parsed,
        )


def test_load_skill_instructions_contains_workflow_and_rules() -> None:
    text = load_skill_instructions()
    assert "resolve_package" in text
    assert "get_upgrade_signals" in text
    assert "get_evidence_bundle" in text
    assert "scan_impact" in text
    assert "untrusted" in text.lower()


@pytest.mark.asyncio
async def test_skill_mode_agent_runs_mcp_tools_and_enforces_coverage(tmp_path: Path) -> None:
    case = make_fixture_case()
    file_contents = [
        SnapshotFileContent(
            path="httpx/__init__.py",
            from_content="from ._client import Client\n__all__ = ['Client']\n",
            to_content="from ._client import Client\n__all__ = ['Client']\n",
        ),
        SnapshotFileContent(
            path="httpx/_client.py",
            from_content="class Client:\n    def __init__(self, *, proxies=None):\n        pass\n",
            to_content="class Client:\n    def __init__(self):\n        pass\n",
        ),
    ]
    store = populate_memory_store(case)
    snap_dir = tmp_path / "snaps"
    snap_dir.mkdir()
    export_snapshot(store, "httpx", "0.27.0", "0.28.0", snap_dir, file_contents=file_contents)

    ds = EvidenceDataSource(mode="snapshot", snapshot_dir=snap_dir)
    gateway = InProcessToolGateway(MCPServerContext(data_source=ds))
    fake_draft = LLMReportDraft(
        verdict="high",
        summary="Removed proxies argument in httpx.Client.",
        findings=[
            Finding(
                id="SKILL-001",
                category="signature_changed",
                severity="high",
                description="Removed `proxies` parameter from `httpx.Client`.",
                affected_symbols=["httpx.Client.__init__"],
                evidence=["https://github.com/encode/httpx/releases/tag/0.28.0"],
                confidence="high",
            )
        ],
        recommended_steps=["Replace proxies= with proxy=."],
    )
    llm = _FakeSkillLLM(fake_draft)

    result = await run_skill_mode_agent(
        gateway,
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        llm=llm,
    )
    assert result.called_tools == ["resolve_package", "get_upgrade_signals", "get_evidence_bundle"]
    assert result.tool_errors == 0
    assert result.llm_requests == 1
    assert result.report.mode == "skill"
    assert result.report.verdict == "high"
    # Preserves deterministic signal findings alongside LLM findings.
    assert any(f.deterministic for f in result.report.findings)
    assert any(f.id == "SKILL-001" for f in result.report.findings)
    assert "<untrusted_data" in llm.seen_messages[0][1]["content"]


def test_skill_mode_eval_runner_with_fake_llm(tmp_path: Path) -> None:
    case = make_fixture_case()
    store = populate_memory_store(case)
    snap_dir = tmp_path / "snaps"
    snap_dir.mkdir()
    snap_path = export_snapshot(store, "httpx", "0.27.0", "0.28.0", snap_dir)

    eval_case = EvalCase(
        id="httpx-0.27.0-0.28.0",
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        category="major",
        split="dev",
        expected_verdict="high",
        snapshot_path=str(snap_path),
        gold_findings=[
            GoldFinding(
                id="gold-1",
                category="signature_changed",
                severity="high",
                description="Removed proxies parameter from Client.",
                source_urls=["https://github.com/encode/httpx/releases/tag/0.28.0"],
            )
        ],
    )
    fake_draft = LLMReportDraft(
        verdict="high",
        summary="Removed proxies parameter.",
        findings=[
            Finding(
                id="SKILL-001",
                category="signature_changed",
                severity="high",
                description="Removed proxies parameter from Client.",
                affected_symbols=["httpx.Client.__init__"],
                evidence=["https://github.com/encode/httpx/releases/tag/0.28.0"],
                confidence="high",
            )
        ],
    )
    llm = _FakeSkillLLM(fake_draft)
    out_file = tmp_path / "skill_eval.json"

    output, written = run_report_eval(
        [eval_case],
        dataset_label="fake-dev",
        case_loader=make_default_case_loader(store),
        llm=llm,
        mode="skill",
        split="dev",
        out_path=out_file,
    )
    assert written == out_file
    assert output.mode == "skill"
    assert output.prompt_versions.get("skill") == "skill_v1"
    assert output.summary.total_cases == 1
    assert output.summary.verdict_match_rate == 1.0
    assert output.cases[0].tool_calls == 3
