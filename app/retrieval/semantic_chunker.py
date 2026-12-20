import hashlib
import re
from collections.abc import Sequence

from app.retrieval.embedder import Embedder
from app.retrieval.models import Chunk, SourceDocument
from app.retrieval.urls import normalize_url

_MD_HEADING_RE = re.compile(r"^#{1,6}\s+")
_RST_UNDERLINE_RE = re.compile(r"^([=\-~^`+#*\"'])\1{2,}\s*$")
_HR_RE = re.compile(r"^\s*([-*_])\1{2,}\s*$")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


def _make_semantic_chunk_id(
    package: str,
    version_window: str,
    source_type: str,
    source_id: str,
    chunk_index: int,
    chunker_name: str,
) -> str:
    raw = f"{chunker_name}|{package}|{version_window}|{source_type}|{source_id}|{chunk_index}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


def split_markdown_paragraphs(text: str) -> list[str]:
    """Split text on Markdown/RST headings, horizontal rules, and blank-line paragraphs."""
    lines = text.splitlines()
    segments: list[str] = []
    buf: list[str] = []
    in_code_fence = False

    def _flush() -> None:
        joined = "\n".join(buf).strip()
        if joined:
            segments.append(joined)
        buf.clear()

    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()

        if stripped.startswith("```"):
            in_code_fence = not in_code_fence
            buf.append(line)
            i += 1
            continue

        if in_code_fence:
            buf.append(line)
            i += 1
            continue

        if not stripped:
            _flush()
            i += 1
            continue

        if _HR_RE.match(line):
            _flush()
            i += 1
            continue

        if _MD_HEADING_RE.match(line):
            _flush()
            segments.append(stripped)
            i += 1
            continue

        if (
            i + 1 < len(lines)
            and not line.startswith((" ", "\t"))
            and _RST_UNDERLINE_RE.match(lines[i + 1])
            and len(lines[i + 1].strip()) >= min(3, len(stripped))
        ):
            _flush()
            segments.append(f"{stripped}\n{lines[i + 1].strip()}")
            i += 2
            continue

        buf.append(line)
        i += 1

    _flush()
    return segments


def _split_oversized_text(
    text: str,
    embedder: Embedder,
    max_tokens: int,
) -> list[str]:
    """Sub-split any segment that exceeds max_tokens measured by embedder.count_tokens."""
    if embedder.count_tokens(text) <= max_tokens:
        return [text]

    # Try splitting by lines first, then sentences, then whitespace words.
    pieces: list[str] = []
    for line in text.splitlines():
        cleaned = line.strip()
        if not cleaned:
            continue
        if embedder.count_tokens(cleaned) <= max_tokens:
            pieces.append(cleaned)
        else:
            for sentence in _SENTENCE_SPLIT_RE.split(cleaned):
                sent = sentence.strip()
                if not sent:
                    continue
                if embedder.count_tokens(sent) <= max_tokens:
                    pieces.append(sent)
                else:
                    pieces.extend(_split_by_words(sent, embedder, max_tokens))

    # Pack small pieces back together up to max_tokens without exceeding it.
    packed: list[str] = []
    current = ""
    for piece in pieces:
        candidate = f"{current} {piece}".strip() if current else piece
        if embedder.count_tokens(candidate) <= max_tokens:
            current = candidate
        else:
            if current:
                packed.append(current)
            current = piece
    if current:
        packed.append(current)
    return packed


def _split_by_words(text: str, embedder: Embedder, max_tokens: int) -> list[str]:
    words = text.split()
    out: list[str] = []
    current_words: list[str] = []

    for word in words:
        candidate_words = [*current_words, word]
        if embedder.count_tokens(" ".join(candidate_words)) <= max_tokens:
            current_words = candidate_words
            continue

        if current_words:
            out.append(" ".join(current_words))
            current_words = []

        if embedder.count_tokens(word) <= max_tokens:
            current_words = [word]
        else:
            # Handle a single pathological unspaced token (e.g. long hash/base64).
            out.extend(_split_long_token(word, embedder, max_tokens))

    if current_words:
        out.append(" ".join(current_words))
    return out


def _split_long_token(token: str, embedder: Embedder, max_tokens: int) -> list[str]:
    parts: list[str] = []
    start = 0
    n = len(token)
    while start < n:
        low = start + 1
        high = n
        best = low
        while low <= high:
            mid = (low + high) // 2
            if embedder.count_tokens(token[start:mid]) <= max_tokens:
                best = mid
                low = mid + 1
            else:
                high = mid - 1
        parts.append(token[start:best])
        start = best
    return parts


class SemanticChunker:
    """Split on markdown/paragraph boundaries and merge segments by embedding similarity."""

    def __init__(
        self,
        *,
        embedder: Embedder,
        similarity_threshold: float = 0.72,
        max_tokens: int | None = None,
        min_tokens: int = 40,
    ) -> None:
        if not (-1.0 <= similarity_threshold <= 1.0):
            raise ValueError("similarity_threshold must be in [-1.0, 1.0]")
        if max_tokens is not None and max_tokens < 1:
            raise ValueError("max_tokens must be >= 1")
        if min_tokens < 0:
            raise ValueError("min_tokens must be >= 0")

        self._embedder = embedder
        self.similarity_threshold = similarity_threshold
        self._configured_max_tokens = max_tokens
        self.min_tokens = min_tokens

    @property
    def effective_max_tokens(self) -> int:
        model_limit = self._embedder.max_seq_length
        if self._configured_max_tokens is not None and model_limit is not None:
            return min(self._configured_max_tokens, model_limit)
        if self._configured_max_tokens is not None:
            return self._configured_max_tokens
        if model_limit is not None:
            return model_limit
        return 512

    @property
    def name(self) -> str:
        return f"semantic_t{self.similarity_threshold:.2f}_m{self.effective_max_tokens}"

    def chunk(self, document: SourceDocument) -> list[Chunk]:
        text = document.text.strip()
        if not text:
            return []

        max_tok = self.effective_max_tokens
        raw_segments = split_markdown_paragraphs(text)
        bounded_segments: list[str] = []
        for seg in raw_segments:
            bounded_segments.extend(_split_oversized_text(seg, self._embedder, max_tok))

        if not bounded_segments:
            return []

        embeddings = self._embedder.embed_texts(bounded_segments)

        merged_texts: list[str] = [bounded_segments[0]]
        last_emb = embeddings[0]

        for seg_text, seg_emb in zip(bounded_segments[1:], embeddings[1:], strict=True):
            current = merged_texts[-1]
            candidate = f"{current}\n\n{seg_text}"
            candidate_tokens = self._embedder.count_tokens(candidate)
            current_tokens = self._embedder.count_tokens(current)
            sim = _cosine_similarity(last_emb, seg_emb)

            should_merge = candidate_tokens <= max_tok and (
                sim >= self.similarity_threshold or current_tokens < self.min_tokens
            )
            if should_merge:
                merged_texts[-1] = candidate
                last_emb = seg_emb
            else:
                merged_texts.append(seg_text)
                last_emb = seg_emb

        norm_url = normalize_url(document.url)
        chunker_name = self.name
        chunks: list[Chunk] = []
        for idx, body in enumerate(merged_texts):
            tok_count = max(1, self._embedder.count_tokens(body))
            chunks.append(
                Chunk(
                    chunk_id=_make_semantic_chunk_id(
                        document.package,
                        document.version_window,
                        document.source_type,
                        document.source_id,
                        idx,
                        chunker_name,
                    ),
                    package=document.package,
                    version_window=document.version_window,
                    source_type=document.source_type,
                    source_id=document.source_id,
                    url=document.url,
                    normalized_url=norm_url,
                    title=document.title,
                    content=body,
                    token_count=tok_count,
                    chunk_index=idx,
                    timestamp=document.timestamp,
                    metadata=dict(document.metadata),
                )
            )
        return chunks

    def chunk_many(self, documents: Sequence[SourceDocument]) -> list[Chunk]:
        result: list[Chunk] = []
        for doc in documents:
            result.extend(self.chunk(doc))
        return result
