from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.db.chunk_store import InMemoryChunkStore
from app.ingestion.models import ChangelogSection, IngestedCase, PullRequest, Release, SyncState
from app.retrieval.embedder import HashEmbedder
from app.retrieval.hybrid import reciprocal_rank_fusion
from app.retrieval.models import Chunk, RetrievedChunk
from app.retrieval.reranker import CrossEncoderReranker
from evals.experiments.config import (
    EmbedderConfig,
    RerankerConfig,
    load_experiment_config,
    load_experiment_configs,
)
from evals.experiments.runner import (
    DEFAULT_EXPERIMENTS_DIR,
    format_experiments_markdown,
    percentile,
    run_retrieval_experiments,
)
from evals.schema import EvalCase, GoldFinding


def _hit(cid: str, score: float = 1.0) -> RetrievedChunk:
    return RetrievedChunk(
        chunk=Chunk(
            chunk_id=cid,
            package="demo",
            version_window="1.0.0..2.0.0",
            source_type="changelog",
            source_id=cid,
            url=f"https://github.com/org/demo/pull/{cid}",
            normalized_url=f"https://github.com/org/demo/pull/{cid}",
            content=f"content {cid}",
            token_count=2,
            chunk_index=0,
        ),
        score=score,
    )


def test_reciprocal_rank_fusion_exact_scores_dedup_weights_and_tiebreak() -> None:
    list_a = [_hit("b"), _hit("a"), _hit("b")]  # duplicate "b" must be ignored
    list_b = [_hit("a"), _hit("c")]

    fused = reciprocal_rank_fusion([list_a, list_b], k=10, weights=[1.0, 2.0])
    scores = {item.chunk.chunk_id: item.score for item in fused}

    # "a": rank 2 in list_a (1/12) + rank 1 in list_b (2/11)
    assert scores["a"] == pytest.approx(1.0 / 12.0 + 2.0 / 11.0)
    # "b": rank 1 in list_a (1/11), second occurrence ignored
    assert scores["b"] == pytest.approx(1.0 / 11.0)
    # "c": rank 2 in list_b (2/12)
    assert scores["c"] == pytest.approx(2.0 / 12.0)
    assert [item.chunk.chunk_id for item in fused] == ["a", "c", "b"]

    # Equal scores tie-break deterministically by ascending chunk_id.
    tied = reciprocal_rank_fusion([[_hit("z")], [_hit("a")]], k=60)
    assert [item.chunk.chunk_id for item in tied] == ["a", "z"]

    # Zero-weight list is ignored completely.
    only_first = reciprocal_rank_fusion([list_a, list_b], k=60, weights=[1.0, 0.0], top_k=1)
    assert [item.chunk.chunk_id for item in only_first] == ["b"]


def test_reciprocal_rank_fusion_validates_arguments() -> None:
    with pytest.raises(ValueError, match="rrf k"):
        reciprocal_rank_fusion([], k=0)
    with pytest.raises(ValueError, match="top_k"):
        reciprocal_rank_fusion([], top_k=0)
    with pytest.raises(ValueError, match="weights length"):
        reciprocal_rank_fusion([[_hit("a")]], weights=[1.0, 1.0])
    with pytest.raises(ValueError, match="non-negative"):
        reciprocal_rank_fusion([[_hit("a")]], weights=[-0.1])


def test_load_shipped_experiment_configs() -> None:
    configs = load_experiment_configs(DEFAULT_EXPERIMENTS_DIR)
    assert [c.name for c in configs] == [
        "fixed_vector",
        "semantic_vector",
        "semantic_hybrid",
        "hybrid_reranker",
    ]
    assert len({c.index_name for c in configs}) == 4

    fixed, sem_vec, sem_hyb, hyb_rr = configs
    assert fixed.chunker.type == "fixed"
    assert fixed.chunker.chunk_size == 300
    assert fixed.chunker.chunk_overlap == 50
    assert fixed.retriever.type == "vector"
    assert fixed.reranker.enabled is False

    assert sem_vec.chunker.type == "semantic"
    assert sem_vec.retriever.type == "vector"

    assert sem_hyb.retriever.type == "hybrid"
    assert sem_hyb.retriever.rrf_k == 60
    assert sem_hyb.reranker.enabled is False

    assert hyb_rr.retriever.type == "hybrid"
    assert hyb_rr.reranker.enabled is True
    assert hyb_rr.reranker.model_name == "BAAI/bge-reranker-v2-m3"
    assert hyb_rr.reranker.top_n == 20


def test_experiment_config_validation_rejects_bad_yaml(tmp_path: Path) -> None:
    bad_overlap = tmp_path / "bad_overlap.yaml"
    bad_overlap.write_text(
        """
name: bad
index_name: exp_bad
chunker:
  type: fixed
  chunk_size: 100
  chunk_overlap: 100
embedder:
  model_name: BAAI/bge-small-en-v1.5
retriever:
  type: vector
  top_k: 5
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="chunk_overlap"):
        load_experiment_config(bad_overlap)

    bad_reranker = tmp_path / "bad_reranker.yaml"
    bad_reranker.write_text(
        """
name: bad_rr
index_name: exp_bad_rr
chunker:
  type: fixed
embedder:
  model_name: BAAI/bge-small-en-v1.5
retriever:
  type: hybrid
  top_k: 10
reranker:
  enabled: true
  model_name: BAAI/bge-reranker-v2-m3
  top_n: 5
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="reranker.top_n"):
        load_experiment_config(bad_reranker)

    dup_dir = tmp_path / "dups"
    dup_dir.mkdir()
    for fname, name in [("a.yaml", "one"), ("b.yaml", "two")]:
        (dup_dir / fname).write_text(
            f"""
name: {name}
index_name: shared_index
chunker:
  type: fixed
embedder:
  model_name: BAAI/bge-small-en-v1.5
retriever:
  type: vector
  top_k: 5
""",
            encoding="utf-8",
        )
    with pytest.raises(ValueError, match="Duplicate index_name"):
        load_experiment_configs(dup_dir)


def test_percentile_interpolation() -> None:
    assert percentile([], 50.0) is None
    assert percentile([12.345], 95.0) == 12.35
    assert percentile([10.0, 20.0, 30.0, 40.0], 50.0) == 25.0
    assert percentile([10.0, 20.0, 30.0, 40.0], 95.0) == 38.5


class _FakeCrossEncoder:
    max_length = 512

    def predict(
        self,
        pairs: list[tuple[str, str]],
        *,
        batch_size: int = 16,
        show_progress_bar: bool = False,
    ) -> list[float]:
        del batch_size, show_progress_bar
        scores: list[float] = []
        for query, doc in pairs:
            q_words = set(query.lower().split())
            d_words = set(doc.lower().split())
            scores.append(float(len(q_words & d_words)))
        return scores


def _synthetic_ingested_case(pkg: str, v_from: str, v_to: str, topic: str) -> IngestedCase:
    window = f"{v_from}..{v_to}"
    now = datetime(2026, 2, 1, tzinfo=UTC)
    return IngestedCase(
        sync_state=SyncState(
            package=pkg,
            from_version=v_from,
            to_version=v_to,
            version_window=window,
            status="complete",
            synced_at=now,
        ),
        releases=[
            Release(
                package=pkg,
                version_window=window,
                tag_name=v_to,
                name=f"{pkg} {v_to}",
                body=f"Breaking change in {pkg} {v_to}: removed `{topic}` API.",
                url=f"https://github.com/org/{pkg}/releases/tag/{v_to}",
                published_at=now,
            )
        ],
        changelog_sections=[
            ChangelogSection(
                package=pkg,
                version_window=window,
                version=v_to,
                heading=f"## {v_to}",
                body=(
                    f"### Removed\n\n"
                    f"The deprecated `{topic}` parameter was removed in {pkg} {v_to}.\n\n"
                    f"### Docs\n\nUpdated examples and minor typo fixes."
                ),
                source_path="CHANGELOG.md",
                url=f"https://github.com/org/{pkg}/blob/{v_to}/CHANGELOG.md",
            )
        ],
        pull_requests=[
            PullRequest(
                package=pkg,
                version_window=window,
                number=42,
                title=f"Remove deprecated {topic}",
                body=f"Drops `{topic}` in {pkg} {v_to}.",
                url=f"https://github.com/org/{pkg}/pull/42",
                merged_at=now,
            )
        ],
    )


def test_experiment_runner_executes_four_configs_offline_with_isolated_indexes(
    tmp_path: Path,
) -> None:
    dataset_path = tmp_path / "synthetic_cases.jsonl"
    cases = [
        EvalCase(
            id="SYN-01",
            package="alpha",
            from_version="1.0.0",
            to_version="2.0.0",
            category="major",
            gold_findings=[
                GoldFinding(
                    description="Removed proxies parameter",
                    category="api_removed",
                    gold_source_urls=["https://github.com/org/alpha/releases/tag/2.0.0"],
                )
            ],
            expected_verdict="high",
        ),
        EvalCase(
            id="SYN-02",
            package="beta",
            from_version="0.9.0",
            to_version="1.0.0",
            category="major",
            gold_findings=[
                GoldFinding(
                    description="Removed timeout_ms option",
                    category="config_changed",
                    gold_source_urls=["https://github.com/org/beta/blob/1.0.0/CHANGELOG.md"],
                )
            ],
            expected_verdict="medium",
        ),
    ]
    dataset_path.write_text(
        "\n".join(c.model_dump_json() for c in cases) + "\n",
        encoding="utf-8",
    )

    ingested_by_key = {
        ("alpha", "1.0.0..2.0.0"): _synthetic_ingested_case("alpha", "1.0.0", "2.0.0", "proxies"),
        ("beta", "0.9.0..1.0.0"): _synthetic_ingested_case("beta", "0.9.0", "1.0.0", "timeout_ms"),
    }

    def case_loader(case: EvalCase) -> IngestedCase:
        return ingested_by_key[(case.package, case.version_window)]

    configs = load_experiment_configs(DEFAULT_EXPERIMENTS_DIR)
    store = InMemoryChunkStore()
    out_dir = tmp_path / "results"
    report_out = tmp_path / "reports" / "comparison.md"

    def make_embedder(cfg: EmbedderConfig) -> HashEmbedder:
        return HashEmbedder(model_name=cfg.model_name, dimension=16, max_seq_length=512)

    def make_reranker(cfg: RerankerConfig) -> CrossEncoderReranker:
        assert cfg.model_name is not None
        return CrossEncoderReranker(
            model_name=cfg.model_name,
            batch_size=cfg.batch_size,
            max_length=cfg.max_length,
            device=cfg.device,
            model_factory=lambda name, device, max_len: _FakeCrossEncoder(),
        )

    report, json_path, md_path = run_retrieval_experiments(
        configs,
        dataset_path=dataset_path,
        case_loader=case_loader,
        chunk_store=store,
        out_dir=out_dir,
        report_out=report_out,
        embedder_factory=make_embedder,
        reranker_factory=make_reranker,
    )

    assert report.dataset_size == 2
    assert len(report.results) == 4
    assert json_path.is_file()
    assert md_path.is_file()
    assert report_out.is_file()

    # Each config got its own named index with its full YAML config stored.
    for cfg, run in zip(configs, report.results, strict=True):
        meta = store.get_index_metadata(cfg.index_name)
        assert meta is not None
        assert meta.config == cfg.to_index_config()
        assert run.index_info.rebuilt is True
        assert run.index_info.chunks_count > 0
        assert run.retrieval_latency.p50_ms is not None
        assert run.retrieval_latency.p95_ms is not None
        if cfg.reranker.enabled:
            assert run.reranker_model == "BAAI/bge-reranker-v2-m3"
            assert run.reranker_latency is not None
            assert run.reranker_latency.p50_ms is not None
        else:
            assert run.reranker_latency is None

    markdown = format_experiments_markdown(report)
    assert "| Experiment | Index | Chunker | Retriever | Reranker |" in markdown
    for name in ["fixed_vector", "semantic_vector", "semantic_hybrid", "hybrid_reranker"]:
        assert f"`{name}`" in markdown
    assert report_out.read_text(encoding="utf-8") == markdown

    # Second run without --rebuild reuses all four named indexes cleanly.
    report_reuse, _, _ = run_retrieval_experiments(
        configs,
        dataset_path=dataset_path,
        case_loader=case_loader,
        chunk_store=store,
        rebuild=False,
        out_dir=out_dir,
        embedder_factory=make_embedder,
        reranker_factory=make_reranker,
    )
    assert all(r.index_info.rebuilt is False for r in report_reuse.results)


def test_experiment_runner_fails_clearly_when_dataset_is_missing(tmp_path: Path) -> None:
    configs = load_experiment_configs(DEFAULT_EXPERIMENTS_DIR)
    store = InMemoryChunkStore()
    missing = tmp_path / "does_not_exist.jsonl"

    with pytest.raises(FileNotFoundError, match="Evaluation dataset not found"):
        run_retrieval_experiments(
            configs,
            dataset_path=missing,
            case_loader=lambda _c: pytest.fail("should not load cases"),
            chunk_store=store,
        )
