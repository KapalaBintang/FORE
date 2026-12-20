import hashlib
import re
from collections.abc import Sequence
from typing import Protocol

from app.ingestion.models import IngestedCase
from app.retrieval.models import Chunk, SourceDocument
from app.retrieval.urls import normalize_url

_TOKEN_SPAN_RE = re.compile(r"\w+|[^\w\s]", re.UNICODE)


def _make_chunk_id(
    package: str,
    version_window: str,
    source_type: str,
    source_id: str,
    chunk_index: int,
) -> str:
    raw = f"{package}|{version_window}|{source_type}|{source_id}|{chunk_index}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def tokenize_spans(text: str) -> list[tuple[int, int]]:
    return [(m.start(), m.end()) for m in _TOKEN_SPAN_RE.finditer(text)]


class Chunker(Protocol):
    @property
    def name(self) -> str: ...

    def chunk(self, document: SourceDocument) -> list[Chunk]: ...

    def chunk_many(self, documents: Sequence[SourceDocument]) -> list[Chunk]: ...


class FixedSizeChunker:
    def __init__(self, *, chunk_size: int = 600, chunk_overlap: int = 100) -> None:
        if chunk_size < 1:
            raise ValueError("chunk_size must be >= 1")
        if chunk_overlap < 0 or chunk_overlap >= chunk_size:
            raise ValueError("chunk_overlap must satisfy 0 <= chunk_overlap < chunk_size")
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap

    @property
    def name(self) -> str:
        return f"fixed_{self.chunk_size}_{self.chunk_overlap}"

    def chunk(self, document: SourceDocument) -> list[Chunk]:
        text = document.text.strip()
        if not text:
            return []

        spans = tokenize_spans(text)
        if not spans:
            return []

        step = self.chunk_size - self.chunk_overlap
        norm_url = normalize_url(document.url)
        chunks: list[Chunk] = []
        chunk_index = 0
        start_tok = 0

        while start_tok < len(spans):
            end_tok = min(start_tok + self.chunk_size, len(spans))
            char_start = spans[start_tok][0]
            char_end = spans[end_tok - 1][1]
            slice_text = text[char_start:char_end].strip()
            if slice_text:
                chunks.append(
                    Chunk(
                        chunk_id=_make_chunk_id(
                            document.package,
                            document.version_window,
                            document.source_type,
                            document.source_id,
                            chunk_index,
                        ),
                        package=document.package,
                        version_window=document.version_window,
                        source_type=document.source_type,
                        source_id=document.source_id,
                        url=document.url,
                        normalized_url=norm_url,
                        title=document.title,
                        content=slice_text,
                        token_count=end_tok - start_tok,
                        chunk_index=chunk_index,
                        timestamp=document.timestamp,
                        metadata=dict(document.metadata),
                    )
                )
                chunk_index += 1
            if end_tok >= len(spans):
                break
            start_tok += step

        return chunks

    def chunk_many(self, documents: Sequence[SourceDocument]) -> list[Chunk]:
        result: list[Chunk] = []
        for doc in documents:
            result.extend(self.chunk(doc))
        return result


def documents_from_ingested_case(case: IngestedCase) -> list[SourceDocument]:
    state = case.sync_state
    docs: list[SourceDocument] = []

    for rel in case.releases:
        heading = f"Release {rel.tag_name}" + (f": {rel.name}" if rel.name else "")
        body = f"{heading}\n\n{rel.body}".strip()
        docs.append(
            SourceDocument(
                package=rel.package,
                version_window=rel.version_window,
                source_type="release",
                source_id=rel.tag_name,
                url=rel.url,
                title=rel.name or rel.tag_name,
                text=body,
                timestamp=rel.published_at,
                metadata={"tag_name": rel.tag_name, "prerelease": rel.prerelease},
            )
        )

    for sec in case.changelog_sections:
        body = f"{sec.source_path} - {sec.heading}\n\n{sec.body}".strip()
        docs.append(
            SourceDocument(
                package=sec.package,
                version_window=sec.version_window,
                source_type="changelog",
                source_id=f"{sec.source_path}#{sec.heading}",
                url=sec.url,
                title=sec.heading,
                text=body,
                timestamp=state.synced_at,
                metadata={"source_path": sec.source_path, "version": sec.version},
            )
        )

    if case.compare_result is not None:
        cmp_res = case.compare_result
        commit_lines = [f"- {c.sha[:8]} {c.message.splitlines()[0]}" for c in cmp_res.commits]
        file_lines = [
            f"- {f.status}: {f.filename} (+{f.additions}/-{f.deletions})" for f in cmp_res.files
        ]
        parts = [
            f"Compare {cmp_res.base_tag}...{cmp_res.head_tag} ({cmp_res.total_commits} commits)",
        ]
        if commit_lines:
            parts.append("Commits:\n" + "\n".join(commit_lines))
        if file_lines:
            parts.append("Changed files:\n" + "\n".join(file_lines))
        docs.append(
            SourceDocument(
                package=cmp_res.package,
                version_window=cmp_res.version_window,
                source_type="compare",
                source_id=f"{cmp_res.base_tag}...{cmp_res.head_tag}",
                url=cmp_res.url,
                title=f"Compare {cmp_res.base_tag}...{cmp_res.head_tag}",
                text="\n\n".join(parts),
                timestamp=state.synced_at,
                metadata={
                    "base_tag": cmp_res.base_tag,
                    "head_tag": cmp_res.head_tag,
                    "commits_truncated": cmp_res.commits_truncated,
                    "files_truncated": cmp_res.files_truncated,
                },
            )
        )

    for pr in case.pull_requests:
        labels = ", ".join(pr.labels)
        header = f"PR #{pr.number}: {pr.title}" + (f" [{labels}]" if labels else "")
        body = f"{header}\n\n{pr.body}".strip()
        docs.append(
            SourceDocument(
                package=pr.package,
                version_window=pr.version_window,
                source_type="pr",
                source_id=f"pr-{pr.number}",
                url=pr.url,
                title=pr.title,
                text=body,
                timestamp=pr.merged_at,
                metadata={"number": pr.number, "labels": pr.labels, "author": pr.author},
            )
        )

    for issue in case.issues:
        labels = ", ".join(issue.labels)
        header = f"Issue #{issue.number} ({issue.state}): {issue.title}" + (
            f" [{labels}]" if labels else ""
        )
        body = f"{header}\n\n{issue.body}".strip()
        docs.append(
            SourceDocument(
                package=issue.package,
                version_window=issue.version_window,
                source_type="issue",
                source_id=f"issue-{issue.number}",
                url=issue.url,
                title=issue.title,
                text=body,
                timestamp=issue.created_at,
                metadata={
                    "number": issue.number,
                    "state": issue.state,
                    "labels": issue.labels,
                    "comments": issue.comments,
                },
            )
        )

    return docs
