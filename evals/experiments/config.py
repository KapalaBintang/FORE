from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator


class ChunkerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["fixed", "semantic"]
    chunk_size: int = Field(default=300, ge=1)
    chunk_overlap: int = Field(default=50, ge=0)
    similarity_threshold: float = Field(default=0.72, ge=-1.0, le=1.0)
    max_tokens: int | None = Field(default=None, ge=1)
    min_tokens: int = Field(default=40, ge=0)

    @model_validator(mode="after")
    def _validate_chunker(self) -> "ChunkerConfig":
        if self.type == "fixed" and self.chunk_overlap >= self.chunk_size:
            raise ValueError("chunk_overlap must be smaller than chunk_size")
        return self


class EmbedderConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model_name: str = Field(min_length=1)
    batch_size: int = Field(default=32, ge=1)
    device: str = Field(default="cpu", min_length=1)


class RetrieverConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["vector", "keyword", "hybrid"]
    top_k: int = Field(default=5, ge=1)
    rrf_k: int = Field(default=60, ge=1)
    vector_weight: float = Field(default=1.0, ge=0.0)
    keyword_weight: float = Field(default=1.0, ge=0.0)
    candidate_multiplier: int = Field(default=3, ge=1)

    @model_validator(mode="after")
    def _validate_retriever(self) -> "RetrieverConfig":
        if self.type == "hybrid" and (self.vector_weight + self.keyword_weight) <= 0.0:
            raise ValueError("hybrid retriever requires at least one positive weight")
        return self


class RerankerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    model_name: str | None = None
    top_n: int = Field(default=20, ge=1)
    batch_size: int = Field(default=16, ge=1)
    max_length: int = Field(default=512, ge=8)
    device: str = Field(default="cpu", min_length=1)

    @model_validator(mode="after")
    def _validate_reranker(self) -> "RerankerConfig":
        if self.enabled and (not self.model_name or not self.model_name.strip()):
            raise ValueError("reranker.model_name is required when reranker.enabled is true")
        return self


class ExperimentConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    description: str = ""
    index_name: str = Field(min_length=1)
    chunker: ChunkerConfig
    embedder: EmbedderConfig
    retriever: RetrieverConfig
    reranker: RerankerConfig = Field(default_factory=RerankerConfig)

    @model_validator(mode="after")
    def _validate_experiment(self) -> "ExperimentConfig":
        if self.reranker.enabled and self.reranker.top_n < self.retriever.top_k:
            raise ValueError(
                f"reranker.top_n ({self.reranker.top_n}) must be >= "
                f"retriever.top_k ({self.retriever.top_k})"
            )
        return self

    def to_index_config(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


def load_experiment_config(path: Path) -> ExperimentConfig:
    if not path.is_file():
        raise FileNotFoundError(f"Experiment config file not found: {path}")
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Experiment config {path} must be a YAML mapping")
    return ExperimentConfig.model_validate(raw)


def load_experiment_configs(source: Path | Sequence[Path]) -> list[ExperimentConfig]:
    paths: list[Path] = []
    if isinstance(source, Path):
        if source.is_dir():
            paths = sorted(
                p for p in source.iterdir() if p.is_file() and p.suffix.lower() in {".yaml", ".yml"}
            )
        elif source.is_file():
            paths = [source]
        else:
            raise FileNotFoundError(f"Experiment config path not found: {source}")
    else:
        for item in source:
            if item.is_dir():
                paths.extend(
                    sorted(
                        p
                        for p in item.iterdir()
                        if p.is_file() and p.suffix.lower() in {".yaml", ".yml"}
                    )
                )
            elif item.is_file():
                paths.append(item)
            else:
                raise FileNotFoundError(f"Experiment config path not found: {item}")

    if not paths:
        raise ValueError(f"No YAML experiment configs found in {source}")

    configs = [load_experiment_config(p) for p in paths]

    seen_names: set[str] = set()
    seen_indexes: set[str] = set()
    for cfg in configs:
        if cfg.name in seen_names:
            raise ValueError(f"Duplicate experiment name {cfg.name!r}")
        seen_names.add(cfg.name)
        if cfg.index_name in seen_indexes:
            raise ValueError(
                f"Duplicate index_name {cfg.index_name!r}; each experiment config must use "
                "its own named index so runs do not overwrite each other."
            )
        seen_indexes.add(cfg.index_name)

    return configs
