"""Export the compiled LangGraph agent StateGraph to docs/agent-graph.md via draw_mermaid()."""

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from app.agent.gateway import ToolResult
from app.agent.graph import build_agent_graph
from app.llm.base import ChatMessage, LLMResponse
from app.mcp_server.errors import MCPErrorPayload

DEFAULT_OUT = Path("docs/agent-graph.md")


class _StubGateway:
    async def call(self, tool_name: str, arguments: dict[str, Any]) -> ToolResult:
        del arguments
        return ToolResult(
            tool_name=tool_name,
            ok=False,
            error=MCPErrorPayload(code="not_found", message="stub"),
        )


class _StubLLM:
    def chat(
        self,
        messages: Sequence[ChatMessage | dict[str, Any]],
        *,
        tools: Sequence[dict[str, Any]] | None = None,
        response_schema: type[BaseModel] | None = None,
        temperature: float = 0.0,
    ) -> LLMResponse:
        del messages, tools, response_schema, temperature
        raise RuntimeError("Stub LLM is never invoked during diagram export.")


def export_agent_graph_markdown(out_path: Path = DEFAULT_OUT) -> Path:
    compiled = build_agent_graph(_StubGateway(), llm=_StubLLM())
    mermaid = compiled.get_graph().draw_mermaid().strip()

    content = (
        "# Upgrade Risk Analyst — LangGraph Agent Diagram\n\n"
        "> Generated automatically by `uv run python scripts/export_agent_graph.py` from "
        "`compiled.get_graph().draw_mermaid()`. Do not edit by hand.\n\n"
        "```mermaid\n"
        f"{mermaid}\n"
        "```\n"
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(content, encoding="utf-8")
    return out_path


if __name__ == "__main__":
    written = export_agent_graph_markdown()
    print(f"Exported compiled agent graph diagram to {written}")
