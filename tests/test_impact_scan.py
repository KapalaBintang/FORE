import json
import logging
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from langgraph.checkpoint.memory import MemorySaver
from pydantic import BaseModel

from app.agent.classify import GroupClassificationOutput
from app.agent.evidence_store import EvidenceStore
from app.agent.gateway import InProcessToolGateway
from app.agent.graph import run_agent_graph
from app.agent.state import AgentBudgets
from app.agent.synthesize import SynthesisDraft
from app.cli import _execute_check
from app.config import Settings
from app.db.llm_store import InMemoryLLMStore
from app.db.repository import InMemoryIngestionStore
from app.impact.models import IMPACT_LIMITS_NOTE, ImpactScanError, ImpactScanLimits
from app.impact.requirements import (
    check_target_dependency,
    parse_pyproject_toml_text,
    parse_requirements_txt_text,
)
from app.impact.scan import scan_github_repo, scan_impact, scan_local_project
from app.ingestion.models import (
    ChangedFile,
    ChangelogSection,
    CompareResult,
    PackageVersion,
    Release,
    RepoRef,
    SnapshotFileContent,
    SyncState,
)
from app.ingestion.snapshot import export_snapshot_with_stats
from app.llm.base import ChatMessage, LLMResponse, LLMUsage, normalize_messages
from app.mcp_server.data_source import EvidenceDataSource
from app.mcp_server.server import MCPServerContext
from app.obs.tracing import InMemoryTraceBackend, ReportTracer
from app.report.render import render_report_markdown
from app.report.schema import Finding


def _sample_findings() -> list[Finding]:
    return [
        Finding(
            id="SIG-API-001",
            category="signature_changed",
            severity="high",
            description="Removed parameter `proxies` from `httpx.Client.__init__`.",
            affected_symbols=["httpx.Client.__init__"],
            evidence=["https://github.com/encode/httpx/compare/0.27.0...0.28.0"],
            confidence="high",
            deterministic=True,
        ),
        Finding(
            id="SIG-API-002",
            category="signature_changed",
            severity="high",
            description="Removed parameter `cert` from `httpx.get`.",
            affected_symbols=["httpx.get"],
            evidence=["https://github.com/encode/httpx/compare/0.27.0...0.28.0"],
            confidence="high",
            deterministic=True,
        ),
        Finding(
            id="SIG-API-003",
            category="api_removed",
            severity="high",
            description="Removed public function `httpx.legacy_helper`.",
            affected_symbols=["httpx.legacy_helper"],
            evidence=["https://github.com/encode/httpx/compare/0.27.0...0.28.0"],
            confidence="high",
            deterministic=True,
        ),
        Finding(
            id="SIG-API-004",
            category="api_removed",
            severity="high",
            description="Removed public method `httpx.Client.old_send`.",
            affected_symbols=["httpx.Client.old_send"],
            evidence=["https://github.com/encode/httpx/compare/0.27.0...0.28.0"],
            confidence="high",
            deterministic=True,
        ),
        Finding(
            id="SIG-API-005",
            category="api_removed",
            severity="high",
            description="Removed public class `httpx.UnusedClass`.",
            affected_symbols=["httpx.UnusedClass"],
            evidence=["https://github.com/encode/httpx/compare/0.27.0...0.28.0"],
            confidence="high",
            deterministic=True,
        ),
    ]


def test_requirements_parsing_ranges_extras_and_pyproject() -> None:
    req_txt = """
    # Comment line
    -r base.txt
    --index-url https://pypi.org/simple
    httpx[http2,socks]>=0.25.0,<0.28.0  # inline comment
    pydantic==2.9.2 --hash=sha256:abc123
    """
    parsed_txt = parse_requirements_txt_text(req_txt)
    match_httpx = check_target_dependency(
        parsed_txt,
        package="HTTPX",
        to_version="0.28.0",
        source_file="requirements.txt",
    )
    assert match_httpx.direct is True
    assert match_httpx.extras == ["http2", "socks"]
    assert match_httpx.pinned_version is None
    assert match_httpx.target_version_allowed is False
    assert match_httpx.range_warning is not None
    assert "0.28.0" in match_httpx.range_warning

    match_pyd = check_target_dependency(
        parsed_txt,
        package="pydantic",
        to_version="2.9.2",
        source_file="requirements.txt",
    )
    assert match_pyd.direct is True
    assert match_pyd.pinned_version == "2.9.2"
    assert match_pyd.target_version_allowed is True
    assert match_pyd.range_warning is None

    pyproject = """
    [project]
    name = "sample-app"
    dependencies = ["httpx[http2]>=0.27,<1.0"]

    [project.optional-dependencies]
    dev = ["pytest>=8.0"]
    """
    parsed_toml = parse_pyproject_toml_text(pyproject)
    match_toml = check_target_dependency(
        parsed_toml,
        package="httpx",
        to_version="0.28.0",
        source_file="pyproject.toml",
    )
    assert match_toml.direct is True
    assert match_toml.extras == ["http2"]
    assert match_toml.target_version_allowed is True
    assert match_toml.range_warning is None

    missing = check_target_dependency(
        parsed_toml,
        package="requests",
        to_version="2.32.0",
        source_file="pyproject.toml",
    )
    assert missing.direct is False


def test_ast_usage_detection_imports_aliases_chains_kwargs_subclass_and_no_usage(
    tmp_path: Path,
) -> None:
    proj = tmp_path / "app_proj"
    (proj / "src").mkdir(parents=True)
    (proj / "requirements.txt").write_text("httpx>=0.26,<0.28\n", encoding="utf-8")
    (proj / "src" / "client_use.py").write_text(
        "import httpx as hx\n"
        "from httpx import Client as MyClient, legacy_helper\n"
        "\n"
        "ClientAlias = hx.Client\n"
        "\n"
        "class SubClient(MyClient):\n"
        "    pass\n"
        "\n"
        "def run(url: str) -> None:\n"
        "    c = ClientAlias(proxies='http://proxy.local')\n"
        "    c.old_send()\n"
        "    hx.get(url, cert='cert.pem')\n"
        "    fn = hx.legacy_helper\n"
        "    fn()\n",
        encoding="utf-8",
    )

    result = scan_local_project(
        proj,
        package="httpx",
        to_version="0.28.0",
        findings=_sample_findings(),
    )

    assert result.dependency is not None
    assert result.dependency.direct is True
    assert result.dependency.target_version_allowed is False
    assert result.dependency.range_warning is not None
    assert result.limits_note == IMPACT_LIMITS_NOTE
    assert result.coverage.files_scanned == 1
    assert result.coverage.capped is False

    by_fid: dict[str, list[tuple[str, int, str, str]]] = {}
    for hit in result.affects_project:
        by_fid.setdefault(hit.finding_id, []).append(
            (hit.file_path, hit.line, hit.symbol, hit.reason)
        )

    sym_by_fid: dict[str, list[tuple[str, int, str, str]]] = {}
    for hit in result.uses_affected_symbol:
        sym_by_fid.setdefault(hit.finding_id, []).append(
            (hit.file_path, hit.line, hit.symbol, hit.reason)
        )

    # 1. Keyword argument match through local alias `ClientAlias(proxies=...)`.
    assert any(
        "proxies" in reason and sym == "httpx.Client.__init__" and line == 10
        for _, line, sym, reason in by_fid["SIG-API-001"]
    )
    # 2. Subclassing `class SubClient(MyClient)` lands in check_manually (not affects_project).
    assert any(
        h.finding_id == "SIG-API-001" and "subclasses" in h.reason and h.line == 6
        for h in result.check_manually
    )
    # 3. Attribute chain + keyword argument `hx.get(url, cert=...)`.
    assert any(
        "cert" in reason and sym == "httpx.get" and line == 12
        for _, line, sym, reason in by_fid["SIG-API-002"]
    )
    # 4. Non-argument-specific symbol hits (`legacy_helper` & `old_send`) go to symbol tier.
    assert "SIG-API-003" in sym_by_fid
    assert "SIG-API-003" not in by_fid
    # 5. Instance method call `c.old_send()`.
    assert any(
        sym == "httpx.Client.old_send" and line == 11
        for _, line, sym, _ in sym_by_fid["SIG-API-004"]
    )
    assert "SIG-API-004" not in by_fid
    # 6. Finding with no usage lands in no_usage_found.
    assert result.no_usage_found == ["SIG-API-005"]


def test_negative_detection_and_check_manually_for_subclasses_and_kwargs(
    tmp_path: Path,
) -> None:
    # 1. Negative cases: non-httpx Client, requests.get(proxies=...), httpx.Client(timeout=5)
    neg_proj = tmp_path / "neg_proj"
    neg_proj.mkdir()
    (neg_proj / "unrelated.py").write_text(
        "import requests\n"
        "import httpx\n"
        "from other_sdk import Client\n"
        "\n"
        "def run(url: str) -> None:\n"
        "    Client(proxies='http://proxy')\n"
        "    requests.get(url, proxies={'http': 'http://proxy'})\n"
        "    httpx.Client(timeout=5)\n",
        encoding="utf-8",
    )

    removed_param_findings = [
        Finding(
            id="SIG-API-001",
            category="signature_changed",
            severity="high",
            description="Removed parameter `proxies` from `httpx.Client.__init__`.",
            affected_symbols=["httpx.Client.__init__"],
            evidence=["https://github.com/encode/httpx/compare/0.27.0...0.28.0"],
            confidence="high",
            deterministic=True,
        ),
        Finding(
            id="SIG-API-002",
            category="signature_changed",
            severity="high",
            description="Removed parameter `proxies` from `httpx.get`.",
            affected_symbols=["httpx.get"],
            evidence=["https://github.com/encode/httpx/compare/0.27.0...0.28.0"],
            confidence="high",
            deterministic=True,
        ),
    ]

    neg_res = scan_local_project(
        neg_proj,
        package="httpx",
        to_version="0.28.0",
        findings=removed_param_findings,
    )
    assert neg_res.affects_project == []
    assert neg_res.check_manually == []
    assert neg_res.no_usage_found == ["SIG-API-001", "SIG-API-002"]

    # 2. Subclass that never passes proxies + **kwargs call -> check_manually, NOT affects_project,
    #    and MUST NOT appear under no_usage_found.
    manual_proj = tmp_path / "manual_proj"
    manual_proj.mkdir()
    (manual_proj / "manual.py").write_text(
        "import httpx\n"
        "\n"
        "class MyClient(httpx.Client):\n"
        "    pass\n"
        "\n"
        "def fetch(url: str, opts: dict) -> None:\n"
        "    httpx.get(url, **opts)\n",
        encoding="utf-8",
    )

    manual_res = scan_local_project(
        manual_proj,
        package="httpx",
        to_version="0.28.0",
        findings=removed_param_findings,
    )
    assert manual_res.affects_project == []
    assert any(
        h.finding_id == "SIG-API-001" and "subclasses" in h.reason and h.line == 3
        for h in manual_res.check_manually
    )
    assert any(
        h.finding_id == "SIG-API-002" and "**kwargs" in h.reason and h.line == 7
        for h in manual_res.check_manually
    )
    assert "SIG-API-001" not in manual_res.no_usage_found
    assert "SIG-API-002" not in manual_res.no_usage_found
    assert manual_res.no_usage_found == []


@pytest.mark.asyncio
async def test_incomplete_scans_syntax_error_remote_fetch_failure_and_cap(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from app.ingestion.exceptions import GitHubAPIError
    from app.report.schema import Coverage, UpgradeReport

    sentinel = "SENTINEL_SYNTAX_ERROR_LINE_7c9e2a"

    # 1. Local .py file with a SyntaxError containing a sentinel string.
    syntax_proj = tmp_path / "syntax_proj"
    syntax_proj.mkdir()
    (syntax_proj / "broken.py").write_text(
        f"def broken_{sentinel}(:\n    secret = '{sentinel}'\n",
        encoding="utf-8",
    )

    with caplog.at_level(logging.DEBUG):
        syn_res = scan_local_project(
            syntax_proj,
            package="httpx",
            to_version="0.28.0",
            findings=_sample_findings(),
        )

    assert syn_res.coverage.incomplete is True
    assert syn_res.coverage.skipped_reasons.get("syntax_error", 0) == 1
    assert any("syntax" in r.lower() for r in syn_res.coverage.incomplete_reasons)
    assert syn_res.no_usage_incomplete_note is not None
    assert "incomplete" in syn_res.no_usage_incomplete_note.lower()
    # Sentinel must NOT appear in logs or serialized impact output.
    assert sentinel not in caplog.text
    assert sentinel not in syn_res.model_dump_json()

    # Rendered markdown explicitly states that "no usage found" is incomplete.
    rep = UpgradeReport(
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        mode="agent",
        verdict="high",
        summary="Summary",
        findings=_sample_findings(),
        coverage=Coverage(sources_found=["compare"]),
        impact=syn_res,
    )
    md = render_report_markdown(rep)
    assert "incomplete" in md.lower()
    assert sentinel not in md

    # 2. Failed remote file fetch (GitHubAPIError and None) marks coverage incomplete without crash.
    class _FailingFetchGitHub:
        async def get_default_branch(self, owner: str, repo: str) -> str:
            return "main"

        async def get_repo_tree(
            self,
            owner: str,
            repo: str,
            *,
            ref: str,
            max_entries: int = 2000,
        ) -> tuple[list[dict[str, Any]], bool]:
            return (
                [
                    {"path": "ok.py", "type": "blob", "size": 30},
                    {"path": "err.py", "type": "blob", "size": 30},
                ],
                False,
            )

        async def get_file_at_tag(
            self,
            owner: str,
            repo: str,
            path: str,
            *,
            ref: str,
            max_bytes: int = 262_144,
        ) -> tuple[str, str] | None:
            if path == "err.py":
                raise GitHubAPIError("HTTP 500 fetching err.py", status_code=500)
            return "import httpx\n", f"https://github.com/{owner}/{repo}/blob/{ref}/{path}"

    rem_res = await scan_github_repo(
        "https://github.com/acme/flaky",
        package="httpx",
        to_version="0.28.0",
        findings=_sample_findings(),
        github=_FailingFetchGitHub(),  # type: ignore[arg-type]
    )
    assert rem_res.coverage.incomplete is True
    assert rem_res.coverage.skipped_reasons.get("fetch_failed", 0) == 1
    assert any("fetch" in r.lower() for r in rem_res.coverage.incomplete_reasons)
    assert rem_res.no_usage_incomplete_note is not None

    # 3. Capped scan also marks coverage incomplete and notes no_usage_found is incomplete.
    cap_proj = tmp_path / "cap_proj"
    cap_proj.mkdir()
    (cap_proj / "a.py").write_text("import httpx\n", encoding="utf-8")
    (cap_proj / "b.py").write_text("import httpx\n", encoding="utf-8")
    cap_res = scan_local_project(
        cap_proj,
        package="httpx",
        to_version="0.28.0",
        findings=_sample_findings(),
        limits=ImpactScanLimits(max_files=1),
    )
    assert cap_res.coverage.capped is True
    assert cap_res.coverage.incomplete is True
    assert cap_res.no_usage_incomplete_note is not None


def test_caps_skipped_dirs_non_py_symlinks_and_path_traversal_rejection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proj = tmp_path / "untrusted"
    (proj / ".git").mkdir(parents=True)
    (proj / ".venv" / "lib").mkdir(parents=True)
    (proj / "node_modules" / "pkg").mkdir(parents=True)
    (proj / "build").mkdir(parents=True)
    (proj / "src").mkdir(parents=True)

    (proj / ".git" / "hook.py").write_text(
        "import httpx\nhttpx.legacy_helper()\n", encoding="utf-8"
    )
    (proj / ".venv" / "lib" / "v.py").write_text(
        "import httpx\nhttpx.legacy_helper()\n", encoding="utf-8"
    )
    (proj / "node_modules" / "pkg" / "n.py").write_text(
        "import httpx\nhttpx.legacy_helper()\n", encoding="utf-8"
    )
    (proj / "build" / "b.py").write_text("import httpx\nhttpx.legacy_helper()\n", encoding="utf-8")
    (proj / "README.md").write_text("httpx.legacy_helper()\n", encoding="utf-8")
    (proj / "src" / "a.py").write_text("import httpx\nhttpx.legacy_helper()\n", encoding="utf-8")
    (proj / "src" / "b.py").write_text("import httpx\nhttpx.legacy_helper()\n", encoding="utf-8")
    (proj / "src" / "huge.py").write_text("# " + ("x" * 2048) + "\n", encoding="utf-8")

    # Simulate a symlink file safely (works on Windows without Developer Mode).
    symlink_target = proj / "src" / "linked.py"
    symlink_target.write_text("import httpx\nhttpx.legacy_helper()\n", encoding="utf-8")
    real_is_symlink = Path.is_symlink

    def _fake_is_symlink(self: Path) -> bool:
        if self.name == "linked.py":
            return True
        return real_is_symlink(self)

    monkeypatch.setattr(Path, "is_symlink", _fake_is_symlink)

    # Direct symlink target is rejected.
    with pytest.raises(ImpactScanError, match="Symlink"):
        scan_local_project(
            symlink_target,
            package="httpx",
            to_version="0.28.0",
            findings=_sample_findings(),
        )

    result = scan_local_project(
        proj,
        package="httpx",
        to_version="0.28.0",
        findings=_sample_findings(),
        limits=ImpactScanLimits(max_files=1, max_bytes_per_file=1024, max_total_bytes=4096),
    )

    assert result.coverage.files_scanned == 1
    assert result.coverage.capped is True
    assert result.coverage.skipped_reasons.get("ignored_dir", 0) >= 4
    assert result.coverage.skipped_reasons.get("non_py", 0) >= 1
    assert result.coverage.skipped_reasons.get("symlink", 0) == 1
    assert result.coverage.skipped_reasons.get("max_files", 0) >= 1
    # Only src/a.py was scanned; .git, .venv, node_modules, build, and symlink were ignored.
    assert {h.file_path for h in result.uses_affected_symbol} == {"src/a.py"}


@pytest.mark.asyncio
async def test_remote_repo_url_allowlist_and_mocked_github_scan() -> None:
    for disallowed in (
        "https://evil.example.com/org/repo",
        "http://localhost:8000/org/repo",
        "ssh://github.com/org/repo",
        "file:///etc/passwd",
        "git@github.com:org/repo.git",
    ):
        with pytest.raises(ImpactScanError, match="allowlisted"):
            await scan_impact(
                disallowed,
                package="httpx",
                to_version="0.28.0",
                findings=_sample_findings(),
            )

    class _FakeGitHub:
        async def get_default_branch(self, owner: str, repo: str) -> str:
            assert (owner, repo) == ("acme", "demo-app")
            return "main"

        async def get_repo_tree(
            self,
            owner: str,
            repo: str,
            *,
            ref: str,
            max_entries: int = 2000,
        ) -> tuple[list[dict[str, Any]], bool]:
            return (
                [
                    {"path": "requirements.txt", "type": "blob", "size": 20},
                    {"path": ".venv/ignore.py", "type": "blob", "size": 30},
                    {"path": "app/main.py", "type": "blob", "size": 80},
                ],
                False,
            )

        async def get_file_at_tag(
            self,
            owner: str,
            repo: str,
            path: str,
            *,
            ref: str,
            max_bytes: int = 262_144,
        ) -> tuple[str, str] | None:
            files = {
                "requirements.txt": "httpx==0.27.0\n",
                "app/main.py": "from httpx import Client\nClient(proxies='http://p')\n",
            }
            if path not in files:
                return None
            return files[path], f"https://github.com/{owner}/{repo}/blob/{ref}/{path}"

    res = await scan_github_repo(
        "https://github.com/acme/demo-app",
        package="httpx",
        to_version="0.28.0",
        findings=_sample_findings(),
        github=_FakeGitHub(),  # type: ignore[arg-type]
    )
    assert res.target == "github:acme/demo-app"
    assert res.dependency is not None
    assert res.dependency.pinned_version == "0.27.0"
    assert res.dependency.target_version_allowed is False
    assert res.coverage.files_scanned == 1
    assert res.coverage.skipped_reasons.get("ignored_dir", 0) == 1
    assert any(
        h.finding_id == "SIG-API-001" and h.file_path == "app/main.py" for h in res.affects_project
    )


def test_cli_scan_rejected_for_baseline_modes() -> None:
    with pytest.raises(ValueError, match="--scan is only supported in --mode agent"):
        _execute_check(
            Settings(_env_file=None),
            package="httpx",
            from_version="0.27.0",
            to_version="0.28.0",
            mode="baseline-a",
            snapshot_path=None,
            snapshot_dir=None,
            data_source="snapshot",
            top_k=5,
            context_budget=4000,
            max_llm_requests=4,
            embedding_model="BAAI/bge-small-en-v1.5",
            thread_id=None,
            no_checkpointer=True,
            signals_enabled=True,
            dry_run=True,
            scan=".",
        )


class _RecordingFakeLLM:
    def __init__(self, cache_store: InMemoryLLMStore) -> None:
        self.received_messages: list[list[dict[str, Any]]] = []
        self._cache = cache_store

    def chat(
        self,
        messages: Sequence[ChatMessage | dict[str, Any]],
        *,
        tools: Sequence[dict[str, Any]] | None = None,
        response_schema: type[BaseModel] | None = None,
        temperature: float = 0.0,
    ) -> LLMResponse:
        normalized = normalize_messages(messages)
        self.received_messages.append([m.model_dump() for m in normalized])
        if response_schema is GroupClassificationOutput:
            parsed: BaseModel | None = GroupClassificationOutput()
        elif response_schema is SynthesisDraft:
            parsed = SynthesisDraft(
                verdict="high",
                summary="High risk from deterministic Client.proxies removal.",
                recommended_steps=["Migrate proxies argument to proxy."],
            )
        elif response_schema is not None:
            parsed = response_schema()
        else:
            parsed = None

        text = parsed.model_dump_json() if parsed is not None else "ok"
        key = f"cache-{len(self.received_messages)}"
        self._cache.put_cached_response(key, "fake:free", {"text": text})
        return LLMResponse(
            text=text,
            model="fake:free",
            usage=LLMUsage(prompt_tokens=10, completion_tokens=5),
            latency=0.01,
            parsed=parsed,
        )


@pytest.mark.asyncio
async def test_privacy_sentinel_never_leaks_to_llm_cache_checkpoint_trace_logs_db_or_report(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sentinel = "SENTINEL_PRIVATE_SOURCE_SECRET_9f8a7b6c"

    # 1. Build a frozen v2 snapshot with a real deterministic signal finding.
    store = InMemoryIngestionStore()
    now = datetime(2026, 3, 1, tzinfo=UTC)
    window = "0.27.0..0.28.0"
    store.upsert_package(
        "httpx",
        RepoRef(
            owner="encode",
            name="httpx",
            source="project_urls",
            url="https://github.com/encode/httpx",
        ),
    )
    store.upsert_version(
        PackageVersion(
            package="httpx",
            version="0.27.0",
            requires_python=">=3.8",
            pypi_url="https://pypi.org/project/httpx/0.27.0/",
        ),
        window,
    )
    store.upsert_version(
        PackageVersion(
            package="httpx",
            version="0.28.0",
            requires_python=">=3.8",
            pypi_url="https://pypi.org/project/httpx/0.28.0/",
        ),
        window,
    )
    store.upsert_releases(
        [
            Release(
                package="httpx",
                version_window=window,
                tag_name="0.28.0",
                body="Removed proxies.",
                url="https://github.com/encode/httpx/releases/tag/0.28.0",
            )
        ]
    )
    store.upsert_changelog_sections(
        [
            ChangelogSection(
                package="httpx",
                version_window=window,
                source_path="CHANGELOG.md",
                heading="0.28.0",
                version="0.28.0",
                body="Removed proxies.",
                url="https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md",
            )
        ]
    )
    store.upsert_compare_result(
        CompareResult(
            package="httpx",
            version_window=window,
            base_tag="0.27.0",
            head_tag="0.28.0",
            url="https://github.com/encode/httpx/compare/0.27.0...0.28.0",
            files=[
                ChangedFile(filename="httpx/__init__.py", status="modified"),
                ChangedFile(filename="httpx/_client.py", status="modified"),
            ],
        )
    )
    store.upsert_sync_state(
        SyncState(
            package="httpx",
            from_version="0.27.0",
            to_version="0.28.0",
            version_window=window,
            repo_owner="encode",
            repo_name="httpx",
            from_tag="0.27.0",
            to_tag="0.28.0",
            from_tag_confidence="high",
            to_tag_confidence="high",
            status="complete",
            synced_at=now,
        )
    )
    snap_dir = tmp_path / "snap"
    export_snapshot_with_stats(
        store,
        "httpx",
        "0.27.0",
        "0.28.0",
        snap_dir,
        file_contents=[
            SnapshotFileContent(
                path="httpx/__init__.py",
                from_ref="0.27.0",
                to_ref="0.28.0",
                from_content='from ._client import Client\n__all__ = ["Client"]\n',
                to_content='from ._client import Client\n__all__ = ["Client"]\n',
            ),
            SnapshotFileContent(
                path="httpx/_client.py",
                from_ref="0.27.0",
                to_ref="0.28.0",
                from_content="class Client:\n    def __init__(self, proxies=None): ...\n",
                to_content="class Client:\n    def __init__(self): ...\n",
            ),
        ],
    )

    # 2. Create a user project containing the sentinel in comments, literals, and identifiers.
    user_proj = tmp_path / "user_repo"
    (user_proj / "service").mkdir(parents=True)
    (user_proj / "requirements.txt").write_text("httpx==0.27.0\n", encoding="utf-8")
    (user_proj / "service" / "worker.py").write_text(
        f"# Confidential: {sentinel}\n"
        "from httpx import Client\n"
        f"{sentinel} = 'http://internal-proxy'\n"
        f"def call_internal():\n"
        f"    return Client(proxies={sentinel})\n",
        encoding="utf-8",
    )

    # 3. Run the agent graph + impact scan with all fake/in-memory stores, MemorySaver & tracer.
    cache_store = InMemoryLLMStore()
    fake_llm = _RecordingFakeLLM(cache_store)
    saver = MemorySaver()
    trace_backend = InMemoryTraceBackend()
    tracer = ReportTracer(backend=trace_backend)
    ds = EvidenceDataSource(mode="snapshot", snapshot_dir=snap_dir)
    gateway = InProcessToolGateway(MCPServerContext(data_source=ds))

    with caplog.at_level(logging.DEBUG):
        final = await run_agent_graph(
            gateway,
            package="httpx",
            from_version="0.27.0",
            to_version="0.28.0",
            llm=fake_llm,  # type: ignore[arg-type]
            signals_enabled=True,
            evidence_store=EvidenceStore(),
            budgets=AgentBudgets(max_llm_requests=8, max_replan_loops=0),
            checkpointer=saver,
            thread_id="privacy-thread-1",
            tracer=tracer,
        )
        report = final["report"]
        assert report is not None
        report.impact = scan_local_project(
            user_proj,
            package="httpx",
            to_version="0.28.0",
            findings=report.findings,
        )
        report_json = report.model_dump_json(indent=2)
        report_md = render_report_markdown(report)

    # Verify the impact scan genuinely matched the affected call site.
    assert len(report.impact.affects_project) == 1
    hit = report.impact.affects_project[0]
    assert hit.file_path == "service/worker.py"
    assert hit.line == 5
    assert hit.symbol == "httpx.Client.__init__"
    assert "proxies" in hit.reason

    # Verify the sentinel NEVER appears in ANY output, trace payload, or store used by this run.
    assert len(trace_backend.records) > 0
    trace_dump = json.dumps(
        [
            {
                "name": r.name,
                "input": r.input,
                "output": r.output,
                "metadata": r.metadata,
                "status_message": r.status_message,
            }
            for r in trace_backend.records
        ]
    )
    assert sentinel not in trace_dump
    assert "internal-proxy" not in trace_dump
    assert "call_internal" not in trace_dump
    assert sentinel not in json.dumps(fake_llm.received_messages)
    assert sentinel not in repr(cache_store.cache)
    checkpoint_tuple = saver.get_tuple({"configurable": {"thread_id": "privacy-thread-1"}})
    assert checkpoint_tuple is not None
    assert sentinel not in repr(checkpoint_tuple)
    assert sentinel not in json.dumps(report.run_trace)
    assert sentinel not in caplog.text
    assert sentinel not in report_json
    assert sentinel not in report_md
    # Also verify no user code lines leaked into the report.
    assert "internal-proxy" not in report_json
    assert "call_internal" not in report_json


def test_cli_check_scan_privacy_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from contextlib import asynccontextmanager

    from typer.testing import CliRunner

    import app.cli as cli_mod

    sentinel = "SENTINEL_CLI_CHECK_PRIVATE_4d2e9f"

    # 1. Frozen v2 snapshot with deterministic Client.proxies removal.
    store = InMemoryIngestionStore()
    now = datetime(2026, 3, 1, tzinfo=UTC)
    window = "0.27.0..0.28.0"
    store.upsert_package(
        "httpx",
        RepoRef(
            owner="encode",
            name="httpx",
            source="project_urls",
            url="https://github.com/encode/httpx",
        ),
    )
    store.upsert_version(
        PackageVersion(
            package="httpx",
            version="0.27.0",
            requires_python=">=3.8",
            pypi_url="https://pypi.org/project/httpx/0.27.0/",
        ),
        window,
    )
    store.upsert_version(
        PackageVersion(
            package="httpx",
            version="0.28.0",
            requires_python=">=3.8",
            pypi_url="https://pypi.org/project/httpx/0.28.0/",
        ),
        window,
    )
    store.upsert_releases(
        [
            Release(
                package="httpx",
                version_window=window,
                tag_name="0.28.0",
                body="Removed proxies.",
                url="https://github.com/encode/httpx/releases/tag/0.28.0",
            )
        ]
    )
    store.upsert_changelog_sections(
        [
            ChangelogSection(
                package="httpx",
                version_window=window,
                source_path="CHANGELOG.md",
                heading="0.28.0",
                version="0.28.0",
                body="Removed proxies.",
                url="https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md",
            )
        ]
    )
    store.upsert_compare_result(
        CompareResult(
            package="httpx",
            version_window=window,
            base_tag="0.27.0",
            head_tag="0.28.0",
            url="https://github.com/encode/httpx/compare/0.27.0...0.28.0",
            files=[
                ChangedFile(filename="httpx/__init__.py", status="modified"),
                ChangedFile(filename="httpx/_client.py", status="modified"),
            ],
        )
    )
    store.upsert_sync_state(
        SyncState(
            package="httpx",
            from_version="0.27.0",
            to_version="0.28.0",
            version_window=window,
            repo_owner="encode",
            repo_name="httpx",
            from_tag="0.27.0",
            to_tag="0.28.0",
            from_tag_confidence="high",
            to_tag_confidence="high",
            status="complete",
            synced_at=now,
        )
    )
    snap_dir = tmp_path / "cli_snap"
    export_snapshot_with_stats(
        store,
        "httpx",
        "0.27.0",
        "0.28.0",
        snap_dir,
        file_contents=[
            SnapshotFileContent(
                path="httpx/__init__.py",
                from_ref="0.27.0",
                to_ref="0.28.0",
                from_content='from ._client import Client\n__all__ = ["Client"]\n',
                to_content='from ._client import Client\n__all__ = ["Client"]\n',
            ),
            SnapshotFileContent(
                path="httpx/_client.py",
                from_ref="0.27.0",
                to_ref="0.28.0",
                from_content="class Client:\n    def __init__(self, proxies=None): ...\n",
                to_content="class Client:\n    def __init__(self): ...\n",
            ),
        ],
    )

    # 2. Local --scan directory with sentinel in comments, strings, identifiers, and broken file.
    user_proj = tmp_path / "my_service"
    (user_proj / "pkg").mkdir(parents=True)
    (user_proj / "requirements.txt").write_text("httpx==0.27.0\n", encoding="utf-8")
    (user_proj / "pkg" / "api.py").write_text(
        f"# {sentinel}\n"
        "from httpx import Client\n"
        f"{sentinel} = 'http://corp-proxy.internal'\n"
        f"Client(proxies={sentinel})\n",
        encoding="utf-8",
    )
    (user_proj / "pkg" / "broken.py").write_text(
        f"def {sentinel}(:\n    pass\n",
        encoding="utf-8",
    )

    # 3. Wire fake components into CLI check path (only stores actually touched by CLI).
    cache_store = InMemoryLLMStore()
    fake_llm = _RecordingFakeLLM(cache_store)
    saver = MemorySaver()
    out_json = tmp_path / "out_report.json"

    @asynccontextmanager
    async def _fake_checkpointer(*args: Any, **kwargs: Any) -> Any:
        yield saver

    def _forbid_github_client(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Local --scan must not instantiate GitHubClient")

    monkeypatch.setattr(cli_mod, "get_settings", lambda: Settings(_env_file=None))
    monkeypatch.setattr(cli_mod, "run_migrations", lambda _url: [])
    monkeypatch.setattr(cli_mod, "PostgresLLMStore", lambda _url: cache_store)
    monkeypatch.setattr(cli_mod.OpenRouterClient, "from_settings", lambda _s, store=None: fake_llm)
    monkeypatch.setattr(cli_mod, "open_checkpointer", _fake_checkpointer)
    monkeypatch.setattr(cli_mod, "GitHubClient", _forbid_github_client)

    runner = CliRunner()
    with caplog.at_level(logging.DEBUG):
        res = runner.invoke(
            cli_mod.app,
            [
                "check",
                "httpx",
                "--from",
                "0.27.0",
                "--to",
                "0.28.0",
                "--data-source",
                "snapshot",
                "--snapshot-dir",
                str(snap_dir),
                "--scan",
                str(user_proj),
                "--thread-id",
                "cli-privacy-thread",
                "--out",
                str(out_json),
            ],
        )

    assert res.exit_code == 0, f"stdout={res.stdout!r}\nstderr={res.stderr!r}"
    assert out_json.is_file()
    written_json = out_json.read_text(encoding="utf-8")
    parsed_report = json.loads(written_json)

    # Impact scan genuinely ran and detected the proxies call + incomplete syntax-error file.
    assert len(parsed_report["impact"]["affects_project"]) == 1
    assert parsed_report["impact"]["affects_project"][0]["file_path"] == "pkg/api.py"
    assert parsed_report["impact"]["coverage"]["incomplete"] is True

    # Sentinel must be absent from stdout, stderr, logs, JSON, LLM messages, cache, checkpoints.
    assert sentinel not in res.stdout
    assert sentinel not in (res.stderr or "")
    assert sentinel not in caplog.text
    assert sentinel not in written_json
    assert sentinel not in json.dumps(fake_llm.received_messages)
    assert sentinel not in repr(cache_store.cache)
    cp = saver.get_tuple({"configurable": {"thread_id": "cli-privacy-thread"}})
    assert cp is not None
    assert sentinel not in repr(cp)
    assert "corp-proxy.internal" not in written_json
    assert "corp-proxy.internal" not in res.stdout


def test_root_path_with_dotdot_resolves_and_enforces_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outside = tmp_path / "outside_secret.py"
    outside.write_text("import httpx\nhttpx.legacy_helper()\n", encoding="utf-8")

    app_root = tmp_path / "workspace" / "app_root"
    (app_root / "nested").mkdir(parents=True)
    (app_root / "main.py").write_text("import httpx\nhttpx.legacy_helper()\n", encoding="utf-8")
    escaped_entry = app_root / "escaped.py"
    escaped_entry.write_text("import httpx\nhttpx.legacy_helper()\n", encoding="utf-8")

    # 1. User-supplied root containing '..' resolves cleanly and scans files inside it.
    dotdot_root = str(app_root / "nested" / "..")

    # 2. Any file whose resolved path escapes root_resolved is skipped (outside_root).
    real_resolve = Path.resolve

    def _escape_resolve(self: Path, strict: bool = False) -> Path:
        if self.name == "escaped.py":
            return real_resolve(outside, strict=strict)
        return real_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", _escape_resolve)

    res = scan_local_project(
        dotdot_root,
        package="httpx",
        to_version="0.28.0",
        findings=_sample_findings(),
    )
    assert res.target == "app_root"
    assert res.coverage.files_scanned == 1
    assert res.coverage.skipped_reasons.get("outside_root", 0) == 1
    assert {h.file_path for h in res.uses_affected_symbol} == {"main.py"}


def test_impact_scan_tiers_kwarg_vs_symbol_only_and_deduped_imports(tmp_path: Path) -> None:
    from app.report.schema import Coverage, UpgradeReport

    proj = tmp_path / "tiered_proj"
    proj.mkdir()
    (proj / "kwarg_hit.py").write_text(
        "from httpx import Client\nClient(proxies='http://p')\n",
        encoding="utf-8",
    )
    (proj / "safe_timeout.py").write_text(
        "import httpx\nhttpx.Client(timeout=5)\n",
        encoding="utf-8",
    )
    (proj / "symbol_call.py").write_text(
        "from httpx import legacy_helper\nlegacy_helper()\n",
        encoding="utf-8",
    )
    (proj / "import_only.py").write_text(
        "from httpx import legacy_helper\nfrom httpx import legacy_helper as lh\n",
        encoding="utf-8",
    )

    findings = [
        Finding(
            id="F-PROXIES-DET",
            category="signature_changed",
            severity="high",
            description="Removed parameter `proxies` from `httpx.Client.__init__`.",
            affected_symbols=["httpx.Client.__init__"],
            evidence=["https://github.com/encode/httpx/blob/0.27.0/httpx/_client.py"],
            confidence="high",
            deterministic=True,
        ),
        Finding(
            id="F-PROXIES-LLM",
            category="signature_changed",
            severity="high",
            description="The deprecated `proxies` argument was removed from httpx.Client.",
            affected_symbols=["httpx.Client"],
            evidence=["https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md"],
            confidence="high",
            deterministic=False,
        ),
        Finding(
            id="F-SYM-1",
            category="api_removed",
            severity="high",
            description="Removed public function `httpx.legacy_helper`.",
            affected_symbols=["httpx.legacy_helper"],
            evidence=["https://github.com/encode/httpx/compare/0.27.0...0.28.0"],
            confidence="high",
            deterministic=True,
        ),
        Finding(
            id="F-SYM-2",
            category="behavior_changed",
            severity="medium",
            description="Changed behavior of `httpx.legacy_helper`.",
            affected_symbols=["httpx.legacy_helper"],
            evidence=["https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md"],
            confidence="medium",
            deterministic=False,
        ),
    ]

    result = scan_local_project(
        proj,
        package="httpx",
        to_version="0.28.0",
        findings=findings,
    )

    # 1. "Affects your project" contains ONLY keyword-argument call matches.
    assert {h.file_path for h in result.affects_project} == {"kwarg_hit.py"}
    assert all("proxies" in h.reason for h in result.affects_project)
    # httpx.Client(timeout=5) MUST NOT appear under "Affects your project".
    assert all(h.file_path != "safe_timeout.py" for h in result.affects_project)

    # 2. Symbol-only hits (non-argument-specific call or import) go under uses_affected_symbol.
    sym_files = {h.file_path for h in result.uses_affected_symbol}
    assert "symbol_call.py" in sym_files
    assert "import_only.py" in sym_files
    assert "safe_timeout.py" not in sym_files

    # 3. Import-only hits are listed ONCE per (file, symbol).
    import_only_hits = [h for h in result.uses_affected_symbol if h.file_path == "import_only.py"]
    assert len(import_only_hits) == 1
    assert import_only_hits[0].symbol == "httpx.legacy_helper"

    # Both F-SYM-1 and F-SYM-2 had usage, so neither lands in no_usage_found.
    assert "F-SYM-1" not in result.no_usage_found
    assert "F-SYM-2" not in result.no_usage_found

    # 4. Markdown renders the new heading verbatim.
    rep = UpgradeReport(
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        mode="agent",
        verdict="high",
        summary="Summary",
        findings=findings,
        coverage=Coverage(sources_found=["compare"]),
        impact=result,
    )
    md = render_report_markdown(rep)
    assert "### Affects your project" in md
    assert "### Uses an affected symbol (finding is not argument-specific)" in md
