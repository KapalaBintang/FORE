import json
from datetime import date
from pathlib import Path
from typing import Any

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


@pytest.mark.asyncio
async def test_signals_node_follows_pagination_cursor_and_reports_cap() -> None:
    from app.agent.gateway import ToolResult
    from app.agent.signals_node import make_signals_node
    from app.agent.state import initial_agent_state
    from app.agent.synthesize import build_deterministic_report
    from app.report.schema import Coverage

    pages: dict[str | None, dict[str, Any]] = {
        None: {
            "ok": True,
            "total_items": 5,
            "truncated": True,
            "next_cursor": "cursor-p2",
            "next_page_hint": "Truncated by token budget (offset 2/5).",
            "coverage_notes": ["AST out of scope note."],
            "items": [
                {
                    "evidence_id": "ev_sig_1",
                    "url": "https://github.com/encode/httpx/blob/0.27.0/httpx/_client.py",
                    "finding_id": "SIG-API-001",
                    "category": "signature_changed",
                    "severity": "high",
                    "confidence": "high",
                    "affected_symbols": ["httpx.Client.__init__"],
                    "description": "Removed parameter `app` from `httpx.Client.__init__`.",
                },
                {
                    "evidence_id": "ev_sig_2",
                    "url": "https://github.com/encode/httpx/blob/0.27.0/httpx/_client.py",
                    "finding_id": "SIG-API-002",
                    "category": "signature_changed",
                    "severity": "high",
                    "confidence": "high",
                    "affected_symbols": ["httpx.Client.__init__"],
                    "description": "Removed parameter `proxies` from `httpx.Client.__init__`.",
                },
            ],
        },
        "cursor-p2": {
            "ok": True,
            "total_items": 5,
            "truncated": True,
            "next_cursor": "cursor-p3",
            "next_page_hint": "Truncated by token budget (offset 4/5).",
            "coverage_notes": ["AST out of scope note."],
            "items": [
                {
                    "evidence_id": "ev_sig_3",
                    "url": "https://github.com/encode/httpx/blob/0.27.0/httpx/_api.py",
                    "finding_id": "SIG-API-003",
                    "category": "signature_changed",
                    "severity": "high",
                    "confidence": "high",
                    "affected_symbols": ["httpx.get"],
                    "description": "Removed parameter `cert` from `httpx.get`.",
                },
                {
                    "evidence_id": "ev_sig_4",
                    "url": "https://github.com/encode/httpx/blob/0.27.0/httpx/_api.py",
                    "finding_id": "SIG-API-004",
                    "category": "signature_changed",
                    "severity": "high",
                    "confidence": "high",
                    "affected_symbols": ["httpx.get"],
                    "description": "Removed parameter `proxies` from `httpx.get`.",
                },
            ],
        },
        "cursor-p3": {
            "ok": True,
            "total_items": 5,
            "truncated": False,
            "next_cursor": None,
            "next_page_hint": None,
            "coverage_notes": ["AST out of scope note."],
            "items": [
                {
                    "evidence_id": "ev_sig_5",
                    "url": "https://pypi.org/pypi/httpx/0.28.0/json",
                    "finding_id": "SIG-DEP-001",
                    "category": "dependency_changed",
                    "severity": "medium",
                    "confidence": "high",
                    "affected_symbols": ["sniffio"],
                    "description": "Removed base dependency `sniffio`.",
                },
            ],
        },
    }

    class _PagedFakeGateway:
        def __init__(self) -> None:
            self.cursors_requested: list[str | None] = []

        async def call(self, tool_name: str, arguments: dict[str, Any]) -> ToolResult:
            assert tool_name == "get_upgrade_signals"
            cur = arguments.get("cursor")
            self.cursors_requested.append(cur)
            return ToolResult(tool_name=tool_name, ok=True, data=pages[cur])

    # 1. Follows cursor across all 3 pages and collects all 5/5 deterministic findings.
    gw = _PagedFakeGateway()
    store = EvidenceStore()
    node = make_signals_node(gw, store)
    state = initial_agent_state("httpx", "0.27.0", "0.28.0")
    state["coverage"] = Coverage(sources_found=["mapped_tags", "releases", "changelog", "compare"])

    out = await node(state)
    assert gw.cursors_requested == [None, "cursor-p2", "cursor-p3"]
    assert len(out["findings"]) == 5
    assert out["signals_seen"] == 5
    assert out["signals_total"] == 5
    assert out["coverage"].truncated is False
    assert not any("Truncated by token budget" in n for n in out["coverage"].truncation_notes)

    # 2. When hard cap is reached (max_pages=2 -> 4/5 items), Coverage and summary say so.
    gw_cap = _PagedFakeGateway()
    store_cap = EvidenceStore()
    node_cap = make_signals_node(gw_cap, store_cap, max_pages=2)
    state_cap = initial_agent_state("httpx", "0.27.0", "0.28.0")
    state_cap["coverage"] = Coverage(
        sources_found=["mapped_tags", "releases", "changelog", "compare"]
    )
    out_cap = await node_cap(state_cap)
    assert gw_cap.cursors_requested == [None, "cursor-p2"]
    assert len(out_cap["findings"]) == 4
    assert out_cap["signals_seen"] == 4
    assert out_cap["signals_total"] == 5
    assert out_cap["coverage"].truncated is True
    assert any("4/5" in n for n in out_cap["coverage"].truncation_notes)

    state_cap["findings"] = out_cap["findings"]
    state_cap["coverage"] = out_cap["coverage"]
    report = build_deterministic_report(state_cap)
    assert "4/5" in report.summary
    assert "capped" in report.summary.lower()


def test_dedup_preserves_distinct_deterministic_findings_on_same_symbol() -> None:
    from app.agent.dedup import deduplicate_findings
    from app.report.schema import Finding

    f_app = Finding(
        id="SIG-API-004",
        category="signature_changed",
        severity="high",
        description="Removed parameter `app` from `httpx.Client.__init__`.",
        affected_symbols=["httpx.Client.__init__"],
        evidence=["https://github.com/encode/httpx/blob/0.27.0/httpx/_client.py"],
        evidence_ids=["ev_app"],
        confidence="high",
        deterministic=True,
    )
    f_proxies = Finding(
        id="SIG-API-005",
        category="signature_changed",
        severity="high",
        description="Removed parameter `proxies` from `httpx.Client.__init__`.",
        affected_symbols=["httpx.Client.__init__"],
        evidence=["https://github.com/encode/httpx/blob/0.27.0/httpx/_client.py"],
        evidence_ids=["ev_proxies"],
        confidence="high",
        deterministic=True,
    )
    f_llm_dup = Finding(
        id="LLM-001",
        category="signature_changed",
        severity="high",
        description="The `proxies` argument was removed from `httpx.Client.__init__`.",
        affected_symbols=["httpx.Client.__init__"],
        evidence=["https://github.com/encode/httpx/releases/tag/0.28.0"],
        evidence_ids=["ev_rel"],
        confidence="high",
        deterministic=False,
    )

    deduped = deduplicate_findings([f_app, f_proxies, f_llm_dup])
    assert len(deduped) == 2
    descs = [f.description for f in deduped]
    assert any("`app`" in d for d in descs)
    assert any("`proxies`" in d for d in descs)


@pytest.mark.asyncio
async def test_graph_and_impact_scan_detect_client_proxies_across_multipage_signals(
    tmp_path: Path,
) -> None:
    from app.impact.scan import scan_local_project

    case = make_fixture_case()
    assert case.compare_result is not None
    case.compare_result.files.extend(
        [
            ChangedFile(filename="httpx/__init__.py", status="modified"),
            ChangedFile(filename="httpx/_client.py", status="modified"),
            ChangedFile(filename="httpx/_api.py", status="modified"),
        ]
    )
    snap_dir = tmp_path / "snap_multi"
    export_snapshot_with_stats(
        populate_memory_store(case),
        "httpx",
        "0.27.0",
        "0.28.0",
        snap_dir,
        snapshot_date=date(2026, 3, 15),
        file_contents=[
            SnapshotFileContent(
                path="httpx/__init__.py",
                from_ref="0.27.0",
                to_ref="0.28.0",
                from_content=(
                    "from ._client import Client\nfrom ._api import get, post\n"
                    '__all__ = ["Client", "get", "post"]\n'
                ),
                to_content=(
                    "from ._client import Client\nfrom ._api import get, post\n"
                    '__all__ = ["Client", "get", "post"]\n'
                ),
                from_url="https://github.com/encode/httpx/blob/0.27.0/httpx/__init__.py",
                to_url="https://github.com/encode/httpx/blob/0.28.0/httpx/__init__.py",
            ),
            SnapshotFileContent(
                path="httpx/_client.py",
                from_ref="0.27.0",
                to_ref="0.28.0",
                from_content=(
                    "class Client:\n"
                    "    def __init__(self, *, app=None, proxies=None, timeout=5):\n"
                    "        pass\n"
                ),
                to_content="class Client:\n    def __init__(self, *, timeout=5):\n        pass\n",
                from_url="https://github.com/encode/httpx/blob/0.27.0/httpx/_client.py",
                to_url="https://github.com/encode/httpx/blob/0.28.0/httpx/_client.py",
            ),
            SnapshotFileContent(
                path="httpx/_api.py",
                from_ref="0.27.0",
                to_ref="0.28.0",
                from_content=(
                    "def get(url, *, cert=None, proxies=None): ...\n"
                    "def post(url, *, cert=None, proxies=None): ...\n"
                ),
                to_content="def get(url): ...\ndef post(url): ...\n",
                from_url="https://github.com/encode/httpx/blob/0.27.0/httpx/_api.py",
                to_url="https://github.com/encode/httpx/blob/0.28.0/httpx/_api.py",
            ),
        ],
    )

    # Force multi-page pagination on get_upgrade_signals with a small max_response_tokens budget.
    ds = EvidenceDataSource(mode="snapshot", snapshot_dir=snap_dir)
    gateway = InProcessToolGateway(MCPServerContext(data_source=ds, max_response_tokens=450))

    llm = _SchemaAwareFakeLLM(
        classify_responses=[GroupClassificationOutput() for _ in range(4)],
        synthesize_responses=[
            SynthesisDraft(
                verdict="high",
                summary="High risk from deterministic signals.",
                recommended_steps=["Update Client(proxies=...) calls."],
            )
        ],
        verify_responses=[],
    )

    final = await run_agent_graph(
        gateway,
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        llm=llm,
        signals_enabled=True,
        evidence_store=EvidenceStore(),
        budgets=AgentBudgets(max_llm_requests=8, max_replan_loops=0),
    )
    report = final["report"]
    assert report is not None
    # All deterministic signals (metadata + grouped proxies/cert + app) collected across pages.
    assert final["signals_seen"] == final["signals_total"]
    assert final["signals_total"] >= 5
    proxies_findings = [
        f
        for f in report.findings
        if "`proxies`" in f.description and "httpx.Client.__init__" in f.affected_symbols
    ]
    assert len(proxies_findings) == 1
    assert set(proxies_findings[0].affected_symbols) == {
        "httpx.Client.__init__",
        "httpx.get",
        "httpx.post",
    }
    assert len(proxies_findings[0].evidence) == 3
    assert report.finding_counts.deterministic == len(report.findings)
    assert report.finding_counts.llm == 0
    assert any(
        "`app`" in f.description and f.affected_symbols == ["httpx.Client.__init__"]
        for f in report.findings
    )

    # Impact scan on a fixture calling h.Client(proxies=...) matches the proxies finding.
    user_proj = tmp_path / "consumer"
    user_proj.mkdir()
    (user_proj / "requirements.txt").write_text("httpx==0.27.0\n", encoding="utf-8")
    (user_proj / "app_client.py").write_text(
        "import httpx as h\n"
        "def make_client():\n"
        "    return h.Client(proxies='http://proxy.local')\n",
        encoding="utf-8",
    )

    impact = scan_local_project(
        user_proj,
        package="httpx",
        to_version="0.28.0",
        findings=report.findings,
    )
    assert any(
        h.file_path == "app_client.py"
        and h.line == 3
        and "proxies" in h.reason
        and h.symbol == "httpx.Client.__init__"
        for h in impact.affects_project
    )


@pytest.mark.asyncio
async def test_deterministic_symbol_grounding_marks_absent_package_symbols_without_dropping(
    tmp_path: Path,
) -> None:
    from app.report.render import render_report_markdown

    case = make_fixture_case()
    assert case.compare_result is not None
    case.compare_result.files.extend(
        [
            ChangedFile(filename="httpx/__init__.py", status="modified"),
            ChangedFile(filename="httpx/_client.py", status="modified"),
        ]
    )
    snap_dir = tmp_path / "snap_grounding"
    export_snapshot_with_stats(
        populate_memory_store(case),
        "httpx",
        "0.27.0",
        "0.28.0",
        snap_dir,
        snapshot_date=date(2026, 3, 15),
        file_contents=[
            SnapshotFileContent(
                path="httpx/__init__.py",
                from_ref="0.27.0",
                to_ref="0.28.0",
                from_content='from ._client import Client\n__all__ = ["Client"]\n',
                to_content='from ._client import Client\n__all__ = ["Client"]\n',
                from_url="https://github.com/encode/httpx/blob/0.27.0/httpx/__init__.py",
                to_url="https://github.com/encode/httpx/blob/0.28.0/httpx/__init__.py",
            ),
            SnapshotFileContent(
                path="httpx/_client.py",
                from_ref="0.27.0",
                to_ref="0.28.0",
                from_content="class Client:\n    def __init__(self, *, verify=True): ...\n",
                to_content="class Client:\n    def __init__(self, *, verify=True): ...\n",
                from_url="https://github.com/encode/httpx/blob/0.27.0/httpx/_client.py",
                to_url="https://github.com/encode/httpx/blob/0.28.0/httpx/_client.py",
            ),
        ],
    )

    ds = EvidenceDataSource(mode="snapshot", snapshot_dir=snap_dir)
    gateway = InProcessToolGateway(MCPServerContext(data_source=ds))

    # Inspect the real changelog evidence_id by letting the fake LLM extract it from the prompt.
    class _GroundingFakeLLM(_SchemaAwareFakeLLM):
        def chat(
            self,
            messages: Any,
            *,
            tools: Any = None,
            response_schema: Any = None,
            temperature: float = 0.0,
        ) -> Any:
            if response_schema is GroupClassificationOutput and not self._injected:
                self._injected = True
                import re

                user_text = "\n".join(
                    m.content if hasattr(m, "content") else m["content"] for m in messages
                )
                match = re.search(r"\[evidence_id=(ev_[a-f0-9]+)\]", user_text)
                assert match is not None
                ev_id = match.group(1)
                self._classify[0] = GroupClassificationOutput(
                    findings=[
                        ClassifiedFinding(
                            category="api_removed",
                            severity="medium",
                            affected_symbols=["httpx.SSLContext"],
                            evidence_ids=[ev_id],
                            confidence="medium",
                            description="Removed httpx.SSLContext helper.",
                        ),
                        ClassifiedFinding(
                            category="deprecation",
                            severity="medium",
                            affected_symbols=["httpx.Client"],
                            evidence_ids=[ev_id],
                            confidence="high",
                            description="Passing verify as a string to httpx.Client is deprecated.",
                        ),
                    ]
                )
            return super().chat(
                messages, tools=tools, response_schema=response_schema, temperature=temperature
            )

    llm = _GroundingFakeLLM(
        classify_responses=[GroupClassificationOutput() for _ in range(4)],
        synthesize_responses=[
            SynthesisDraft(
                verdict="high",
                summary="Summary with LLM findings.",
                recommended_steps=["Verify SSL configuration."],
            )
        ],
        verify_responses=[
            CitationVerifyBatchOutput(
                results=[
                    CitationCheckDecision(finding_id="F-001", supported=True),
                    CitationCheckDecision(finding_id="F-002", supported=True),
                ]
            )
        ],
    )
    llm._injected = False

    final = await run_agent_graph(
        gateway,
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        llm=llm,
        signals_enabled=True,
        evidence_store=EvidenceStore(),
        budgets=AgentBudgets(max_llm_requests=8, max_replan_loops=0),
    )
    report = final["report"]
    assert report is not None

    # Both LLM findings are kept (not dropped).
    ssl_finding = next(
        (f for f in report.findings if "httpx.SSLContext" in f.affected_symbols), None
    )
    client_finding = next(
        (
            f
            for f in report.findings
            if not f.deterministic and "httpx.Client" in f.affected_symbols
        ),
        None,
    )
    assert ssl_finding is not None
    assert client_finding is not None

    # Absent symbol is marked symbol_not_found in JSON and markdown; present symbol is grounded.
    assert ssl_finding.grounding == "symbol_not_found"
    assert ssl_finding.grounding_note is not None
    assert "httpx.SSLContext" in ssl_finding.grounding_note
    assert client_finding.grounding != "symbol_not_found"

    payload = json.loads(report.model_dump_json())
    ssl_json = next(
        item for item in payload["findings"] if "httpx.SSLContext" in item["affected_symbols"]
    )
    assert ssl_json["grounding"] == "symbol_not_found"

    md = render_report_markdown(report)
    assert "symbol_not_found" in md
    assert "httpx.SSLContext" in md
    # Zero extra LLM calls for grounding (4 classify + 1 synthesize + 1 verify = 6).
    assert final["requests_used"] == 6


@pytest.mark.asyncio
async def test_large_public_symbols_never_breaks_signals_and_unavailable_signals_warn_prominently(
    tmp_path: Path,
) -> None:
    from app.agent.gateway import ToolResult
    from app.mcp_server.errors import MCPErrorPayload
    from app.report.render import render_report_markdown

    # 1. Synthetic package whose public_symbols alone exceed max_response_tokens (600 tokens).
    case = make_fixture_case()
    assert case.compare_result is not None
    case.compare_result.files.extend(
        [
            ChangedFile(filename="httpx/__init__.py", status="modified"),
            ChangedFile(filename="httpx/_big.py", status="modified"),
        ]
    )
    extra_names = [f"VeryLongExportedSymbolNameNumber{i:03d}" for i in range(120)]
    all_names = ["Client", *extra_names]
    init_src = f"from ._big import {', '.join(all_names)}\n__all__ = {all_names!r}\n"
    big_from = (
        "class Client:\n    def __init__(self, *, proxies=None): ...\n\n"
        + "\n".join(
            f"def {n}(alpha=1, beta=2, gamma=3, delta=4, epsilon=5): pass" for n in extra_names
        )
        + "\n"
    )
    big_to = (
        "class Client:\n    def __init__(self): ...\n\n"
        + "\n".join(
            f"def {n}(alpha=1, beta=2, gamma=3, delta=4, epsilon=5): pass" for n in extra_names
        )
        + "\n"
    )

    snap_dir = tmp_path / "snap_huge_syms"
    export_snapshot_with_stats(
        populate_memory_store(case),
        "httpx",
        "0.27.0",
        "0.28.0",
        snap_dir,
        snapshot_date=date(2026, 3, 15),
        file_contents=[
            SnapshotFileContent(
                path="httpx/__init__.py",
                from_ref="0.27.0",
                to_ref="0.28.0",
                from_content=init_src,
                to_content=init_src,
                from_url="https://github.com/encode/httpx/blob/0.27.0/httpx/__init__.py",
                to_url="https://github.com/encode/httpx/blob/0.28.0/httpx/__init__.py",
            ),
            SnapshotFileContent(
                path="httpx/_big.py",
                from_ref="0.27.0",
                to_ref="0.28.0",
                from_content=big_from,
                to_content=big_to,
                from_url="https://github.com/encode/httpx/blob/0.27.0/httpx/_big.py",
                to_url="https://github.com/encode/httpx/blob/0.28.0/httpx/_big.py",
            ),
        ],
    )

    ds = EvidenceDataSource(mode="snapshot", snapshot_dir=snap_dir)
    # Tight response cap: 120 long symbol names alone exceed 600 tokens!
    gateway = InProcessToolGateway(MCPServerContext(data_source=ds, max_response_tokens=600))
    llm = _SchemaAwareFakeLLM(
        classify_responses=[GroupClassificationOutput() for _ in range(4)],
        synthesize_responses=[
            SynthesisDraft(
                verdict="high",
                summary="High risk from deterministic proxies removal.",
                recommended_steps=["Update Client(proxies=...) calls."],
            )
        ],
        verify_responses=[],
    )

    final = await run_agent_graph(
        gateway,
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        llm=llm,
        signals_enabled=True,
        evidence_store=EvidenceStore(),
        budgets=AgentBudgets(max_llm_requests=8, max_replan_loops=0),
    )
    report = final["report"]
    assert report is not None
    assert final["signals_seen"] >= 2
    assert any("`proxies`" in f.description for f in report.findings)
    assert "httpx.Client" in final["public_api_symbols"]
    assert len(final["public_api_symbols"]) >= 120

    # 2. If signals fail/are unavailable for any reason, summary first line & verdict section warn.
    class _FailingSignalsGateway:
        def __init__(self, inner: InProcessToolGateway) -> None:
            self._inner = inner

        async def call(self, tool_name: str, arguments: dict[str, Any]) -> ToolResult:
            if tool_name == "get_upgrade_signals":
                return ToolResult(
                    tool_name=tool_name,
                    ok=False,
                    error=MCPErrorPayload(
                        code="truncated",
                        message="Simulated signals tool failure.",
                        retryable=False,
                    ),
                )
            return await self._inner.call(tool_name, arguments)

    fail_llm = _SchemaAwareFakeLLM(
        classify_responses=[GroupClassificationOutput() for _ in range(4)],
        synthesize_responses=[
            SynthesisDraft(
                verdict="low",
                summary="No changelog issues found.",
                recommended_steps=["Run tests."],
            )
        ],
        verify_responses=[],
    )
    final_fail = await run_agent_graph(
        _FailingSignalsGateway(gateway),  # type: ignore[arg-type]
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        llm=fail_llm,
        signals_enabled=True,
        evidence_store=EvidenceStore(),
        budgets=AgentBudgets(max_llm_requests=8, max_replan_loops=0),
    )
    rep_fail = final_fail["report"]
    assert rep_fail is not None
    assert rep_fail.signals_status == "unavailable"
    first_line = rep_fail.summary.splitlines()[0]
    assert "signals" in first_line.lower() and "unavailable" in first_line.lower()
    md_fail = render_report_markdown(rep_fail)
    verdict_block = md_fail.split("## Findings", 1)[0]
    assert "unavailable" in verdict_block.lower() and "signals" in verdict_block.lower()


@pytest.mark.asyncio
async def test_three_state_grounding_params_uncaptured_descriptions_and_recommended_steps(
    tmp_path: Path,
) -> None:
    from app.report.render import render_report_markdown

    case = make_fixture_case()
    assert case.compare_result is not None
    case.compare_result.files.extend(
        [
            ChangedFile(filename="httpx/__init__.py", status="modified"),
            ChangedFile(filename="httpx/_client.py", status="modified"),
        ]
    )
    # httpx/_missing.py is intentionally NOT captured so ExternalHelper is uncaptured.
    snap_dir = tmp_path / "snap_three_state"
    export_snapshot_with_stats(
        populate_memory_store(case),
        "httpx",
        "0.27.0",
        "0.28.0",
        snap_dir,
        snapshot_date=date(2026, 3, 15),
        file_contents=[
            SnapshotFileContent(
                path="httpx/__init__.py",
                from_ref="0.27.0",
                to_ref="0.28.0",
                from_content=(
                    "from ._client import Client\n"
                    "from ._missing import ExternalHelper\n"
                    '__all__ = ["Client", "ExternalHelper"]\n'
                ),
                to_content=(
                    "from ._client import Client\n"
                    "from ._missing import ExternalHelper\n"
                    '__all__ = ["Client", "ExternalHelper"]\n'
                ),
                from_url="https://github.com/encode/httpx/blob/0.27.0/httpx/__init__.py",
                to_url="https://github.com/encode/httpx/blob/0.28.0/httpx/__init__.py",
            ),
            SnapshotFileContent(
                path="httpx/_client.py",
                from_ref="0.27.0",
                to_ref="0.28.0",
                from_content=(
                    "class Client:\n    def __init__(self, *, proxies=None, verify=True): ...\n"
                ),
                to_content=(
                    "class Client:\n    def __init__(self, *, proxy=None, verify=True): ...\n"
                ),
                from_url="https://github.com/encode/httpx/blob/0.27.0/httpx/_client.py",
                to_url="https://github.com/encode/httpx/blob/0.28.0/httpx/_client.py",
            ),
        ],
    )

    ds = EvidenceDataSource(mode="snapshot", snapshot_dir=snap_dir)
    gateway = InProcessToolGateway(MCPServerContext(data_source=ds))

    class _ThreeStateFakeLLM(_SchemaAwareFakeLLM):
        def chat(
            self,
            messages: Any,
            *,
            tools: Any = None,
            response_schema: Any = None,
            temperature: float = 0.0,
        ) -> Any:
            if response_schema is GroupClassificationOutput and not self._injected:
                self._injected = True
                import re

                user_text = "\n".join(
                    m.content if hasattr(m, "content") else m["content"] for m in messages
                )
                match = re.search(r"\[evidence_id=(ev_[a-f0-9]+)\]", user_text)
                assert match is not None
                ev_id = match.group(1)
                self._classify[0] = GroupClassificationOutput(
                    findings=[
                        # 1. <owner>.<param> -> grounded (proxies was a param of Client.__init__)
                        ClassifiedFinding(
                            category="deprecation",
                            severity="medium",
                            affected_symbols=["httpx.Client.proxies"],
                            evidence_ids=[ev_id],
                            confidence="high",
                            description="httpx.Client.proxies was deprecated then removed.",
                        ),
                        # 2. Defining module absent from snapshot -> cannot_check
                        ClassifiedFinding(
                            category="behavior_changed",
                            severity="medium",
                            affected_symbols=["httpx.ExternalHelper"],
                            evidence_ids=[ev_id],
                            confidence="medium",
                            description="Changed behavior of httpx.ExternalHelper.",
                        ),
                        # 3. Absent symbol ONLY in description -> symbol_not_found
                        ClassifiedFinding(
                            category="config_changed",
                            severity="medium",
                            affected_symbols=[],
                            evidence_ids=[ev_id],
                            confidence="medium",
                            description="Pass ssl_context=httpx.SSLContext(...) for custom TLS.",
                        ),
                    ]
                )
            return super().chat(
                messages, tools=tools, response_schema=response_schema, temperature=temperature
            )

    llm = _ThreeStateFakeLLM(
        classify_responses=[GroupClassificationOutput() for _ in range(4)],
        synthesize_responses=[
            SynthesisDraft(
                verdict="high",
                summary="Summary",
                recommended_steps=[
                    "Migrate TLS config to ssl_context=httpx.SSLContext().",
                    "Use httpx.Client(proxy=...) instead of proxies.",
                ],
            )
        ],
        verify_responses=[CitationVerifyBatchOutput(results=[])],
    )
    llm._injected = False

    final = await run_agent_graph(
        gateway,
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        llm=llm,
        signals_enabled=True,
        evidence_store=EvidenceStore(),
        budgets=AgentBudgets(max_llm_requests=8, max_replan_loops=0),
    )
    report = final["report"]
    assert report is not None

    f_param = next(f for f in report.findings if "httpx.Client.proxies" in f.affected_symbols)
    f_uncap = next(f for f in report.findings if "httpx.ExternalHelper" in f.affected_symbols)
    f_desc = next(f for f in report.findings if "httpx.SSLContext" in f.description)

    assert f_param.grounding == "grounded"
    assert f_uncap.grounding == "cannot_check"
    assert f_desc.grounding == "symbol_not_found"
    assert f_desc.grounding_note is not None and "httpx.SSLContext" in f_desc.grounding_note

    # Recommended step mentioning httpx.SSLContext is flagged, NOT removed!
    assert len(report.recommended_steps) == 2
    assert any("httpx.SSLContext" in s for s in report.recommended_steps)
    assert len(report.step_grounding) == 2
    assert report.step_grounding[0].grounding == "symbol_not_found"
    assert "httpx.SSLContext" in report.step_grounding[0].missing_symbols
    assert report.step_grounding[1].grounding == "grounded"

    md = render_report_markdown(report)
    assert "cannot_check" in md
    assert "symbol_not_found" in md
    steps_block = md.split("## Recommended steps", 1)[1].split("## Coverage", 1)[0]
    assert "httpx.SSLContext" in steps_block
    assert "symbol_not_found" in steps_block or "ungrounded" in steps_block.lower()


def test_grounding_enumerates_inherited_public_methods_like_build_request() -> None:
    from app.report.schema import Finding
    from app.signals.api_diff import diff_public_api, ground_llm_findings

    init_fc = SnapshotFileContent(
        path="httpx/__init__.py",
        from_ref="0.27.0",
        to_ref="0.28.0",
        from_content=(
            'from ._client import AsyncClient, Client\n__all__ = ["Client", "AsyncClient"]\n'
        ),
        to_content=(
            'from ._client import AsyncClient, Client\n__all__ = ["Client", "AsyncClient"]\n'
        ),
    )
    client_fc = SnapshotFileContent(
        path="httpx/_client.py",
        from_ref="0.27.0",
        to_ref="0.28.0",
        from_content=(
            "class BaseClient:\n"
            "    def build_request(self, method, url, *, json=None): ...\n\n"
            "class Client(BaseClient):\n"
            "    def __init__(self, *, proxies=None): ...\n\n"
            "class AsyncClient(BaseClient):\n"
            "    def __init__(self, *, proxies=None): ...\n"
        ),
        to_content=(
            "class BaseClient:\n"
            "    def build_request(self, method, url, *, json=None): ...\n\n"
            "class Client(BaseClient):\n"
            "    def __init__(self): ...\n\n"
            "class AsyncClient(BaseClient):\n"
            "    def __init__(self): ...\n"
        ),
    )
    batch = diff_public_api([init_fc, client_fc], version_window="0.27.0..0.28.0")
    assert "httpx.Client.build_request" in batch.public_symbols
    assert "httpx.AsyncClient.build_request" in batch.public_symbols

    f_sync = Finding(
        id="F-1",
        category="behavior_changed",
        severity="medium",
        description="httpx.Client.build_request uses compact JSON.",
        affected_symbols=["httpx.Client.build_request"],
        evidence=["https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md"],
        deterministic=False,
    )
    f_async = Finding(
        id="F-2",
        category="behavior_changed",
        severity="medium",
        description="httpx.AsyncClient.build_request uses compact JSON.",
        affected_symbols=["httpx.AsyncClient.build_request"],
        evidence=["https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md"],
        deterministic=False,
    )
    grounded = ground_llm_findings(
        [f_sync, f_async],
        package="httpx",
        public_symbols=batch.public_symbols,
        symbol_params=batch.symbol_params,
        uncaptured_symbols=batch.uncaptured_symbols,
    )
    assert grounded[0].grounding == "grounded"
    assert grounded[1].grounding == "grounded"


def test_grounding_marks_private_segment_as_cannot_check_with_reason() -> None:
    from app.report.schema import Finding
    from app.signals.api_diff import ground_llm_findings

    f_priv = Finding(
        id="F-PRIV",
        category="behavior_changed",
        severity="medium",
        description="Internal URL parsing in httpx._urlparse changed.",
        affected_symbols=["httpx._urlparse"],
        evidence=["https://github.com/encode/httpx/pull/3371"],
        deterministic=False,
    )
    grounded = ground_llm_findings(
        [f_priv],
        package="httpx",
        public_symbols=["httpx.Client", "httpx.URL"],
    )
    assert grounded[0].grounding == "cannot_check"
    assert grounded[0].grounding_note is not None
    assert "private module, outside the public API diff" in grounded[0].grounding_note


def test_grounding_marks_class_attribute_or_constant_as_cannot_check_not_missing() -> None:
    from app.report.schema import Finding
    from app.signals.api_diff import ground_llm_findings

    f_attr = Finding(
        id="F-ATTR",
        category="behavior_changed",
        severity="low",
        description="httpx.Client.ATTRIBUTE behavior changed.",
        affected_symbols=["httpx.Client.ATTRIBUTE"],
        evidence=["https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md"],
        deterministic=False,
    )
    f_const = Finding(
        id="F-CONST",
        category="config_changed",
        severity="low",
        description="httpx.DEFAULT_TIMEOUT_CONFIG updated.",
        affected_symbols=["httpx.DEFAULT_TIMEOUT_CONFIG"],
        evidence=["https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md"],
        deterministic=False,
    )
    f_absent = Finding(
        id="F-ABSENT",
        category="api_removed",
        severity="medium",
        description="Removed httpx.SSLContext.",
        affected_symbols=["httpx.SSLContext"],
        evidence=["https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md"],
        deterministic=False,
    )
    grounded = ground_llm_findings(
        [f_attr, f_const, f_absent],
        package="httpx",
        public_symbols=["httpx.Client", "httpx.Client.__init__"],
    )
    assert grounded[0].grounding == "cannot_check"
    assert grounded[1].grounding == "cannot_check"
    assert grounded[2].grounding == "symbol_not_found"


@pytest.mark.asyncio
async def test_graph_classify_then_followup_preserves_app_cert_proxies_and_impact_hits(
    tmp_path: Path,
) -> None:
    """Real graph through classify then followup must keep app/cert/proxies distinct."""
    import re

    from app.agent.gateway import ToolResult
    from app.impact.scan import scan_local_project
    from app.llm.base import LLMResponse, LLMUsage

    case = make_fixture_case()
    assert case.compare_result is not None
    case.compare_result.files.extend(
        [
            ChangedFile(filename="httpx/__init__.py", status="modified"),
            ChangedFile(filename="httpx/_client.py", status="modified"),
            ChangedFile(filename="httpx/_api.py", status="modified"),
        ]
    )
    snap_dir = tmp_path / "snap_followup_dedup"
    export_snapshot_with_stats(
        populate_memory_store(case),
        "httpx",
        "0.27.0",
        "0.28.0",
        snap_dir,
        snapshot_date=date(2026, 3, 15),
        file_contents=[
            SnapshotFileContent(
                path="httpx/__init__.py",
                from_ref="0.27.0",
                to_ref="0.28.0",
                from_content=(
                    "from ._client import AsyncClient, Client\n"
                    "from ._api import get, post\n"
                    '__all__ = ["AsyncClient", "Client", "get", "post"]\n'
                ),
                to_content=(
                    "from ._client import AsyncClient, Client\n"
                    "from ._api import get, post\n"
                    '__all__ = ["AsyncClient", "Client", "get", "post"]\n'
                ),
                from_url="https://github.com/encode/httpx/blob/0.27.0/httpx/__init__.py",
                to_url="https://github.com/encode/httpx/blob/0.28.0/httpx/__init__.py",
            ),
            SnapshotFileContent(
                path="httpx/_client.py",
                from_ref="0.27.0",
                to_ref="0.28.0",
                from_content=(
                    "class Client:\n"
                    "    def __init__(self, *, app=None, cert=None, proxies=None, timeout=5):\n"
                    "        pass\n"
                    "class AsyncClient:\n"
                    "    def __init__(self, *, app=None, cert=None, proxies=None, timeout=5):\n"
                    "        pass\n"
                ),
                to_content=(
                    "class Client:\n"
                    "    def __init__(self, *, timeout=5):\n"
                    "        pass\n"
                    "class AsyncClient:\n"
                    "    def __init__(self, *, timeout=5):\n"
                    "        pass\n"
                ),
                from_url="https://github.com/encode/httpx/blob/0.27.0/httpx/_client.py",
                to_url="https://github.com/encode/httpx/blob/0.28.0/httpx/_client.py",
            ),
            SnapshotFileContent(
                path="httpx/_api.py",
                from_ref="0.27.0",
                to_ref="0.28.0",
                from_content=(
                    "def get(url, *, cert=None, proxies=None): ...\n"
                    "def post(url, *, cert=None, proxies=None): ...\n"
                ),
                to_content="def get(url): ...\ndef post(url): ...\n",
                from_url="https://github.com/encode/httpx/blob/0.27.0/httpx/_api.py",
                to_url="https://github.com/encode/httpx/blob/0.28.0/httpx/_api.py",
            ),
        ],
    )

    base_gw = InProcessToolGateway(
        MCPServerContext(data_source=EvidenceDataSource(mode="snapshot", snapshot_dir=snap_dir))
    )

    class _FollowupAugmentingGateway:
        def __init__(self) -> None:
            self._issue_calls = 0

        async def call(self, name: str, arguments: dict[str, Any]) -> ToolResult:
            if name == "search_issues":
                self._issue_calls += 1
                if self._issue_calls > 1 and arguments.get("query"):
                    return ToolResult(
                        tool_name=name,
                        ok=True,
                        data={
                            "items": [
                                {
                                    "evidence_id": "ev_followup_issue_3424",
                                    "source_type": "issue",
                                    "url": "https://github.com/encode/httpx/issues/3424",
                                    "snippet": "proxies kwarg removed in 0.28.0",
                                    "number": 3424,
                                    "title": "proxies argument removed in 0.28.0",
                                    "body": "Client(proxies=...) fails in 0.28.0.",
                                    "state": "open",
                                    "comments": 3,
                                    "untrusted": True,
                                }
                            ],
                            "total_items": 1,
                            "truncated": False,
                            "next_cursor": None,
                        },
                    )
            return await base_gw.call(name, arguments)

    class _SharedChangelogFakeLLM:
        def chat(
            self,
            messages: Any,
            *,
            tools: Any = None,
            response_schema: Any = None,
            temperature: float = 0.0,
        ) -> LLMResponse:
            del tools, temperature
            user_text = "\n".join(
                m.content if hasattr(m, "content") else str(m.get("content", "")) for m in messages
            )
            ev_ids = re.findall(r"\[evidence_id=(ev_[A-Za-z0-9_]+)\]", user_text)
            if response_schema is GroupClassificationOutput:
                if "Evidence group: notes" in user_text and ev_ids:
                    shared_ev = ev_ids[0]
                    parsed: Any = GroupClassificationOutput(
                        findings=[
                            ClassifiedFinding(
                                category="api_removed",
                                severity="high",
                                confidence="high",
                                description="Removed deprecated `app` parameter.",
                                affected_symbols=["app"],
                                evidence_ids=[shared_ev],
                            ),
                            ClassifiedFinding(
                                category="api_removed",
                                severity="high",
                                confidence="high",
                                description="Removed deprecated `cert` parameter.",
                                affected_symbols=["cert"],
                                evidence_ids=[shared_ev],
                            ),
                            ClassifiedFinding(
                                category="api_removed",
                                severity="high",
                                confidence="high",
                                description="Removed deprecated `proxies` parameter.",
                                affected_symbols=["proxies"],
                                evidence_ids=[shared_ev],
                            ),
                        ]
                    )
                elif "Evidence group: followup" in user_text and ev_ids:
                    parsed = GroupClassificationOutput(
                        findings=[
                            ClassifiedFinding(
                                category="signature_changed",
                                severity="high",
                                confidence="high",
                                description="The `proxies` argument was removed in 0.28.0.",
                                affected_symbols=["httpx.Client"],
                                evidence_ids=[ev_ids[0]],
                            )
                        ]
                    )
                else:
                    parsed = GroupClassificationOutput()
            elif response_schema is SynthesisDraft:
                parsed = SynthesisDraft(
                    verdict="high",
                    summary="Breaking parameter removals in httpx 0.28.0.",
                    recommended_steps=["Remove `proxies` and `app` arguments from Client calls."],
                )
            elif response_schema is CitationVerifyBatchOutput:
                f_ids = re.findall(r"^- (F-\d+)\b", user_text, flags=re.MULTILINE)
                parsed = CitationVerifyBatchOutput(
                    results=[
                        CitationCheckDecision(finding_id=fid, supported=True, reason="ok")
                        for fid in f_ids
                    ]
                )
            else:
                raise AssertionError(f"Unexpected schema: {response_schema}")

            return LLMResponse(
                text=parsed.model_dump_json(),
                parsed=parsed,
                usage=LLMUsage(prompt_tokens=100, completion_tokens=40),
                model="fake/model:free",
                latency=0.01,
                requests_made=1,
            )

    final = await run_agent_graph(
        _FollowupAugmentingGateway(),
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        llm=_SharedChangelogFakeLLM(),
        signals_enabled=True,
        evidence_store=EvidenceStore(),
        budgets=AgentBudgets(max_llm_requests=8, max_replan_loops=1),
    )
    report = final["report"]
    assert report is not None

    # Confirm followup actually ran (so deduplicate_findings executed twice in the graph).
    assert report.run_trace is not None
    ran_nodes = {n["node"] for n in report.run_trace["nodes"] if n["status"] == "ran"}
    assert "classify" in ran_nodes
    assert "followup" in ran_nodes

    det_findings = [
        f for f in report.findings if f.deterministic and f.category == "signature_changed"
    ]
    app_f = [f for f in det_findings if "Removed parameter `app`" in f.description]
    cert_f = [f for f in det_findings if "Removed parameter `cert`" in f.description]
    proxies_f = [f for f in det_findings if "Removed parameter `proxies`" in f.description]

    assert len(app_f) == 1
    assert len(cert_f) == 1
    assert len(proxies_f) == 1
    assert set(app_f[0].affected_symbols) == {"httpx.AsyncClient.__init__", "httpx.Client.__init__"}
    assert set(cert_f[0].affected_symbols) == {
        "httpx.AsyncClient.__init__",
        "httpx.Client.__init__",
        "httpx.get",
        "httpx.post",
    }
    assert set(proxies_f[0].affected_symbols) == {
        "httpx.AsyncClient.__init__",
        "httpx.Client.__init__",
        "httpx.get",
        "httpx.post",
    }

    # Impact scan on a fixture project must report both `proxies` and `app` keyword hits.
    proj = tmp_path / "user_proj"
    proj.mkdir()
    (proj / "requirements.txt").write_text("httpx==0.27.0\n", encoding="utf-8")
    (proj / "main.py").write_text(
        "import httpx as h\n"
        "from httpx import AsyncClient as AC\n\n"
        "h.Client(proxies='http://proxy')\n"
        "AC(app=object())\n",
        encoding="utf-8",
    )
    impact = scan_local_project(
        proj,
        package="httpx",
        to_version="0.28.0",
        findings=report.findings,
    )
    hit_reasons = [hit.reason for hit in impact.affects_project]
    assert any("'proxies'" in r for r in hit_reasons), f"Missing proxies hit: {hit_reasons}"
    assert any("'app'" in r for r in hit_reasons), f"Missing app hit: {hit_reasons}"
