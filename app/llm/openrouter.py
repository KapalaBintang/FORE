import json
import logging
import random
import re
import time
from collections.abc import Callable, Sequence
from typing import Any

import httpx
import openai
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, SecretStr, ValidationError

from app.config import Settings
from app.db.llm_store import InMemoryLLMStore, LLMStore, LLMUsageRecord
from app.llm.base import ChatMessage, LLMResponse, LLMUsage, ToolCall, normalize_messages
from app.llm.cache import CacheMode, LLMResponseCache, build_cache_key
from app.llm.exceptions import LLMConfigError, LLMUnavailable, StructuredOutputError
from app.llm.providers import OPENROUTER_BASE_URL, resolve_provider_endpoint
from app.llm.quota import DailyQuotaGuard, RPMLimiter
from app.obs.redact import ephemeral_secrets, redact_text
from app.obs.tracing import get_current_tracer

AUTO_ROUTER_MODEL_ID = "openrouter/free"
_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL | re.IGNORECASE)

logger = logging.getLogger(__name__)


def validate_model_id(model: str | None, *, allow_paid_models: bool = False) -> str:
    cleaned = (model or "").strip()
    if not cleaned:
        raise LLMConfigError(
            "OPENROUTER_MODEL is not set. Pick a free model with "
            "'uv run python scripts/list_free_models.py'."
        )
    if cleaned == AUTO_ROUTER_MODEL_ID:
        raise LLMConfigError(
            "Refusing 'openrouter/free' auto-router because the underlying model changes "
            "between requests. Pin an explicit ':free' model id."
        )
    if not allow_paid_models and not cleaned.endswith(":free"):
        raise LLMConfigError(
            f"Model {cleaned!r} does not end in ':free'. "
            "Set ALLOW_PAID_MODELS=true to allow paid models."
        )
    return cleaned


def _to_langchain_messages(
    messages: Sequence[ChatMessage],
    response_schema: type[BaseModel] | None,
) -> list[BaseMessage]:
    converted: list[BaseMessage] = []
    if response_schema is not None:
        schema_json = json.dumps(response_schema.model_json_schema(), sort_keys=True)
        converted.append(
            SystemMessage(
                content=(
                    "Return ONLY valid JSON matching this JSON schema with no extra prose:\n"
                    f"{schema_json}"
                )
            )
        )

    for msg in messages:
        if msg.role == "system":
            converted.append(SystemMessage(content=msg.content))
        elif msg.role == "user":
            converted.append(HumanMessage(content=msg.content))
        elif msg.role == "assistant":
            converted.append(AIMessage(content=msg.content))
        elif msg.role == "tool":
            converted.append(
                ToolMessage(
                    content=msg.content,
                    tool_call_id=msg.tool_call_id or "",
                    name=msg.name,
                )
            )
    return converted


def _extract_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "".join(parts)
    return str(content)


def _extract_usage(ai_message: AIMessage) -> LLMUsage:
    usage_meta = getattr(ai_message, "usage_metadata", None)
    if isinstance(usage_meta, dict):
        return LLMUsage(
            prompt_tokens=int(usage_meta.get("input_tokens") or 0),
            completion_tokens=int(usage_meta.get("output_tokens") or 0),
        )
    token_usage = (ai_message.response_metadata or {}).get("token_usage") or {}
    return LLMUsage(
        prompt_tokens=int(token_usage.get("prompt_tokens") or 0),
        completion_tokens=int(token_usage.get("completion_tokens") or 0),
    )


def _extract_tool_calls(ai_message: AIMessage) -> list[ToolCall]:
    raw_calls = getattr(ai_message, "tool_calls", None) or []
    calls: list[ToolCall] = []
    for call in raw_calls:
        if isinstance(call, dict):
            calls.append(
                ToolCall(
                    id=str(call.get("id") or ""),
                    name=str(call.get("name") or ""),
                    args=dict(call.get("args") or {}),
                )
            )
    return calls


def _parse_structured_output(text: str, schema: type[BaseModel]) -> BaseModel:
    cleaned = text.strip()
    fence_match = _CODE_FENCE_RE.match(cleaned)
    if fence_match:
        cleaned = fence_match.group(1).strip()
    data = json.loads(cleaned)
    return schema.model_validate(data)


def _parse_retry_after(exc: Exception) -> float | None:
    response = getattr(exc, "response", None)
    if response is None:
        return None
    raw = response.headers.get("retry-after")
    if raw is None:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        return None


def _is_retryable_exception(exc: Exception) -> bool:
    if isinstance(
        exc,
        (
            openai.RateLimitError,
            openai.APITimeoutError,
            openai.APIConnectionError,
            openai.InternalServerError,
            httpx.TimeoutException,
            httpx.TransportError,
        ),
    ):
        return True
    if isinstance(exc, openai.APIStatusError):
        return exc.status_code in {408, 429} or 500 <= exc.status_code < 600
    return False


def _is_fallback_eligible(exc: Exception) -> bool:
    if _is_retryable_exception(exc):
        return True
    if isinstance(exc, openai.NotFoundError):
        return True
    return isinstance(exc, openai.APIStatusError) and exc.status_code == 404


class OpenRouterClient:
    def __init__(
        self,
        *,
        api_key: str | None,
        model: str | None,
        fallback_models: Sequence[str] = (),
        allow_paid_models: bool = False,
        base_url: str = OPENROUTER_BASE_URL,
        provider: str = "openrouter",
        byok_mode: bool = False,
        extra_redacted_secrets: Sequence[str] = (),
        store: LLMStore | None = None,
        daily_quota: int = 50,
        rpm_limit: int = 20,
        cache_mode: CacheMode = "readwrite",
        timeout: float = 60.0,
        max_retries: int = 2,
        backoff_base: float = 1.0,
        max_backoff: float = 60.0,
        http_client: httpx.Client | None = None,
        quota_guard: DailyQuotaGuard | None = None,
        rpm_limiter: RPMLimiter | None = None,
        clock_fn: Callable[[], float] = time.perf_counter,
        sleep_fn: Callable[[float], None] = time.sleep,
        jitter_fn: Callable[[float, float], float] = random.uniform,
    ) -> None:
        effective_allow_paid = allow_paid_models or byok_mode or provider != "openrouter"
        self.model = validate_model_id(model, allow_paid_models=effective_allow_paid)
        self.fallback_models = [
            validate_model_id(fb, allow_paid_models=effective_allow_paid) for fb in fallback_models
        ]
        self.provider = provider
        self.base_url = base_url
        self.byok_mode = byok_mode
        self._api_key = SecretStr(api_key) if api_key else None
        self._extra_redacted_secrets = tuple(
            s for s in extra_redacted_secrets if isinstance(s, str) and len(s.strip()) >= 4
        )
        # BYOK requests must never touch shared DB stores or shared caches.
        self._store: LLMStore = (
            InMemoryLLMStore()
            if byok_mode
            else (store if store is not None else InMemoryLLMStore())
        )
        effective_cache_mode: CacheMode = "off" if byok_mode else cache_mode
        self.quota_guard = quota_guard or DailyQuotaGuard(self._store, daily_limit=daily_quota)
        self.rpm_limiter = rpm_limiter or RPMLimiter(rpm_limit=rpm_limit)
        self.cache = LLMResponseCache(self._store, mode=effective_cache_mode)
        self._timeout = timeout
        self._max_retries = max_retries
        self._backoff_base = backoff_base
        self._max_backoff = max_backoff
        self._http_client = http_client
        self._clock = clock_fn
        self._sleep = sleep_fn
        self._jitter = jitter_fn

    @classmethod
    def for_byok(
        cls,
        *,
        api_key: str,
        provider: str | None = None,
        model: str | None = None,
        custom_base_url: str | None = None,
        self_host: bool = False,
        default_openrouter_model: str | None = None,
        extra_redacted_secrets: Sequence[str] = (),
        daily_quota: int = 20,
        rpm_limit: int = 20,
        timeout: float = 60.0,
        http_client: httpx.Client | None = None,
    ) -> "OpenRouterClient":
        """Create an ephemeral in-memory client for a single BYOK job (no DB/cache persistence)."""
        cleaned_key = (api_key or "").strip()
        if not cleaned_key:
            raise LLMConfigError("BYOK X-LLM-Api-Key header must not be empty.")
        resolved = resolve_provider_endpoint(
            provider,
            custom_base_url=custom_base_url,
            self_host=self_host,
        )
        chosen_model = (model or "").strip() or (
            default_openrouter_model if resolved.provider == "openrouter" else None
        )
        if not chosen_model:
            raise LLMConfigError(
                f"X-LLM-Model header is required for provider {resolved.provider!r}."
            )
        return cls(
            api_key=cleaned_key,
            model=chosen_model,
            base_url=resolved.base_url,
            provider=resolved.provider,
            byok_mode=True,
            extra_redacted_secrets=extra_redacted_secrets,
            store=InMemoryLLMStore(),
            daily_quota=daily_quota,
            rpm_limit=rpm_limit,
            cache_mode="off",
            timeout=timeout,
            http_client=http_client,
        )

    def __repr__(self) -> str:
        return (
            f"OpenRouterClient(provider={self.provider!r}, model={self.model!r}, "
            f"byok_mode={self.byok_mode!r})"
        )

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        store: LLMStore,
        cache_mode: CacheMode | None = None,
        http_client: httpx.Client | None = None,
    ) -> "OpenRouterClient":
        api_key = (
            settings.openrouter_api_key.get_secret_value()
            if settings.openrouter_api_key is not None
            else None
        )
        return cls(
            api_key=api_key,
            model=settings.openrouter_model,
            fallback_models=settings.openrouter_fallback_models,
            allow_paid_models=settings.allow_paid_models,
            store=store,
            daily_quota=settings.llm_daily_quota,
            rpm_limit=settings.llm_rpm_limit,
            cache_mode=cache_mode or settings.llm_cache_mode,
            http_client=http_client,
        )

    def remaining_quota(self) -> int:
        return self.quota_guard.remaining_today()

    def _build_chat_model(self, model_id: str, *, temperature: float) -> ChatOpenAI:
        if self._api_key is None or not self._api_key.get_secret_value().strip():
            raise LLMConfigError("LLM API key is not set.")
        return ChatOpenAI(
            model=model_id,
            api_key=self._api_key,
            base_url=self.base_url,
            temperature=temperature,
            timeout=self._timeout,
            max_retries=0,
            http_client=self._http_client,
            http_socket_options=(),
        )

    def _compute_backoff(self, exc: Exception, attempt: int) -> float:
        retry_after = _parse_retry_after(exc)
        if retry_after is not None:
            return min(retry_after, self._max_backoff)
        base = self._backoff_base * (2**attempt)
        jitter = max(0.0, self._jitter(0.0, self._backoff_base * 0.5))
        return min(base + jitter, self._max_backoff)

    def _secret_literals(self) -> list[str]:
        literals = list(self._extra_redacted_secrets)
        if self._api_key is not None:
            literals.append(self._api_key.get_secret_value())
        return literals

    def _sanitize_error_text(self, text: str) -> str:
        return redact_text(text, secrets=self._secret_literals())

    def _invoke_with_resilience(
        self,
        lc_messages: list[BaseMessage],
        *,
        tools: Sequence[dict[str, Any]] | None,
        temperature: float,
        preferred_model: str | None = None,
    ) -> tuple[AIMessage, float, str]:
        if preferred_model is not None:
            models_to_try = [preferred_model]
        else:
            models_to_try = [self.model, *self.fallback_models]

        last_exc: Exception | None = None
        for model_id in models_to_try:
            for attempt in range(self._max_retries + 1):
                self.quota_guard.check_and_consume()
                self.rpm_limiter.acquire()
                llm = self._build_chat_model(model_id, temperature=temperature)
                runnable: Any = llm.bind_tools(list(tools)) if tools else llm
                start = self._clock()
                try:
                    ai_message = runnable.invoke(lc_messages)
                    latency = max(0.0, self._clock() - start)
                    used_model = str(
                        (ai_message.response_metadata or {}).get("model_name") or model_id
                    )
                    return ai_message, latency, used_model
                except (
                    openai.APIError,
                    httpx.TimeoutException,
                    httpx.TransportError,
                ) as exc:
                    latency = max(0.0, self._clock() - start)
                    last_exc = exc
                    if isinstance(exc, (openai.AuthenticationError, openai.PermissionDeniedError)):
                        self._record_usage(
                            model=model_id,
                            usage=LLMUsage(),
                            latency=latency,
                            cache_hit=False,
                            success=False,
                            error_type=type(exc).__name__,
                        )
                        auth_hint = (
                            "Check X-LLM-Api-Key."
                            if self.byok_mode
                            else "Check OPENROUTER_API_KEY."
                        )
                        raise LLMUnavailable(
                            f"LLM provider ({self.provider}) authentication or permission error "
                            f"(HTTP {getattr(exc, 'status_code', 'unknown')}). {auth_hint}"
                        ) from (None if self.byok_mode else exc)

                    if _is_retryable_exception(exc) and attempt < self._max_retries:
                        delay = self._compute_backoff(exc, attempt)
                        logger.warning(
                            "Transient LLM failure on %s (%s); retrying in %.2fs",
                            model_id,
                            type(exc).__name__,
                            delay,
                        )
                        self._sleep(delay)
                        continue

                    self._record_usage(
                        model=model_id,
                        usage=LLMUsage(),
                        latency=latency,
                        cache_hit=False,
                        success=False,
                        error_type=type(exc).__name__,
                    )
                    if _is_fallback_eligible(exc):
                        logger.warning(
                            "Model %s failed (%s); trying next fallback if available.",
                            model_id,
                            type(exc).__name__,
                        )
                        break

                    raise LLMUnavailable(
                        f"LLM request failed for {model_id}: {self._sanitize_error_text(str(exc))}"
                    ) from (None if self.byok_mode else exc)

        detail = self._sanitize_error_text(str(last_exc)) if last_exc else "unknown error"
        raise LLMUnavailable(
            f"All configured models failed ({', '.join(models_to_try)}): {detail}"
        ) from (None if self.byok_mode else last_exc)

    def _record_usage(
        self,
        *,
        model: str,
        usage: LLMUsage,
        latency: float,
        cache_hit: bool,
        success: bool = True,
        error_type: str | None = None,
    ) -> None:
        self._store.record_usage(
            LLMUsageRecord(
                utc_date=self.quota_guard.today(),
                model=model,
                prompt_tokens=usage.prompt_tokens,
                completion_tokens=usage.completion_tokens,
                latency_ms=round(latency * 1000.0, 2),
                cache_hit=cache_hit,
                success=success,
                error_type=error_type,
            )
        )

    def chat(
        self,
        messages: Sequence[ChatMessage | dict[str, Any]],
        *,
        tools: Sequence[dict[str, Any]] | None = None,
        response_schema: type[BaseModel] | None = None,
        temperature: float = 0.0,
    ) -> LLMResponse:
        normalized = normalize_messages(messages)
        with ephemeral_secrets(self._secret_literals()):
            return self._chat_traced(
                normalized,
                tools=tools,
                response_schema=response_schema,
                temperature=temperature,
            )

    def _chat_traced(
        self,
        normalized: list[ChatMessage],
        *,
        tools: Sequence[dict[str, Any]] | None = None,
        response_schema: type[BaseModel] | None = None,
        temperature: float = 0.0,
    ) -> LLMResponse:
        cache_key = build_cache_key(
            model=self.model,
            messages=normalized,
            tools=tools,
            response_schema=response_schema,
            temperature=temperature,
        )

        cached = self.cache.get(cache_key, response_schema=response_schema)
        if cached is not None:
            self._record_usage(
                model=cached.model,
                usage=cached.usage,
                latency=0.0,
                cache_hit=True,
            )
            get_current_tracer().record_generation(
                model=cached.model,
                messages=[m.model_dump(exclude_none=True) for m in normalized],
                output_text=cached.text,
                prompt_tokens=cached.usage.prompt_tokens,
                completion_tokens=cached.usage.completion_tokens,
                requests_made=0,
                latency_s=0.0,
                cache_hit=True,
                metadata={
                    "response_schema": response_schema.__name__ if response_schema else None,
                    "temperature": temperature,
                    "cached_original_requests": cached.requests_made,
                },
            )
            return cached

        lc_messages = _to_langchain_messages(normalized, response_schema)
        ai_message, latency, used_model = self._invoke_with_resilience(
            lc_messages,
            tools=tools,
            temperature=temperature,
        )
        text = _extract_text(ai_message.content)
        usage = _extract_usage(ai_message)
        tool_calls = _extract_tool_calls(ai_message)
        requests_made = 1

        parsed: BaseModel | None = None
        if response_schema is not None:
            try:
                parsed = _parse_structured_output(text, response_schema)
            except (json.JSONDecodeError, ValidationError) as first_err:
                requests_made = 2
                repair_messages = [
                    *lc_messages,
                    AIMessage(content=text),
                    HumanMessage(
                        content=(
                            "Your previous output failed validation:\n"
                            f"{first_err}\n"
                            "Return ONLY valid JSON matching the required schema."
                        )
                    ),
                ]
                ai_retry, retry_latency, used_model = self._invoke_with_resilience(
                    repair_messages,
                    tools=tools,
                    temperature=temperature,
                    preferred_model=used_model,
                )
                text = _extract_text(ai_retry.content)
                retry_usage = _extract_usage(ai_retry)
                usage = LLMUsage(
                    prompt_tokens=usage.prompt_tokens + retry_usage.prompt_tokens,
                    completion_tokens=usage.completion_tokens + retry_usage.completion_tokens,
                )
                latency += retry_latency
                tool_calls = _extract_tool_calls(ai_retry)
                try:
                    parsed = _parse_structured_output(text, response_schema)
                except (json.JSONDecodeError, ValidationError) as second_err:
                    self._record_usage(
                        model=used_model,
                        usage=usage,
                        latency=latency,
                        cache_hit=False,
                        success=False,
                        error_type="StructuredOutputError",
                    )
                    raise StructuredOutputError(
                        "Structured output validation failed after retry: "
                        f"{self._sanitize_error_text(str(second_err))}",
                        requests_made=requests_made,
                    ) from None

        response = LLMResponse(
            text=text,
            tool_calls=tool_calls,
            usage=usage,
            model=used_model,
            latency=latency,
            cache_hit=False,
            requests_made=requests_made,
            parsed=parsed,
        )
        self._record_usage(
            model=response.model,
            usage=response.usage,
            latency=response.latency,
            cache_hit=False,
        )
        get_current_tracer().record_generation(
            model=response.model,
            messages=[m.model_dump(exclude_none=True) for m in normalized],
            output_text=response.text,
            prompt_tokens=response.usage.prompt_tokens,
            completion_tokens=response.usage.completion_tokens,
            requests_made=response.requests_made,
            latency_s=response.latency,
            cache_hit=False,
            metadata={
                "response_schema": response_schema.__name__ if response_schema else None,
                "temperature": temperature,
                "structured_output_retried": response.requests_made > 1,
            },
        )
        self.cache.put(cache_key, response)
        return response
