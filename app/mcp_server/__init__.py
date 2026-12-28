from __future__ import annotations

from typing import Any

from app.extras import require_extra
from app.mcp_server.errors import ErrorCode, MCPErrorPayload, MCPToolError
from app.mcp_server.models import EvidenceItem, make_evidence_id

_LAZY_EXPORTS: dict[str, tuple[str, str, str | None, str | None]] = {
    "DataSourceMode": ("app.mcp_server.data_source", "DataSourceMode", None, None),
    "EvidenceDataSource": ("app.mcp_server.data_source", "EvidenceDataSource", None, None),
    "RetrievalMode": ("app.mcp_server.data_source", "RetrievalMode", None, None),
    "SERVER_NAME": ("app.mcp_server.server", "SERVER_NAME", "mcp", "MCP server"),
    "MCPServerContext": ("app.mcp_server.server", "MCPServerContext", "mcp", "MCP server"),
    "ToolSpec": ("app.mcp_server.server", "ToolSpec", "mcp", "MCP server"),
    "create_mcp_server": ("app.mcp_server.server", "create_mcp_server", "mcp", "MCP server"),
    "run_stdio_server": ("app.mcp_server.server", "run_stdio_server", "mcp", "MCP server"),
    "run_stdio_server_async": (
        "app.mcp_server.server",
        "run_stdio_server_async",
        "mcp",
        "MCP server",
    ),
}

__all__ = [
    "DataSourceMode",
    "ErrorCode",
    "EvidenceDataSource",
    "EvidenceItem",
    "MCPErrorPayload",
    "MCPServerContext",
    "MCPToolError",
    "RetrievalMode",
    "SERVER_NAME",
    "ToolSpec",
    "create_mcp_server",
    "make_evidence_id",
    "run_stdio_server",
    "run_stdio_server_async",
]


def __getattr__(name: str) -> Any:
    spec = _LAZY_EXPORTS.get(name)
    if spec is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_path, attr_name, extra, feature = spec
    if extra is not None:
        require_extra("mcp", extra, feature=feature or "MCP server")
    import importlib

    mod = importlib.import_module(mod_path)
    return getattr(mod, attr_name)
