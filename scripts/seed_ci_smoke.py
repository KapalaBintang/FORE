"""Seed Postgres with the frozen CI smoke snapshot, chunk index, and recorded LLM replay cache.

Used by GitHub Actions (`.github/workflows/ci.yml`) and local CI gate verification so
retrieval and agent smoke evals run with zero live GitHub/PyPI/OpenRouter calls.
"""

import json
import sys
from pathlib import Path

from app.config import get_settings
from app.db.chunk_store import PostgresChunkStore
from app.db.llm_store import PostgresLLMStore
from app.db.migrations import run_migrations
from app.db.repository import PostgresIngestionStore
from app.ingestion.models import IngestedCase, RepoRef
from app.retrieval.chunker import FixedSizeChunker
from app.retrieval.embedder import DEFAULT_EMBEDDING_MODEL, SentenceTransformerEmbedder
from app.retrieval.indexer import IndexService, load_case_from_snapshot

DEFAULT_SMOKE_DIR = Path("evals/ci_smoke")


def seed_ci_smoke(smoke_dir: Path = DEFAULT_SMOKE_DIR) -> None:
    settings = get_settings()
    run_migrations(settings.database_url)

    cases_path = smoke_dir / "cases.jsonl"
    cache_path = smoke_dir / "llm_cache.jsonl"
    if not cases_path.is_file():
        raise FileNotFoundError(f"CI smoke cases file not found: {cases_path}")
    if not cache_path.is_file():
        raise FileNotFoundError(f"CI smoke replay cache file not found: {cache_path}")

    ing_store = PostgresIngestionStore(settings.database_url)
    loaded_cases: list[IngestedCase] = []
    for raw_line in cases_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        row = json.loads(line)
        snap_path = Path(row["snapshot_path"])
        case = load_case_from_snapshot(snap_path)
        repo: RepoRef | None = None
        if case.sync_state.repo_owner and case.sync_state.repo_name:
            repo = RepoRef(
                owner=case.sync_state.repo_owner,
                name=case.sync_state.repo_name,
                source="cache",
                url=f"https://github.com/{case.sync_state.repo_owner}/{case.sync_state.repo_name}",
            )
        ing_store.upsert_package(case.sync_state.package, repo)
        ing_store.upsert_sync_state(case.sync_state)
        for ver in case.versions:
            ing_store.upsert_version(ver, case.sync_state.version_window)
        ing_store.upsert_releases(case.releases)
        ing_store.upsert_changelog_sections(case.changelog_sections)
        if case.compare_result is not None:
            ing_store.upsert_compare_result(case.compare_result)
        ing_store.upsert_pull_requests(case.pull_requests)
        ing_store.upsert_issues(case.issues)
        loaded_cases.append(case)

    chunk_store = PostgresChunkStore(settings.database_url)
    embedder = SentenceTransformerEmbedder(model_name=DEFAULT_EMBEDDING_MODEL)
    chunker = FixedSizeChunker(
        chunk_size=settings.chunk_size,
        chunk_overlap=settings.chunk_overlap,
    )
    index_service = IndexService(
        chunker=chunker,
        embedder=embedder,
        chunk_store=chunk_store,
    )
    summary = index_service.index_cases(loaded_cases, rebuild=True)

    llm_store = PostgresLLMStore(settings.database_url)
    cached_rows = 0
    for raw_line in cache_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        entry = json.loads(line)
        llm_store.put_cached_response(
            entry["cache_key"],
            entry["model"],
            entry["response_json"],
        )
        cached_rows += 1

    print(
        f"Seeded CI smoke fixture: {len(loaded_cases)} case(s), "
        f"{summary.chunks_count} chunk(s), {cached_rows} cached LLM response(s)."
    )


def main() -> int:
    smoke_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_SMOKE_DIR
    seed_ci_smoke(smoke_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
