from collections.abc import Sequence

from pydantic import BaseModel

from app.retrieval.urls import normalize_url
from evals.schema import CaseCategory, EvalCase


class RetrievalCaseMetrics(BaseModel):
    case_id: str
    package: str
    version_window: str
    category: CaseCategory
    k: int
    gold_url_count: int
    retrieved_count: int
    first_hit_rank: int | None = None
    hit_rate_at_k: float | None = None
    mrr: float | None = None
    skipped_no_gold: bool = False


class RetrievalSummaryMetrics(BaseModel):
    k: int
    total_cases: int
    evaluated_cases: int
    skipped_no_gold_cases: int
    mean_hit_rate_at_k: float | None = None
    mean_mrr: float | None = None


def compute_case_retrieval_metrics(
    case: EvalCase,
    retrieved_urls: Sequence[str],
    *,
    k: int = 5,
) -> RetrievalCaseMetrics:
    if k < 1:
        raise ValueError("k must be >= 1")

    gold_normalized = {norm for url in case.all_gold_source_urls() if (norm := normalize_url(url))}
    if not gold_normalized:
        return RetrievalCaseMetrics(
            case_id=case.id,
            package=case.package,
            version_window=case.version_window,
            category=case.category,
            k=k,
            gold_url_count=0,
            retrieved_count=len(retrieved_urls),
            skipped_no_gold=True,
        )

    # Deduplicate normalized retrieved URLs preserving first-seen rank order.
    deduped_retrieved: list[str] = []
    seen: set[str] = set()
    for url in retrieved_urls:
        norm = normalize_url(url)
        if norm and norm not in seen:
            seen.add(norm)
            deduped_retrieved.append(norm)

    first_hit_rank: int | None = None
    for idx, url in enumerate(deduped_retrieved, start=1):
        if url in gold_normalized:
            first_hit_rank = idx
            break

    hit_at_k = 1.0 if (first_hit_rank is not None and first_hit_rank <= k) else 0.0
    mrr = (1.0 / first_hit_rank) if first_hit_rank is not None else 0.0

    return RetrievalCaseMetrics(
        case_id=case.id,
        package=case.package,
        version_window=case.version_window,
        category=case.category,
        k=k,
        gold_url_count=len(gold_normalized),
        retrieved_count=len(deduped_retrieved),
        first_hit_rank=first_hit_rank,
        hit_rate_at_k=hit_at_k,
        mrr=mrr,
        skipped_no_gold=False,
    )


def aggregate_retrieval_metrics(
    results: Sequence[RetrievalCaseMetrics],
    *,
    k: int = 5,
) -> RetrievalSummaryMetrics:
    evaluated = [r for r in results if not r.skipped_no_gold]
    skipped = len(results) - len(evaluated)
    if not evaluated:
        return RetrievalSummaryMetrics(
            k=k,
            total_cases=len(results),
            evaluated_cases=0,
            skipped_no_gold_cases=skipped,
        )

    mean_hit = sum(r.hit_rate_at_k or 0.0 for r in evaluated) / len(evaluated)
    mean_mrr = sum(r.mrr or 0.0 for r in evaluated) / len(evaluated)
    return RetrievalSummaryMetrics(
        k=k,
        total_cases=len(results),
        evaluated_cases=len(evaluated),
        skipped_no_gold_cases=skipped,
        mean_hit_rate_at_k=round(mean_hit, 4),
        mean_mrr=round(mean_mrr, 4),
    )
