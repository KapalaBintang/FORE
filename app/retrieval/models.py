from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

SourceType = Literal["release", "changelog", "compare", "pr", "issue"]


class SourceDocument(BaseModel):
    package: str
    version_window: str
    source_type: SourceType
    source_id: str
    url: str
    title: str | None = None
    text: str
    timestamp: datetime | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class Chunk(BaseModel):
    chunk_id: str
    package: str
    version_window: str
    source_type: SourceType
    source_id: str
    url: str
    normalized_url: str
    title: str | None = None
    content: str
    token_count: int = Field(ge=1)
    chunk_index: int = Field(ge=0)
    timestamp: datetime | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class RetrievedChunk(BaseModel):
    chunk: Chunk
    score: float


class IndexMetadata(BaseModel):
    index_name: str = "default"
    embedding_model: str
    embedding_dim: int = Field(ge=1)
    chunker_name: str
    embedder_max_seq_length: int | None = None
    chunks_exceeding_max_length: int = Field(default=0, ge=0)
    config: dict[str, Any] = Field(default_factory=dict)
    updated_at: datetime
