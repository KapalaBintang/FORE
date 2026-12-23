import json
from typing import Any

import httpx

from app.config import Settings
from app.db.llm_store import InMemoryLLMStore
from app.llm.openrouter import OpenRouterClient
from app.obs.redact import REDACTED, make_langfuse_mask_fn
from app.obs.tracing import InMemoryTraceBackend, ReportTracer


def _dump_records(backend: InMemoryTraceBackend) -> str:
    return json.dumps(
        [
            {
                "name": r.name,
                "as_type": r.as_type,
                "model": r.model,
                "input": r.input,
                "output": r.output,
                "metadata": r.metadata,
                "usage_details": r.usage_details,
                "cost_details": r.cost_details,
                "level": r.level,
                "status_message": r.status_message,
            }
            for r in backend.records
        ]
    )


def _mock_openrouter_client(
    reply_text: str, *, api_key: str = "sk-or-test-key"
) -> OpenRouterClient:
    def _handler(_request: httpx.Request) -> httpx.Response:
        body: dict[str, Any] = {
            "id": "chatcmpl-cc",
            "object": "chat.completion",
            "model": "demo/model:free",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": reply_text}}],
            "usage": {"prompt_tokens": 111, "completion_tokens": 22, "total_tokens": 133},
        }
        return httpx.Response(200, json=body)

    return OpenRouterClient(
        api_key=api_key,
        model="demo/model:free",
        store=InMemoryLLMStore(),
        cache_mode="off",
        http_client=httpx.Client(transport=httpx.MockTransport(_handler)),
    )


def test_capture_content_defaults_to_false_in_settings() -> None:
    settings = Settings(_env_file=None)
    assert settings.langfuse_capture_content is False


def test_default_tracer_omits_prompt_response_and_span_text_but_keeps_metrics() -> None:
    prompt_sentinel = "SENTINEL_PROMPT_TEXT_112233"
    response_sentinel = "SENTINEL_RESPONSE_TEXT_445566"
    query_sentinel = "SENTINEL_QUERY_TEXT_778899"
    err_sentinel = "SENTINEL_ERROR_BODY_990011"
    signal_sentinel = "SENTINEL_SIGNAL_DESC_223344"

    backend = InMemoryTraceBackend()
    tracer = ReportTracer(backend=backend)
    assert tracer.capture_content is False

    client = _mock_openrouter_client(response_sentinel)
    with tracer.report_trace(package="httpx", from_version="0.27.0", to_version="0.28.0"):
        tracer.record_planning(
            package="httpx",
            from_version="0.27.0",
            to_version="0.28.0",
            tasks=[
                {"source": "releases", "tool_name": "list_releases", "rationale": prompt_sentinel}
            ],
        )
        tracer.record_tool_call(
            tool_name="search_prs",
            arguments={"package": "httpx", "query": query_sentinel},
            ok=False,
            elapsed_ms=15.0,
            error_code="upstream_error",
            error_message=err_sentinel,
        )
        tracer.record_retrieval(
            query=query_sentinel,
            mode="hybrid",
            index_name="default",
            package="httpx",
            version_window="0.27.0..0.28.0",
            chunks=[
                {
                    "rank": 1,
                    "chunk_id": "c1",
                    "source_type": "pr",
                    "url": "https://github.com/encode/httpx/pull/1",
                    "score": 0.91,
                }
            ],
            elapsed_ms=5.0,
        )
        tracer.record_reranking(
            query=query_sentinel,
            model_name="rerank-model",
            before=[{"rank": 1, "chunk_id": "c1", "source_type": "pr", "score": 0.5}],
            after=[{"rank": 1, "chunk_id": "c1", "source_type": "pr", "score": 0.9}],
            elapsed_ms=4.0,
        )
        tracer.record_signals(
            package="httpx",
            version_window="0.27.0..0.28.0",
            findings=[{"id": "SIG-1", "category": "api_removed", "description": signal_sentinel}],
            signals_seen=1,
            signals_total=1,
            capped=False,
            unavailable_reason=err_sentinel,
        )
        with tracer.generation_scope(
            "llm:synthesize",
            metadata={"prompt_version": "synthesize_v2", "node": "synthesize"},
        ):
            client.chat([{"role": "user", "content": prompt_sentinel}])

    dumped = _dump_records(backend)
    for sentinel in (
        prompt_sentinel,
        response_sentinel,
        query_sentinel,
        err_sentinel,
        signal_sentinel,
    ):
        assert sentinel not in dumped

    gen = next(r for r in backend.records if r.as_type == "generation")
    assert gen.model == "demo/model:free"
    assert gen.usage_details == {"input": 111, "output": 22, "total": 133}
    assert gen.metadata["cache_hit"] is False
    assert gen.metadata["requests_made"] == 1
    assert gen.metadata["prompt_version"] == "synthesize_v2"
    assert gen.metadata["content_captured"] is False
    assert gen.input["message_count"] == 1
    assert gen.output["output_chars"] == len(response_sentinel)


def test_capture_content_true_sends_text_with_secret_redaction_still_active() -> None:
    byok = "SENTINEL_BYOK_CAPTURE_TRUE_998877"
    prompt_body = f"Public changelog text with leaked {byok} and ghp_ABCDEF1234567890123456"
    reply_body = f"Summary referencing {byok}"

    backend = InMemoryTraceBackend()
    tracer = ReportTracer(backend=backend, capture_content=True)
    assert tracer.capture_content is True

    client = _mock_openrouter_client(reply_body, api_key=byok)
    with (
        tracer.report_trace(package="httpx", from_version="0.27.0", to_version="0.28.0"),
        tracer.generation_scope("llm:synthesize", metadata={"prompt_version": "synthesize_v2"}),
    ):
        client.chat([{"role": "user", "content": prompt_body}])

    gen = next(r for r in backend.records if r.as_type == "generation")
    dumped = _dump_records(backend)
    assert "Public changelog text" in dumped
    assert "Summary referencing" in dumped
    assert byok not in dumped
    assert "ghp_ABCDEF1234567890123456" not in dumped
    assert REDACTED in dumped
    assert gen.metadata["content_captured"] is True


def test_langfuse_mask_fn_strips_content_fields_when_capture_content_false() -> None:
    mask_off = make_langfuse_mask_fn(capture_content=False)
    masked = mask_off(
        data={
            "package": "httpx",
            "prompt_version": "synthesize_v2",
            "total_tokens": 500,
            "cache_hit": False,
            "messages": [{"role": "user", "content": "SECRET_PROMPT_BODY"}],
            "summary": "SECRET_REPORT_SUMMARY",
            "evidence": [{"full_text": "SECRET_EVIDENCE_TEXT"}],
        }
    )
    serialized = json.dumps(masked)
    assert "SECRET_PROMPT_BODY" not in serialized
    assert "SECRET_REPORT_SUMMARY" not in serialized
    assert "SECRET_EVIDENCE_TEXT" not in serialized
    assert masked["package"] == "httpx"
    assert masked["prompt_version"] == "synthesize_v2"
    assert masked["total_tokens"] == 500
    assert masked["cache_hit"] is False
