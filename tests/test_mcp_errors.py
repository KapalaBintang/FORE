import json

import httpx
import psycopg
import pytest
from mcp.client import Client
from pydantic import BaseModel

from app.db.repository import InMemoryIngestionStore
from app.ingestion.exceptions import GitHubAPIError
from app.mcp_server.data_source import EvidenceDataSource
from app.mcp_server.errors import (
    MCPErrorPayload,
    MCPToolError,
    map_exception_to_error,
    sanitize_error_message,
)
from app.mcp_server.security import validate_allowed_url
from app.mcp_server.server import MCPServerContext, ToolSpec, create_mcp_server


def test_map_exception_covers_all_structured_error_codes_and_redacts_secrets() -> None:
    not_found = map_exception_to_error(GitHubAPIError("404 missing", status_code=404))
    assert not_found.code == "not_found"
    assert not_found.retryable is False

    rate_limited = map_exception_to_error(
        GitHubAPIError("API rate limit exceeded", status_code=403)
    )
    assert rate_limited.code == "rate_limited"
    assert rate_limited.retryable is True

    db_down = map_exception_to_error(
        psycopg.OperationalError("connection to postgresql://user:supersecret@localhost/db failed")
    )
    assert db_down.code == "upstream_error"
    assert db_down.retryable is True
    assert "supersecret" not in db_down.message

    net_err = map_exception_to_error(httpx.ReadTimeout("timed out"))
    assert net_err.code == "upstream_error"
    assert net_err.retryable is True

    truncated = map_exception_to_error(MCPToolError("truncated", "too large"))
    assert truncated.code == "truncated"

    with pytest.raises(MCPToolError) as exc_info:
        validate_allowed_url("https://evil.example.com/payload")
    not_allowed = map_exception_to_error(exc_info.value)
    assert not_allowed.code == "not_allowed"

    # Never leak secrets, raw HTML, or stack traces in error messages.
    assert "[REDACTED]" in sanitize_error_message("failed with Bearer ghp_secret123456")
    assert "ghp_secret123456" not in sanitize_error_message("failed with ghp_secret123456")
    assert "sk-or-secret999" not in sanitize_error_message("key sk-or-secret999 rejected")
    assert sanitize_error_message("<!DOCTYPE html><html><body>502</body></html>") == (
        "Upstream service returned an HTML error response."
    )
    assert "Traceback" not in sanitize_error_message(
        "Traceback (most recent call last):\n  File 'x.py', line 1\nRuntimeError: boom"
    )


class _DummyIn(BaseModel):
    x: str = "ok"


class _DummyOut(BaseModel):
    text: str


@pytest.mark.asyncio
async def test_server_returns_structured_error_on_unknown_crash_and_overflow() -> None:
    ds = EvidenceDataSource(mode="db", ingestion_store=InMemoryIngestionStore())

    async def crash_handler(_raw: BaseModel) -> _DummyOut:
        raise RuntimeError("boom with ghp_topsecret999 and secret stack")

    async def huge_handler(_raw: BaseModel) -> _DummyOut:
        return _DummyOut(text="word " * 2000)

    custom_tools = [
        ToolSpec(
            name="crash_tool",
            description="When to use: test. When NOT to use: never.",
            input_model=_DummyIn,
            handler=crash_handler,
        ),
        ToolSpec(
            name="huge_tool",
            description="When to use: test. When NOT to use: never.",
            input_model=_DummyIn,
            handler=huge_handler,
        ),
    ]
    server = create_mcp_server(
        MCPServerContext(data_source=ds, max_response_tokens=300),
        tools=custom_tools,
    )

    async with Client(server) as session:
        # Unknown tool -> structured not_found
        unknown = await session.call_tool("does_not_exist", {})
        assert unknown.is_error is True
        err = MCPErrorPayload.model_validate(json.loads(unknown.content[0].text))
        assert err.code == "not_found"

        # Unexpected exception -> generic upstream_error, zero stack trace, zero secret leak
        crashed = await session.call_tool("crash_tool", {})
        assert crashed.is_error is True
        c_err = MCPErrorPayload.model_validate(json.loads(crashed.content[0].text))
        assert c_err.code == "upstream_error"
        assert "ghp_topsecret999" not in crashed.content[0].text
        assert "Traceback" not in crashed.content[0].text

        # Hard response token cap guard -> structured truncated error
        huge = await session.call_tool("huge_tool", {})
        assert huge.is_error is True
        h_err = MCPErrorPayload.model_validate(json.loads(huge.content[0].text))
        assert h_err.code == "truncated"
