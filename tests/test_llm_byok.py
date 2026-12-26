import logging

import httpx
import pytest

from app.guardrails.policy import PolicyViolationError
from app.llm.exceptions import LLMConfigError, LLMUnavailable
from app.llm.models import FreeModelInfo, FreeModelsCache
from app.llm.openrouter import OpenRouterClient
from app.llm.providers import ALLOWED_PROVIDERS, resolve_provider_endpoint
from app.obs.redact import SecretRedactionFilter, ephemeral_secrets, make_langfuse_mask_fn


def test_provider_allowlist_and_ssrf_custom_base_url_rejection() -> None:
    resolved = resolve_provider_endpoint("openrouter", self_host=False)
    assert resolved.provider == "openrouter"
    assert resolved.base_url == ALLOWED_PROVIDERS["openrouter"].base_url
    assert resolved.is_custom is False

    openai_res = resolve_provider_endpoint("OpenAI", self_host=False)
    assert openai_res.provider == "openai"
    assert openai_res.base_url == "https://api.openai.com/v1"

    with pytest.raises(PolicyViolationError) as exc_unknown:
        resolve_provider_endpoint("evil-provider", self_host=False)
    assert exc_unknown.value.code == "not_allowed"

    # Custom base_url MUST be rejected in hosted mode (SSRF guard).
    for ssrf_url in (
        "http://169.254.169.254/latest/meta-data/",
        "http://127.0.0.1:8080/v1",
        "https://attacker.example/v1",
    ):
        with pytest.raises(PolicyViolationError) as exc_ssrf:
            resolve_provider_endpoint("openrouter", custom_base_url=ssrf_url, self_host=False)
        assert exc_ssrf.value.code == "not_allowed"

    # SELF_HOST=true permits local localhost or https custom endpoints, still blocking metadata IPs.
    local_res = resolve_provider_endpoint(
        "ollama", custom_base_url="http://localhost:11434/v1/", self_host=True
    )
    assert local_res.base_url == "http://localhost:11434/v1"
    assert local_res.is_custom is True

    with pytest.raises(PolicyViolationError):
        resolve_provider_endpoint(
            "custom", custom_base_url="http://169.254.169.254/v1", self_host=True
        )
    with pytest.raises(PolicyViolationError):
        resolve_provider_endpoint(
            "custom", custom_base_url="http://remote-plain.example/v1", self_host=True
        )


def test_byok_client_disables_cache_and_redacts_sentinel_key_everywhere(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sentinel_key = "SENTINEL_BYOK_KEY_9876543210_SECRET"
    sentinel_gh = "SENTINEL_GH_TOKEN_1122334455_SECRET"

    def _failing_handler(request: httpx.Request) -> httpx.Response:
        # Simulate an upstream error body echoing the supplied bearer key.
        return httpx.Response(
            400,
            json={"error": {"message": f"Bad request for key {sentinel_key} and {sentinel_gh}"}},
        )

    transport = httpx.MockTransport(_failing_handler)
    with httpx.Client(transport=transport) as http_client:
        client = OpenRouterClient.for_byok(
            api_key=sentinel_key,
            provider="openai",
            model="gpt-4o-mini",
            extra_redacted_secrets=[sentinel_gh],
            http_client=http_client,
        )
        assert client.byok_mode is True
        assert client.cache.mode == "off"
        assert sentinel_key not in repr(client)
        assert sentinel_gh not in repr(client)

        with pytest.raises(LLMUnavailable) as exc_info:
            client.chat([{"role": "user", "content": "hello"}])

        err_text = str(exc_info.value)
        assert sentinel_key not in err_text
        assert sentinel_gh not in err_text
        assert exc_info.value.__cause__ is None

    # Logging filter redacts sentinel keys from msg, args, and tracebacks.
    test_logger = logging.getLogger("test.byok.redaction")
    flt = SecretRedactionFilter()
    test_logger.addFilter(flt)
    try:
        with (
            caplog.at_level(logging.WARNING, logger="test.byok.redaction"),
            ephemeral_secrets([sentinel_key, sentinel_gh]),
        ):
            test_logger.warning("Leak attempt: %s and %s", sentinel_key, sentinel_gh)
            try:
                raise RuntimeError(f"boom {sentinel_key}")
            except RuntimeError:
                test_logger.exception("Failed with %s", sentinel_gh)
    finally:
        test_logger.removeFilter(flt)

    joined_logs = "\n".join(rec.getMessage() + (rec.exc_text or "") for rec in caplog.records)
    assert sentinel_key not in joined_logs
    assert sentinel_gh not in joined_logs
    assert "[REDACTED]" in joined_logs

    # Langfuse mask function redacts ephemeral BYOK keys even when capture_content=True.
    mask = make_langfuse_mask_fn(capture_content=True)
    with ephemeral_secrets([sentinel_key]):
        masked = mask(
            data={"headers": {"X-LLM-Api-Key": sentinel_key}, "text": f"key={sentinel_key}"}
        )
    assert sentinel_key not in str(masked)


def test_byok_rejects_empty_key_and_missing_model() -> None:
    with pytest.raises(LLMConfigError):
        OpenRouterClient.for_byok(api_key="   ", provider="openrouter", model="m:free")
    with pytest.raises(LLMConfigError):
        OpenRouterClient.for_byok(api_key="sk-valid-test-key", provider="openai", model=None)


def test_free_models_cache_ttl_and_stale_fallback() -> None:
    now = [100.0]
    calls = [0]
    should_fail = [False]

    def _fetch() -> list[FreeModelInfo]:
        calls[0] += 1
        if should_fail[0]:
            raise httpx.ConnectError("upstream down")
        return [
            FreeModelInfo(
                id="demo/model:free",
                context_length=128000,
                supports_tools=True,
                supports_structured_output=True,
            )
        ]

    cache = FreeModelsCache(ttl_seconds=60, fetcher=_fetch, clock_fn=lambda: now[0])
    models, hit, stale = cache.get()
    assert len(models) == 1
    assert hit is False and stale is False and calls[0] == 1

    # Within TTL -> cache hit, no upstream call.
    now[0] = 130.0
    models2, hit2, stale2 = cache.get()
    assert len(models2) == 1
    assert hit2 is True and stale2 is False and calls[0] == 1

    # After TTL with upstream failure -> returns stale cache cleanly.
    now[0] = 200.0
    should_fail[0] = True
    models3, hit3, stale3 = cache.get()
    assert len(models3) == 1
    assert hit3 is True and stale3 is True and calls[0] == 2
