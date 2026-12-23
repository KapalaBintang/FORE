import json
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from app.agent.evidence_store import EvidenceStore
from app.agent.graph import run_agent_graph
from app.agent.state import AgentBudgets
from app.db.llm_store import InMemoryLLMStore
from app.llm.openrouter import OpenRouterClient
from app.obs.pricing import (
    ModelPrice,
    estimate_generation_cost,
    load_price_table,
)
from app.obs.tracing import InMemoryTraceBackend, ReportTracer
from tests.test_obs_tracing import _FakeGateway, _StubLLM


class _SimpleAnswer(BaseModel):
    answer: str


def _make_mock_http_client(responses: list[dict[str, Any]]) -> httpx.Client:
    queue = list(responses)

    def _handler(_request: httpx.Request) -> httpx.Response:
        assert queue, "Unexpected extra HTTP call"
        payload = queue.pop(0)
        return httpx.Response(200, json=payload)

    return httpx.Client(transport=httpx.MockTransport(_handler))


def test_price_table_and_hypothetical_cost_for_free_models() -> None:
    table = load_price_table(
        overrides_json=json.dumps(
            {
                "custom/fast-model": {
                    "input_per_1m": 1.0,
                    "output_per_1m": 2.0,
                    "source": "https://openrouter.ai/models/custom/fast-model",
                    "as_of": "2026-12-23",
                },
                "nvidia/nemotron": {
                    "input_per_1m": 0.60,
                    "output_per_1m": 1.80,
                    "source": "https://openrouter.ai/models/nvidia/nemotron",
                    "as_of": "2026-12-23",
                },
            }
        )
    )
    assert "custom/fast-model" in table

    # Free model -> actual_cost_usd == 0.0, hypothetical_cost_usd > 0.0.
    free_est = estimate_generation_cost(
        "custom/fast-model:free",
        prompt_tokens=100_000,
        completion_tokens=50_000,
        price_table=table,
    )
    assert free_est.actual_cost_usd == 0.0
    assert free_est.hypothetical_cost_usd == pytest.approx(0.20, rel=1e-6)
    assert free_est.matched_price_key == "custom/fast-model"

    # Prefix match works for nvidia/nemotron-* ':free' when configured.
    nemo_est = estimate_generation_cost(
        "nvidia/nemotron-3-ultra-550b-a55b:free",
        prompt_tokens=1_000_000,
        completion_tokens=1_000_000,
        price_table=table,
    )
    assert nemo_est.actual_cost_usd == 0.0
    assert nemo_est.matched_price_key == "nvidia/nemotron"
    assert nemo_est.hypothetical_cost_usd == pytest.approx(2.40, rel=1e-6)

    # Paid model (no ':free' suffix) reports actual == hypothetical.
    paid_est = estimate_generation_cost(
        "custom/fast-model",
        prompt_tokens=100_000,
        completion_tokens=50_000,
        price_table=table,
    )
    assert paid_est.actual_cost_usd == paid_est.hypothetical_cost_usd

    with pytest.raises(ValueError, match="Invalid LANGFUSE_PRICING_JSON"):
        load_price_table(overrides_json="{bad json")


def test_openrouter_records_tokens_requests_retry_and_cache_hit_generations() -> None:
    http_client = _make_mock_http_client(
        [
            # First call: invalid JSON to trigger single structured-output repair retry.
            {
                "id": "chatcmpl-1",
                "object": "chat.completion",
                "model": "nvidia/nemotron-test:free",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "not json"}}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 10, "total_tokens": 130},
            },
            # Repair retry: valid JSON matching _SimpleAnswer.
            {
                "id": "chatcmpl-2",
                "object": "chat.completion",
                "model": "nvidia/nemotron-test:free",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": '{"answer": "ok"}'},
                    }
                ],
                "usage": {"prompt_tokens": 150, "completion_tokens": 20, "total_tokens": 170},
            },
        ]
    )
    client = OpenRouterClient(
        api_key="sk-or-test-key",
        model="nvidia/nemotron-test:free",
        store=InMemoryLLMStore(),
        cache_mode="readwrite",
        http_client=http_client,
    )

    backend = InMemoryTraceBackend()
    price_table = {
        "default": ModelPrice(
            input_per_1m=1.0,
            output_per_1m=2.0,
            source="https://openrouter.ai/models/test",
            as_of="2026-12-23",
        )
    }
    tracer = ReportTracer(backend=backend, price_table=price_table, capture_content=True)

    with tracer.report_trace(package="httpx", from_version="0.27.0", to_version="0.28.0"):
        with tracer.generation_scope(
            "llm:synthesize", metadata={"prompt_version": "synthesize_v2"}
        ):
            resp1 = client.chat(
                [{"role": "user", "content": "Summarize upgrade risks."}],
                response_schema=_SimpleAnswer,
                temperature=0.0,
            )
        # Second identical call hits the response cache -> 0 live requests made.
        with tracer.generation_scope(
            "llm:synthesize", metadata={"prompt_version": "synthesize_v2"}
        ):
            resp2 = client.chat(
                [{"role": "user", "content": "Summarize upgrade risks."}],
                response_schema=_SimpleAnswer,
                temperature=0.0,
            )

    assert resp1.requests_made == 2
    assert resp1.cache_hit is False
    assert resp2.cache_hit is True

    gens = [r for r in backend.records if r.as_type == "generation"]
    assert len(gens) == 2

    live_gen = gens[0]
    assert live_gen.name == "llm:synthesize"
    assert live_gen.model == "nvidia/nemotron-test:free"
    assert live_gen.usage_details == {"input": 270, "output": 30, "total": 300}
    assert live_gen.metadata["requests_made"] == 2
    assert live_gen.metadata["cache_hit"] is False
    assert live_gen.metadata["structured_output_retried"] is True
    assert live_gen.metadata["actual_cost_usd"] == 0.0
    assert live_gen.metadata["hypothetical_cost_usd"] == pytest.approx(0.00033, rel=1e-6)
    assert live_gen.input[0]["content"] == "Summarize upgrade risks."
    assert live_gen.output == '{"answer": "ok"}'

    cached_gen = gens[1]
    assert cached_gen.metadata["cache_hit"] is True
    assert cached_gen.metadata["requests_made"] == 0
    assert cached_gen.metadata["cached_original_requests"] == 2
    assert cached_gen.usage_details == {"input": 270, "output": 30, "total": 300}


@pytest.mark.asyncio
async def test_agent_graph_records_final_prompt_response_and_hypothetical_cost_in_run_trace() -> (
    None
):
    backend = InMemoryTraceBackend()
    price_table = {
        "default": ModelPrice(
            input_per_1m=1.0,
            output_per_1m=2.0,
            source="https://openrouter.ai/models/test",
            as_of="2026-12-23",
        )
    }
    tracer = ReportTracer(backend=backend, price_table=price_table, capture_content=True)

    final = await run_agent_graph(
        _FakeGateway(),
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        llm=_StubLLM(),  # type: ignore[arg-type]
        signals_enabled=True,
        evidence_store=EvidenceStore(),
        budgets=AgentBudgets(max_llm_requests=8, max_replan_loops=0),
        tracer=tracer,
    )

    report = final["report"]
    assert report is not None
    assert report.run_trace is not None
    assert report.run_trace["hypothetical_cost_usd"] > 0.0

    gens = [r for r in backend.records if r.as_type == "generation"]
    assert any(g.name.startswith("llm:classify:") for g in gens)
    synth_gen = next(g for g in gens if g.name == "llm:synthesize")
    assert synth_gen.metadata["is_final_report_prompt"] is True
    assert synth_gen.usage_details == {"input": 100, "output": 40, "total": 140}
    assert synth_gen.metadata["requests_made"] == 1
    assert synth_gen.metadata["actual_cost_usd"] == 0.0
    assert synth_gen.metadata["hypothetical_cost_usd"] == pytest.approx(0.00018, rel=1e-6)
    assert "VERIFIED FINDINGS" in synth_gen.input[1]["content"]
    assert "High risk: Client proxies parameter removed." in synth_gen.output
