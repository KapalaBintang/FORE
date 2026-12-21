import logging
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from app.db.chunk_store import ChunkStore
from app.ingestion.models import (
    ChangelogSection,
    CompareResult,
    IngestedCase,
    Issue,
    PackageVersion,
    PullRequest,
    Release,
    SnapshotFileContent,
    SyncState,
)
from app.ingestion.snapshot import load_snapshot
from app.retrieval.chunker import Chunker, documents_from_ingested_case
from app.retrieval.embedder import Embedder
from app.retrieval.exceptions import RetrievalError

logger = logging.getLogger(__name__)


class IndexSummary(BaseModel):
    cases_indexed: int
    documents_count: int
    chunks_count: int
    embedding_model: str
    embedding_dim: int
    chunker_name: str
    embedder_max_seq_length: int | None = None
    chunks_exceeding_max_length: int = 0


def load_case_from_snapshot(snapshot_path: Path) -> IngestedCase:
    if not snapshot_path.is_file():
        raise RetrievalError(f"Snapshot file not found: {snapshot_path}")

    records = load_snapshot(snapshot_path)
    sync_state: SyncState | None = None
    versions: list[PackageVersion] = []
    releases: list[Release] = []
    changelog_sections: list[ChangelogSection] = []
    compare_result: CompareResult | None = None
    pull_requests: list[PullRequest] = []
    issues: list[Issue] = []
    changed_file_contents: list[SnapshotFileContent] = []
    snapshot_schema_version = 1
    file_contents_truncated = False
    file_contents_note: str | None = None

    for entry in records:
        record_type = entry.get("record_type")
        data = entry.get("data")
        if not isinstance(data, dict):
            continue
        if record_type == "snapshot_meta":
            snapshot_schema_version = int(data.get("schema_version") or 1)
            file_contents_truncated = bool(data.get("file_contents_truncated", False))
            raw_note = data.get("file_contents_note")
            file_contents_note = str(raw_note) if raw_note else None
        elif record_type == "sync_state":
            sync_state = SyncState.model_validate(data)
        elif record_type == "version":
            versions.append(PackageVersion.model_validate(data))
        elif record_type == "release":
            releases.append(Release.model_validate(data))
        elif record_type == "changelog_section":
            changelog_sections.append(ChangelogSection.model_validate(data))
        elif record_type == "compare_result":
            compare_result = CompareResult.model_validate(data)
        elif record_type == "pull_request":
            pull_requests.append(PullRequest.model_validate(data))
        elif record_type == "issue":
            issues.append(Issue.model_validate(data))
        elif record_type == "changed_file_content":
            changed_file_contents.append(SnapshotFileContent.model_validate(data))

    if sync_state is None:
        raise RetrievalError(f"Snapshot file {snapshot_path} is missing a sync_state record.")

    return IngestedCase(
        sync_state=sync_state,
        versions=versions,
        releases=releases,
        changelog_sections=changelog_sections,
        compare_result=compare_result,
        pull_requests=pull_requests,
        issues=issues,
        snapshot_schema_version=snapshot_schema_version,
        changed_file_contents=changed_file_contents,
        file_contents_truncated=file_contents_truncated,
        file_contents_note=file_contents_note,
    )


class IndexService:
    def __init__(
        self,
        *,
        chunker: Chunker,
        embedder: Embedder,
        chunk_store: ChunkStore,
        index_name: str = "default",
    ) -> None:
        self._chunker = chunker
        self._embedder = embedder
        self._chunk_store = chunk_store
        self._index_name = index_name

    def index_cases(
        self,
        cases: Sequence[IngestedCase],
        *,
        rebuild: bool = False,
        config: dict[str, Any] | None = None,
    ) -> IndexSummary:
        if not cases:
            raise RetrievalError(
                "No ingested cases found to index. Run 'repo-analyst ingest' or pass --snapshot."
            )

        dim = self._embedder.dimension
        max_seq_len = self._embedder.max_seq_length

        docs = [doc for case in cases for doc in documents_from_ingested_case(case)]
        chunks = self._chunker.chunk_many(docs)

        exceeding = 0
        max_observed_tokens = 0
        if max_seq_len is not None and chunks:
            for chunk in chunks:
                tok_count = self._embedder.count_tokens(chunk.content)
                if tok_count > max_observed_tokens:
                    max_observed_tokens = tok_count
                if tok_count > max_seq_len:
                    exceeding += 1
            if exceeding > 0:
                logger.warning(
                    "Index %r: %d/%d chunks exceed embedder %r max_seq_length (%d tokens; "
                    "max observed=%d) and will be truncated at embedding time.",
                    self._index_name,
                    exceeding,
                    len(chunks),
                    self._embedder.model_name,
                    max_seq_len,
                    max_observed_tokens,
                )

        self._chunk_store.ensure_index(
            embedding_model=self._embedder.model_name,
            embedding_dim=dim,
            chunker_name=self._chunker.name,
            embedder_max_seq_length=max_seq_len,
            chunks_exceeding_max_length=exceeding,
            config=config,
            rebuild=rebuild,
            index_name=self._index_name,
        )

        if chunks:
            embeddings = self._embedder.embed_texts([chunk.content for chunk in chunks])
            self._chunk_store.upsert_chunks(
                chunks,
                embeddings,
                embedding_model=self._embedder.model_name,
                embedding_dim=dim,
                index_name=self._index_name,
            )

        return IndexSummary(
            cases_indexed=len(cases),
            documents_count=len(docs),
            chunks_count=len(chunks),
            embedding_model=self._embedder.model_name,
            embedding_dim=dim,
            chunker_name=self._chunker.name,
            embedder_max_seq_length=max_seq_len,
            chunks_exceeding_max_length=exceeding,
        )
