import json
from typing import Any

import httpx
import pytest
import respx
from pydantic import BaseModel

from app.db.llm_store import InMemoryLLMStore
from app.llm.exceptions import (
    CacheMissError,
    LLMConfigError,
    LLMUnavailable,
    QuotaExceeded,
    StructuredOutputError,
)
from app.llm.openrouter import OpenRouterClient, validate_model_id

CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"


class RiskVerdict(BaseModel):
    verdict: str
    reason: str


def _chat_completion_json(
    content: str,
    *,
    model: str = "demo/model:free",
    prompt_tokens: int = 12,
    completion_tokens: int = 6,
    tool_calls: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 1700000000,
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }


def test_validate_model_id_enforces_free_policy_and_rejects_auto_router() -> None:
    assert validate_model_id("meta-llama/llama-3.3-70b-instruct:free") == (
        "meta-llama/llama-3.3-70b-instruct:free"
    )
    with pytest.raises(LLMConfigError, match="OPENROUTER_MODEL"):
        validate_model_id("")
    with pytest.raises(LLMConfigError, match="openrouter/free"):
        validate_model_id("openrouter/free")
    with pytest.raises(LLMConfigError, match="ALLOW_PAID_MODELS"):
        validate_model_id("openai/gpt-4o-mini")
    assert validate_model_id("openai/gpt-4o-mini", allow_paid_models=True) == "openai/gpt-4o-mini"


@respx.mock
def test_chat_records_usage_and_serves_cache_hit_without_consuming_quota() -> None:
    route = respx.post(CHAT_URL).mock(
        return_value=httpx.Response(200, json=_chat_completion_json("OK"))
    )
    store = InMemoryLLMStore()
    with httpx.Client(verify=False) as http_client:
        client = OpenRouterClient(
            api_key="sk-or-test",
            model="demo/model:free",
            store=store,
            daily_quota=1,
            cache_mode="readwrite",
            http_client=http_client,
        )
        first = client.chat([{"role": "user", "content": "Reply with OK."}])
        second = client.chat([{"role": "user", "content": "Reply with OK."}])

    assert route.call_count == 1
    assert first.text == "OK"
    assert first.cache_hit is False
    assert first.usage.prompt_tokens == 12
    assert first.usage.completion_tokens == 6
    assert second.cache_hit is True
    assert second.text == "OK"
    assert client.remaining_quota() == 0
    assert len(store.usage_records) == 2
    assert store.usage_records[0].cache_hit is False
    assert store.usage_records[1].cache_hit is True


@respx.mock
def test_replay_mode_fails_on_cache_miss_without_network() -> None:
    route = respx.post(CHAT_URL).mock(
        return_value=httpx.Response(200, json=_chat_completion_json("OK"))
    )
    store = InMemoryLLMStore()
    with httpx.Client(verify=False) as http_client:
        client = OpenRouterClient(
            api_key=None,
            model="demo/model:free",
            store=store,
            cache_mode="replay",
            http_client=http_client,
        )
        with pytest.raises(CacheMissError):
            client.chat([{"role": "user", "content": "Not cached"}])

    assert route.call_count == 0


@respx.mock
def test_quota_exceeded_blocks_uncached_request() -> None:
    route = respx.post(CHAT_URL).mock(
        return_value=httpx.Response(200, json=_chat_completion_json("OK"))
    )
    store = InMemoryLLMStore()
    with httpx.Client(verify=False) as http_client:
        client = OpenRouterClient(
            api_key="sk-or-test",
            model="demo/model:free",
            store=store,
            daily_quota=1,
            cache_mode="off",
            http_client=http_client,
        )
        client.chat([{"role": "user", "content": "First"}])
        with pytest.raises(QuotaExceeded):
            client.chat([{"role": "user", "content": "Second"}])

    assert route.call_count == 1


@respx.mock
def test_structured_output_retries_once_and_validates() -> None:
    route = respx.post(CHAT_URL).mock(
        side_effect=[
            httpx.Response(200, json=_chat_completion_json("not json")),
            httpx.Response(
                200,
                json=_chat_completion_json(
                    '```json\n{"verdict":"high","reason":"API removed"}\n```'
                ),
            ),
        ]
    )
    store = InMemoryLLMStore()
    with httpx.Client(verify=False) as http_client:
        client = OpenRouterClient(
            api_key="sk-or-test",
            model="demo/model:free",
            store=store,
            cache_mode="readwrite",
            http_client=http_client,
        )
        response = client.chat(
            [{"role": "user", "content": "Assess risk."}],
            response_schema=RiskVerdict,
        )

    assert route.call_count == 2
    assert isinstance(response.parsed, RiskVerdict)
    assert response.parsed.verdict == "high"
    assert response.usage.prompt_tokens == 24


@respx.mock
def test_structured_output_raises_after_second_failure() -> None:
    respx.post(CHAT_URL).mock(
        side_effect=[
            httpx.Response(200, json=_chat_completion_json("bad")),
            httpx.Response(200, json=_chat_completion_json('{"verdict": 123}')),
        ]
    )
    store = InMemoryLLMStore()
    with httpx.Client(verify=False) as http_client:
        client = OpenRouterClient(
            api_key="sk-or-test",
            model="demo/model:free",
            store=store,
            cache_mode="off",
            http_client=http_client,
        )
        with pytest.raises(StructuredOutputError):
            client.chat(
                [{"role": "user", "content": "Assess risk."}],
                response_schema=RiskVerdict,
            )

    assert len(store.usage_records) == 1
    assert store.usage_records[0].success is False
    assert store.usage_records[0].error_type == "StructuredOutputError"


@respx.mock
def test_429_honors_retry_after_and_retries() -> None:
    slept: list[float] = []
    respx.post(CHAT_URL).mock(
        side_effect=[
            httpx.Response(
                429,
                json={"error": {"message": "Rate limited"}},
                headers={"Retry-After": "3"},
            ),
            httpx.Response(200, json=_chat_completion_json("OK")),
        ]
    )
    with httpx.Client(verify=False) as http_client:
        client = OpenRouterClient(
            api_key="sk-or-test",
            model="demo/model:free",
            cache_mode="off",
            max_retries=2,
            http_client=http_client,
            sleep_fn=slept.append,
            jitter_fn=lambda _a, _b: 0.0,
        )
        res = client.chat([{"role": "user", "content": "hi"}])

    assert res.text == "OK"
    assert slept == [3.0]


@respx.mock
def test_5xx_and_timeout_use_exponential_backoff_with_jitter() -> None:
    slept: list[float] = []
    respx.post(CHAT_URL).mock(
        side_effect=[
            httpx.ReadTimeout("timed out"),
            httpx.Response(503, json={"error": {"message": "upstream down"}}),
            httpx.Response(200, json=_chat_completion_json("Recovered")),
        ]
    )
    with httpx.Client(verify=False) as http_client:
        client = OpenRouterClient(
            api_key="sk-or-test",
            model="demo/model:free",
            cache_mode="off",
            max_retries=2,
            backoff_base=1.0,
            http_client=http_client,
            sleep_fn=slept.append,
            jitter_fn=lambda _a, _b: 0.25,
        )
        res = client.chat([{"role": "user", "content": "hi"}])

    assert res.text == "Recovered"
    assert slept == [1.25, 2.25]


@respx.mock
def test_fallback_models_tried_in_order_when_primary_fails() -> None:
    slept: list[float] = []
    route = respx.post(CHAT_URL).mock(
        side_effect=[
            httpx.Response(503, json={"error": {"message": "down"}}),
            httpx.Response(503, json={"error": {"message": "still down"}}),
            httpx.Response(404, json={"error": {"message": "fallback1 gone"}}),
            httpx.Response(
                200,
                json=_chat_completion_json("From fallback 2", model="demo/fb2:free"),
            ),
        ]
    )
    with httpx.Client(verify=False) as http_client:
        client = OpenRouterClient(
            api_key="sk-or-test",
            model="demo/primary:free",
            fallback_models=["demo/fb1:free", "demo/fb2:free"],
            cache_mode="off",
            max_retries=1,
            backoff_base=0.5,
            http_client=http_client,
            sleep_fn=slept.append,
            jitter_fn=lambda _a, _b: 0.0,
        )
        res = client.chat([{"role": "user", "content": "hi"}])

    sent_models = [json.loads(call.request.content)["model"] for call in route.calls]
    assert sent_models == [
        "demo/primary:free",
        "demo/primary:free",
        "demo/fb1:free",
        "demo/fb2:free",
    ]
    assert res.text == "From fallback 2"
    assert res.model == "demo/fb2:free"
    assert slept == [0.5]


@respx.mock
def test_all_models_failing_raises_llm_unavailable_without_leaking_key() -> None:
    secret_key = "sk-or-very-secret-sentinel"
    respx.post(CHAT_URL).mock(
        return_value=httpx.Response(502, json={"error": {"message": f"bad {secret_key}"}})
    )
    store = InMemoryLLMStore()
    with httpx.Client(verify=False) as http_client:
        client = OpenRouterClient(
            api_key=secret_key,
            model="demo/primary:free",
            fallback_models=["demo/fb1:free"],
            store=store,
            cache_mode="off",
            max_retries=1,
            http_client=http_client,
            sleep_fn=lambda _s: None,
            jitter_fn=lambda _a, _b: 0.0,
        )
        with pytest.raises(LLMUnavailable) as exc_info:
            client.chat([{"role": "user", "content": "hi"}])

    assert secret_key not in str(exc_info.value)
    assert len(store.usage_records) == 2
    assert all(rec.success is False for rec in store.usage_records)
