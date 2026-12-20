from pathlib import Path

import pytest
from mcp.client import Client

from app.agent.gateway import InProcessToolGateway, McpToolGateway
from app.ingestion.snapshot import export_snapshot
from app.mcp_server.data_source import EvidenceDataSource
from app.mcp_server.server import MCPServerContext, create_mcp_server
from tests.test_mcp_tools import make_fixture_case, populate_memory_store


@pytest.mark.asyncio
async def test_in_process_and_mcp_gateways_return_matching_results_and_errors(
    tmp_path: Path,
) -> None:
    case = make_fixture_case()
    store = populate_memory_store(case)
    export_snapshot(store, "httpx", "0.27.0", "0.28.0", tmp_path)

    ds = EvidenceDataSource(mode="snapshot", snapshot_dir=tmp_path)
    ctx = MCPServerContext(data_source=ds, max_response_tokens=2000)

    in_proc = InProcessToolGateway(ctx)
    server = create_mcp_server(ctx)

    async with Client(server) as session:
        mcp_gw = McpToolGateway(session)

        args = {"package": "httpx", "from_version": "0.27.0", "to_version": "0.28.0"}
        r_local = await in_proc.call("resolve_package", args)
        r_mcp = await mcp_gw.call("resolve_package", args)

        assert r_local.ok is True
        assert r_mcp.ok is True
        assert r_local.data == r_mcp.data
        assert r_local.data["source_mode"] == "snapshot"
        assert r_local.data["repo_full_name"] == "encode/httpx"

        # Structured error parity for missing snapshot
        missing_args = {"package": "missingpkg", "from_version": "1.0.0", "to_version": "2.0.0"}
        e_local = await in_proc.call("resolve_package", missing_args)
        e_mcp = await mcp_gw.call("resolve_package", missing_args)
        assert e_local.ok is False and e_local.error is not None
        assert e_mcp.ok is False and e_mcp.error is not None
        assert e_local.error.code == "not_found"
        assert e_mcp.error.code == "not_found"

        # Structured error parity for invalid input
        bad_args = {"package": "https://evil.com/x", "from_version": "1.0.0", "to_version": "2.0.0"}
        b_local = await in_proc.call("resolve_package", bad_args)
        b_mcp = await mcp_gw.call("resolve_package", bad_args)
        assert b_local.ok is False and b_local.error is not None
        assert b_mcp.ok is False and b_mcp.error is not None
        assert b_local.error.code == "invalid_input"
        assert b_mcp.error.code == "invalid_input"
