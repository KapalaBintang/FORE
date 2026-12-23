import json
from typing import Any

import httpx

from app.config import Settings
from app.db.llm_store import InMemoryLLMStore
from app.llm.openrouter import OpenRouterClient
from app.obs.redact import (
    REDACTED,
    collect_settings_secrets,
    make_langfuse_mask_fn,
    redact_payload,
    redact_text,
)
from app.obs.tracing import InMemoryTraceBackend, ReportTracer


def test_redact_text_strips_known_patterns_and_literals() -> None:
    byok = "BYOK_SENTINEL_KEY_9911aabbcc"
    raw = (
        f"openrouter=sk-or-v1-abcdef1234567890 "
        f"langfuse_sk=sk-lf-1234567890abcdef "
        f"langfuse_pk=pk-lf-abcdef1234567890 "
        f"gh=ghp_1234567890abcdef1234567890abcdef "
        f"gh_fine=github_pat_11AA22BB33CC44DD55EE66FF77 "
        f"auth='Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig' "
        f"db=postgresql://repo_analyst:supersecretpw@localhost:5433/repo_analyst "
        f"url=https://api.example.com/v1?api_key=mysecret123&ok=1 "
        f"custom={byok}"
    )
    cleaned = redact_text(raw, secrets=[byok])

    for leaked in (
        "sk-or-v1-abcdef1234567890",
        "sk-lf-1234567890abcdef",
        "pk-lf-abcdef1234567890",
        "ghp_1234567890abcdef1234567890abcdef",
        "github_pat_11AA22BB33CC44DD55EE66FF77",
        "eyJhbGciOiJIUzI1NiJ9.payload.sig",
        "supersecretpw",
        "mysecret123",
        byok,
    ):
        assert leaked not in cleaned

    assert REDACTED in cleaned
    assert "ok=1" in cleaned


def test_redact_payload_masks_sensitive_keys_while_preserving_token_counts() -> None:
    payload = {
        "api_key": "raw-api-key",
        "github_token": "raw-gh-token",
        "byok_header": "raw-byok",
        "database_url": "postgresql://u:p@localhost:5433/db",
        "Authorization": "Bearer secret-jwt-token-value",
        "prompt_tokens": 1200,
        "completion_tokens": 350,
        "total_tokens": 1550,
        "max_tokens": 24000,
        "nested": [{"secret_value": "hidden", "safe_note": "public release 0.28.0"}],
    }
    cleaned = redact_payload(payload)

    assert cleaned["api_key"] == REDACTED
    assert cleaned["github_token"] == REDACTED
    assert cleaned["byok_header"] == REDACTED
    assert cleaned["database_url"] == REDACTED
    assert cleaned["Authorization"] == REDACTED
    assert cleaned["nested"][0]["secret_value"] == REDACTED
    assert cleaned["nested"][0]["safe_note"] == "public release 0.28.0"

    # Numeric token-count metrics must remain intact.
    assert cleaned["prompt_tokens"] == 1200
    assert cleaned["completion_tokens"] == 350
    assert cleaned["total_tokens"] == 1550
    assert cleaned["max_tokens"] == 24000


def test_collect_settings_secrets_and_langfuse_mask_fn() -> None:
    settings = Settings(
        _env_file=None,
        github_token="ghp_settings_secret_1234567890123456",
        openrouter_api_key="sk-or-v1-settings_secret_1234567890",
        langfuse_public_key="pk-lf-settings-public",
        langfuse_secret_key="sk-lf-settings-secret",
        database_url="postgresql://user:db_pass_sentinel@localhost:5433/repo_analyst",
    )
    secrets = collect_settings_secrets(settings)
    mask_fn = make_langfuse_mask_fn(secrets)

    masked = mask_fn(
        data={
            "msg": (
                "leaked ghp_settings_secret_1234567890123456 "
                "and sk-or-v1-settings_secret_1234567890 "
                "and sk-lf-settings-secret and db_pass_sentinel"
            ),
            "safe": "httpx 0.27.0 -> 0.28.0",
        }
    )
    serialized = json.dumps(masked)
    assert "ghp_settings_secret_1234567890123456" not in serialized
    assert "sk-or-v1-settings_secret_1234567890" not in serialized
    assert "sk-lf-settings-secret" not in serialized
    assert "db_pass_sentinel" not in serialized
    assert "httpx 0.27.0 -> 0.28.0" in serialized


def test_byok_sentinel_never_appears_in_trace_spans_or_generations() -> None:
    byok_sentinel = "SENTINEL_BYOK_API_KEY_7f6e5d4c3b"
    gh_sentinel = "ghp_SENTINELGITHUBTOKEN1234567890ab"

    def _handler(_request: httpx.Request) -> httpx.Response:
        body: dict[str, Any] = {
            "id": "chatcmpl-byok",
            "object": "chat.completion",
            "model": "fake/model:free",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        # Even if an adversarial response echoes a key/token, traces redact it.
                        "content": f"Echoed {byok_sentinel} and {gh_sentinel}",
                    },
                }
            ],
            "usage": {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70},
        }
        return httpx.Response(200, json=body)

    client = OpenRouterClient(
        api_key=byok_sentinel,
        model="fake/model:free",
        store=InMemoryLLMStore(),
        cache_mode="off",
        http_client=httpx.Client(transport=httpx.MockTransport(_handler)),
    )

    backend = InMemoryTraceBackend()
    tracer = ReportTracer(backend=backend, capture_content=True)
    with tracer.report_trace(
        package="httpx",
        from_version="0.27.0",
        to_version="0.28.0",
        metadata={"api_key": byok_sentinel, "github_token": gh_sentinel},
    ):
        tracer.record_tool_call(
            tool_name="resolve_package",
            arguments={"package": "httpx", "token": gh_sentinel},
            ok=False,
            elapsed_ms=12.0,
            error_code="upstream_error",
            error_message=f"Auth failed with Bearer {byok_sentinel}",
        )
        client.chat([{"role": "user", "content": f"Check with {byok_sentinel} and {gh_sentinel}"}])

    dumped = json.dumps(
        [
            {
                "name": r.name,
                "input": r.input,
                "output": r.output,
                "metadata": r.metadata,
                "status_message": r.status_message,
            }
            for r in backend.records
        ]
    )
    assert byok_sentinel not in dumped
    assert gh_sentinel not in dumped
    assert REDACTED in dumped
