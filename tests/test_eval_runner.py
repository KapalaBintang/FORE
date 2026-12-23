from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import respx

from app.db.chunk_store import InMemoryChunkStore
from app.db.llm_store import InMemoryLLMStore
from app.db.repository import InMemoryIngestionStore
from app.ingestion.models import ChangelogSection, CompareResult, IngestedCase, Release, SyncState
from app.llm.openrouter import OpenRouterClient
from app.report.schema import Finding, LLMReportDraft
from app.retrieval.chunker import FixedSizeChunker
from app.retrieval.embedder import HashEmbedder
from app.retrieval.indexer import IndexService
from app.retrieval.vector import VectorRetriever
from evals.report_metrics import (
    BatchedCitationCheckResult,
    BatchedFindingMatchResult,
    CitationVerdict,
    GoldMatchDecision,
    ReportedFindingDecision,
)
from evals.runner import (
    format_report_table,
    format_retrieval_table,
    make_default_case_loader,
    run_report_eval,
    run_retrieval_eval,
)
from evals.schema import load_eval_cases

CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"


def _seed_example_cases() -> tuple[InMemoryIngestionStore, VectorRetriever]:
    now = datetime(2026, 2, 1, tzinfo=UTC)
    ing_store = InMemoryIngestionStore()
    cases_data: list[IngestedCase] = [
        IngestedCase(
            sync_state=SyncState(
                package="example-pkg",
                from_version="1.0.0",
                to_version="2.0.0",
                version_window="1.0.0..2.0.0",
                from_tag="v1.0.0",
                to_tag="v2.0.0",
                status="complete",
                synced_at=now,
            ),
            releases=[
                Release(
                    package="example-pkg",
                    version_window="1.0.0..2.0.0",
                    tag_name="v2.0.0",
                    body="Dropped Python 3.8 support.",
                    url="https://github.com/example-org/example-pkg/releases/tag/v2.0.0",
                    published_at=now,
                )
            ],
            changelog_sections=[
                ChangelogSection(
                    package="example-pkg",
                    version_window="1.0.0..2.0.0",
                    source_path="CHANGELOG.md",
                    heading="2.0.0",
                    version="2.0.0",
                    body="Removed deprecated LegacyClient class.",
                    url="https://github.com/example-org/example-pkg/blob/v2.0.0/CHANGELOG.md",
                )
            ],
            compare_result=CompareResult(
                package="example-pkg",
                version_window="1.0.0..2.0.0",
                base_tag="v1.0.0",
                head_tag="v2.0.0",
                url="https://github.com/example-org/example-pkg/compare/v1.0.0...v2.0.0",
            ),
        ),
        IngestedCase(
            sync_state=SyncState(
                package="example-control",
                from_version="1.2.0",
                to_version="1.2.1",
                version_window="1.2.0..1.2.1",
                from_tag="v1.2.0",
                to_tag="v1.2.1",
                status="complete",
                synced_at=now,
            ),
            releases=[
                Release(
                    package="example-control",
                    version_window="1.2.0..1.2.1",
                    tag_name="v1.2.1",
                    body="Minor internal bugfix.",
                    url="https://github.com/example-org/example-control/releases/tag/v1.2.1",
                    published_at=now,
                )
            ],
            changelog_sections=[
                ChangelogSection(
                    package="example-control",
                    version_window="1.2.0..1.2.1",
                    source_path="CHANGELOG.md",
                    heading="1.2.1",
                    version="1.2.1",
                    body="Fixed minor typo.",
                    url="https://github.com/example-org/example-control/blob/v1.2.1/CHANGELOG.md",
                )
            ],
            compare_result=CompareResult(
                package="example-control",
                version_window="1.2.0..1.2.1",
                base_tag="v1.2.0",
                head_tag="v1.2.1",
                url="https://github.com/example-org/example-control/compare/v1.2.0...v1.2.1",
            ),
        ),
        IngestedCase(
            sync_state=SyncState(
                package="example-sparse",
                from_version="0.4.0",
                to_version="0.5.0",
                version_window="0.4.0..0.5.0",
                status="unmapped_tags",
                synced_at=now,
            ),
        ),
    ]

    for case in cases_data:
        ing_store.upsert_sync_state(case.sync_state)
        ing_store.upsert_releases(case.releases)
        ing_store.upsert_changelog_sections(case.changelog_sections)
        if case.compare_result is not None:
            ing_store.upsert_compare_result(case.compare_result)

    chunk_store = InMemoryChunkStore()
    embedder = HashEmbedder(model_name="test/eval-16", dimension=16)
    IndexService(
        chunker=FixedSizeChunker(chunk_size=300, chunk_overlap=50),
        embedder=embedder,
        chunk_store=chunk_store,
    ).index_cases(cases_data)
    retriever = VectorRetriever(embedder=embedder, store=chunk_store)
    return ing_store, retriever


def _openai_json(payload_text: str) -> dict[str, Any]:
    return {
        "id": "chatcmpl-eval",
        "object": "chat.completion",
        "created": 1700000000,
        "model": "demo/model:free",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": payload_text},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 50, "completion_tokens": 25, "total_tokens": 75},
    }


def test_retrieval_runner_executes_on_examples_jsonl_and_writes_json(tmp_path: Path) -> None:
    _, retriever = _seed_example_cases()
    cases = load_eval_cases(Path("evals/datasets/examples.jsonl"))
    out_file = tmp_path / "retrieval.json"

    output, path = run_retrieval_eval(
        cases,
        retriever,
        dataset_label="evals/datasets/examples.jsonl",
        k=5,
        out_path=out_file,
    )

    assert path == out_file
    assert out_file.is_file()
    assert output.summary.total_cases == 3
    assert output.summary.evaluated_cases == 1
    assert output.summary.skipped_no_gold_cases == 2
    assert output.summary.mean_hit_rate_at_k == 1.0
    table = format_retrieval_table(output)
    assert "EXAMPLE-01-major" in table


@respx.mock
def test_report_runner_limit_and_cache_resume(tmp_path: Path) -> None:
    ing_store, retriever = _seed_example_cases()
    cases = load_eval_cases(Path("evals/datasets/examples.jsonl"))

    draft_major = LLMReportDraft(
        verdict="high",
        summary="Removed LegacyClient and dropped Python 3.8.",
        findings=[
            Finding(
                id="F1",
                category="api_removed",
                severity="high",
                description="Removed LegacyClient.",
                evidence=["https://github.com/example-org/example-pkg/blob/v2.0.0/CHANGELOG.md"],
            )
        ],
    )
    match_major = BatchedFindingMatchResult(
        gold_matches=[
            GoldMatchDecision(
                gold_index=0,
                matched=True,
                matched_finding_id="F1",
                justification="Matched LegacyClient removal.",
            ),
            GoldMatchDecision(
                gold_index=1,
                matched=False,
                matched_finding_id=None,
                justification="Python 3.8 drop not listed as a finding.",
            ),
        ],
        reported_matches=[
            ReportedFindingDecision(
                finding_id="F1",
                matched=True,
                matched_gold_index=0,
                justification="Matches gold 0.",
            )
        ],
    )
    cite_major = BatchedCitationCheckResult(
        results=[
            CitationVerdict(
                finding_id="F1",
                supported=True,
                justification="Supported by changelog.",
            )
        ]
    )
    draft_control = LLMReportDraft(verdict="low", summary="Patch bugfix only.", findings=[])
    draft_sparse = LLMReportDraft(verdict="low", summary="Looks okay.", findings=[])

    # Run 1 (--limit 1): 3 live HTTP calls (report + finding match + citation check).
    # Run 2 (--limit 3): case 1 is served from cache (0 HTTP calls), cases 2 & 3 use 1 call each
    # (0 judge calls because both have 0 findings and 0 gold findings) -> total 5 HTTP calls!
    route = respx.post(CHAT_URL).mock(
        side_effect=[
            httpx.Response(200, json=_openai_json(draft_major.model_dump_json())),
            httpx.Response(200, json=_openai_json(match_major.model_dump_json())),
            httpx.Response(200, json=_openai_json(cite_major.model_dump_json())),
            httpx.Response(200, json=_openai_json(draft_control.model_dump_json())),
            httpx.Response(200, json=_openai_json(draft_sparse.model_dump_json())),
        ]
    )

    llm_store = InMemoryLLMStore()
    loader = make_default_case_loader(ing_store)

    with httpx.Client(verify=False) as http_client:
        llm = OpenRouterClient(
            api_key="sk-or-test",
            model="demo/model:free",
            store=llm_store,
            daily_quota=50,
            cache_mode="readwrite",
            http_client=http_client,
        )
        run1, _ = run_report_eval(
            cases,
            dataset_label="evals/datasets/examples.jsonl",
            case_loader=loader,
            llm=llm,
            mode="baseline-b",
            retriever=retriever,
            limit=1,
            out_path=tmp_path / "run1.json",
        )
        assert run1.summary.total_cases == 1
        assert route.call_count == 3

        run2, _ = run_report_eval(
            cases,
            dataset_label="evals/datasets/examples.jsonl",
            case_loader=loader,
            llm=llm,
            mode="baseline-b",
            retriever=retriever,
            limit=3,
            out_path=tmp_path / "run2.json",
        )

    assert route.call_count == 5
    assert run2.summary.total_cases == 3
    assert run2.summary.control_pass_count == 1
    assert run2.summary.coverage_honest_count == 1
    assert run2.cases[2].actual_verdict == "unknown"
    assert run2.summary.mean_groundedness_rate == 1.0
    table = format_report_table(run2)
    assert "EXAMPLE-03-low-coverage" in table
    assert "Groundedness:" in table


@respx.mock
def test_report_runner_stops_gracefully_on_quota_exceeded(tmp_path: Path) -> None:
    ing_store, retriever = _seed_example_cases()
    cases = load_eval_cases(Path("evals/datasets/examples.jsonl"))

    draft_major = LLMReportDraft(verdict="high", summary="Major upgrade.", findings=[])
    respx.post(CHAT_URL).mock(
        return_value=httpx.Response(200, json=_openai_json(draft_major.model_dump_json()))
    )

    llm_store = InMemoryLLMStore()
    with httpx.Client(verify=False) as http_client:
        # Daily quota = 1 allows only case 1's report call, then raises QuotaExceeded on case 2.
        llm = OpenRouterClient(
            api_key="sk-or-test",
            model="demo/model:free",
            store=llm_store,
            daily_quota=1,
            cache_mode="readwrite",
            http_client=http_client,
        )
        output, out_path = run_report_eval(
            cases,
            dataset_label="evals/datasets/examples.jsonl",
            case_loader=make_default_case_loader(ing_store),
            llm=llm,
            mode="baseline-a",
            out_path=tmp_path / "partial.json",
        )

    assert out_path.is_file()
    assert output.stopped_reason == "quota_exceeded"
    assert output.summary.total_cases == 1
