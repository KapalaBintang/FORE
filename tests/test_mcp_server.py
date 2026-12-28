import base64
import json
import sys
from pathlib import Path

import httpx
import pytest
import respx
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters

from app.db.repository import InMemoryIngestionStore
from app.ingestion.github_client import GITHUB_API_BASE, GitHubClient
from app.ingestion.pypi_client import PYPI_BASE_URL, PyPIClient
from app.ingestion.snapshot import export_snapshot
from app.mcp_server.data_source import EvidenceDataSource
from app.mcp_server.errors import MCPErrorPayload, MCPToolError
from app.mcp_server.security import validate_allowed_url
from app.mcp_server.server import MCPServerContext, create_mcp_server
from tests.test_mcp_tools import make_fixture_case, populate_memory_store

EXPECTED_TOOLS = {
    "resolve_package",
    "list_releases",
    "get_changelog_section",
    "compare_versions",
    "search_prs",
    "search_issues",
    "search_code_context",
    "get_file_at_tag",
    "get_upgrade_signals",
    "get_evidence_bundle",
    "scan_impact",
}


@pytest.mark.asyncio
async def test_list_tools_schemas_annotations_and_descriptions() -> None:
    ds = EvidenceDataSource(mode="db", ingestion_store=InMemoryIngestionStore())
    server = create_mcp_server(MCPServerContext(data_source=ds))

    async with Client(server) as session:
        listed = await session.list_tools()

    names = {tool.name for tool in listed.tools}
    assert names == EXPECTED_TOOLS

    for tool in listed.tools:
        # Every tool must declare read-only annotations.
        assert tool.annotations is not None
        assert tool.annotations.read_only_hint is True
        assert tool.annotations.destructive_hint is False

        # Description gate: must clearly state when to use, when NOT to use, and output fields.
        desc = tool.description or ""
        assert "When to use:" in desc, f"Tool {tool.name!r} is missing 'When to use:'"
        assert "When NOT to use:" in desc, f"Tool {tool.name!r} is missing 'When NOT to use:'"
        assert "Output fields:" in desc, f"Tool {tool.name!r} is missing 'Output fields:'"

        # Input schema must expose bounded limit and cursor pagination.
        schema = tool.input_schema
        props = schema.get("properties", {})
        assert "package" in props
        assert "from_version" in props
        assert "to_version" in props
        assert "limit" in props
        assert "cursor" in props
        assert props["limit"].get("minimum", 0) >= 1
        assert props["limit"].get("maximum", 9999) <= 300


@pytest.mark.asyncio
async def test_security_validation_html_stripping_and_host_allowlist() -> None:
    # Host allowlist permits only https pypi.org and api.github.com.
    assert validate_allowed_url("https://pypi.org/pypi/httpx/json").startswith("https://pypi.org")
    assert validate_allowed_url("https://api.github.com/repos/encode/httpx").startswith(
        "https://api.github.com"
    )
    for bad_url in [
        "http://pypi.org/pypi/httpx/json",
        "https://evil.example.com/pypi/httpx/json",
        "https://127.0.0.1:8080/internal",
        "file:///etc/passwd",
    ]:
        with pytest.raises(MCPToolError) as exc_info:
            validate_allowed_url(bad_url)
        assert exc_info.value.code == "not_allowed"

    # Raw HTML in stored release notes must never be echoed verbatim.
    case = make_fixture_case()
    case.releases[0].body = "<!DOCTYPE html><html><body><h1>502 Bad Gateway</h1></body></html>"
    store = populate_memory_store(case)
    ds = EvidenceDataSource(mode="db", ingestion_store=store)
    server = create_mcp_server(MCPServerContext(data_source=ds))

    async with Client(server) as session:
        rel_res = await session.call_tool(
            "list_releases",
            {"package": "httpx", "from_version": "0.27.0", "to_version": "0.28.0"},
        )
        assert rel_res.is_error is False
        rel_data = json.loads(rel_res.content[0].text)
        assert "<html" not in rel_data["items"][0]["body"].lower()
        assert "[raw upstream HTML omitted]" in rel_data["items"][0]["body"]

        # Reject URLs in package name, path traversal, bad cursor, extra fields, bad limit.
        bad_calls = [
            (
                "resolve_package",
                {
                    "package": "https://evil.com/httpx",
                    "from_version": "0.27.0",
                    "to_version": "0.28.0",
                },
            ),
            (
                "resolve_package",
                {
                    "package": "httpx",
                    "from_version": "0.27.0",
                    "to_version": "0.28.0",
                    "repo_override": "https://github.com/encode/httpx",
                },
            ),
            (
                "get_file_at_tag",
                {
                    "package": "httpx",
                    "from_version": "0.27.0",
                    "to_version": "0.28.0",
                    "path": "../../etc/passwd",
                    "ref": "0.28.0",
                },
            ),
            (
                "get_file_at_tag",
                {
                    "package": "httpx",
                    "from_version": "0.27.0",
                    "to_version": "0.28.0",
                    "path": "/etc/passwd",
                    "ref": "0.28.0",
                },
            ),
            (
                "get_file_at_tag",
                {
                    "package": "httpx",
                    "from_version": "0.27.0",
                    "to_version": "0.28.0",
                    "path": "httpx/_client.py",
                    "ref": "0.27.0..0.28.0",
                },
            ),
            (
                "list_releases",
                {
                    "package": "httpx",
                    "from_version": "0.27.0",
                    "to_version": "0.28.0",
                    "cursor": "not-a-valid-cursor!",
                },
            ),
            (
                "list_releases",
                {
                    "package": "httpx",
                    "from_version": "0.27.0",
                    "to_version": "0.28.0",
                    "limit": 999,
                },
            ),
            (
                "list_releases",
                {
                    "package": "httpx",
                    "from_version": "0.27.0",
                    "to_version": "0.28.0",
                    "unexpected_arg": True,
                },
            ),
        ]
        for tool_name, args in bad_calls:
            res = await session.call_tool(tool_name, args)
            assert res.is_error is True, f"Expected error for {tool_name}({args})"
            err = MCPErrorPayload.model_validate(json.loads(res.content[0].text))
            assert err.code == "invalid_input"


@pytest.mark.asyncio
async def test_db_mode_live_fallback_and_mocked_live_get_file_at_tag() -> None:
    # 1. Default db mode without fallback returns structured not_found for uningested case.
    empty_store = InMemoryIngestionStore()
    strict_ds = EvidenceDataSource(
        mode="db", allow_live_fallback=False, ingestion_store=empty_store
    )
    strict_server = create_mcp_server(MCPServerContext(data_source=strict_ds))
    async with Client(strict_server) as session:
        missing = await session.call_tool(
            "resolve_package",
            {"package": "httpx", "from_version": "0.27.0", "to_version": "0.28.0"},
        )
        assert missing.is_error is True
        err = MCPErrorPayload.model_validate(json.loads(missing.content[0].text))
        assert err.code == "not_found"

    # 2. db mode with allow_live_fallback=True falls back cleanly to mocked PyPI & GitHub APIs.
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{PYPI_BASE_URL}/pypi/httpx/json").mock(
            return_value=httpx.Response(
                200,
                json={"releases": {"0.27.0": [], "0.28.0": []}},
            )
        )
        mock.get(f"{PYPI_BASE_URL}/pypi/httpx/0.27.0/json").mock(
            return_value=httpx.Response(
                200,
                json={
                    "info": {
                        "name": "httpx",
                        "version": "0.27.0",
                        "requires_python": ">=3.8",
                        "requires_dist": ["anyio"],
                        "project_urls": {"Source": "https://github.com/encode/httpx"},
                    },
                    "urls": [],
                },
            )
        )
        mock.get(f"{PYPI_BASE_URL}/pypi/httpx/0.28.0/json").mock(
            return_value=httpx.Response(
                200,
                json={
                    "info": {
                        "name": "httpx",
                        "version": "0.28.0",
                        "requires_python": ">=3.9",
                        "requires_dist": ["anyio"],
                        "project_urls": {"Source": "https://github.com/encode/httpx"},
                    },
                    "urls": [],
                },
            )
        )
        mock.get(f"{GITHUB_API_BASE}/repos/encode/httpx/tags?per_page=100").mock(
            return_value=httpx.Response(200, json=[{"name": "0.27.0"}, {"name": "0.28.0"}])
        )
        mock.get(f"{GITHUB_API_BASE}/repos/encode/httpx/releases?per_page=100").mock(
            return_value=httpx.Response(200, json=[{"tag_name": "0.28.0"}])
        )
        encoded_py = base64.b64encode(
            b"class Client:\n    def __init__(self, proxy=None): ...\n"
        ).decode("ascii")
        mock.get(f"{GITHUB_API_BASE}/repos/encode/httpx/contents/httpx/_client.py?ref=0.28.0").mock(
            return_value=httpx.Response(
                200,
                json={
                    "type": "file",
                    "size": 52,
                    "encoding": "base64",
                    "content": encoded_py,
                    "html_url": "https://github.com/encode/httpx/blob/0.28.0/httpx/_client.py",
                },
            )
        )

        fallback_ds = EvidenceDataSource(
            mode="db",
            allow_live_fallback=True,
            ingestion_store=empty_store,
            pypi_client_factory=PyPIClient,
            github_client_factory=GitHubClient,
        )
        live_server = create_mcp_server(MCPServerContext(data_source=fallback_ds))

        async with Client(live_server) as session:
            res = await session.call_tool(
                "resolve_package",
                {"package": "httpx", "from_version": "0.27.0", "to_version": "0.28.0"},
            )
            assert res.is_error is False
            data = json.loads(res.content[0].text)
            assert data["source_mode"] == "live"
            assert data["repo_full_name"] == "encode/httpx"
            assert data["to_tag"] == "0.28.0"

            file_res = await session.call_tool(
                "get_file_at_tag",
                {
                    "package": "httpx",
                    "from_version": "0.27.0",
                    "to_version": "0.28.0",
                    "path": "httpx/_client.py",
                    "ref": "0.28.0",
                    "repo_override": "encode/httpx",
                },
            )
            assert file_res.is_error is False
            fdata = json.loads(file_res.content[0].text)
            assert fdata["source_mode"] == "live"
            assert "def __init__(self, proxy=None)" in fdata["content"]
            assert fdata["evidence"]["untrusted"] is True


@pytest.mark.asyncio
async def test_stdio_entrypoint_lists_and_calls_tool_in_snapshot_mode(tmp_path: Path) -> None:
    case = make_fixture_case()
    store = populate_memory_store(case)
    export_snapshot(store, "httpx", "0.27.0", "0.28.0", tmp_path)

    # Spawn the real CLI stdio entrypoint using the current venv Python (zero Postgres needed).
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-c",
            "from app.cli import app; app()",
            "mcp",
            "--data-source",
            "snapshot",
            "--snapshot-dir",
            str(tmp_path),
        ],
    )
    async with Client(params, read_timeout_seconds=15.0) as session:
        listed = await session.list_tools()
        assert {t.name for t in listed.tools} == EXPECTED_TOOLS

        res = await session.call_tool(
            "resolve_package",
            {"package": "httpx", "from_version": "0.27.0", "to_version": "0.28.0"},
        )
        assert res.is_error is False
        data = json.loads(res.content[0].text)
        assert data["source_mode"] == "snapshot"
        assert data["repo_full_name"] == "encode/httpx"


@pytest.mark.asyncio
async def test_bounded_output_truncates_by_token_budget_with_next_cursor() -> None:
    case = make_fixture_case()
    case.releases[0].body = "Breaking change details. " * 80
    case.releases[2].body = "Second release notes details. " * 80
    store = populate_memory_store(case)
    ds = EvidenceDataSource(mode="db", ingestion_store=store)
    server = create_mcp_server(MCPServerContext(data_source=ds, max_response_tokens=450))

    async with Client(server) as session:
        res = await session.call_tool(
            "list_releases",
            {"package": "httpx", "from_version": "0.27.0", "to_version": "0.28.0", "limit": 10},
        )
        assert res.is_error is False
        data = json.loads(res.content[0].text)
        assert len(data["items"]) == 1
        assert data["truncated"] is True
        assert data["next_cursor"] is not None
        assert "token budget" in (data["next_page_hint"] or "")
