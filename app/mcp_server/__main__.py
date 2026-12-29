from __future__ import annotations

import argparse
import sys
from pathlib import Path

from app.config import get_settings
from app.extras import MissingExtraError, require_extra


def main(argv: list[str] | None = None) -> int:
    """Run the read-only Upgrade Risk Analyst MCP server over stdio."""
    settings = get_settings()
    parser = argparse.ArgumentParser(
        prog="repo-analyst-mcp",
        description="Read-only Upgrade Risk Analyst MCP server over stdio.",
    )
    parser.add_argument(
        "--data-source",
        choices=("db", "snapshot", "live"),
        default=settings.data_source,
        help="Evidence backend mode (default: DATA_SOURCE env or 'db').",
    )
    parser.add_argument(
        "--snapshot-dir",
        type=Path,
        default=settings.mcp_snapshot_dir,
        help="Snapshot directory when --data-source=snapshot.",
    )
    parser.add_argument(
        "--max-response-tokens",
        type=int,
        default=settings.mcp_max_response_tokens,
        help="Conservative hard token cap per MCP tool response.",
    )
    args = parser.parse_args(argv)

    try:
        require_extra("mcp", "mcp", feature="MCP server")
        from app.mcp_server.data_source import EvidenceDataSource
        from app.mcp_server.server import MCPServerContext, create_mcp_server, run_stdio_server

        data_source = EvidenceDataSource.from_settings(
            settings,
            mode_override=args.data_source,
            snapshot_dir_override=args.snapshot_dir,
        )
        ctx = MCPServerContext(
            data_source=data_source,
            max_response_tokens=args.max_response_tokens,
        )
        server = create_mcp_server(ctx)
        run_stdio_server(server)
    except MissingExtraError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
