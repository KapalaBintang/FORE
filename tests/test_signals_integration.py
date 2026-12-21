import json
from datetime import date
from pathlib import Path

import pytest
from mcp.client import Client

from app.agent.classify import ClassifiedFinding, GroupClassificationOutput
from app.agent.evidence_store import EvidenceStore
from app.agent.gateway import InProcessToolGateway
from app.agent.graph import run_agent_graph
from app.agent.state import AgentBudgets
from app.agent.synthesize import SynthesisDraft
from app.agent.verify import CitationCheckDecision, CitationVerifyBatchOutput
from app.ingestion.models import ChangedFile, SnapshotFileContent
from app.ingestion.snapshot import export_snapshot_with_stats
from app.mcp_server.data_source import EvidenceDataSource
from app.mcp_server.server import MCPServerContext, create_mcp_server
from tests.test_agent_session_b import _SchemaAwareFakeLLM
from tests.test_mcp_tools import make_fixture_case, populate_memory_store


def _export_httpx_v2_snapshot(out_dir: Path) -> Path:
    case = make_fixture_case()
    assert case.compare_result is not None
    # Add a public module change so AST API diff exercises both metadata + API diff.
    case.compare_result.files.append(
        ChangedFile(
            filename="httpx/client.py",
            status="modified",
            additions=2,
            deletions=4,
            changes=6,
        )
    )
    store = populate_memory_store(case)
    files = [
        SnapshotFileContent(
            path="httpx/client.py",
            from_ref="0.27.0",
            to_ref="0.28.0",
            from_content=(
                "def old_helper(x):\n    return x\n\n"
                "class Client:\n    def __init__(self, proxies=None, timeout=5):\n        pass\n"
            ),
            to_content=(
                "class Client:\n    def __init__(self, proxy=None, timeout=10):\n        pass\n"
            ),
            to_url="https://github.com/encode/httpx/blob/0.28.0/httpx/client.py",
        )
    ]
    stats = export_snapshot_with_stats(
        store,
        "httpx",
        "0.27.0",
        "0.28.0",
        out_dir,
        snapshot_date=date(2026, 3, 15),
        file_contents=files,
    )
    return stats.path


@pytest.mark.asyncio
async def test_mcp_get_upgrade_signals_on_v2_and_v1_snapshots(tmp_path: Path) -> None:
    snap_dir = tmp_path / "v2"
    _export_httpx_v2_snapshot(snap_dir)

    ds = EvidenceDataSource(mode="snapshot", snapshot_dir=snap_dir)
    server = create_mcp_server(MCPServerContext(data_source=ds))

    async with Client(server) as session:
        res = await session.call_tool(
            "get_upgrade_signals",
            {"package": "httpx", "from_version": "0.27.0", "to_version": "0.28.0"},
        )
        assert res.is_error is False
        data = json.loads(res.content[0].text)
        assert data["ok"] is True
        assert data["metadata_complete"] is True
        assert data["api_diff_complete"] is True
        categories = {item["category"] for item in data["items"]}
        assert categories == {
            "python_support_dropped",
            "dependency_changed",
            "api_removed",
            "signature_changed",
        }
        assert all(item["source_type"] == "signal" for item in data["items"])
        assert all(item["evidence_id"].startswith("ev_") for item in data["items"])

    # v1 snapshot (no changed_file_contents) reports reduced coverage instead of erroring.
    v1_dir = tmp_path / "v1"
    v1_case = make_fixture_case()
    assert v1_case.compare_result is not None
    v1_case.compare_result.files.append(ChangedFile(filename="httpx/client.py", status="modified"))
    v1_store = populate_memory_store(v1_case)
    export_snapshot_with_stats(v1_store, "httpx", "0.27.0", "0.28.0", v1_dir)

    ds_v1 = EvidenceDataSource(mode="snapshot", snapshot_dir=v1_dir)
    server_v1 = create_mcp_server(MCPServerContext(data_source=ds_v1))
    async with Client(server_v1) as session:
        res_v1 = await session.call_tool(
            "get_upgrade_signals",
            {"package": "httpx", "from_version": "0.27.0", "to_version": "0.28.0"},
        )
        assert res_v1.is_error is False
        d1 = json.loads(res_v1.content[0].text)
        assert d1["metadata_complete"] is True
        assert d1["api_diff_complete"] is False
        assert any("missing file contents" in note for note in d1["coverage_notes"])


@pytest.mark.asyncio
async def test_graph_with_signals_on_vs_off_and_verify_skips_deterministic_findings(
    tmp_path: Path,
) -> None:
    snap_dir = tmp_path / "snap"
    _export_httpx_v2_snapshot(snap_dir)
    ds = EvidenceDataSource(mode="snapshot", snapshot_dir=snap_dir)
    gateway = InProcessToolGateway(MCPServerContext(data_source=ds))

    # 1. Signals ON, LLM adds NO extra findings -> verify makes 0 LLM calls!
    store_on = EvidenceStore()
    llm_on = _SchemaAwareFakeLLM(
        classify_responses=[GroupClassificationOutput() for _ in range(4)],
        synthesize_responses=[
            SynthesisDraft(
                verdict="high",
                summary="High risk from deterministic Python drop and API changes.",
                recommended_steps=["Upgrade to Python >=3.9 and update Client.proxies."],
            )
        ],
        verify_responses=[],
    )
    final_on = await run_agent_graph(
        gateway,
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        llm=llm_on,
        signals_enabled=True,
        evidence_store=store_on,
        budgets=AgentBudgets(max_llm_requests=8, max_replan_loops=0),
    )

    assert final_on["report"] is not None
    assert final_on["report"].verdict == "high"
    assert len(final_on["report"].findings) >= 4
    assert all(f.deterministic is True for f in final_on["report"].findings)
    # Verify ran deterministically but made 0 LLM calls because all findings are deterministic!
    assert "CitationVerifyBatchOutput" not in llm_on.call_schemas
    assert final_on["requests_used"] == 5  # 4 classify + 1 synthesize

    # 2. Signals OFF -> 0 signal findings, only LLM finding is verified!
    store_off = EvidenceStore()
    llm_off = _SchemaAwareFakeLLM(
        classify_responses=[
            GroupClassificationOutput(
                findings=[
                    ClassifiedFinding(
                        category="behavior_changed",
                        severity="medium",
                        affected_symbols=["Stream"],
                        evidence_ids=[],  # will be skipped/dropped if empty -> use none
                        description="No valid id",
                    )
                ]
            ),
            GroupClassificationOutput(),
            GroupClassificationOutput(),
            GroupClassificationOutput(),
        ],
        synthesize_responses=[
            SynthesisDraft(
                verdict="low",
                summary="No findings without signals.",
                recommended_steps=["Run test suite."],
            )
        ],
        verify_responses=[
            CitationVerifyBatchOutput(
                results=[CitationCheckDecision(finding_id="F-001", supported=True)]
            )
        ],
    )
    final_off = await run_agent_graph(
        gateway,
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        llm=llm_off,
        signals_enabled=False,
        evidence_store=store_off,
        budgets=AgentBudgets(max_llm_requests=8, max_replan_loops=0),
    )
    assert final_off["report"] is not None
    assert final_off["report"].findings == []
    assert final_off["report"].verdict == "low"
