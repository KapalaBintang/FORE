from collections.abc import Sequence
from typing import Any

import pytest
from pydantic import BaseModel

from app.agent.evidence_store import EvidenceStore
from app.agent.graph import run_agent_graph
from app.llm.base import ChatMessage, LLMResponse
from app.llm.exceptions import LLMUnavailable, QuotaExceeded, StructuredOutputError
from tests.test_agent_graph import FakeToolGateway, _happy_responses


class _FailingLLM:
    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    def chat(
        self,
        messages: Sequence[ChatMessage | dict[str, Any]],
        *,
        tools: Sequence[dict[str, Any]] | None = None,
        response_schema: type[BaseModel] | None = None,
        temperature: float = 0.0,
    ) -> LLMResponse:
        del messages, tools, response_schema, temperature
        raise self._exc


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc", "expected_stop", "expected_reqs"),
    [
        (QuotaExceeded("Daily free quota of 50 reached."), "quota_exceeded", 0),
        (LLMUnavailable("All free models returned 503."), "llm_unavailable", 1),
        (
            StructuredOutputError("Invalid JSON after retry", requests_made=2),
            "structured_output_error",
            2,
        ),
    ],
)
async def test_llm_failures_return_partial_report_without_losing_collected_evidence(
    exc: Exception,
    expected_stop: str,
    expected_reqs: int,
) -> None:
    gw = FakeToolGateway(_happy_responses())
    store = EvidenceStore()
    llm = _FailingLLM(exc)

    final = await run_agent_graph(
        gw,
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        llm=llm,
        evidence_store=store,
    )

    assert final["stop_reason"] == expected_stop
    assert final["requests_used"] == expected_reqs
    # Collected evidence is preserved in both state and EvidenceStore.
    assert len(final["evidence"]) == 6
    assert len(store) == 6
    assert final["report"] is not None
    assert final["report"].verdict == "unknown"
    assert "Partial report" in final["report"].summary
    assert "Traceback" not in final["report"].summary
    assert final["coverage"] is not None
    assert final["coverage"].truncated is True
