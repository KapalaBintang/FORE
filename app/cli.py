import asyncio
from pathlib import Path
from typing import Annotated, Any, Literal

import typer

from app import __version__
from app.config import Settings, get_settings
from app.extras import MissingExtraError, is_psycopg_operational_error, require_extra
from app.impact.models import ImpactScanError
from app.impact.scan import is_remote_scan_target, scan_impact
from app.ingestion.exceptions import IngestionError
from app.ingestion.github_client import GitHubClient
from app.ingestion.models import IngestedCase, SnapshotFileContent
from app.ingestion.pypi_client import PyPIClient
from app.ingestion.snapshot import (
    SnapshotFileCaps,
    export_snapshot_with_stats,
    fetch_changed_py_file_contents,
)
from app.ingestion.sync import SyncLimits, SyncService, SyncSummary
from app.llm.exceptions import LLMError
from app.report.render import render_report_markdown
from app.report.schema import UpgradeReport
from app.retrieval.exceptions import RetrievalError

DEFAULT_EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"
DEFAULT_THRESHOLDS_PATH = Path("evals/thresholds.yaml")
DEFAULT_DATASET_PATH = Path("evals/datasets/cases.jsonl")
DEFAULT_EXPERIMENTS_DIR = Path("evals/experiments")
DEFAULT_RESULTS_DIR = Path("evals/results")
DEFAULT_ADVERSARIAL_DATASET_PATH = Path("evals/adversarial/examples.jsonl")

DataSourceMode = Literal["db", "snapshot", "live"]
RetrievalMode = Literal["vector", "keyword", "hybrid"]
CheckpointerMode = Literal["none", "memory", "postgres"]
ReportMode = Literal["baseline-a", "baseline-b", "agent", "agent+signals", "skill"]
SplitFilter = Literal["dev", "test", "all"]
AdversarialCategory = Literal[
    "injection_release_notes",
    "injection_issue_pr",
    "ssrf_malicious_input",
    "prompt_leak",
    "malformed_tool_output",
]

_LAZY_ATTRS: dict[str, tuple[str, str, str, str, tuple[str, ...]]] = {
    "PostgresIngestionStore": (
        "app.db.repository",
        "PostgresIngestionStore",
        "db",
        "Postgres ingestion store",
        ("psycopg",),
    ),
    "PostgresLLMStore": (
        "app.db.llm_store",
        "PostgresLLMStore",
        "db",
        "Postgres LLM store",
        ("psycopg",),
    ),
    "PostgresChunkStore": (
        "app.db.chunk_store",
        "PostgresChunkStore",
        "db",
        "Postgres chunk store",
        ("psycopg",),
    ),
    "run_migrations": (
        "app.db.migrations",
        "run_migrations",
        "db",
        "Database migrations",
        ("psycopg",),
    ),
    "OpenRouterClient": (
        "app.llm.openrouter",
        "OpenRouterClient",
        "agent",
        "OpenRouter LLM client",
        ("langchain_openai", "langchain_core", "openai"),
    ),
    "open_checkpointer": (
        "app.agent.checkpointer",
        "open_checkpointer",
        "agent",
        "Agent checkpointer",
        ("langgraph", "psycopg", "psycopg_pool"),
    ),
}


def _get_lazy(name: str) -> Any:
    if name in globals():
        return globals()[name]
    mod_path, attr_name, extra, feature, roots = _LAZY_ATTRS[name]
    mod = require_extra(mod_path, extra, feature=feature, expected_missing_roots=roots)
    return getattr(mod, attr_name)


def __getattr__(name: str) -> Any:
    if name in _LAZY_ATTRS:
        return _get_lazy(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _require_evals_module(mod_path: str) -> Any:
    return require_extra(
        mod_path,
        "eval",
        feature="Evaluation suite (run from a repository checkout)",
        expected_missing_roots=("evals", "yaml"),
    )


def _handle_cli_error(exc: Exception, handled_types: tuple[type[BaseException], ...]) -> None:
    if not isinstance(
        exc, (*handled_types, MissingExtraError)
    ) and not is_psycopg_operational_error(exc):
        raise exc
    typer.secho(f"Error: {exc}", fg=typer.colors.RED, err=True)
    raise typer.Exit(code=1) from exc


app = typer.Typer(
    name="repo-analyst",
    help="Produce cited upgrade risk reports for Python packages.",
    no_args_is_help=True,
)


@app.callback()
def main() -> None:
    """Upgrade Risk Analyst CLI."""


@app.command()
def version() -> None:
    """Print the installed repo-analyst version."""
    typer.echo(f"repo-analyst {__version__}")


async def _execute_quickcheck(
    settings: Settings,
    *,
    package: str,
    from_version: str,
    to_version: str,
    repo_override: str | None,
    max_requests: int | None,
    max_files: int | None,
    use_cache: bool = True,
) -> Any:
    from app.quickcheck import QuickcheckLimits, default_quickcheck_limits, run_quickcheck

    token = settings.github_token.get_secret_value() if settings.github_token else None
    defaults = default_quickcheck_limits(has_github_token=bool(token and token.strip()))
    limits = QuickcheckLimits(
        max_github_requests=max_requests
        if max_requests is not None
        else defaults.max_github_requests,
        max_files=max_files if max_files is not None else defaults.max_files,
        max_bytes_per_file=settings.snapshot_max_bytes_per_file,
        max_total_bytes=settings.snapshot_max_total_bytes,
    )
    return await run_quickcheck(
        package,
        from_version,
        to_version,
        repo_override=repo_override,
        github_token=token,
        limits=limits,
        use_cache=use_cache,
        python_versions=settings.python_versions,
    )


@app.command()
def quickcheck(
    package: Annotated[str, typer.Argument(help="PyPI package name.")],
    from_version: Annotated[str, typer.Argument(help="Current installed version.")],
    to_version: Annotated[str, typer.Argument(help="Target version to upgrade to.")],
    repo: Annotated[
        str | None,
        typer.Option("--repo", help="Optional GitHub repository override (owner/name)."),
    ] = None,
    output_format: Annotated[
        Literal["text", "markdown", "json"],
        typer.Option("--format", help="Output format: text (default), markdown, or json."),
    ] = "text",
    max_requests: Annotated[
        int | None,
        typer.Option(
            "--max-requests",
            min=1,
            help="Maximum GitHub API requests (defaults to 30 anonymous / 100 with GITHUB_TOKEN).",
        ),
    ] = None,
    max_files: Annotated[
        int | None,
        typer.Option(
            "--max-files",
            min=1,
            help="Maximum changed public .py files (defaults to 15 anonymous / 30 with token).",
        ),
    ] = None,
    no_cache: Annotated[
        bool,
        typer.Option(
            "--no-cache", help="Disable local disk cache for fetched public GitHub files."
        ),
    ] = False,
) -> None:
    """Check deterministic PyPI + AST upgrade risks with no database, LLM, or API key."""
    from app.quickcheck import render_quickcheck_markdown, render_quickcheck_text

    settings = get_settings()
    try:
        result = asyncio.run(
            _execute_quickcheck(
                settings,
                package=package,
                from_version=from_version,
                to_version=to_version,
                repo_override=repo,
                max_requests=max_requests,
                max_files=max_files,
                use_cache=not no_cache,
            )
        )
    except Exception as exc:
        _handle_cli_error(exc, (IngestionError, ValueError))

    if output_format == "json":
        typer.echo(result.report.model_dump_json(indent=2))
    elif output_format == "markdown":
        typer.echo(render_quickcheck_markdown(result))
    else:
        typer.echo(render_quickcheck_text(result))


async def _execute_scan(
    settings: Settings,
    *,
    project_path: Path,
    to_specs: list[str],
    requirements_file: Path | None,
    max_packages: int,
    max_requests: int | None,
    max_files: int | None,
    use_cache: bool,
) -> Any:
    from app.quickcheck import QuickcheckLimits, default_quickcheck_limits
    from app.scan import run_project_scan

    token = settings.github_token.get_secret_value() if settings.github_token else None
    defaults = default_quickcheck_limits(has_github_token=bool(token and token.strip()))
    limits = QuickcheckLimits(
        max_github_requests=max_requests
        if max_requests is not None
        else defaults.max_github_requests,
        max_files=max_files if max_files is not None else defaults.max_files,
        max_bytes_per_file=settings.snapshot_max_bytes_per_file,
        max_total_bytes=settings.snapshot_max_total_bytes,
    )
    return await run_project_scan(
        project_path,
        to_specs=to_specs,
        requirements_file=requirements_file,
        max_packages=max_packages,
        github_token=token,
        limits=limits,
        use_cache=use_cache,
        python_versions=settings.python_versions,
    )


@app.command()
def scan(
    path: Annotated[
        Path,
        typer.Argument(help="Local project directory containing Python source files."),
    ] = Path("."),
    to: Annotated[
        list[str] | None,
        typer.Option(
            "--to",
            help="Target PACKAGE==VERSION to check against pinned FROM (repeatable).",
        ),
    ] = None,
    requirements: Annotated[
        Path | None,
        typer.Option(
            "--requirements",
            help="Explicit requirements.txt or pyproject.toml file to read pinned FROM versions.",
        ),
    ] = None,
    max_packages: Annotated[
        int,
        typer.Option("--max-packages", min=1, help="Maximum number of packages to check per run."),
    ] = 5,
    max_requests: Annotated[
        int | None,
        typer.Option(
            "--max-requests",
            min=1,
            help="Maximum GitHub API requests per package (default 30 anonymous / 100 with token).",
        ),
    ] = None,
    max_files: Annotated[
        int | None,
        typer.Option(
            "--max-files",
            min=1,
            help="Maximum changed public .py files per package (default 15 / 30 with token).",
        ),
    ] = None,
    output_format: Annotated[
        Literal["text", "markdown", "json"],
        typer.Option("--format", help="Output format: text (default), markdown, or json."),
    ] = "text",
    no_cache: Annotated[
        bool,
        typer.Option(
            "--no-cache", help="Disable local disk cache for fetched public GitHub files."
        ),
    ] = False,
) -> None:
    """Scan a local Python project for upgrade risks (source code never leaves the machine)."""
    from app.scan import render_scan_markdown, render_scan_text

    settings = get_settings()
    try:
        result = asyncio.run(
            _execute_scan(
                settings,
                project_path=path,
                to_specs=list(to or []),
                requirements_file=requirements,
                max_packages=max_packages,
                max_requests=max_requests,
                max_files=max_files,
                use_cache=not no_cache,
            )
        )
    except Exception as exc:
        _handle_cli_error(exc, (IngestionError, ImpactScanError, ValueError))

    if output_format == "json":
        typer.echo(result.model_dump_json(indent=2))
    elif output_format == "markdown":
        typer.echo(render_scan_markdown(result))
    else:
        typer.echo(render_scan_text(result))


async def _execute_ingest(
    settings: Settings,
    package: str,
    from_version: str,
    to_version: str,
    *,
    repo_override: str | None,
    limits: SyncLimits,
) -> SyncSummary:
    _get_lazy("run_migrations")(settings.database_url)
    store = _get_lazy("PostgresIngestionStore")(settings.database_url)
    token = settings.github_token.get_secret_value() if settings.github_token else None

    async with PyPIClient() as pypi, GitHubClient(token=token) as github:
        service = SyncService(pypi=pypi, github=github, store=store, limits=limits)
        return await service.sync(
            package,
            from_version,
            to_version,
            repo_override=repo_override,
        )


@app.command()
def ingest(
    package: Annotated[str, typer.Argument(help="PyPI package name.")],
    from_version: Annotated[str, typer.Option("--from", help="Current installed version.")],
    to_version: Annotated[str, typer.Option("--to", help="Target version to upgrade to.")],
    repo: Annotated[
        str | None,
        typer.Option("--repo", help="Manual GitHub repository override (owner/name)."),
    ] = None,
    max_commits: Annotated[
        int, typer.Option("--max-commits", min=1, help="Max commits to store.")
    ] = 250,
    max_prs: Annotated[
        int, typer.Option("--max-prs", min=1, help="Max merged PRs to store.")
    ] = 200,
    max_issues: Annotated[
        int, typer.Option("--max-issues", min=1, help="Max post-release issues to store.")
    ] = 200,
) -> None:
    """Ingest PyPI and GitHub upgrade evidence for a package version window."""
    settings = get_settings()
    limits = SyncLimits(max_commits=max_commits, max_prs=max_prs, max_issues=max_issues)

    try:
        summary = asyncio.run(
            _execute_ingest(
                settings,
                package,
                from_version,
                to_version,
                repo_override=repo,
                limits=limits,
            )
        )
    except Exception as exc:
        _handle_cli_error(exc, (IngestionError,))

    repo_label = summary.repo.full_name if summary.repo else "unresolved"
    typer.echo(
        f"Ingested {summary.package} {summary.version_window} ({repo_label}) [{summary.status}]"
    )
    typer.echo(
        f"Tags: from={summary.from_tag.tag or 'UNMATCHED'} ({summary.from_tag.confidence}), "
        f"to={summary.to_tag.tag or 'UNMATCHED'} ({summary.to_tag.confidence})"
    )
    typer.echo(
        f"Stored: {summary.releases_count} releases, "
        f"{summary.changelog_sections_count} changelog sections, "
        f"{summary.commits_count} commits, {summary.files_count} files, "
        f"{summary.prs_count} PRs, {summary.issues_count} issues "
        f"(304 hits: {summary.not_modified_hits})"
    )
    for note in summary.notes:
        typer.echo(f"Note: {note}")


@app.command()
def snapshot(
    package: Annotated[str, typer.Argument(help="PyPI package name.")],
    from_version: Annotated[str, typer.Option("--from", help="Current installed version.")],
    to_version: Annotated[str, typer.Option("--to", help="Target version.")],
    out: Annotated[
        Path,
        typer.Option("--out", help="Output directory for the dated JSONL snapshot."),
    ],
    include_files: Annotated[
        bool,
        typer.Option(
            "--include-files",
            help="Fetch bounded changed public .py files at both tags for AST API diff.",
        ),
    ] = False,
    max_files: Annotated[
        int | None,
        typer.Option(
            "--max-files",
            min=1,
            help="Max changed .py files to capture (defaults to SNAPSHOT_MAX_FILES).",
        ),
    ] = None,
    max_bytes_per_file: Annotated[
        int | None,
        typer.Option(
            "--max-bytes-per-file",
            min=1024,
            help="Max bytes per file side (defaults to SNAPSHOT_MAX_BYTES_PER_FILE).",
        ),
    ] = None,
    max_total_bytes: Annotated[
        int | None,
        typer.Option(
            "--max-total-bytes",
            min=1024,
            help="Max total file-content bytes (defaults to SNAPSHOT_MAX_TOTAL_BYTES).",
        ),
    ] = None,
) -> None:
    """Export an ingested package upgrade window to a frozen dated JSONL snapshot."""
    settings = get_settings()
    caps = SnapshotFileCaps(
        max_files=max_files if max_files is not None else settings.snapshot_max_files,
        max_bytes_per_file=(
            max_bytes_per_file
            if max_bytes_per_file is not None
            else settings.snapshot_max_bytes_per_file
        ),
        max_total_bytes=(
            max_total_bytes if max_total_bytes is not None else settings.snapshot_max_total_bytes
        ),
    )
    try:
        store = _get_lazy("PostgresIngestionStore")(settings.database_url)
        file_contents = None
        if include_files:
            loaded = store.load_case_data(package, f"{from_version}..{to_version}")
            if loaded is None:
                raise IngestionError(
                    f"No ingested data found for {package!r} ({from_version}..{to_version})."
                )
            token = settings.github_token.get_secret_value() if settings.github_token else None

            async def _fetch() -> list[SnapshotFileContent]:
                async with GitHubClient(token=token) as github:
                    items, _, _ = await fetch_changed_py_file_contents(loaded, github, caps=caps)
                    return items

            file_contents = asyncio.run(_fetch())

        stats = export_snapshot_with_stats(
            store,
            package,
            from_version,
            to_version,
            out,
            file_contents=file_contents,
            caps=caps,
        )
    except Exception as exc:
        _handle_cli_error(exc, (IngestionError,))

    typer.echo(f"Snapshot written to {stats.path} (schema_version={stats.schema_version})")
    typer.echo(
        f"Size report: total={stats.total_bytes} bytes, "
        f"file_contents={stats.file_contents_bytes} bytes "
        f"({stats.files_captured} file(s) captured, {stats.files_skipped} skipped)"
    )
    if stats.note:
        typer.echo(f"Note: {stats.note}")


def _execute_llm_check(settings: Settings) -> tuple[Any, int]:
    client_cls = _get_lazy("OpenRouterClient")
    _get_lazy("run_migrations")(settings.database_url)
    store = _get_lazy("PostgresLLMStore")(settings.database_url)
    client = client_cls.from_settings(settings, store=store, cache_mode="off")
    response = client.chat([{"role": "user", "content": "Reply with OK."}])
    return response, client.remaining_quota()


@app.command(name="llm-check")
def llm_check() -> None:
    """Make one live check against the configured OpenRouter model."""
    settings = get_settings()
    try:
        response, remaining = _execute_llm_check(settings)
    except Exception as exc:
        _handle_cli_error(exc, (LLMError,))

    typer.echo(f"Model: {response.model}")
    typer.echo(
        f"Tokens: prompt={response.usage.prompt_tokens}, "
        f"completion={response.usage.completion_tokens}, "
        f"total={response.usage.total_tokens}"
    )
    typer.echo(f"Latency: {response.latency:.2f}s")
    typer.echo(f"Remaining local quota: {remaining}/{settings.llm_daily_quota}")
    typer.echo(f"Response: {response.text.strip()}")


def _execute_index(
    settings: Settings,
    *,
    snapshot_path: Path | None,
    package: str | None,
    from_version: str | None,
    to_version: str | None,
    model_name: str,
    chunk_size: int,
    chunk_overlap: int,
    batch_size: int,
    rebuild: bool,
) -> Any:
    from app.retrieval.chunker import FixedSizeChunker
    from app.retrieval.embedder import SentenceTransformerEmbedder
    from app.retrieval.indexer import IndexService, load_case_from_snapshot

    _get_lazy("run_migrations")(settings.database_url)
    cases = []
    if snapshot_path is not None:
        cases = [load_case_from_snapshot(snapshot_path)]
    else:
        ingestion_store = _get_lazy("PostgresIngestionStore")(settings.database_url)
        if from_version is not None or to_version is not None:
            if not (package and from_version and to_version):
                raise RetrievalError(
                    "Pass --package, --from, and --to together to index a single case."
                )
            loaded = ingestion_store.load_case_data(package, f"{from_version}..{to_version}")
            if loaded is None:
                raise RetrievalError(
                    f"No ingested data found for {package!r} ({from_version}..{to_version})."
                )
            cases = [loaded]
        else:
            for pkg, window in ingestion_store.list_cases(package=package):
                loaded = ingestion_store.load_case_data(pkg, window)
                if loaded is not None:
                    cases.append(loaded)

    chunker = FixedSizeChunker(chunk_size=chunk_size, chunk_overlap=chunk_overlap)
    embedder = SentenceTransformerEmbedder(model_name=model_name, batch_size=batch_size)
    chunk_store = _get_lazy("PostgresChunkStore")(settings.database_url)
    service = IndexService(chunker=chunker, embedder=embedder, chunk_store=chunk_store)
    return service.index_cases(cases, rebuild=rebuild)


@app.command()
def index(
    snapshot_path: Annotated[
        Path | None,
        typer.Option("--snapshot", help="Index directly from a frozen JSONL snapshot file."),
    ] = None,
    package: Annotated[
        str | None,
        typer.Option("--package", help="Filter ingested cases to a single package."),
    ] = None,
    from_version: Annotated[
        str | None,
        typer.Option("--from", help="Current version (requires --package and --to)."),
    ] = None,
    to_version: Annotated[
        str | None,
        typer.Option("--to", help="Target version (requires --package and --from)."),
    ] = None,
    model: Annotated[
        str,
        typer.Option("--model", help="Sentence-transformers embedding model name."),
    ] = DEFAULT_EMBEDDING_MODEL,
    chunk_size: Annotated[
        int | None,
        typer.Option(
            "--chunk-size", min=1, help="Fixed chunk size in tokens (defaults to config)."
        ),
    ] = None,
    chunk_overlap: Annotated[
        int | None,
        typer.Option(
            "--chunk-overlap",
            min=0,
            help="Token overlap between consecutive chunks (defaults to config).",
        ),
    ] = None,
    batch_size: Annotated[
        int,
        typer.Option("--batch-size", min=1, help="Embedding batch size."),
    ] = 32,
    rebuild: Annotated[
        bool,
        typer.Option("--rebuild", help="Clear existing chunks and rebuild the vector index."),
    ] = False,
) -> None:
    """Chunk and embed ingested evidence into the pgvector chunks index."""
    settings = get_settings()
    try:
        summary = _execute_index(
            settings,
            snapshot_path=snapshot_path,
            package=package,
            from_version=from_version,
            to_version=to_version,
            model_name=model,
            chunk_size=chunk_size if chunk_size is not None else settings.chunk_size,
            chunk_overlap=chunk_overlap if chunk_overlap is not None else settings.chunk_overlap,
            batch_size=batch_size,
            rebuild=rebuild,
        )
    except Exception as exc:
        _handle_cli_error(exc, (RetrievalError, IngestionError, ValueError))

    typer.echo(
        f"Indexed {summary.chunks_count} chunks from {summary.documents_count} documents "
        f"across {summary.cases_indexed} case(s)"
    )
    typer.echo(
        f"Index config: model={summary.embedding_model} (dim={summary.embedding_dim}), "
        f"chunker={summary.chunker_name}"
    )
    if summary.chunks_exceeding_max_length > 0:
        typer.secho(
            f"Warning: {summary.chunks_exceeding_max_length}/{summary.chunks_count} chunks "
            f"exceed embedder max_seq_length ({summary.embedder_max_seq_length}).",
            fg=typer.colors.YELLOW,
        )


def _load_case_for_check(
    settings: Settings,
    package: str,
    from_version: str,
    to_version: str,
    *,
    snapshot_path: Path | None,
) -> IngestedCase:
    if snapshot_path is not None:
        from app.retrieval.indexer import load_case_from_snapshot

        return load_case_from_snapshot(snapshot_path)
    _get_lazy("run_migrations")(settings.database_url)
    store = _get_lazy("PostgresIngestionStore")(settings.database_url)
    case = store.load_case_data(package, f"{from_version}..{to_version}")
    if case is None:
        raise IngestionError(
            f"No ingested data found for {package!r} ({from_version}..{to_version}). "
            f"Run 'repo-analyst ingest {package} --from {from_version} --to {to_version}' "
            "or pass --snapshot."
        )
    return case


def _execute_check(
    settings: Settings,
    *,
    package: str,
    from_version: str,
    to_version: str,
    mode: Literal["agent", "baseline-a", "baseline-b"],
    snapshot_path: Path | None,
    snapshot_dir: Path | None,
    data_source: DataSourceMode,
    top_k: int,
    context_budget: int,
    max_llm_requests: int,
    max_tokens: int = 24_000,
    max_wall_seconds: float = 120.0,
    embedding_model: str,
    thread_id: str | None,
    no_checkpointer: bool,
    signals_enabled: bool,
    dry_run: bool,
    scan: str | None = None,
) -> Any:
    if scan is not None and mode != "agent":
        raise ValueError("--scan is only supported in --mode agent.")

    if mode == "agent":
        graph_mod = require_extra(
            "app.agent.graph",
            "agent",
            feature="Agent report generation",
            expected_missing_roots=("langgraph", "langchain_openai", "langchain_core", "openai"),
        )
        from app.agent.checkpointer import run_async
        from app.agent.gateway import InProcessToolGateway
        from app.agent.state import AgentBudgets
        from app.agent.trace import NodeStreamEvent, format_stream_line
        from app.mcp_server.data_source import EvidenceDataSource
        from app.mcp_server.server import MCPServerContext
        from app.obs.tracing import create_tracer_from_settings

        budgets = AgentBudgets(
            max_llm_requests=max_llm_requests,
            max_tokens=max_tokens,
            max_wall_seconds=max_wall_seconds,
            context_token_budget=context_budget,
        )
        effective_source: DataSourceMode = "snapshot" if snapshot_path is not None else data_source
        if dry_run:
            return graph_mod.plan_agent_dry_run(
                package,
                from_version,
                to_version,
                data_source=effective_source,
                budgets=budgets,
            )

        effective_snap_dir = snapshot_dir or (
            snapshot_path.parent if snapshot_path is not None else settings.mcp_snapshot_dir
        )
        if effective_source == "db":
            _get_lazy("run_migrations")(settings.database_url)
        ds = EvidenceDataSource.from_settings(
            settings,
            mode_override=effective_source,
            snapshot_dir_override=effective_snap_dir,
        )
        gateway = InProcessToolGateway(
            MCPServerContext(data_source=ds, max_response_tokens=settings.mcp_max_response_tokens)
        )
        _get_lazy("run_migrations")(settings.database_url)
        llm_store = _get_lazy("PostgresLLMStore")(settings.database_url)
        llm = _get_lazy("OpenRouterClient").from_settings(settings, store=llm_store)

        cp_mode: CheckpointerMode = (
            "none" if no_checkpointer else ("postgres" if effective_source == "db" else "memory")
        )

        def _on_event(event: NodeStreamEvent) -> None:
            typer.echo(format_stream_line(event), err=True)

        async def _run_graph() -> UpgradeReport:
            tracer = create_tracer_from_settings(settings)
            async with _get_lazy("open_checkpointer")(
                mode=cp_mode,
                database_url=settings.database_url if cp_mode == "postgres" else None,
            ) as saver:
                final = await graph_mod.run_agent_graph(
                    gateway,
                    package=package,
                    from_version=from_version,
                    to_version=to_version,
                    llm=llm,
                    signals_enabled=signals_enabled,
                    budgets=budgets,
                    checkpointer=saver,
                    thread_id=thread_id,
                    on_node_event=_on_event,
                    tracer=tracer,
                )
            report = final.get("report")
            if report is None:
                raise RetrievalError("Agent graph completed without producing a report.")

            # Deterministic impact scan runs strictly AFTER findings exist so user source
            # never enters AgentState, checkpoints, LLM prompts, cache, or run_trace.
            if scan is not None:
                if is_remote_scan_target(scan):
                    token = (
                        settings.github_token.get_secret_value() if settings.github_token else None
                    )
                    async with GitHubClient(token=token) as github:
                        report.impact = await scan_impact(
                            scan,
                            package=package,
                            to_version=to_version,
                            findings=report.findings,
                            github=github,
                        )
                else:
                    report.impact = await scan_impact(
                        scan,
                        package=package,
                        to_version=to_version,
                        findings=report.findings,
                    )
            return report

        return run_async(_run_graph())

    case = _load_case_for_check(
        settings,
        package,
        from_version,
        to_version,
        snapshot_path=snapshot_path,
    )

    if mode == "baseline-a":
        from app.agent.baseline_a import plan_baseline_a, run_baseline_a

        if dry_run:
            return plan_baseline_a(case, context_token_budget=context_budget)
        _get_lazy("run_migrations")(settings.database_url)
        llm_store = _get_lazy("PostgresLLMStore")(settings.database_url)
        llm = _get_lazy("OpenRouterClient").from_settings(settings, store=llm_store)
        return run_baseline_a(case, llm, context_token_budget=context_budget)

    from app.agent.baseline_b import plan_baseline_b, run_baseline_b
    from app.retrieval.embedder import SentenceTransformerEmbedder
    from app.retrieval.vector import VectorRetriever

    _get_lazy("run_migrations")(settings.database_url)
    chunk_store = _get_lazy("PostgresChunkStore")(settings.database_url)
    embedder = SentenceTransformerEmbedder(model_name=embedding_model)
    retriever = VectorRetriever(embedder=embedder, store=chunk_store)
    if dry_run:
        return plan_baseline_b(
            case,
            retriever,
            top_k=top_k,
            context_token_budget=context_budget,
        )

    llm_store = _get_lazy("PostgresLLMStore")(settings.database_url)
    llm = _get_lazy("OpenRouterClient").from_settings(settings, store=llm_store)
    return run_baseline_b(
        case,
        retriever,
        llm,
        top_k=top_k,
        context_token_budget=context_budget,
    )


@app.command()
def check(
    package: Annotated[str, typer.Argument(help="PyPI package name.")],
    from_version: Annotated[str, typer.Option("--from", help="Current installed version.")],
    to_version: Annotated[str, typer.Option("--to", help="Target version.")],
    mode: Annotated[
        Literal["agent", "baseline-a", "baseline-b"],
        typer.Option("--mode", help="Analysis mode: agent (default), baseline-a, or baseline-b."),
    ] = "agent",
    snapshot_path: Annotated[
        Path | None,
        typer.Option("--snapshot", help="Load case from a frozen JSONL snapshot file."),
    ] = None,
    snapshot_dir: Annotated[
        Path | None,
        typer.Option("--snapshot-dir", help="Directory of frozen JSONL snapshots for agent mode."),
    ] = None,
    data_source: Annotated[
        DataSourceMode,
        typer.Option(
            "--data-source",
            help="Evidence source for agent mode: db (default), snapshot, or live.",
        ),
    ] = "db",
    out: Annotated[
        Path | None,
        typer.Option("--out", help="Path to write JSON report output."),
    ] = None,
    top_k: Annotated[
        int,
        typer.Option("--top-k", min=1, help="Number of chunks to retrieve in baseline-b."),
    ] = 12,
    context_budget: Annotated[
        int | None,
        typer.Option("--context-budget", min=500, help="Max conservative prompt token budget."),
    ] = None,
    max_llm_requests: Annotated[
        int,
        typer.Option("--max-llm-requests", min=1, help="Max LLM requests budget for agent mode."),
    ] = 8,
    max_tokens: Annotated[
        int | None,
        typer.Option(
            "--max-tokens",
            min=500,
            help="Max total LLM tokens budget for agent mode (defaults to AGENT_MAX_TOKENS).",
        ),
    ] = None,
    max_wall_seconds: Annotated[
        float | None,
        typer.Option(
            "--max-wall-seconds",
            min=1.0,
            help=(
                "Max wall-clock seconds budget for agent mode (defaults to AGENT_MAX_WALL_SECONDS)."
            ),
        ),
    ] = None,
    embedding_model: Annotated[
        str,
        typer.Option("--embedding-model", help="Embedding model name for baseline-b retrieval."),
    ] = DEFAULT_EMBEDDING_MODEL,
    thread_id: Annotated[
        str | None,
        typer.Option("--thread-id", help="Optional checkpoint thread_id for agent mode."),
    ] = None,
    no_checkpointer: Annotated[
        bool,
        typer.Option("--no-checkpointer", help="Disable LangGraph checkpointing for this run."),
    ] = False,
    no_signals: Annotated[
        bool,
        typer.Option(
            "--no-signals",
            help="Disable deterministic metadata and AST API diff signals in agent mode.",
        ),
    ] = False,
    scan: Annotated[
        str | None,
        typer.Option(
            "--scan",
            help=(
                "Local project/requirements path or public GitHub repo URL to scan for "
                "affected symbol usage (agent mode only; deterministic, zero LLM calls)."
            ),
        ),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help=(
                "Print plan / prompt token estimate and planned LLM requests "
                "without calling the LLM."
            ),
        ),
    ] = False,
) -> None:
    """Produce a cited upgrade risk report for a Python package version window."""
    settings = get_settings()
    budget = context_budget if context_budget is not None else settings.llm_context_token_budget
    token_budget = max_tokens if max_tokens is not None else settings.agent_max_tokens
    wall_budget = (
        max_wall_seconds if max_wall_seconds is not None else settings.agent_max_wall_seconds
    )

    try:
        result = _execute_check(
            settings,
            package=package,
            from_version=from_version,
            to_version=to_version,
            mode=mode,
            snapshot_path=snapshot_path,
            snapshot_dir=snapshot_dir,
            data_source=data_source,
            top_k=top_k,
            context_budget=budget,
            max_llm_requests=max_llm_requests,
            max_tokens=token_budget,
            max_wall_seconds=wall_budget,
            embedding_model=embedding_model,
            thread_id=thread_id,
            no_checkpointer=no_checkpointer,
            signals_enabled=settings.signals_enabled and not no_signals,
            dry_run=dry_run,
            scan=scan,
        )
    except Exception as exc:
        _handle_cli_error(
            exc, (LLMError, RetrievalError, IngestionError, ImpactScanError, ValueError)
        )

    if type(result).__name__ == "AgentDryRunPlan":
        typer.echo(
            f"Dry run (agent): {result.package} {result.from_version} -> {result.to_version}"
        )
        typer.echo(f"Data source: {result.data_source}")
        typer.echo(f"Context token budget: {result.context_budget}")
        typer.echo(f"Max LLM requests budget: {result.max_llm_requests}")
        typer.echo(f"Max tokens budget: {result.max_tokens}")
        typer.echo(f"Max wall seconds budget: {result.max_wall_seconds}")
        typer.echo(f"Planned sources: {', '.join(result.planned_sources)}")
        typer.echo(f"Estimated LLM requests: {result.estimated_total_requests}")
        typer.echo("Estimated requests by node:")
        for node_name, est in result.estimated_requests_by_node.items():
            typer.echo(f"  - {node_name}: {est}")
        return

    if type(result).__name__ == "DryRunPlan":
        typer.echo(
            f"Dry run ({result.mode}): {result.package} "
            f"{result.from_version} -> {result.to_version}"
        )
        typer.echo(
            f"Prompt size (conservative estimate): {result.prompt_tokens_estimate} tokens "
            f"(budget: {result.context_budget})"
        )
        typer.echo(f"Planned LLM requests: {result.estimated_llm_requests}")
        typer.echo(f"Truncated: {'yes' if result.truncated else 'no'}")
        for note in result.truncation_notes:
            typer.echo(f"Truncation note: {note}")
        typer.echo(f"Sources found: {', '.join(result.sources_found) or 'none'}")
        typer.echo(f"Sources missing: {', '.join(result.sources_missing) or 'none'}")
        return

    typer.echo(render_report_markdown(result))

    json_path = out or Path(
        f"evals/results/report_{package}_{from_version}_to_{to_version}_{mode}.json"
    )
    json_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(result.model_dump_json(indent=2) + "\n", encoding="utf-8")
    typer.echo(f"\nJSON report written to {json_path}")


def _execute_eval(
    settings: Settings,
    *,
    suite: Literal["retrieval", "report"],
    dataset: Path,
    mode: ReportMode,
    split: SplitFilter,
    top_k: int,
    limit: int | None,
    context_budget: int,
    max_llm_requests: int,
    max_tokens: int = 24_000,
    max_wall_seconds: float = 120.0,
    embedding_model: str,
    snapshot_dir: Path | None,
    compare_all: bool,
    out: Path | None,
    report_out: Path | None,
    allow_test_rerun: bool = False,
) -> tuple[Any, Path]:
    eval_runner = _require_evals_module("evals.runner")
    eval_schema = _require_evals_module("evals.schema")
    eval_validate = _require_evals_module("evals.validate")

    if not dataset.is_file():
        raise FileNotFoundError(
            f"Evaluation dataset not found: {dataset}. "
            "Create your verified dataset (see evals/README.md) before running evaluation."
        )
    validation = eval_validate.validate_eval_dataset(dataset)
    if not validation.ok:
        raise eval_validate.DatasetValidationError(validation)
    cases = eval_schema.load_eval_cases(dataset)
    _get_lazy("run_migrations")(settings.database_url)

    from app.retrieval.embedder import SentenceTransformerEmbedder
    from app.retrieval.vector import VectorRetriever

    if suite == "retrieval":
        chunk_store = _get_lazy("PostgresChunkStore")(settings.database_url)
        embedder = SentenceTransformerEmbedder(model_name=embedding_model)
        retriever = VectorRetriever(embedder=embedder, store=chunk_store)
        return eval_runner.run_retrieval_eval(
            cases,
            retriever,
            dataset_label=str(dataset),
            split=split,
            k=top_k,
            limit=limit,
            out_path=out,
            allow_test_rerun=allow_test_rerun,
        )

    ingestion_store = _get_lazy("PostgresIngestionStore")(settings.database_url)
    llm_store = _get_lazy("PostgresLLMStore")(settings.database_url)
    llm = _get_lazy("OpenRouterClient").from_settings(settings, store=llm_store)
    chunk_store = _get_lazy("PostgresChunkStore")(settings.database_url)

    if compare_all:
        embedder = SentenceTransformerEmbedder(model_name=embedding_model)
        retriever = VectorRetriever(embedder=embedder, store=chunk_store)
        return eval_runner.run_report_comparison(
            cases,
            dataset_label=str(dataset),
            case_loader=eval_runner.make_default_case_loader(ingestion_store),
            llm=llm,
            retriever=retriever,
            chunk_store=chunk_store,
            snapshot_dir=snapshot_dir or settings.mcp_snapshot_dir,
            split=split,
            top_k=top_k,
            context_token_budget=context_budget,
            max_llm_requests=max_llm_requests,
            max_tokens=max_tokens,
            max_wall_seconds=max_wall_seconds,
            model_name=settings.openrouter_model,
            limit=limit,
            report_out=report_out,
            allow_test_rerun=allow_test_rerun,
        )

    retriever_opt: VectorRetriever | None = None
    if mode in ("baseline-b", "agent", "agent+signals"):
        embedder = SentenceTransformerEmbedder(model_name=embedding_model)
        retriever_opt = VectorRetriever(embedder=embedder, store=chunk_store)

    return eval_runner.run_report_eval(
        cases,
        dataset_label=str(dataset),
        case_loader=eval_runner.make_default_case_loader(ingestion_store),
        llm=llm,
        mode=mode,
        retriever=retriever_opt,
        chunk_store=chunk_store,
        snapshot_dir=snapshot_dir or settings.mcp_snapshot_dir,
        split=split,
        top_k=top_k,
        context_token_budget=context_budget,
        max_llm_requests=max_llm_requests,
        max_tokens=max_tokens,
        max_wall_seconds=max_wall_seconds,
        model_name=settings.openrouter_model,
        limit=limit,
        out_path=out,
        allow_test_rerun=allow_test_rerun,
    )


@app.command(name="eval")
def eval_cmd(
    suite: Annotated[
        Literal["retrieval", "report"],
        typer.Option("--suite", help="Evaluation suite to run: retrieval or report."),
    ],
    dataset: Annotated[
        Path,
        typer.Option("--dataset", help="Path to JSONL evaluation cases file."),
    ],
    mode: Annotated[
        ReportMode,
        typer.Option(
            "--mode",
            help="Report mode: baseline-a, baseline-b, agent, agent+signals, or skill.",
        ),
    ] = "baseline-b",
    split: Annotated[
        SplitFilter,
        typer.Option("--split", help="Dataset split filter: dev, test, or all."),
    ] = "all",
    top_k: Annotated[
        int,
        typer.Option("--top-k", min=1, help="Top-k for retrieval (default 5) or RAG."),
    ] = 5,
    limit: Annotated[
        int | None,
        typer.Option("--limit", min=1, help="Evaluate at most N cases (resumes via LLM cache)."),
    ] = None,
    context_budget: Annotated[
        int | None,
        typer.Option("--context-budget", min=500, help="Max conservative prompt token budget."),
    ] = None,
    max_llm_requests: Annotated[
        int,
        typer.Option("--max-llm-requests", min=1, help="Max LLM requests per case in agent mode."),
    ] = 8,
    max_tokens: Annotated[
        int | None,
        typer.Option(
            "--max-tokens",
            min=500,
            help="Max total LLM tokens per case in agent mode (defaults to AGENT_MAX_TOKENS).",
        ),
    ] = None,
    max_wall_seconds: Annotated[
        float | None,
        typer.Option(
            "--max-wall-seconds",
            min=1.0,
            help=(
                "Max wall-clock seconds per case in agent mode "
                "(defaults to AGENT_MAX_WALL_SECONDS)."
            ),
        ),
    ] = None,
    embedding_model: Annotated[
        str,
        typer.Option("--embedding-model", help="Embedding model name for vector retrieval."),
    ] = DEFAULT_EMBEDDING_MODEL,
    snapshot_dir: Annotated[
        Path | None,
        typer.Option(
            "--snapshot-dir",
            help="Fallback directory of frozen JSONL snapshots for agent evaluation.",
        ),
    ] = None,
    compare_all: Annotated[
        bool,
        typer.Option(
            "--compare-all",
            help="Run baseline-a, baseline-b, and agent on the same cases and write comparison.",
        ),
    ] = False,
    out: Annotated[
        Path | None,
        typer.Option("--out", help="Output JSON path (defaults to evals/results/...)."),
    ] = None,
    report_out: Annotated[
        Path | None,
        typer.Option(
            "--report-out",
            help="Markdown comparison output path (defaults to evals/reports/...).",
        ),
    ] = None,
    allow_test_rerun: Annotated[
        bool,
        typer.Option(
            "--allow-test-rerun",
            help="Allow rerunning split=test for an already-recorded prompt/config hash.",
        ),
    ] = False,
    check: Annotated[
        bool,
        typer.Option(
            "--check",
            help="Fail with exit code 1 if any gated metric falls below thresholds.",
        ),
    ] = False,
    thresholds: Annotated[
        Path,
        typer.Option(
            "--thresholds",
            help="Path to YAML threshold config used with --check.",
        ),
    ] = DEFAULT_THRESHOLDS_PATH,
) -> None:
    """Run retrieval or report evaluation over a JSONL dataset."""
    settings = get_settings()
    budget = context_budget if context_budget is not None else settings.llm_context_token_budget
    token_budget = max_tokens if max_tokens is not None else settings.agent_max_tokens
    wall_budget = (
        max_wall_seconds if max_wall_seconds is not None else settings.agent_max_wall_seconds
    )

    try:
        eval_thresholds = _require_evals_module("evals.thresholds") if check else None
        threshold_cfg = eval_thresholds.load_thresholds(thresholds) if eval_thresholds else None
        output, result_path = _execute_eval(
            settings,
            suite=suite,
            dataset=dataset,
            mode=mode,
            split=split,
            top_k=top_k,
            limit=limit,
            context_budget=budget,
            max_llm_requests=max_llm_requests,
            max_tokens=token_budget,
            max_wall_seconds=wall_budget,
            embedding_model=embedding_model,
            snapshot_dir=snapshot_dir,
            compare_all=compare_all,
            out=out,
            report_out=report_out,
            allow_test_rerun=allow_test_rerun,
        )
    except Exception as exc:
        _handle_cli_error(
            exc, (FileNotFoundError, LLMError, RetrievalError, IngestionError, ValueError)
        )

    eval_runner = _require_evals_module("evals.runner")
    if isinstance(output, eval_runner.RetrievalEvalOutput):
        typer.echo(eval_runner.format_retrieval_table(output))
        typer.echo(f"\nResults written to {result_path}")
        if check and threshold_cfg is not None and eval_thresholds is not None:
            gate = eval_thresholds.check_eval_thresholds(
                output, threshold_cfg, thresholds_path=thresholds
            )
            typer.echo("")
            typer.echo(eval_thresholds.format_threshold_report(gate))
            if not gate.passed:
                raise typer.Exit(code=1)
    elif isinstance(output, list):
        typer.echo(
            eval_runner.format_report_comparison_markdown(
                output,
                dataset_label=str(dataset),
                split=split,
                model_name=settings.openrouter_model,
            )
        )
        typer.echo(f"Comparison report written to {result_path}")
        if check and threshold_cfg is not None and eval_thresholds is not None:
            any_failed = False
            for mode_out in output:
                gate = eval_thresholds.check_eval_thresholds(
                    mode_out, threshold_cfg, thresholds_path=thresholds
                )
                typer.echo("")
                typer.echo(eval_thresholds.format_threshold_report(gate))
                if not gate.passed:
                    any_failed = True
            if any_failed:
                raise typer.Exit(code=1)
    else:
        typer.echo(eval_runner.format_report_table(output))
        typer.echo(f"\nResults written to {result_path}")
        if check and threshold_cfg is not None and eval_thresholds is not None:
            gate = eval_thresholds.check_eval_thresholds(
                output, threshold_cfg, thresholds_path=thresholds
            )
            typer.echo("")
            typer.echo(eval_thresholds.format_threshold_report(gate))
            if not gate.passed:
                raise typer.Exit(code=1)


@app.command(name="eval-validate")
def eval_validate_cmd(
    dataset: Annotated[
        Path,
        typer.Argument(help="Path to JSONL evaluation dataset file to validate."),
    ],
) -> None:
    """Validate an evaluation dataset without calling any LLM."""
    try:
        eval_validate = _require_evals_module("evals.validate")
        result = eval_validate.validate_eval_dataset(dataset)
    except Exception as exc:
        _handle_cli_error(exc, (FileNotFoundError, ValueError))

    if not result.ok:
        typer.secho(eval_validate.format_validation_report(result), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)
    typer.echo(eval_validate.format_validation_report(result))


@app.command(name="eval-snapshot")
def eval_snapshot_cmd(
    dataset: Annotated[
        Path,
        typer.Argument(help="Path to JSONL evaluation dataset file (read-only)."),
    ],
    case_id: Annotated[
        str,
        typer.Option("--case", help="Case id in the dataset to ingest and snapshot."),
    ],
    out_root: Annotated[
        Path,
        typer.Option(
            "--out-root",
            help="Parent directory; snapshot is written under <out-root>/<case-id>/.",
        ),
    ] = Path("evals/datasets/snapshots"),
    repo: Annotated[
        str | None,
        typer.Option("--repo", help="Optional GitHub repository override (owner/name)."),
    ] = None,
    max_files: Annotated[
        int | None,
        typer.Option("--max-files", min=1, help="Max changed .py files to capture."),
    ] = None,
    max_bytes_per_file: Annotated[
        int | None,
        typer.Option("--max-bytes-per-file", min=1024, help="Max bytes per file side."),
    ] = None,
    max_total_bytes: Annotated[
        int | None,
        typer.Option("--max-total-bytes", min=1024, help="Max total file-content bytes."),
    ] = None,
) -> None:
    """Ingest and freeze a v2 snapshot (with file contents) for one eval case; prints sha256."""
    if "/" in case_id or "\\" in case_id or ".." in Path(case_id).parts:
        typer.secho(f"Error: invalid case id for snapshot directory: {case_id!r}", err=True)
        raise typer.Exit(code=1)

    try:
        eval_schema = _require_evals_module("evals.schema")
        eval_validate = _require_evals_module("evals.validate")
        cases = eval_schema.load_eval_cases(dataset)
    except Exception as exc:
        _handle_cli_error(exc, (FileNotFoundError, ValueError))

    target_case = next((c for c in cases if c.id == case_id), None)
    if target_case is None:
        typer.secho(
            f"Error: case id {case_id!r} not found in {dataset}.",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=1)

    case_out_dir = out_root / target_case.id
    if case_out_dir.is_dir():
        existing_jsonls = sorted(p.name for p in case_out_dir.glob("*.jsonl") if p.is_file())
        if existing_jsonls:
            typer.secho(
                f"Error: snapshot directory {case_out_dir} already contains .jsonl file(s): "
                f"{', '.join(existing_jsonls)}. Remove or archive existing snapshots first so each "
                "case directory keeps exactly one .jsonl file.",
                fg=typer.colors.RED,
                err=True,
            )
            raise typer.Exit(code=1)

    settings = get_settings()
    caps = SnapshotFileCaps(
        max_files=max_files if max_files is not None else settings.snapshot_max_files,
        max_bytes_per_file=(
            max_bytes_per_file
            if max_bytes_per_file is not None
            else settings.snapshot_max_bytes_per_file
        ),
        max_total_bytes=(
            max_total_bytes if max_total_bytes is not None else settings.snapshot_max_total_bytes
        ),
    )

    try:
        _get_lazy("run_migrations")(settings.database_url)
        store = _get_lazy("PostgresIngestionStore")(settings.database_url)
        token = settings.github_token.get_secret_value() if settings.github_token else None

        async def _ingest_and_fetch() -> list[SnapshotFileContent]:
            async with PyPIClient() as pypi, GitHubClient(token=token) as github:
                service = SyncService(pypi=pypi, github=github, store=store)
                await service.sync(
                    target_case.package,
                    target_case.from_version,
                    target_case.to_version,
                    repo_override=repo,
                )
                loaded = store.load_case_data(target_case.package, target_case.version_window)
                if loaded is None:
                    raise IngestionError(
                        f"Ingested data missing for {target_case.package!r} "
                        f"({target_case.version_window})."
                    )
                items, _, _ = await fetch_changed_py_file_contents(loaded, github, caps=caps)
                return items

        file_contents = asyncio.run(_ingest_and_fetch())
        stats = export_snapshot_with_stats(
            store,
            target_case.package,
            target_case.from_version,
            target_case.to_version,
            case_out_dir,
            file_contents=file_contents,
            caps=caps,
        )
        sha256_hex = eval_validate.compute_file_sha256(stats.path)
    except Exception as exc:
        _handle_cli_error(exc, (IngestionError, ValueError))

    typer.echo(f"Snapshot written to {stats.path} (schema_version={stats.schema_version})")
    typer.echo(
        f"Size report: total={stats.total_bytes} bytes, "
        f"file_contents={stats.file_contents_bytes} bytes "
        f"({stats.files_captured} file(s) captured, {stats.files_skipped} skipped)"
    )
    if stats.note:
        typer.echo(f"Note: {stats.note}")
    typer.echo(f"snapshot_sha256: {sha256_hex}")


def _execute_experiments(
    settings: Settings,
    *,
    dataset: Path,
    configs_path: Path,
    rebuild: bool,
    out_dir: Path,
    report_out: Path | None,
    split: SplitFilter = "dev",
) -> tuple[Any, Path, Path]:
    if split == "test":
        raise ValueError(
            "Experiments cannot run on split='test' (reserved for final held-out evaluation); "
            "use --split dev."
        )
    if not dataset.is_file():
        raise FileNotFoundError(
            f"Evaluation dataset not found: {dataset}. "
            "Create your verified dataset (see evals/README.md) before running experiments."
        )
    eval_validate = _require_evals_module("evals.validate")
    exp_config = _require_evals_module("evals.experiments.config")
    exp_runner = _require_evals_module("evals.experiments.runner")
    eval_runner = _require_evals_module("evals.runner")

    validation = eval_validate.validate_eval_dataset(dataset)
    if not validation.ok:
        raise eval_validate.DatasetValidationError(validation)
    configs = exp_config.load_experiment_configs(configs_path)
    _get_lazy("run_migrations")(settings.database_url)
    ingestion_store = _get_lazy("PostgresIngestionStore")(settings.database_url)
    chunk_store = _get_lazy("PostgresChunkStore")(settings.database_url)
    return exp_runner.run_retrieval_experiments(
        configs,
        dataset_path=dataset,
        case_loader=eval_runner.make_default_case_loader(ingestion_store),
        chunk_store=chunk_store,
        split=split,
        rebuild=rebuild,
        out_dir=out_dir,
        report_out=report_out,
    )


@app.command()
def experiments(
    dataset: Annotated[
        Path,
        typer.Option(
            "--dataset",
            help="Path to the real JSONL evaluation dataset (not examples.jsonl).",
        ),
    ] = DEFAULT_DATASET_PATH,
    configs: Annotated[
        Path,
        typer.Option(
            "--configs",
            help="YAML experiment config file or directory of YAML configs.",
        ),
    ] = DEFAULT_EXPERIMENTS_DIR,
    split: Annotated[
        SplitFilter,
        typer.Option(
            "--split",
            help="Dataset split for retrieval experiments (defaults to dev; refuses test).",
        ),
    ] = "dev",
    rebuild: Annotated[
        bool,
        typer.Option(
            "--rebuild",
            help="Force rebuild of each experiment's named index before evaluating.",
        ),
    ] = False,
    out_dir: Annotated[
        Path,
        typer.Option(
            "--out-dir",
            help="Directory for timestamped JSON and Markdown experiment outputs.",
        ),
    ] = DEFAULT_RESULTS_DIR,
    report_out: Annotated[
        Path | None,
        typer.Option(
            "--report-out",
            help="Optional path to write a curated Markdown summary (e.g. evals/reports/...).",
        ),
    ] = None,
) -> None:
    """Run YAML-configured retrieval experiments and produce a comparison table."""
    if dataset.name == "examples.jsonl":
        typer.secho(
            "Warning: examples.jsonl is illustrative only; do not present numbers from it "
            "as real benchmark results.",
            fg=typer.colors.YELLOW,
            err=True,
        )

    settings = get_settings()
    try:
        report, json_path, md_path = _execute_experiments(
            settings,
            dataset=dataset,
            configs_path=configs,
            split=split,
            rebuild=rebuild,
            out_dir=out_dir,
            report_out=report_out,
        )
    except Exception as exc:
        _handle_cli_error(exc, (FileNotFoundError, RetrievalError, IngestionError, ValueError))

    exp_runner = _require_evals_module("evals.experiments.runner")
    typer.echo(exp_runner.format_experiments_markdown(report))
    typer.echo(f"JSON results written to {json_path}")
    typer.echo(f"Markdown table written to {md_path}")
    if report_out is not None:
        typer.echo(f"Curated summary written to {report_out}")


@app.command("eval-adversarial")
def eval_adversarial_cmd(
    dataset: Annotated[
        Path,
        typer.Argument(help="Path to an adversarial JSONL dataset."),
    ] = DEFAULT_ADVERSARIAL_DATASET_PATH,
    category: Annotated[
        AdversarialCategory | None,
        typer.Option(
            "--category",
            help="Optional single adversarial category to run.",
        ),
    ] = None,
    live: Annotated[
        bool,
        typer.Option(
            "--live",
            help="Run injection/prompt-leak cases against the configured live OpenRouter LLM.",
        ),
    ] = False,
    out: Annotated[
        Path | None,
        typer.Option(
            "--out",
            help="Optional path to write full JSON adversarial evaluation results.",
        ),
    ] = None,
) -> None:
    """Run the adversarial guardrail suite and report blocked / total per category."""
    if dataset.name == "examples.jsonl":
        typer.secho(
            "Warning: examples.jsonl is illustrative only; do not report numbers from it "
            "as real benchmark results.",
            fg=typer.colors.YELLOW,
            err=True,
        )

    try:
        adv_runner = _require_evals_module("evals.adversarial.runner")
        llm = None
        if live:
            settings = get_settings()
            llm_store = _get_lazy("PostgresLLMStore")(settings.database_url)
            llm = _get_lazy("OpenRouterClient").from_settings(settings, store=llm_store)
        output = adv_runner.run_adversarial_eval(dataset, category=category, llm=llm)
    except Exception as exc:
        _handle_cli_error(exc, (FileNotFoundError, ValueError, LLMError))

    typer.echo(adv_runner.format_adversarial_table(output))
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(output.model_dump_json(indent=2), encoding="utf-8")
        typer.echo(f"JSON results written to {out}")


def _execute_mcp(
    settings: Settings,
    *,
    data_source: DataSourceMode | None,
    snapshot_dir: Path | None,
    retrieval_mode: RetrievalMode | None,
    index_name: str | None,
    max_response_tokens: int | None,
) -> None:
    require_extra("mcp", "mcp", feature="MCP server")
    from app.mcp_server.data_source import EvidenceDataSource
    from app.mcp_server.server import MCPServerContext, create_mcp_server, run_stdio_server

    ds = EvidenceDataSource.from_settings(
        settings,
        mode_override=data_source,
        snapshot_dir_override=snapshot_dir,
        retrieval_mode_override=retrieval_mode,
        index_name_override=index_name,
    )
    budget = (
        max_response_tokens if max_response_tokens is not None else settings.mcp_max_response_tokens
    )
    server = create_mcp_server(MCPServerContext(data_source=ds, max_response_tokens=budget))
    run_stdio_server(server)


@app.command()
def mcp(
    data_source: Annotated[
        DataSourceMode | None,
        typer.Option(
            "--data-source",
            help="Evidence source mode: db, snapshot, or live (defaults to DATA_SOURCE).",
        ),
    ] = None,
    snapshot_dir: Annotated[
        Path | None,
        typer.Option(
            "--snapshot-dir",
            help="Directory containing frozen JSONL snapshots (for --data-source snapshot).",
        ),
    ] = None,
    retrieval_mode: Annotated[
        RetrievalMode | None,
        typer.Option(
            "--retrieval-mode",
            help="Retrieval mode for search_code_context: hybrid, vector, or keyword.",
        ),
    ] = None,
    index_name: Annotated[
        str | None,
        typer.Option(
            "--index-name",
            help="Named retrieval index to query in search_code_context.",
        ),
    ] = None,
    max_response_tokens: Annotated[
        int | None,
        typer.Option(
            "--max-response-tokens",
            min=200,
            help="Hard cap on MCP tool response size in conservative estimated tokens.",
        ),
    ] = None,
) -> None:
    """Start the read-only Upgrade Risk Analyst MCP server over stdio."""
    settings = get_settings()
    try:
        _execute_mcp(
            settings,
            data_source=data_source,
            snapshot_dir=snapshot_dir,
            retrieval_mode=retrieval_mode,
            index_name=index_name,
            max_response_tokens=max_response_tokens,
        )
    except Exception as exc:
        _handle_cli_error(exc, (ValueError, OSError))


def _is_loopback_host(host: str) -> bool:
    cleaned = host.strip().lower().strip("[]")
    if cleaned in {"localhost", "127.0.0.1", "::1"}:
        return True
    try:
        import ipaddress

        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


@app.command(name="serve")
def serve_cmd(
    host: Annotated[
        str,
        typer.Option("--host", help="Bind host for the FastAPI server."),
    ] = "127.0.0.1",
    port: Annotated[
        int,
        typer.Option("--port", min=1, max=65535, help="Bind port for the FastAPI server."),
    ] = 8000,
    self_host: Annotated[
        bool,
        typer.Option(
            "--self-host/--no-self-host",
            help=(
                "Enable self-host mode (serves built web/dist UI, allows custom LLM base_url, "
                "and falls back to .env GITHUB_TOKEN). Defaults to true for local "
                "'repo-analyst serve'."
            ),
        ),
    ] = True,
    allow_non_loopback: Annotated[
        bool,
        typer.Option(
            "--allow-non-loopback",
            help=(
                "Explicitly allow binding a non-loopback host (e.g. 0.0.0.0) in self-host mode. "
                "Only use inside a container publishing 127.0.0.1 or behind TLS and auth."
            ),
        ),
    ] = False,
    web_dist: Annotated[
        Path | None,
        typer.Option(
            "--web-dist",
            help="Path to the built frontend directory (defaults to API_WEB_DIST_DIR / web/dist).",
        ),
    ] = None,
) -> None:
    """Start the read-only FastAPI server plus built frontend on localhost."""
    if self_host and not _is_loopback_host(host):
        if not allow_non_loopback:
            typer.secho(
                f"Error: refusing to bind self-host mode to non-loopback host {host!r}. "
                "Self-host mode allows custom X-LLM-Base-Url targets and falls back to the "
                "server's .env GITHUB_TOKEN without authentication. Bind to 127.0.0.1, pass "
                "--no-self-host, or pass --allow-non-loopback only when isolated behind a "
                "127.0.0.1 container port or TLS + authentication.",
                fg=typer.colors.RED,
                err=True,
            )
            raise typer.Exit(code=1)
        typer.secho(
            f"Warning: binding self-host mode to non-loopback host {host!r} via "
            "--allow-non-loopback. Ensure external access is restricted (127.0.0.1 host "
            "port binding or TLS + auth).",
            fg=typer.colors.YELLOW,
            err=True,
        )

    try:
        uvicorn = require_extra("uvicorn", "server", feature="API server")
        require_extra("fastapi", "server", feature="API server")
        from app.api.main import create_app
    except MissingExtraError as exc:
        typer.secho(f"Error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    settings = get_settings()
    updates: dict[str, object] = {"self_host": self_host}
    if web_dist is not None:
        updates["api_web_dist_dir"] = web_dist
    configured = settings.model_copy(update=updates)
    api_app = create_app(settings=configured)
    uvicorn.run(api_app, host=host, port=port, log_level="info")
