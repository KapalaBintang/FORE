import logging
import re
import time
from collections.abc import Callable, Sequence
from typing import Any, Protocol

from pydantic import BaseModel, Field

from app.obs.tracing import get_current_tracer
from app.retrieval.models import RetrievedChunk
from app.retrieval.vector import Retriever

DEFAULT_RERANKER_MODEL = "BAAI/bge-reranker-v2-m3"
_WORD_RE = re.compile(r"\S+")
_MAX_REASONABLE_SEQ_LEN = 1_000_000
# Reserve room for model-specific pair special tokens (e.g. XLM-R uses 4: <s> q </s></s> d </s>).
_PAIR_SPECIAL_TOKENS_RESERVE = 4

logger = logging.getLogger(__name__)


class RerankResult(BaseModel):
    chunks: list[RetrievedChunk] = Field(default_factory=list)
    latency_ms: float = Field(ge=0.0)
    truncated_pairs: int = Field(default=0, ge=0)


class RetrievalTimings(BaseModel):
    total_ms: float = Field(ge=0.0)
    base_ms: float = Field(ge=0.0)
    rerank_ms: float | None = Field(default=None, ge=0.0)
    truncated_pairs: int = Field(default=0, ge=0)


class Reranker(Protocol):
    @property
    def model_name(self) -> str: ...

    @property
    def max_length(self) -> int: ...

    def rerank(
        self,
        query: str,
        candidates: Sequence[RetrievedChunk],
        *,
        top_k: int,
    ) -> RerankResult: ...


def _default_ce_factory(model_name: str, device: str, max_length: int) -> Any:
    from app.extras import require_extra

    st = require_extra(
        "sentence_transformers",
        "retrieval",
        feature="Cross-encoder reranking",
        expected_missing_roots=("sentence_transformers", "torch"),
    )
    return st.CrossEncoder(model_name, device=device, max_length=max_length)


def _read_reranker_max_length(model: Any, configured: int) -> int:
    limits = [configured]
    raw = getattr(model, "max_length", None)
    if isinstance(raw, int) and 1 <= raw < _MAX_REASONABLE_SEQ_LEN:
        limits.append(raw)
    tokenizer = getattr(model, "tokenizer", None)
    tok_max = getattr(tokenizer, "model_max_length", None)
    if isinstance(tok_max, int) and 1 <= tok_max < _MAX_REASONABLE_SEQ_LEN:
        limits.append(tok_max)
    return min(limits)


def _count_pair_tokens(tokenizer: Any, query: str, document: str) -> int:
    if tokenizer is not None and hasattr(tokenizer, "encode"):
        try:
            encoded = tokenizer.encode(query, document, add_special_tokens=True, truncation=False)
            return len(encoded)
        except TypeError:
            q_len = len(tokenizer.encode(query, add_special_tokens=False, truncation=False))
            d_len = len(tokenizer.encode(document, add_special_tokens=False, truncation=False))
            return q_len + d_len + _PAIR_SPECIAL_TOKENS_RESERVE
    return (
        len(_WORD_RE.findall(query))
        + len(_WORD_RE.findall(document))
        + _PAIR_SPECIAL_TOKENS_RESERVE
    )


def _truncate_text_to_fit(
    text: str,
    fits: Callable[[str], bool],
) -> str:
    """Binary-search the longest prefix of text satisfying fits(prefix)."""
    if not text or fits(text):
        return text

    words = _WORD_RE.findall(text)
    if len(words) > 1:
        low = 0
        high = len(words)
        best = 0
        while low <= high:
            mid = (low + high) // 2
            candidate = " ".join(words[:mid])
            if fits(candidate):
                best = mid
                low = mid + 1
            else:
                high = mid - 1
        if best > 0:
            return " ".join(words[:best])

    # Fallback to character-level binary search for a single long unspaced token.
    low = 0
    high = len(text)
    best = 0
    while low <= high:
        mid = (low + high) // 2
        if fits(text[:mid]):
            best = mid
            low = mid + 1
        else:
            high = mid - 1
    return text[:best]


def _truncate_pair(
    tokenizer: Any,
    query: str,
    document: str,
    max_length: int,
) -> tuple[str, str, bool]:
    if _count_pair_tokens(tokenizer, query, document) <= max_length:
        return query, document, False

    truncated_query = query
    # Ensure a very long query leaves at least half the sequence budget for the document.
    query_budget = max(1, max_length // 2)
    if _count_pair_tokens(tokenizer, truncated_query, "") > query_budget:
        truncated_query = _truncate_text_to_fit(
            truncated_query,
            lambda q: _count_pair_tokens(tokenizer, q, "") <= query_budget,
        )

    truncated_doc = _truncate_text_to_fit(
        document,
        lambda d: _count_pair_tokens(tokenizer, truncated_query, d) <= max_length,
    )
    return truncated_query, truncated_doc, True


class CrossEncoderReranker:
    """CPU cross-encoder reranker with deliberate max_length truncation and latency tracking."""

    def __init__(
        self,
        model_name: str = DEFAULT_RERANKER_MODEL,
        *,
        batch_size: int = 16,
        max_length: int = 512,
        device: str = "cpu",
        model_factory: Callable[[str, str, int], Any] | None = None,
        clock_fn: Callable[[], float] | None = None,
    ) -> None:
        if batch_size < 1:
            raise ValueError("batch_size must be >= 1")
        if max_length < 8:
            raise ValueError("max_length must be >= 8")

        self._model_name = model_name
        self.batch_size = batch_size
        self._configured_max_length = max_length
        self.device = device
        self._model_factory = model_factory or _default_ce_factory
        self._clock = clock_fn or time.perf_counter
        self._model: Any | None = None
        self._effective_max_length: int = max_length

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def max_length(self) -> int:
        if self._model is not None:
            return self._effective_max_length
        return self._configured_max_length

    def _load(self) -> Any:
        if self._model is None:
            self._model = self._model_factory(
                self._model_name,
                self.device,
                self._configured_max_length,
            )
            self._effective_max_length = _read_reranker_max_length(
                self._model,
                self._configured_max_length,
            )
        return self._model

    def rerank(
        self,
        query: str,
        candidates: Sequence[RetrievedChunk],
        *,
        top_k: int,
    ) -> RerankResult:
        if top_k < 1:
            raise ValueError("top_k must be >= 1")
        if not candidates or not query.strip():
            return RerankResult(chunks=[], latency_ms=0.0, truncated_pairs=0)

        model = self._load()
        tokenizer = getattr(model, "tokenizer", None)
        limit = self._effective_max_length

        start = self._clock()
        pairs: list[tuple[str, str]] = []
        truncated_pairs = 0
        for item in candidates:
            q_text, d_text, was_truncated = _truncate_pair(
                tokenizer,
                query,
                item.chunk.content,
                limit,
            )
            if was_truncated:
                truncated_pairs += 1
            pairs.append((q_text, d_text))

        if truncated_pairs > 0:
            logger.warning(
                "Reranker %r truncated %d/%d candidate pair(s) to fit max_length=%d tokens.",
                self._model_name,
                truncated_pairs,
                len(pairs),
                limit,
            )

        raw_scores = model.predict(
            pairs,
            batch_size=self.batch_size,
            show_progress_bar=False,
        )
        scores = raw_scores.tolist() if hasattr(raw_scores, "tolist") else list(raw_scores)
        elapsed_ms = max(0.0, (self._clock() - start) * 1000.0)

        reranked = [
            RetrievedChunk(chunk=item.chunk, score=float(score))
            for item, score in zip(candidates, scores, strict=True)
        ]
        reranked.sort(key=lambda item: (-item.score, item.chunk.chunk_id))
        return RerankResult(
            chunks=reranked[:top_k],
            latency_ms=elapsed_ms,
            truncated_pairs=truncated_pairs,
        )


class RerankingRetriever:
    """Runs a reranker strictly over the top-N candidates from a base retriever."""

    def __init__(
        self,
        *,
        base_retriever: Retriever,
        reranker: Reranker,
        candidate_top_n: int = 20,
        clock_fn: Callable[[], float] | None = None,
    ) -> None:
        if candidate_top_n < 1:
            raise ValueError("candidate_top_n must be >= 1")
        self._base = base_retriever
        self._reranker = reranker
        self.candidate_top_n = candidate_top_n
        self._clock = clock_fn or time.perf_counter
        self.last_timings: RetrievalTimings | None = None

    def retrieve_with_timings(
        self,
        query: str,
        *,
        top_k: int = 5,
        package: str | None = None,
        version_window: str | None = None,
        source_types: Sequence[str] | None = None,
    ) -> tuple[list[RetrievedChunk], RetrievalTimings]:
        if top_k < 1:
            raise ValueError("top_k must be >= 1")
        cleaned = query.strip()
        if not cleaned:
            timings = RetrievalTimings(total_ms=0.0, base_ms=0.0, rerank_ms=0.0)
            self.last_timings = timings
            return [], timings

        fetch_n = max(top_k, self.candidate_top_n)
        t0 = self._clock()
        base_hits = self._base.retrieve(
            cleaned,
            top_k=fetch_n,
            package=package,
            version_window=version_window,
            source_types=source_types,
        )
        base_ms = max(0.0, (self._clock() - t0) * 1000.0)

        capped_candidates = base_hits[:fetch_n]
        rerank_result = self._reranker.rerank(cleaned, capped_candidates, top_k=top_k)
        total_ms = base_ms + rerank_result.latency_ms
        timings = RetrievalTimings(
            total_ms=total_ms,
            base_ms=base_ms,
            rerank_ms=rerank_result.latency_ms,
            truncated_pairs=rerank_result.truncated_pairs,
        )
        self.last_timings = timings
        get_current_tracer().record_reranking(
            query=cleaned,
            model_name=self._reranker.model_name,
            before=[
                {
                    "rank": idx + 1,
                    "chunk_id": item.chunk.chunk_id,
                    "source_type": item.chunk.source_type,
                    "url": item.chunk.url,
                    "score": round(float(item.score), 6),
                }
                for idx, item in enumerate(capped_candidates)
            ],
            after=[
                {
                    "rank": idx + 1,
                    "chunk_id": item.chunk.chunk_id,
                    "source_type": item.chunk.source_type,
                    "url": item.chunk.url,
                    "score": round(float(item.score), 6),
                }
                for idx, item in enumerate(rerank_result.chunks)
            ],
            elapsed_ms=rerank_result.latency_ms,
            truncated_pairs=rerank_result.truncated_pairs,
        )
        return rerank_result.chunks, timings

    def retrieve(
        self,
        query: str,
        *,
        top_k: int = 5,
        package: str | None = None,
        version_window: str | None = None,
        source_types: Sequence[str] | None = None,
    ) -> list[RetrievedChunk]:
        chunks, _ = self.retrieve_with_timings(
            query,
            top_k=top_k,
            package=package,
            version_window=version_window,
            source_types=source_types,
        )
        return chunks
