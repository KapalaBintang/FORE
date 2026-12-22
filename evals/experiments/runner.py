import logging
import math
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, Field

from app.agent.baseline_b import build_rag_query
from app.db.chunk_store import ChunkStore
from app.ingestion.models import IngestedCase
from app.retrieval.chunker import Chunker, FixedSizeChunker
from app.retrieval.embedder import Embedder, SentenceTransformerEmbedder
from app.retrieval.hybrid import HybridRetriever
from app.retrieval.indexer import IndexService
from app.retrieval.keyword import KeywordRetriever
from app.retrieval.reranker import CrossEncoderReranker, Reranker, RerankingRetriever
from app.retrieval.semantic_chunker import SemanticChunker
from app.retrieval.vector import Retriever, VectorRetriever
from evals.experiments.config import (
    ChunkerConfig,
    EmbedderConfig,
    ExperimentConfig,
    RerankerConfig,
)
from evals.retrieval_metrics import (
    RetrievalCaseMetrics,
    RetrievalSummaryMetrics,
    aggregate_retrieval_metrics,
    compute_case_retrieval_metrics,
)
from evals.runner import CaseLoader
from evals.schema import SplitFilter, filter_cases_by_split, load_eval_cases

DEFAULT_EXPERIMENTS_DIR = Path("evals/experiments")
DEFAULT_RESULTS_DIR = Path("evals/results")
DEFAULT_DATASET_PATH = Path("evals/datasets/cases.jsonl")

logger = logging.getLogger(__name__)


class LatencyStats(BaseModel):
    p50_ms: float | None = None
    p95_ms: float | None = None
    mean_ms: float | None = None


class ExperimentIndexInfo(BaseModel):
    index_name: str
    chunker_name: str
    chunks_count: int = Field(default=0, ge=0)
    chunks_exceeding_max_length: int = Field(default=0, ge=0)
    rebuilt: bool = False
    rebuild_reason: str | None = None


class ExperimentRunResult(BaseModel):
    name: str
    description: str = ""
    index_name: str
    embedding_model: str
    reranker_model: str | None = None
    config: ExperimentConfig
    index_info: ExperimentIndexInfo
    summary: RetrievalSummaryMetrics
    retrieval_latency: LatencyStats
    reranker_latency: LatencyStats | None = None
    truncated_rerank_pairs: int = Field(default=0, ge=0)
    cases: list[RetrievalCaseMetrics] = Field(default_factory=list)


class ExperimentComparisonReport(BaseModel):
    run_at: datetime
    dataset_path: str
    dataset_size: int = Field(ge=0)
    split: SplitFilter | None = None
    results: list[ExperimentRunResult] = Field(default_factory=list)


def percentile(values: Sequence[float], pct: float) -> float | None:
    if not values:
        return None
    if not (0.0 <= pct <= 100.0):
        raise ValueError("pct must be in [0, 100]")
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    pos = (pct / 100.0) * (len(ordered) - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return round(ordered[lo], 2)
    weight = pos - lo
    interp = ordered[lo] * (1.0 - weight) + ordered[hi] * weight
    return round(interp, 2)


def compute_latency_stats(values: Sequence[float]) -> LatencyStats:
    if not values:
        return LatencyStats()
    return LatencyStats(
        p50_ms=percentile(values, 50.0),
        p95_ms=percentile(values, 95.0),
        mean_ms=round(sum(values) / len(values), 2),
    )


def build_chunker(config: ChunkerConfig, embedder: Embedder) -> Chunker:
    if config.type == "fixed":
        return FixedSizeChunker(
            chunk_size=config.chunk_size,
            chunk_overlap=config.chunk_overlap,
        )
    return SemanticChunker(
        embedder=embedder,
        similarity_threshold=config.similarity_threshold,
        max_tokens=config.max_tokens,
        min_tokens=config.min_tokens,
    )


def build_retriever(
    config: ExperimentConfig,
    *,
    embedder: Embedder,
    chunk_store: ChunkStore,
    reranker: Reranker | None = None,
    clock_fn: Callable[[], float] | None = None,
) -> Retriever:
    r_cfg = config.retriever
    base: Retriever
    if r_cfg.type == "vector":
        base = VectorRetriever(
            embedder=embedder,
            store=chunk_store,
            index_name=config.index_name,
        )
    elif r_cfg.type == "keyword":
        base = KeywordRetriever(store=chunk_store, index_name=config.index_name)
    else:
        vector_retriever = VectorRetriever(
            embedder=embedder,
            store=chunk_store,
            index_name=config.index_name,
        )
        keyword_retriever = KeywordRetriever(store=chunk_store, index_name=config.index_name)
        base = HybridRetriever(
            vector_retriever=vector_retriever,
            keyword_retriever=keyword_retriever,
            rrf_k=r_cfg.rrf_k,
            vector_weight=r_cfg.vector_weight,
            keyword_weight=r_cfg.keyword_weight,
            candidate_multiplier=r_cfg.candidate_multiplier,
        )

    if config.reranker.enabled:
        if reranker is None:
            raise ValueError(
                f"Experiment {config.name!r} enables reranking but no reranker was provided."
            )
        return RerankingRetriever(
            base_retriever=base,
            reranker=reranker,
            candidate_top_n=config.reranker.top_n,
            clock_fn=clock_fn,
        )
    return base


def _default_embedder_factory(cfg: EmbedderConfig) -> Embedder:
    return SentenceTransformerEmbedder(
        model_name=cfg.model_name,
        batch_size=cfg.batch_size,
        device=cfg.device,
    )


def _default_reranker_factory(
    cfg: RerankerConfig,
    clock_fn: Callable[[], float] | None = None,
) -> Reranker:
    assert cfg.model_name is not None
    return CrossEncoderReranker(
        model_name=cfg.model_name,
        batch_size=cfg.batch_size,
        max_length=cfg.max_length,
        device=cfg.device,
        clock_fn=clock_fn,
    )


def _ensure_experiment_index(
    config: ExperimentConfig,
    *,
    chunker: Chunker,
    embedder: Embedder,
    chunk_store: ChunkStore,
    ingested_cases: Sequence[IngestedCase],
    rebuild: bool,
) -> ExperimentIndexInfo:
    expected_cfg = config.to_index_config()
    meta = chunk_store.get_index_metadata(config.index_name)
    rebuild_reason: str | None = None
    do_rebuild = False
    cases_to_index: Sequence[IngestedCase] = []

    if rebuild:
        do_rebuild = True
        rebuild_reason = "explicit --rebuild requested"
        cases_to_index = ingested_cases
    elif meta is None:
        do_rebuild = True
        rebuild_reason = "index does not exist yet"
        cases_to_index = ingested_cases
    elif (
        meta.embedding_model != embedder.model_name
        or meta.embedding_dim != embedder.dimension
        or meta.chunker_name != chunker.name
        or meta.config != expected_cfg
    ):
        do_rebuild = True
        rebuild_reason = "stored index config differs from experiment YAML"
        cases_to_index = ingested_cases
    else:
        missing = [
            case
            for case in ingested_cases
            if chunk_store.count_chunks(
                package=case.sync_state.package,
                version_window=case.sync_state.version_window,
                index_name=config.index_name,
            )
            == 0
        ]
        if missing:
            do_rebuild = False
            rebuild_reason = f"indexing {len(missing)} missing case(s) into existing index"
            cases_to_index = missing

    if cases_to_index:
        logger.info(
            "Experiment %r: %s index %r (%s).",
            config.name,
            "rebuilding" if do_rebuild else "updating",
            config.index_name,
            rebuild_reason,
        )
        service = IndexService(
            chunker=chunker,
            embedder=embedder,
            chunk_store=chunk_store,
            index_name=config.index_name,
        )
        service.index_cases(cases_to_index, rebuild=do_rebuild, config=expected_cfg)
        meta = chunk_store.get_index_metadata(config.index_name)
    else:
        logger.info(
            "Experiment %r: reusing existing index %r (config matches).",
            config.name,
            config.index_name,
        )

    total_chunks = chunk_store.count_chunks(index_name=config.index_name)
    exceeding = meta.chunks_exceeding_max_length if meta is not None else 0
    return ExperimentIndexInfo(
        index_name=config.index_name,
        chunker_name=chunker.name,
        chunks_count=total_chunks,
        chunks_exceeding_max_length=exceeding,
        rebuilt=bool(cases_to_index),
        rebuild_reason=rebuild_reason,
    )


def run_retrieval_experiments(
    configs: Sequence[ExperimentConfig],
    *,
    dataset_path: Path,
    case_loader: CaseLoader,
    chunk_store: ChunkStore,
    split: SplitFilter | None = None,
    rebuild: bool = False,
    out_dir: Path = DEFAULT_RESULTS_DIR,
    report_out: Path | None = None,
    embedder_factory: Callable[[EmbedderConfig], Embedder] | None = None,
    reranker_factory: Callable[[RerankerConfig], Reranker] | None = None,
    clock_fn: Callable[[], float] | None = None,
) -> tuple[ExperimentComparisonReport, Path, Path]:
    if split == "test":
        raise ValueError(
            "Retrieval experiments cannot run on split='test' (reserved for held-out evaluation); "
            "use --split dev."
        )
    if not configs:
        raise ValueError("At least one experiment config is required.")
    if not dataset_path.is_file():
        raise FileNotFoundError(
            f"Evaluation dataset not found: {dataset_path}. "
            "Create your verified dataset (see evals/README.md) before running experiments."
        )

    cases = load_eval_cases(dataset_path)
    if split is not None:
        cases = filter_cases_by_split(cases, split)
        if any(c.split == "test" for c in cases):
            raise ValueError(
                "Retrieval experiments refuse split='all' when the dataset includes split='test' "
                "cases; use --split dev."
            )
    if not cases:
        raise ValueError(
            f"Evaluation dataset {dataset_path} contains no cases for split={split!r}."
        )

    # Load unique ingested cases once so all experiment configs evaluate the exact same corpus.
    unique_ingested: dict[tuple[str, str], IngestedCase] = {}
    for case in cases:
        key = (case.package, case.version_window)
        if key not in unique_ingested:
            unique_ingested[key] = case_loader(case)
    ingested_cases = list(unique_ingested.values())

    clock = clock_fn or time.perf_counter
    make_embedder = embedder_factory or _default_embedder_factory
    make_reranker = reranker_factory or (lambda cfg: _default_reranker_factory(cfg, clock_fn=clock))

    embedder_cache: dict[tuple[str, int, str], Embedder] = {}
    reranker_cache: dict[tuple[str, int, int, str], Reranker] = {}

    now = datetime.now(UTC)
    run_results: list[ExperimentRunResult] = []

    for config in configs:
        emb_key = (config.embedder.model_name, config.embedder.batch_size, config.embedder.device)
        embedder = embedder_cache.get(emb_key)
        if embedder is None:
            embedder = make_embedder(config.embedder)
            embedder_cache[emb_key] = embedder

        reranker: Reranker | None = None
        if config.reranker.enabled:
            assert config.reranker.model_name is not None
            rerank_key = (
                config.reranker.model_name,
                config.reranker.batch_size,
                config.reranker.max_length,
                config.reranker.device,
            )
            reranker = reranker_cache.get(rerank_key)
            if reranker is None:
                reranker = make_reranker(config.reranker)
                reranker_cache[rerank_key] = reranker

        chunker = build_chunker(config.chunker, embedder)
        index_info = _ensure_experiment_index(
            config,
            chunker=chunker,
            embedder=embedder,
            chunk_store=chunk_store,
            ingested_cases=ingested_cases,
            rebuild=rebuild,
        )

        retriever = build_retriever(
            config,
            embedder=embedder,
            chunk_store=chunk_store,
            reranker=reranker,
            clock_fn=clock,
        )

        per_case: list[RetrievalCaseMetrics] = []
        retrieval_latencies_ms: list[float] = []
        reranker_latencies_ms: list[float] = []
        truncated_pairs_total = 0

        for case in cases:
            query = build_rag_query(case.package, case.from_version, case.to_version)
            if isinstance(retriever, RerankingRetriever):
                eval_k = max(config.retriever.top_k, config.reranker.top_n)
                hits, timings = retriever.retrieve_with_timings(
                    query,
                    top_k=eval_k,
                    package=case.package,
                    version_window=case.version_window,
                )
                retrieval_latencies_ms.append(timings.total_ms)
                if timings.rerank_ms is not None:
                    reranker_latencies_ms.append(timings.rerank_ms)
                truncated_pairs_total += timings.truncated_pairs
            else:
                eval_k = max(config.retriever.top_k, 20)
                t0 = clock()
                hits = retriever.retrieve(
                    query,
                    top_k=eval_k,
                    package=case.package,
                    version_window=case.version_window,
                )
                elapsed_ms = max(0.0, (clock() - t0) * 1000.0)
                retrieval_latencies_ms.append(elapsed_ms)

            urls = [hit.chunk.url for hit in hits]
            per_case.append(compute_case_retrieval_metrics(case, urls, k=config.retriever.top_k))

        summary = aggregate_retrieval_metrics(per_case, k=config.retriever.top_k)
        run_results.append(
            ExperimentRunResult(
                name=config.name,
                description=config.description,
                index_name=config.index_name,
                embedding_model=embedder.model_name,
                reranker_model=reranker.model_name if reranker is not None else None,
                config=config,
                index_info=index_info,
                summary=summary,
                retrieval_latency=compute_latency_stats(retrieval_latencies_ms),
                reranker_latency=(
                    compute_latency_stats(reranker_latencies_ms) if reranker is not None else None
                ),
                truncated_rerank_pairs=truncated_pairs_total,
                cases=per_case,
            )
        )

    report = ExperimentComparisonReport(
        run_at=now,
        dataset_path=str(dataset_path),
        dataset_size=len(cases),
        split=split,
        results=run_results,
    )

    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / f"experiments_{stamp}.json"
    md_path = out_dir / f"experiments_{stamp}.md"

    json_path.write_text(report.model_dump_json(indent=2) + "\n", encoding="utf-8")
    markdown = format_experiments_markdown(report)
    md_path.write_text(markdown, encoding="utf-8")

    if report_out is not None:
        report_out.parent.mkdir(parents=True, exist_ok=True)
        report_out.write_text(markdown, encoding="utf-8")

    return report, json_path, md_path


def _fmt_metric(value: float | None) -> str:
    return f"{value:.3f}" if value is not None else "n/a"


def _fmt_ms(value: float | None) -> str:
    return f"{value:.1f}" if value is not None else "-"


def format_experiments_markdown(report: ExperimentComparisonReport) -> str:
    embed_models = sorted({r.embedding_model for r in report.results})
    rerank_models = sorted({r.reranker_model for r in report.results if r.reranker_model})
    k_values = sorted({r.summary.k for r in report.results})
    k_label = f"Hit@{k_values[0]}" if len(k_values) == 1 else "Hit@k"

    lines = [
        "# Retrieval Experiment Comparison",
        "",
        f"- **Date (UTC):** {report.run_at.strftime('%Y-%m-%d %H:%M:%SZ')}",
        f"- **Dataset:** `{report.dataset_path}` ({report.dataset_size} case(s))",
        f"- **Embedding model(s):** {', '.join(f'`{m}`' for m in embed_models) or 'none'}",
        f"- **Reranker model(s):** {', '.join(f'`{m}`' for m in rerank_models) or 'none'}",
        "",
        (
            f"| Experiment | Index | Chunker | Retriever | Reranker | {k_label} | MRR | "
            "p50 (ms) | p95 (ms) | Rerank p50 (ms) | Rerank p95 (ms) | Chunks |"
        ),
        ("| --- | --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"),
    ]

    for r in report.results:
        rerank_label = (
            f"{r.reranker_model} (top {r.config.reranker.top_n})" if r.reranker_model else "-"
        )
        rr_p50 = r.reranker_latency.p50_ms if r.reranker_latency else None
        rr_p95 = r.reranker_latency.p95_ms if r.reranker_latency else None
        lines.append(
            f"| `{r.name}` | `{r.index_name}` | `{r.index_info.chunker_name}` | "
            f"`{r.config.retriever.type}` | {rerank_label} | "
            f"{_fmt_metric(r.summary.mean_hit_rate_at_k)} | "
            f"{_fmt_metric(r.summary.mean_mrr)} | "
            f"{_fmt_ms(r.retrieval_latency.p50_ms)} | "
            f"{_fmt_ms(r.retrieval_latency.p95_ms)} | "
            f"{_fmt_ms(rr_p50)} | "
            f"{_fmt_ms(rr_p95)} | "
            f"{r.index_info.chunks_count} |"
        )

    lines.append("")
    lines.append("## Run Notes")
    lines.append("")
    for r in report.results:
        details: list[str] = [
            f"evaluated={r.summary.evaluated_cases}/{r.summary.total_cases}",
            f"rebuilt={'yes' if r.index_info.rebuilt else 'no'}",
        ]
        if r.index_info.rebuild_reason:
            details.append(f"reason={r.index_info.rebuild_reason}")
        if r.index_info.chunks_exceeding_max_length > 0:
            details.append(f"chunks_exceeding_max_len={r.index_info.chunks_exceeding_max_length}")
        if r.config.retriever.type == "hybrid":
            details.append(
                f"rrf_k={r.config.retriever.rrf_k}, "
                f"weights=({r.config.retriever.vector_weight}, {r.config.retriever.keyword_weight})"
            )
        if r.config.reranker.enabled:
            details.append(
                f"batch_size={r.config.reranker.batch_size}, "
                f"max_length={r.config.reranker.max_length}, "
                f"truncated_pairs={r.truncated_rerank_pairs}"
            )
        lines.append(f"- **`{r.name}`**: {'; '.join(details)}")

    lines.append("")
    return "\n".join(lines)
