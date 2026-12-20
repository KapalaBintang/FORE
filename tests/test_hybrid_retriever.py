from collections.abc import Sequence

from app.retrieval.hybrid import HybridRetriever
from app.retrieval.models import Chunk, RetrievedChunk


def _chunk(cid: str) -> Chunk:
    return Chunk(
        chunk_id=cid,
        package="demo",
        version_window="1.0.0..2.0.0",
        source_type="changelog",
        source_id=cid,
        url=f"https://github.com/org/demo/issues/{cid}",
        normalized_url=f"https://github.com/org/demo/issues/{cid}",
        content=f"content {cid}",
        token_count=2,
        chunk_index=0,
    )


class _StaticRetriever:
    def __init__(self, ids: list[str]) -> None:
        self._hits = [
            RetrievedChunk(chunk=_chunk(cid), score=1.0 / (idx + 1)) for idx, cid in enumerate(ids)
        ]

    def retrieve(
        self,
        query: str,
        *,
        top_k: int = 5,
        package: str | None = None,
        version_window: str | None = None,
        source_types: Sequence[str] | None = None,
    ) -> list[RetrievedChunk]:
        _ = (query, package, version_window, source_types)
        return self._hits[:top_k]


def test_hybrid_retriever_promotes_overlap_and_respects_weights() -> None:
    vec = _StaticRetriever(["c1", "c2", "c3"])
    kw = _StaticRetriever(["c2", "c4", "c1"])

    hybrid = HybridRetriever(
        vector_retriever=vec,
        keyword_retriever=kw,
        rrf_k=60,
        vector_weight=1.0,
        keyword_weight=1.0,
    )
    hits = hybrid.retrieve("breaking change", top_k=3)
    # c2 is rank 2 in vec + rank 1 in kw; c1 is rank 1 in vec + rank 3 in kw -> c2 wins.
    assert [h.chunk.chunk_id for h in hits] == ["c2", "c1", "c4"]

    # Favoring vector strongly promotes c1 (rank 1 in vec) above c2.
    vec_heavy = HybridRetriever(
        vector_retriever=vec,
        keyword_retriever=kw,
        rrf_k=10,
        vector_weight=3.0,
        keyword_weight=0.5,
    )
    hits_heavy = vec_heavy.retrieve("breaking change", top_k=2)
    assert hits_heavy[0].chunk.chunk_id == "c1"
