from collections.abc import Sequence

from app.retrieval.models import Chunk, RetrievedChunk
from app.retrieval.vector import Retriever


def reciprocal_rank_fusion(
    ranked_lists: Sequence[Sequence[RetrievedChunk]],
    *,
    k: int = 60,
    weights: Sequence[float] | None = None,
    top_k: int | None = None,
) -> list[RetrievedChunk]:
    """Fuse multiple ranked chunk lists using Reciprocal Rank Fusion: sum(w_i / (k + rank_i))."""
    if k < 1:
        raise ValueError("rrf k must be >= 1")
    if top_k is not None and top_k < 1:
        raise ValueError("top_k must be >= 1")

    if weights is None:
        resolved_weights = [1.0] * len(ranked_lists)
    else:
        if len(weights) != len(ranked_lists):
            raise ValueError("weights length must match ranked_lists length")
        if any(w < 0.0 for w in weights):
            raise ValueError("weights must be non-negative")
        resolved_weights = [float(w) for w in weights]

    scores: dict[str, float] = {}
    chunks_by_id: dict[str, Chunk] = {}

    for weight, ranked in zip(resolved_weights, ranked_lists, strict=True):
        if weight == 0.0:
            continue
        seen_in_list: set[str] = set()
        rank = 1
        for item in ranked:
            cid = item.chunk.chunk_id
            if cid in seen_in_list:
                continue
            seen_in_list.add(cid)
            chunks_by_id.setdefault(cid, item.chunk)
            scores[cid] = scores.get(cid, 0.0) + (weight / (k + rank))
            rank += 1

    fused = [RetrievedChunk(chunk=chunks_by_id[cid], score=score) for cid, score in scores.items()]
    fused.sort(key=lambda item: (-item.score, item.chunk.chunk_id))
    return fused[:top_k] if top_k is not None else fused


class HybridRetriever:
    """Combines vector and keyword retrievers via configurable Reciprocal Rank Fusion."""

    def __init__(
        self,
        *,
        vector_retriever: Retriever,
        keyword_retriever: Retriever,
        rrf_k: int = 60,
        vector_weight: float = 1.0,
        keyword_weight: float = 1.0,
        candidate_multiplier: int = 3,
    ) -> None:
        if rrf_k < 1:
            raise ValueError("rrf_k must be >= 1")
        if vector_weight < 0.0 or keyword_weight < 0.0:
            raise ValueError("retriever weights must be non-negative")
        if candidate_multiplier < 1:
            raise ValueError("candidate_multiplier must be >= 1")

        self._vector = vector_retriever
        self._keyword = keyword_retriever
        self.rrf_k = rrf_k
        self.vector_weight = vector_weight
        self.keyword_weight = keyword_weight
        self.candidate_multiplier = candidate_multiplier

    def retrieve(
        self,
        query: str,
        *,
        top_k: int = 5,
        package: str | None = None,
        version_window: str | None = None,
        source_types: Sequence[str] | None = None,
    ) -> list[RetrievedChunk]:
        if top_k < 1:
            raise ValueError("top_k must be >= 1")
        cleaned = query.strip()
        if not cleaned:
            return []

        candidate_k = max(top_k, top_k * self.candidate_multiplier)
        vec_hits = self._vector.retrieve(
            cleaned,
            top_k=candidate_k,
            package=package,
            version_window=version_window,
            source_types=source_types,
        )
        kw_hits = self._keyword.retrieve(
            cleaned,
            top_k=candidate_k,
            package=package,
            version_window=version_window,
            source_types=source_types,
        )
        return reciprocal_rank_fusion(
            [vec_hits, kw_hits],
            k=self.rrf_k,
            weights=[self.vector_weight, self.keyword_weight],
            top_k=top_k,
        )
