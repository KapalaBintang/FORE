import logging
from collections.abc import Sequence

import pytest

from app.retrieval.models import Chunk, RetrievedChunk
from app.retrieval.reranker import CrossEncoderReranker, RerankingRetriever


def _make_hit(chunk_id: str, content: str, score: float = 0.5) -> RetrievedChunk:
    return RetrievedChunk(
        chunk=Chunk(
            chunk_id=chunk_id,
            package="httpx",
            version_window="0.27.0..0.28.0",
            source_type="changelog",
            source_id=f"src-{chunk_id}",
            url=f"https://github.com/encode/httpx/pull/{chunk_id}",
            normalized_url=f"https://github.com/encode/httpx/pull/{chunk_id}",
            content=content,
            token_count=max(1, len(content.split())),
            chunk_index=0,
        ),
        score=score,
    )


class FakePairTokenizer:
    model_max_length = 24

    def encode(
        self,
        first: str,
        second: str | None = None,
        *,
        add_special_tokens: bool = True,
        truncation: bool = False,
    ) -> list[int]:
        del truncation
        tokens = first.split()
        if second is not None:
            tokens = tokens + second.split()
        extra = 4 if add_special_tokens else 0
        return list(range(len(tokens) + extra))


class FakeCrossEncoder:
    def __init__(self, *, max_length: int = 24) -> None:
        self.max_length = max_length
        self.tokenizer = FakePairTokenizer()
        self.calls: list[tuple[list[tuple[str, str]], int]] = []

    def predict(
        self,
        pairs: list[tuple[str, str]],
        *,
        batch_size: int = 16,
        show_progress_bar: bool = False,
    ) -> list[float]:
        del show_progress_bar
        self.calls.append((list(pairs), batch_size))
        scores: list[float] = []
        for query, doc in pairs:
            q_terms = set(query.lower().split())
            d_terms = set(doc.lower().split())
            overlap = len(q_terms & d_terms)
            scores.append(float(overlap))
        return scores


class StubBaseRetriever:
    def __init__(self, hits: Sequence[RetrievedChunk]) -> None:
        self._hits = list(hits)
        self.requested_top_k: list[int] = []

    def retrieve(
        self,
        query: str,
        *,
        top_k: int = 5,
        package: str | None = None,
        version_window: str | None = None,
        source_types: Sequence[str] | None = None,
    ) -> list[RetrievedChunk]:
        del query, package, version_window, source_types
        self.requested_top_k.append(top_k)
        return self._hits[:top_k]


def test_cross_encoder_reranker_reorders_and_tracks_latency() -> None:
    fake_model = FakeCrossEncoder(max_length=64)
    ticks = iter([10.0, 10.125])
    reranker = CrossEncoderReranker(
        model_name="fake/bge-reranker",
        batch_size=8,
        max_length=64,
        model_factory=lambda name, device, max_len: fake_model,
        clock_fn=lambda: next(ticks),
    )

    candidates = [
        _make_hit("c1", "unrelated release notes about docs", score=0.99),
        _make_hit("c2", "removed proxies argument in httpx client", score=0.40),
        _make_hit("c3", "proxies deprecation note", score=0.70),
    ]

    result = reranker.rerank("removed proxies argument", candidates, top_k=2)

    assert [h.chunk.chunk_id for h in result.chunks] == ["c2", "c3"]
    assert result.chunks[0].score == 3.0
    assert result.chunks[1].score == 1.0
    assert result.latency_ms == pytest.approx(125.0)
    assert result.truncated_pairs == 0
    assert len(fake_model.calls) == 1
    assert fake_model.calls[0][1] == 8


def test_cross_encoder_reranker_truncates_long_pairs_and_logs_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake_model = FakeCrossEncoder(max_length=20)
    reranker = CrossEncoderReranker(
        model_name="fake/bge-reranker",
        batch_size=4,
        max_length=32,  # model_max_length=20 should tighten effective limit to 20
        model_factory=lambda name, device, max_len: fake_model,
    )

    short_hit = _make_hit("short", "proxies removed in 0.28")
    long_doc = " ".join(f"word{i}" for i in range(40))
    long_hit = _make_hit("long", long_doc)

    with caplog.at_level(logging.WARNING):
        result = reranker.rerank("proxies removed", [short_hit, long_hit], top_k=2)

    assert reranker.max_length == 20
    assert result.truncated_pairs == 1
    assert any("truncated 1/2 candidate pair(s)" in rec.message for rec in caplog.records)

    sent_pairs = fake_model.calls[0][0]
    for query_text, doc_text in sent_pairs:
        assert len(fake_model.tokenizer.encode(query_text, doc_text)) <= 20


def test_reranking_retriever_only_reranks_top_n_candidates_and_separates_timings() -> None:
    all_hits = [_make_hit(f"c{i:02d}", f"document {i} content") for i in range(30)]
    all_hits[9] = _make_hit("c09", "breaking removed proxies argument")
    all_hits[25] = _make_hit("c25", "breaking removed proxies argument extra match")

    base = StubBaseRetriever(all_hits)
    fake_model = FakeCrossEncoder(max_length=64)
    # 4 clock reads: base start, base end, rerank start, rerank end
    ticks = iter([1.000, 1.015, 1.020, 1.120])
    reranker = CrossEncoderReranker(
        model_name="fake/bge-reranker",
        batch_size=10,
        max_length=64,
        model_factory=lambda name, device, max_len: fake_model,
        clock_fn=lambda: next(ticks),
    )

    retriever = RerankingRetriever(
        base_retriever=base,
        reranker=reranker,
        candidate_top_n=12,
        clock_fn=lambda: next(ticks),
    )

    hits, timings = retriever.retrieve_with_timings("breaking removed proxies argument", top_k=3)

    # Base retriever fetched exactly candidate_top_n=12, so c25 was never sent to reranker.
    assert base.requested_top_k == [12]
    assert len(fake_model.calls[0][0]) == 12
    assert len(hits) == 3
    assert hits[0].chunk.chunk_id == "c09"
    assert all(h.chunk.chunk_id != "c25" for h in hits)

    assert timings.base_ms == pytest.approx(15.0)
    assert timings.rerank_ms == pytest.approx(100.0)
    assert timings.total_ms == pytest.approx(115.0)
    assert retriever.last_timings == timings
