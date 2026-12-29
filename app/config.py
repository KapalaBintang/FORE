from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    github_token: SecretStr | None = None
    openrouter_api_key: SecretStr | None = None
    openrouter_model: str | None = None
    openrouter_fallback_models: Annotated[list[str], NoDecode] = Field(default_factory=list)
    allow_paid_models: bool = False
    llm_daily_quota: int = Field(default=50, ge=1)
    llm_rpm_limit: int = Field(default=20, ge=1)
    llm_cache_mode: Literal["off", "readwrite", "replay"] = "readwrite"
    llm_context_token_budget: int = Field(default=6000, ge=500)
    agent_max_tokens: int = Field(default=24_000, ge=500)
    agent_max_wall_seconds: float = Field(default=120.0, gt=0.0)
    database_url: str = "postgresql://repo_analyst:repo_analyst@localhost:5432/repo_analyst"
    chunk_size: int = Field(default=300, ge=1)
    chunk_overlap: int = Field(default=50, ge=0)
    data_source: Literal["db", "snapshot", "live"] = "db"
    mcp_allow_live_fallback: bool = False
    mcp_snapshot_dir: Path | None = None
    mcp_retrieval_mode: Literal["vector", "keyword", "hybrid"] = "hybrid"
    mcp_index_name: str = "default"
    mcp_embedding_model: str = "BAAI/bge-small-en-v1.5"
    mcp_reranker_enabled: bool = False
    mcp_reranker_model: str = "BAAI/bge-reranker-v2-m3"
    mcp_reranker_top_n: int = Field(default=20, ge=1)
    mcp_max_response_tokens: int = Field(default=2500, ge=200)
    signals_enabled: bool = True
    snapshot_max_files: int = Field(default=25, ge=1)
    snapshot_max_bytes_per_file: int = Field(default=262_144, ge=1024)
    snapshot_max_total_bytes: int = Field(default=512_000, ge=1024)
    python_versions: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: [
            "3.7",
            "3.8",
            "3.9",
            "3.10",
            "3.11",
            "3.12",
            "3.13",
            "3.14",
            "3.15",
        ]
    )
    langfuse_enabled: bool = False
    langfuse_capture_content: bool = False
    langfuse_host: str | None = None
    langfuse_public_key: str | None = None
    langfuse_secret_key: SecretStr | None = None
    langfuse_pricing_json: str | None = None
    langfuse_salt: SecretStr | None = None
    langfuse_encryption_key: SecretStr | None = None
    langfuse_nextauth_secret: SecretStr | None = None

    # Public API & BYOK (stage 10)
    self_host: bool = False
    api_serve_web_dist: bool = False
    api_cors_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["http://localhost:5173", "http://127.0.0.1:5173"]
    )
    api_trusted_proxies: Annotated[list[str], NoDecode] = Field(default_factory=list)
    api_require_https: bool = False
    api_max_request_body_bytes: int = Field(default=262_144, ge=4096)
    api_rate_limit_rpm: int = Field(default=10, ge=1)
    api_max_concurrent_jobs_per_ip: int = Field(default=2, ge=1)
    api_max_concurrent_jobs_global: int = Field(default=8, ge=1)
    api_max_queue_size: int = Field(default=32, ge=1)
    api_max_stored_jobs: int = Field(default=200, ge=10)
    api_job_ttl_seconds: float = Field(default=3600.0, gt=0.0)
    api_job_timeout_seconds: float = Field(default=180.0, gt=0.0)
    api_max_requirements_bytes: int = Field(default=65_536, ge=1024)
    api_max_source_bytes: int = Field(default=131_072, ge=1024)
    api_max_source_files: int = Field(default=20, ge=1)
    api_signals_max_github_requests_anon: int = Field(default=15, ge=1, le=60)
    api_signals_max_github_requests_with_token: int = Field(default=60, ge=1, le=200)
    api_models_cache_ttl_seconds: int = Field(default=900, ge=10)
    api_gallery_dir: Path = Path("data/gallery")
    api_web_dist_dir: Path = Path("web/dist")

    @field_validator(
        "github_token",
        "openrouter_api_key",
        "openrouter_model",
        "mcp_snapshot_dir",
        "langfuse_host",
        "langfuse_public_key",
        "langfuse_secret_key",
        "langfuse_pricing_json",
        "langfuse_salt",
        "langfuse_encryption_key",
        "langfuse_nextauth_secret",
        mode="before",
    )
    @classmethod
    def _empty_str_to_none(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value

    @field_validator(
        "openrouter_fallback_models",
        "python_versions",
        "api_cors_origins",
        "api_trusted_proxies",
        mode="before",
    )
    @classmethod
    def _parse_fallback_models(cls, value: object) -> object:
        if value is None:
            return []
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value

    @model_validator(mode="after")
    def _validate_chunk_overlap(self) -> "Settings":
        if self.chunk_overlap >= self.chunk_size:
            raise ValueError("chunk_overlap must be smaller than chunk_size")
        return self


def get_settings() -> Settings:
    return Settings()
