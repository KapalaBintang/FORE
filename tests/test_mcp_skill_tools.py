import json
from pathlib import Path

import pytest
from mcp.client import Client

from app.agent.context import estimate_tokens_conservative
from app.ingestion.models import SnapshotFileContent
from app.ingestion.snapshot import export_snapshot
from app.mcp_server.data_source import EvidenceDataSource
from app.mcp_server.server import MCPServerContext, create_mcp_server
from tests.test_mcp_tools import make_fixture_case, populate_memory_store


@pytest.mark.asyncio
async def test_get_evidence_bundle_returns_bounded_cited_items_and_coverage() -> None:
    case = make_fixture_case()
    # Add oversized body to verify hard token-cap bounding.
    case.releases[0].body = "Breaking details about proxies removal. " * 400
    store = populate_memory_store(case)
    ds = EvidenceDataSource(mode="db", ingestion_store=store)
    ctx = MCPServerContext(data_source=ds, max_response_tokens=900)
    server = create_mcp_server(ctx)

    async with Client(server) as session:
        res = await session.call_tool(
            "get_evidence_bundle",
            {"package": "httpx", "from_version": "0.27.0", "to_version": "0.28.0"},
        )

    assert not res.is_error
    payload = json.loads(res.content[0].text)
    assert payload["ok"] is True
    assert payload["coverage"]["sources_found"]
    assert payload["counts_by_source"]["compare"] == 1
    assert payload["counts_by_source"]["releases"] >= 1
    assert payload["counts_by_source"]["changelog"] >= 1
    assert payload["items"]
    for item in payload["items"]:
        assert item["evidence_id"].startswith("ev_")
        assert item["url"].startswith("https://")
        assert item["untrusted"] is True
    assert estimate_tokens_conservative(res.content[0].text) <= ctx.max_response_tokens + 250


@pytest.mark.asyncio
async def test_scan_impact_splits_affected_and_unaffected_and_never_echoes_source(
    tmp_path: Path,
) -> None:
    case = make_fixture_case()
    file_contents = [
        SnapshotFileContent(
            path="httpx/__init__.py",
            from_content="from ._client import Client\n__all__ = ['Client']\n",
            to_content="from ._client import Client\n__all__ = ['Client']\n",
        ),
        SnapshotFileContent(
            path="httpx/_client.py",
            from_content=(
                "class Client:\n"
                "    def __init__(self, *, proxies=None, timeout=5.0):\n"
                "        pass\n"
            ),
            to_content="class Client:\n    def __init__(self, *, timeout=5.0):\n        pass\n",
        ),
    ]
    store = populate_memory_store(case)
    snap_dir = tmp_path / "snaps"
    snap_dir.mkdir()
    export_snapshot(store, "httpx", "0.27.0", "0.28.0", snap_dir, file_contents=file_contents)
    ds = EvidenceDataSource(mode="snapshot", snapshot_dir=snap_dir)
    ctx = MCPServerContext(data_source=ds, max_response_tokens=2000)
    server = create_mcp_server(ctx)

    secret_sentinel = "USER_SECRET_SOURCE_SENTINEL_12345"
    async with Client(server) as session:
        res = await session.call_tool(
            "scan_impact",
            {
                "package": "httpx",
                "from_version": "0.27.0",
                "to_version": "0.28.0",
                "requirements_text": "httpx>=0.27,<0.28\n",
                "source_files": {
                    "app/client.py": (
                        f"# {secret_sentinel}\n"
                        "import httpx\n"
                        "c = httpx.Client(proxies='http://127.0.0.1:8080')\n"
                    ),
                    "app/broken.py": f"def {secret_sentinel}(:\n    pass\n",
                },
            },
        )

    assert not res.is_error
    raw_text = res.content[0].text
    assert secret_sentinel not in raw_text
    payload = json.loads(raw_text)
    assert payload["ok"] is True
    assert payload["signals_checked"] >= 1
    assert payload["dependency"]["target_version_allowed"] is False
    assert payload["affects_you"], "Expected at least one affected usage match"
    assert any(hit["file_path"] == "app/client.py" for hit in payload["affects_you"])
    assert payload["coverage"]["files_scanned"] == 1
    assert payload["coverage"]["files_skipped"] == 1
    assert payload["coverage"]["skipped_reasons"] == {"syntax_error": 1}
    assert payload["coverage"]["incomplete"] is True

    # Remote URLs in target_path must be rejected with not_allowed.
    async with Client(server) as session:
        bad = await session.call_tool(
            "scan_impact",
            {
                "package": "httpx",
                "from_version": "0.27.0",
                "to_version": "0.28.0",
                "target_path": "https://github.com/encode/httpx",
            },
        )
    assert bad.is_error
    err = json.loads(bad.content[0].text)
    assert err["code"] == "not_allowed"

    # Local directory target_path works deterministically and never echoes code.
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()
    (proj_dir / "requirements.txt").write_text("httpx==0.27.0\n", encoding="utf-8")
    (proj_dir / "use_httpx.py").write_text(
        f"# {secret_sentinel}\nimport httpx\nhttpx.Client(proxies='http://proxy')\n",
        encoding="utf-8",
    )
    async with Client(server) as session:
        local_res = await session.call_tool(
            "scan_impact",
            {
                "package": "httpx",
                "from_version": "0.27.0",
                "to_version": "0.28.0",
                "target_path": str(proj_dir),
            },
        )
    assert not local_res.is_error
    assert secret_sentinel not in local_res.content[0].text
    local_payload = json.loads(local_res.content[0].text)
    assert local_payload["affects_you"]
