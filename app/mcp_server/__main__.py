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

        gh_token = settings.github_token.get_secret_value() if settings.github_token else None
        data_source = EvidenceDataSource(
            mode=args.data_source,
            database_url=settings.database_url if args.data_source == "db" else None,
            snapshot_dir=args.snapshot_dir,
            allow_live_fallback=settings.mcp_allow_live_fallback,
            github_token=gh_token,
            retrieval_mode=settings.mcp_retrieval_mode,
            index_name=settings.mcp_index_name,
            embedding_model=settings.mcp_embedding_model,
            reranker_enabled=settings.mcp_reranker_enabled,
            reranker_model=settings.mcp_reranker_model,
            reranker_top_n=settings.mcp_reranker_top_n,
            python_versions=settings.python_versions,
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
