from app.llm.base import ChatMessage, LLMResponse, LLMUsage, ToolCall, normalize_messages
from app.llm.exceptions import (
    CacheMissError,
    LLMConfigError,
    LLMError,
    LLMUnavailable,
    QuotaExceeded,
    StructuredOutputError,
)


def test_llm_response_usage_and_serialization() -> None:
    response = LLMResponse(
        text="OK",
        tool_calls=[ToolCall(id="call_1", name="list_releases", args={"package": "httpx"})],
        usage=LLMUsage(prompt_tokens=12, completion_tokens=5),
        model="demo/model:free",
        latency=0.42,
        cache_hit=False,
    )
    assert response.usage.total_tokens == 17
    restored = LLMResponse.model_validate_json(response.model_dump_json())
    assert restored == response


def test_normalize_messages_accepts_dicts_and_models() -> None:
    normalized = normalize_messages(
        [
            {"role": "system", "content": "Be concise."},
            ChatMessage(role="user", content="Reply with OK."),
        ]
    )
    assert [m.role for m in normalized] == ["system", "user"]
    assert normalized[1].content == "Reply with OK."


def test_llm_exception_hierarchy() -> None:
    for exc_cls in (
        LLMConfigError,
        QuotaExceeded,
        CacheMissError,
        LLMUnavailable,
        StructuredOutputError,
    ):
        assert issubclass(exc_cls, LLMError)
