from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config import Settings

ENV_EXAMPLE_PATH = Path(".env.example")


def _parse_env_example_keys() -> list[str]:
    keys: list[str] = []
    for raw_line in ENV_EXAMPLE_PATH.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        key, _, _ = line.partition("=")
        keys.append(key.strip())
    return keys


def test_defaults_without_env_file(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in _parse_env_example_keys():
        monkeypatch.delenv(key, raising=False)

    settings = Settings(_env_file=None)

    assert settings.github_token is None
    assert settings.openrouter_api_key is None
    assert settings.openrouter_model is None
    assert settings.openrouter_fallback_models == []
    assert settings.allow_paid_models is False
    assert settings.llm_daily_quota == 50
    assert settings.llm_rpm_limit == 20
    assert settings.llm_cache_mode == "readwrite"
    assert settings.llm_context_token_budget == 6000
    assert settings.agent_max_tokens == 24_000
    assert settings.agent_max_wall_seconds == 120.0
    assert (
        settings.database_url
        == "postgresql://repo_analyst:repo_analyst@localhost:5432/repo_analyst"
    )
    assert settings.chunk_size == 300
    assert settings.chunk_overlap == 50
    assert settings.data_source == "db"
    assert settings.mcp_allow_live_fallback is False
    assert settings.mcp_snapshot_dir is None
    assert settings.mcp_retrieval_mode == "hybrid"
    assert settings.mcp_index_name == "default"
    assert settings.mcp_max_response_tokens == 2500
    assert settings.signals_enabled is True
    assert settings.snapshot_max_files == 25
    assert settings.snapshot_max_bytes_per_file == 262_144
    assert settings.snapshot_max_total_bytes == 512_000
    assert "3.14" in settings.python_versions
    assert "3.15" in settings.python_versions
    assert settings.langfuse_enabled is False
    assert settings.langfuse_capture_content is False
    assert settings.langfuse_host is None
    assert settings.langfuse_public_key is None
    assert settings.langfuse_secret_key is None
    assert settings.langfuse_pricing_json is None
    assert settings.langfuse_salt is None
    assert settings.langfuse_encryption_key is None
    assert settings.langfuse_nextauth_secret is None


def test_env_example_keys_all_mapped(monkeypatch: pytest.MonkeyPatch) -> None:
    keys = _parse_env_example_keys()
    for key in keys:
        monkeypatch.delenv(key, raising=False)
        assert key.lower() in Settings.model_fields, f"Missing setting for {key}"

    settings = Settings(_env_file=ENV_EXAMPLE_PATH)
    assert settings.github_token is None
    assert settings.openrouter_fallback_models == []
    assert settings.langfuse_secret_key is None


def test_fallback_models_comma_separated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENROUTER_FALLBACK_MODELS", "model-a:free, model-b:free , ")
    settings = Settings(_env_file=None)
    assert settings.openrouter_fallback_models == ["model-a:free", "model-b:free"]


def test_secrets_are_masked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret_value_123")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-secret-value-456")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-secret-value-789")

    settings = Settings(_env_file=None)

    rendered = f"{settings!r} {settings}"
    assert "ghp_secret_value_123" not in rendered
    assert "sk-or-secret-value-456" not in rendered
    assert "sk-lf-secret-value-789" not in rendered
    assert settings.github_token is not None
    assert settings.github_token.get_secret_value() == "ghp_secret_value_123"
    assert settings.openrouter_api_key is not None
    assert settings.openrouter_api_key.get_secret_value() == "sk-or-secret-value-456"
    assert settings.langfuse_secret_key is not None
    assert settings.langfuse_secret_key.get_secret_value() == "sk-lf-secret-value-789"


def test_invalid_cache_mode_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_CACHE_MODE", "invalid")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_invalid_chunk_overlap_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CHUNK_SIZE", "100")
    monkeypatch.setenv("CHUNK_OVERLAP", "100")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)
