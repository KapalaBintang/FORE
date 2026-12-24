import json
from typing import Any, Protocol

from mcp import types
from pydantic import BaseModel, Field

from app.agent.context import estimate_tokens_conservative
from app.guardrails.policy import DEFAULT_POLICY
from app.mcp_server.errors import MCPErrorPayload, MCPToolError, map_exception_to_error
from app.mcp_server.server import MCPServerContext, ToolSpec
from app.mcp_server.tools import build_all_tools


class ToolResult(BaseModel):
    tool_name: str
    ok: bool
    data: dict[str, Any] = Field(default_factory=dict)
    error: MCPErrorPayload | None = None


class ToolGateway(Protocol):
    async def call(self, tool_name: str, arguments: dict[str, Any]) -> ToolResult: ...


class _MCPCallSession(Protocol):
    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
    ) -> types.CallToolResult: ...


class InProcessToolGateway:
    """Default gateway invoking the MCP tool specs directly in-process."""

    def __init__(
        self,
        context: MCPServerContext,
        *,
        tools: list[ToolSpec] | None = None,
    ) -> None:
        self._context = context
        self._custom_tools = tools is not None
        registered = tools if tools is not None else build_all_tools(context)
        self._tools: dict[str, ToolSpec] = {spec.name: spec for spec in registered}

    @property
    def tool_names(self) -> list[str]:
        return list(self._tools)

    async def call(self, tool_name: str, arguments: dict[str, Any]) -> ToolResult:
        try:
            DEFAULT_POLICY.check_tool_call(
                tool_name,
                allow_custom_read_only=self._custom_tools,
            )
            spec = self._tools.get(tool_name)
            if spec is None:
                raise MCPToolError(
                    "not_found",
                    f"Unknown MCP tool: {tool_name!r}.",
                    hint="Use one of the registered read-only tools.",
                )
            validated = spec.input_model.model_validate(arguments)
            output = await spec.handler(validated)
            payload_json = output.model_dump_json()
            if estimate_tokens_conservative(payload_json) > self._context.max_response_tokens + 250:
                raise MCPToolError(
                    "truncated",
                    (
                        f"Response from {tool_name!r} exceeded hard token cap "
                        f"({self._context.max_response_tokens} tokens)."
                    ),
                    retryable=False,
                    hint="Retry with a smaller limit or narrower filter.",
                )
            return ToolResult(
                tool_name=tool_name,
                ok=True,
                data=output.model_dump(mode="json"),
            )
        except Exception as exc:
            err = map_exception_to_error(exc)
            return ToolResult(tool_name=tool_name, ok=False, error=err)


class McpToolGateway:
    """Gateway forwarding tool calls through an active MCP Python SDK client session."""

    def __init__(self, session: _MCPCallSession) -> None:
        self._session = session

    async def call(self, tool_name: str, arguments: dict[str, Any]) -> ToolResult:
        try:
            DEFAULT_POLICY.check_tool_call(tool_name)
            raw = await self._session.call_tool(tool_name, arguments)
        except Exception as exc:
            return ToolResult(
                tool_name=tool_name,
                ok=False,
                error=map_exception_to_error(exc),
            )

        payload, malformed_reason = _extract_mcp_payload(raw)
        if raw.is_error:
            try:
                err = MCPErrorPayload.model_validate(payload)
            except Exception:
                err = MCPErrorPayload(
                    code="upstream_error",
                    message=str(payload.get("message") or "MCP tool call returned an error."),
                    retryable=False,
                )
            return ToolResult(tool_name=tool_name, ok=False, error=err)

        if malformed_reason is not None:
            return ToolResult(
                tool_name=tool_name,
                ok=False,
                error=MCPErrorPayload(
                    code="upstream_error",
                    message=malformed_reason,
                    retryable=False,
                ),
            )

        return ToolResult(tool_name=tool_name, ok=True, data=payload)


def _extract_mcp_payload(result: types.CallToolResult) -> tuple[dict[str, Any], str | None]:
    if result.structured_content is not None:
        if isinstance(result.structured_content, dict):
            return dict(result.structured_content), None
        return {}, "Malformed tool output: structured_content must be a JSON object."

    for item in result.content:
        text = getattr(item, "text", None)
        if isinstance(text, str) and text.strip():
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                return {"message": text}, "Malformed tool output: invalid JSON payload."
            if isinstance(parsed, dict):
                return parsed, None
            return {}, "Malformed tool output: expected a JSON object."
    return {}, "Malformed tool output: empty response payload."
