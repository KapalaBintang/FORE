from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from app import __version__
from app import cli as cli_module
from app.agent.context import DryRunPlan
from app.cli import app
from app.db.repository import InMemoryIngestionStore
from app.ingestion.exceptions import PackageNotFoundError
from app.ingestion.models import RepoRef, SyncState, TagMatch
from app.ingestion.sync import SyncSummary
from app.llm.base import ChatMessage, LLMResponse, LLMUsage
from app.llm.exceptions import QuotaExceeded
from app.report.schema import Coverage, Finding, UpgradeReport
from app.retrieval.exceptions import EmbeddingModelMismatchError
from app.retrieval.indexer import IndexSummary
from evals.experiments.config import load_experiment_configs
from evals.experiments.runner import (
    DEFAULT_EXPERIMENTS_DIR,
    ExperimentComparisonReport,
    ExperimentIndexInfo,
    ExperimentRunResult,
    LatencyStats,
)
from evals.retrieval_metrics import RetrievalCaseMetrics, RetrievalSummaryMetrics
from evals.runner import RetrievalEvalOutput

runner = CliRunner()


def test_help_lists_commands() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "repo-analyst" in result.stdout
    assert "version" in result.stdout
    assert "ingest" in result.stdout
    assert "snapshot" in result.stdout
    assert "llm-check" in result.stdout
    assert "index" in result.stdout
    assert "check" in result.stdout
    assert "eval" in result.stdout
    assert "experiments" in result.stdout
    assert "mcp" in result.stdout


def test_version_command_outputs_version() -> None:
    result = runner.invoke(app, ["version"])
    assert result.exit_code == 0
    assert result.stdout.strip() == f"repo-analyst {__version__}"


def test_ingest_command_prints_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_execute(*_args: object, **_kwargs: object) -> SyncSummary:
        return SyncSummary(
            package="httpx",
            from_version="0.27.0",
            to_version="0.28.0",
            version_window="0.27.0..0.28.0",
            repo=RepoRef(
                owner="encode",
                name="httpx",
                source="project_urls",
                url="https://github.com/encode/httpx",
            ),
            from_tag=TagMatch(
                version="0.27.0",
                tag="0.27.0",
                matched=True,
                confidence="high",
                strategy="exact",
            ),
            to_tag=TagMatch(
                version="0.28.0",
                tag="0.28.0",
                matched=True,
                confidence="high",
                strategy="exact",
            ),
            status="complete",
            releases_count=1,
            changelog_sections_count=1,
            commits_count=5,
            files_count=3,
            prs_count=2,
            issues_count=1,
            not_modified_hits=0,
        )

    monkeypatch.setattr(cli_module, "_execute_ingest", fake_execute)
    result = runner.invoke(app, ["ingest", "httpx", "--from", "0.27.0", "--to", "0.28.0"])
    assert result.exit_code == 0
    assert "Ingested httpx 0.27.0..0.28.0 (encode/httpx) [complete]" in result.stdout
    assert "2 PRs, 1 issues" in result.stdout


def test_ingest_command_handles_ingestion_error(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_execute(*_args: object, **_kwargs: object) -> SyncSummary:
        raise PackageNotFoundError("Package 'missing' was not found on PyPI.")

    monkeypatch.setattr(cli_module, "_execute_ingest", fake_execute)
    result = runner.invoke(app, ["ingest", "missing", "--from", "1.0.0", "--to", "2.0.0"])
    assert result.exit_code == 1
    assert "Package 'missing' was not found on PyPI." in result.output


def test_snapshot_command_writes_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    store = InMemoryIngestionStore()
    store.upsert_sync_state(
        SyncState(
            package="demo",
            from_version="1.0.0",
            to_version="2.0.0",
            version_window="1.0.0..2.0.0",
            status="complete",
            synced_at=datetime(2026, 2, 1, tzinfo=UTC),
        )
    )
    monkeypatch.setattr(cli_module, "PostgresIngestionStore", lambda _url: store)

    out_dir = tmp_path / "snap"
    result = runner.invoke(
        app,
        ["snapshot", "demo", "--from", "1.0.0", "--to", "2.0.0", "--out", str(out_dir)],
    )
    assert result.exit_code == 0
    assert "Snapshot written to" in result.stdout
    written = list(out_dir.glob("*.jsonl"))
    assert len(written) == 1


def test_llm_check_command_prints_model_tokens_and_quota(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_llm_check(_settings: object) -> tuple[LLMResponse, int]:
        return (
            LLMResponse(
                text="OK",
                usage=LLMUsage(prompt_tokens=9, completion_tokens=2),
                model="demo/model:free",
                latency=0.35,
                cache_hit=False,
            ),
            49,
        )

    monkeypatch.setattr(cli_module, "_execute_llm_check", fake_llm_check)
    result = runner.invoke(app, ["llm-check"])
    assert result.exit_code == 0
    assert "Model: demo/model:free" in result.stdout
    assert "Tokens: prompt=9, completion=2, total=11" in result.stdout
    assert "Remaining local quota: 49/50" in result.stdout


def test_llm_check_command_handles_quota_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_llm_check(_settings: object) -> tuple[LLMResponse, int]:
        raise QuotaExceeded("Daily LLM quota exceeded (50/50).")

    monkeypatch.setattr(cli_module, "_execute_llm_check", fake_llm_check)
    result = runner.invoke(app, ["llm-check"])
    assert result.exit_code == 1
    assert "Daily LLM quota exceeded" in result.output


def test_index_command_prints_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_index(*_args: object, **_kwargs: object) -> IndexSummary:
        return IndexSummary(
            cases_indexed=1,
            documents_count=5,
            chunks_count=12,
            embedding_model="BAAI/bge-small-en-v1.5",
            embedding_dim=384,
            chunker_name="fixed_600_100",
        )

    monkeypatch.setattr(cli_module, "_execute_index", fake_index)
    result = runner.invoke(app, ["index"])
    assert result.exit_code == 0
    assert "Indexed 12 chunks from 5 documents across 1 case(s)" in result.stdout
    assert "BAAI/bge-small-en-v1.5 (dim=384)" in result.stdout


def test_index_command_handles_model_mismatch_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_index(*_args: object, **_kwargs: object) -> IndexSummary:
        raise EmbeddingModelMismatchError("Index model mismatch. Pass --rebuild.")

    monkeypatch.setattr(cli_module, "_execute_index", fake_index)
    result = runner.invoke(app, ["index"])
    assert result.exit_code == 1
    assert "Index model mismatch" in result.output


def test_check_command_dry_run_prints_tokens_and_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_check(*_args: object, **_kwargs: object) -> DryRunPlan:
        return DryRunPlan(
            mode="baseline-a",
            package="httpx",
            from_version="0.27.0",
            to_version="0.28.0",
            prompt_tokens_estimate=1420,
            context_budget=6000,
            truncated=True,
            truncation_notes=["Dropped 2 blocks"],
            estimated_llm_requests=1,
            sources_found=["mapped_tags", "releases", "changelog"],
            sources_missing=["compare"],
            messages=[ChatMessage(role="user", content="hi")],
        )

    monkeypatch.setattr(cli_module, "_execute_check", fake_check)
    result = runner.invoke(
        app,
        [
            "check",
            "httpx",
            "--from",
            "0.27.0",
            "--to",
            "0.28.0",
            "--mode",
            "baseline-a",
            "--dry-run",
        ],
    )
    assert result.exit_code == 0
    assert "1420 tokens" in result.stdout
    assert "Planned LLM requests: 1" in result.stdout
    assert "Dropped 2 blocks" in result.stdout


def test_check_command_prints_markdown_and_writes_json(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    def fake_check(*_args: object, **_kwargs: object) -> UpgradeReport:
        return UpgradeReport(
            package="httpx",
            from_version="0.27.0",
            to_version="0.28.0",
            mode="baseline-b",
            verdict="high",
            summary="Removed proxies parameter.",
            findings=[
                Finding(
                    id="F1",
                    category="signature_changed",
                    severity="high",
                    description="Client proxies removed.",
                    evidence=["https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md"],
                    confidence="high",
                )
            ],
            coverage=Coverage(sources_found=["mapped_tags", "releases", "changelog"]),
        )

    monkeypatch.setattr(cli_module, "_execute_check", fake_check)
    out_file = tmp_path / "report.json"
    result = runner.invoke(
        app,
        [
            "check",
            "httpx",
            "--from",
            "0.27.0",
            "--to",
            "0.28.0",
            "--mode",
            "baseline-b",
            "--out",
            str(out_file),
        ],
    )
    assert result.exit_code == 0
    assert "**Verdict:** `high`" in result.stdout
    assert out_file.is_file()
    restored = UpgradeReport.model_validate_json(out_file.read_text(encoding="utf-8"))
    assert restored.verdict == "high"
    assert len(restored.findings) == 1


def test_eval_command_prints_table_and_result_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    result_file = tmp_path / "retrieval.json"

    def fake_eval(*_args: object, **_kwargs: object) -> tuple[RetrievalEvalOutput, Path]:
        out = RetrievalEvalOutput(
            dataset="evals/datasets/examples.jsonl",
            run_at=datetime(2026, 3, 1, tzinfo=UTC),
            summary=RetrievalSummaryMetrics(
                k=5,
                total_cases=1,
                evaluated_cases=1,
                skipped_no_gold_cases=0,
                mean_hit_rate_at_k=1.0,
                mean_mrr=0.5,
            ),
            cases=[
                RetrievalCaseMetrics(
                    case_id="EXAMPLE-01-major",
                    package="example-pkg",
                    version_window="1.0.0..2.0.0",
                    category="major",
                    k=5,
                    gold_url_count=2,
                    retrieved_count=5,
                    first_hit_rank=2,
                    hit_rate_at_k=1.0,
                    mrr=0.5,
                )
            ],
        )
        return out, result_file

    monkeypatch.setattr(cli_module, "_execute_eval", fake_eval)
    result = runner.invoke(
        app,
        ["eval", "--suite", "retrieval", "--dataset", "evals/datasets/examples.jsonl"],
    )
    assert result.exit_code == 0
    assert "EXAMPLE-01-major" in result.stdout
    assert "Mean Hit@5: 1.000" in result.stdout
    assert str(result_file) in result.stdout


def test_experiments_command_reports_missing_dataset(tmp_path: Path) -> None:
    missing = tmp_path / "missing_cases.jsonl"
    result = runner.invoke(app, ["experiments", "--dataset", str(missing)])
    assert result.exit_code == 1
    assert "Evaluation dataset not found" in result.output


def test_experiments_command_prints_markdown_table(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cfg = load_experiment_configs(DEFAULT_EXPERIMENTS_DIR)[0]
    json_out = tmp_path / "experiments.json"
    md_out = tmp_path / "experiments.md"
    curated = tmp_path / "curated.md"

    def fake_run(
        *_args: object, **_kwargs: object
    ) -> tuple[ExperimentComparisonReport, Path, Path]:
        report = ExperimentComparisonReport(
            run_at=datetime(2026, 3, 1, tzinfo=UTC),
            dataset_path=str(tmp_path / "cases.jsonl"),
            dataset_size=2,
            results=[
                ExperimentRunResult(
                    name=cfg.name,
                    description=cfg.description,
                    index_name=cfg.index_name,
                    embedding_model=cfg.embedder.model_name,
                    config=cfg,
                    index_info=ExperimentIndexInfo(
                        index_name=cfg.index_name,
                        chunker_name="fixed_300_50",
                        chunks_count=12,
                        rebuilt=True,
                    ),
                    summary=RetrievalSummaryMetrics(
                        k=5,
                        total_cases=2,
                        evaluated_cases=2,
                        skipped_no_gold_cases=0,
                        mean_hit_rate_at_k=1.0,
                        mean_mrr=0.75,
                    ),
                    retrieval_latency=LatencyStats(p50_ms=8.5, p95_ms=11.2, mean_ms=9.0),
                )
            ],
        )
        return report, json_out, md_out

    monkeypatch.setattr(cli_module, "_execute_experiments", fake_run)
    result = runner.invoke(
        app,
        [
            "experiments",
            "--dataset",
            str(tmp_path / "cases.jsonl"),
            "--report-out",
            str(curated),
        ],
    )
    assert result.exit_code == 0
    assert "# Retrieval Experiment Comparison" in result.stdout
    assert "`fixed_vector`" in result.stdout
    assert str(json_out) in result.stdout
    assert str(md_out) in result.stdout
    assert str(curated) in result.stdout


def test_mcp_command_invokes_stdio_server(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    captured: dict[str, object] = {}

    def fake_mcp(settings: object, **kwargs: object) -> None:
        captured["settings"] = settings
        captured.update(kwargs)

    monkeypatch.setattr(cli_module, "_execute_mcp", fake_mcp)
    result = runner.invoke(
        app,
        [
            "mcp",
            "--data-source",
            "snapshot",
            "--snapshot-dir",
            str(tmp_path),
            "--retrieval-mode",
            "hybrid",
            "--max-response-tokens",
            "1500",
        ],
    )
    assert result.exit_code == 0
    assert captured["data_source"] == "snapshot"
    assert captured["snapshot_dir"] == tmp_path
    assert captured["retrieval_mode"] == "hybrid"
    assert captured["max_response_tokens"] == 1500


def test_check_command_agent_dry_run_makes_no_llm_call() -> None:
    result = runner.invoke(
        app,
        [
            "check",
            "httpx",
            "--from",
            "0.27.0",
            "--to",
            "0.28.0",
            "--max-llm-requests",
            "6",
            "--data-source",
            "snapshot",
            "--dry-run",
        ],
    )
    assert result.exit_code == 0
    assert "Dry run (agent): httpx 0.27.0 -> 0.28.0" in result.stdout
    assert "Data source: snapshot" in result.stdout
    assert "Max LLM requests budget: 6" in result.stdout
    assert "Planned sources: releases, changelog, compare, prs, issues" in result.stdout
    assert "classify:" in result.stdout


def test_check_max_tokens_env_and_cli_override(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.config import Settings

    # 1. Default stays unchanged at 24000.
    monkeypatch.delenv("AGENT_MAX_TOKENS", raising=False)
    monkeypatch.setattr(cli_module, "get_settings", lambda: Settings(_env_file=None))
    res_default = runner.invoke(
        app,
        [
            "check",
            "httpx",
            "--from",
            "0.27.0",
            "--to",
            "0.28.0",
            "--data-source",
            "snapshot",
            "--dry-run",
        ],
    )
    assert res_default.exit_code == 0
    assert "Max tokens budget: 24000" in res_default.stdout

    # 2. Env var AGENT_MAX_TOKENS overrides default.
    monkeypatch.setenv("AGENT_MAX_TOKENS", "40000")
    res_env = runner.invoke(
        app,
        [
            "check",
            "httpx",
            "--from",
            "0.27.0",
            "--to",
            "0.28.0",
            "--data-source",
            "snapshot",
            "--dry-run",
        ],
    )
    assert res_env.exit_code == 0
    assert "Max tokens budget: 40000" in res_env.stdout

    # 3. CLI flag --max-tokens overrides env var.
    res_cli = runner.invoke(
        app,
        [
            "check",
            "httpx",
            "--from",
            "0.27.0",
            "--to",
            "0.28.0",
            "--data-source",
            "snapshot",
            "--max-tokens",
            "60000",
            "--dry-run",
        ],
    )
    assert res_cli.exit_code == 0
    assert "Max tokens budget: 60000" in res_cli.stdout


def test_check_and_eval_time_and_token_budgets_env_and_cli(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from app.config import Settings

    # 1. check: default 120.0, env AGENT_MAX_WALL_SECONDS=240, CLI --max-wall-seconds 360.
    monkeypatch.delenv("AGENT_MAX_WALL_SECONDS", raising=False)
    monkeypatch.setattr(cli_module, "get_settings", lambda: Settings(_env_file=None))
    res_def = runner.invoke(
        app,
        [
            "check",
            "httpx",
            "--from",
            "0.27.0",
            "--to",
            "0.28.0",
            "--data-source",
            "snapshot",
            "--dry-run",
        ],
    )
    assert res_def.exit_code == 0
    assert "Max wall seconds budget: 120.0" in res_def.stdout

    monkeypatch.setenv("AGENT_MAX_WALL_SECONDS", "240")
    res_env = runner.invoke(
        app,
        [
            "check",
            "httpx",
            "--from",
            "0.27.0",
            "--to",
            "0.28.0",
            "--data-source",
            "snapshot",
            "--dry-run",
        ],
    )
    assert res_env.exit_code == 0
    assert "Max wall seconds budget: 240.0" in res_env.stdout

    res_cli = runner.invoke(
        app,
        [
            "check",
            "httpx",
            "--from",
            "0.27.0",
            "--to",
            "0.28.0",
            "--data-source",
            "snapshot",
            "--max-wall-seconds",
            "360",
            "--dry-run",
        ],
    )
    assert res_cli.exit_code == 0
    assert "Max wall seconds budget: 360.0" in res_cli.stdout

    # 2. eval --suite report forwards configured AGENT_MAX_TOKENS and AGENT_MAX_WALL_SECONDS
    #    (and CLI --max-tokens / --max-wall-seconds overrides) to _execute_eval.
    captured: dict[str, object] = {}

    def fake_eval(*_args: object, **kwargs: object) -> tuple[RetrievalEvalOutput, Path]:
        captured.update(kwargs)
        out = RetrievalEvalOutput(
            dataset="cases.jsonl",
            run_at=datetime(2026, 3, 1, tzinfo=UTC),
            summary=RetrievalSummaryMetrics(
                k=5,
                total_cases=0,
                evaluated_cases=0,
                skipped_no_gold_cases=0,
                mean_hit_rate_at_k=0.0,
                mean_mrr=0.0,
            ),
            cases=[],
        )
        return out, tmp_path / "out.json"

    monkeypatch.setattr(cli_module, "_execute_eval", fake_eval)
    monkeypatch.setenv("AGENT_MAX_TOKENS", "50000")
    monkeypatch.setenv("AGENT_MAX_WALL_SECONDS", "240")
    ds_file = tmp_path / "cases.jsonl"
    ds_file.write_text("", encoding="utf-8")

    ev_env = runner.invoke(
        app,
        ["eval", "--suite", "report", "--mode", "agent", "--dataset", str(ds_file)],
    )
    assert ev_env.exit_code == 0
    assert captured["max_tokens"] == 50000
    assert captured["max_wall_seconds"] == 240.0

    ev_cli = runner.invoke(
        app,
        [
            "eval",
            "--suite",
            "report",
            "--mode",
            "agent",
            "--dataset",
            str(ds_file),
            "--max-tokens",
            "75000",
            "--max-wall-seconds",
            "420",
        ],
    )
    assert ev_cli.exit_code == 0
    assert captured["max_tokens"] == 75000
    assert captured["max_wall_seconds"] == 420.0
