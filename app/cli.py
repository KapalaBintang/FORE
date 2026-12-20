import asyncio
from pathlib import Path
from typing import Annotated

import psycopg
import typer

from app import __version__
from app.config import Settings, get_settings
from app.db.llm_store import PostgresLLMStore
from app.db.migrations import run_migrations
from app.db.repository import PostgresIngestionStore
from app.ingestion.exceptions import IngestionError
from app.ingestion.github_client import GitHubClient
from app.ingestion.pypi_client import PyPIClient
from app.ingestion.snapshot import export_snapshot
from app.ingestion.sync import SyncLimits, SyncService, SyncSummary
from app.llm.base import LLMResponse
from app.llm.exceptions import LLMError
from app.llm.openrouter import OpenRouterClient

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


async def _execute_ingest(
    settings: Settings,
    package: str,
    from_version: str,
    to_version: str,
    *,
    repo_override: str | None,
    limits: SyncLimits,
) -> SyncSummary:
    run_migrations(settings.database_url)
    store = PostgresIngestionStore(settings.database_url)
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
    except (IngestionError, psycopg.OperationalError) as exc:
        typer.secho(f"Error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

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
) -> None:
    """Export an ingested package upgrade window to a frozen dated JSONL snapshot."""
    settings = get_settings()
    store = PostgresIngestionStore(settings.database_url)
    try:
        output_path = export_snapshot(store, package, from_version, to_version, out)
    except (IngestionError, psycopg.OperationalError) as exc:
        typer.secho(f"Error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    typer.echo(f"Snapshot written to {output_path}")


def _execute_llm_check(settings: Settings) -> tuple[LLMResponse, int]:
    run_migrations(settings.database_url)
    store = PostgresLLMStore(settings.database_url)
    client = OpenRouterClient.from_settings(settings, store=store, cache_mode="off")
    response = client.chat([{"role": "user", "content": "Reply with OK."}])
    return response, client.remaining_quota()


@app.command(name="llm-check")
def llm_check() -> None:
    """Make one live check against the configured OpenRouter model."""
    settings = get_settings()
    try:
        response, remaining = _execute_llm_check(settings)
    except (LLMError, psycopg.OperationalError) as exc:
        typer.secho(f"Error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    typer.echo(f"Model: {response.model}")
    typer.echo(
        f"Tokens: prompt={response.usage.prompt_tokens}, "
        f"completion={response.usage.completion_tokens}, "
        f"total={response.usage.total_tokens}"
    )
    typer.echo(f"Latency: {response.latency:.2f}s")
    typer.echo(f"Remaining local quota: {remaining}/{settings.llm_daily_quota}")
    typer.echo(f"Response: {response.text.strip()}")
