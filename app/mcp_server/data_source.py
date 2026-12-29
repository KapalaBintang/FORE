import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from app.config import Settings
from app.db.chunk_store import ChunkStore, PostgresChunkStore
from app.db.repository import IngestionStore, PostgresIngestionStore
from app.extras import MissingExtraError
from app.ingestion.github_client import GitHubClient
from app.ingestion.models import IngestedCase, PackageVersion, RepoRef, TagMatch
from app.ingestion.pypi_client import PyPIClient
from app.ingestion.repo_resolver import resolve_github_repo_cached
from app.ingestion.snapshot import SnapshotFileCaps, fetch_changed_py_file_contents
from app.ingestion.sync import SyncLimits, SyncService
from app.ingestion.version_mapper import map_version_window
from app.mcp_server.errors import MCPToolError
from app.mcp_server.security import (
    sanitize_upstream_text,
    validate_git_ref,
    validate_package_name,
    validate_repo_file_path,
    validate_repo_slug,
    validate_version,
)
from app.memory.store import MemoryStore, PostgresMemoryStore
from app.obs.tracing import get_current_tracer
from app.retrieval.embedder import Embedder, SentenceTransformerEmbedder
from app.retrieval.hybrid import HybridRetriever
from app.retrieval.indexer import load_case_from_snapshot
from app.retrieval.keyword import KeywordRetriever
from app.retrieval.models import RetrievedChunk
from app.retrieval.reranker import CrossEncoderReranker, Reranker, RerankingRetriever
from app.retrieval.vector import Retriever, VectorRetriever
from app.signals.models import SignalBatch

if TYPE_CHECKING:
    from app.signals.api_diff import APIDiffLimits

DataSourceMode = Literal["db", "snapshot", "live"]
RetrievalMode = Literal["vector", "keyword", "hybrid"]


@dataclass(slots=True)
class ResolvedPackageData:
    package: str
    from_version: str
    to_version: str
    version_window: str
    source_mode_used: DataSourceMode
    from_meta: PackageVersion | None
    to_meta: PackageVersion | None
    repo: RepoRef | None
    from_tag: TagMatch
    to_tag: TagMatch
    notes: list[str]


@dataclass(slots=True)
class FileAtTagData:
    package: str
    version_window: str
    ref: str
    path: str
    url: str
    content: str
    source_mode_used: DataSourceMode
    note: str | None = None


@dataclass(slots=True)
class UpgradeSignalsData:
    package: str
    version_window: str
    source_mode_used: DataSourceMode
    metadata_batch: SignalBatch
    api_batch: SignalBatch


class EvidenceDataSource:
    """Unified read-only data access layer supporting db, snapshot, and live modes."""

    def __init__(
        self,
        *,
        mode: DataSourceMode = "db",
        allow_live_fallback: bool = False,
        ingestion_store: IngestionStore | None = None,
        chunk_store: ChunkStore | None = None,
        snapshot_dir: Path | None = None,
        github_token: str | None = None,
        retrieval_mode: RetrievalMode = "hybrid",
        index_name: str = "default",
        embedding_model: str = "BAAI/bge-small-en-v1.5",
        reranker_enabled: bool = False,
        reranker_model: str = "BAAI/bge-reranker-v2-m3",
        reranker_top_n: int = 20,
        embedder: Embedder | None = None,
        reranker: Reranker | None = None,
        retriever_override: Retriever | None = None,
        pypi_client_factory: Callable[[], PyPIClient] | None = None,
        github_client_factory: Callable[[], GitHubClient] | None = None,
        live_limits: SyncLimits | None = None,
        python_versions: Sequence[str] | None = None,
        snapshot_caps: SnapshotFileCaps | None = None,
        memory_store: MemoryStore | None = None,
    ) -> None:
        self.mode: DataSourceMode = mode
        self.allow_live_fallback = allow_live_fallback
        self._ingestion_store = ingestion_store
        self._chunk_store = chunk_store
        self._snapshot_dir = snapshot_dir
        self._github_token = github_token
        self.retrieval_mode: RetrievalMode = retrieval_mode
        self.index_name = index_name
        self._embedding_model = embedding_model
        self._reranker_enabled = reranker_enabled
        self._reranker_model = reranker_model
        self._reranker_top_n = reranker_top_n
        self._embedder = embedder
        self._reranker = reranker
        self._retriever_override = retriever_override
        self._pypi_factory = pypi_client_factory or PyPIClient
        self._github_factory = github_client_factory or (
            lambda: GitHubClient(token=self._github_token)
        )
        self._live_limits = live_limits or SyncLimits(max_commits=100, max_prs=100, max_issues=100)
        self._python_versions = tuple(python_versions) if python_versions else None
        self._snapshot_caps = snapshot_caps or SnapshotFileCaps()
        self._memory_store = memory_store
        self._snapshot_cache: dict[tuple[str, str], IngestedCase] | None = None
        self._live_case_cache: dict[tuple[str, str, str | None], IngestedCase] = {}
        self._built_retriever: Retriever | None = None

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        mode_override: DataSourceMode | None = None,
        snapshot_dir_override: Path | None = None,
        retrieval_mode_override: RetrievalMode | None = None,
        index_name_override: str | None = None,
    ) -> "EvidenceDataSource":
        mode = mode_override or settings.data_source
        snapshot_dir = snapshot_dir_override or settings.mcp_snapshot_dir
        ingestion_store: IngestionStore | None = None
        memory_store: MemoryStore | None = None
        chunk_store: ChunkStore | None = None
        if mode == "db":
            ingestion_store = PostgresIngestionStore(settings.database_url)
            if settings.mcp_allow_live_fallback:
                memory_store = PostgresMemoryStore(settings.database_url)
            chunk_store = PostgresChunkStore(settings.database_url)
        else:
            # In live/snapshot modes Postgres stores are optional accelerators;
            # allow `repo-analyst[mcp]` to start without the `db` extra installed.
            try:
                if mode == "live":
                    ingestion_store = PostgresIngestionStore(settings.database_url)
                    memory_store = PostgresMemoryStore(settings.database_url)
                chunk_store = PostgresChunkStore(settings.database_url)
            except MissingExtraError:
                ingestion_store = None
                memory_store = None
                chunk_store = None
        token = settings.github_token.get_secret_value() if settings.github_token else None
        return cls(
            mode=mode,
            allow_live_fallback=settings.mcp_allow_live_fallback,
            ingestion_store=ingestion_store,
            chunk_store=chunk_store,
            snapshot_dir=snapshot_dir,
            github_token=token,
            retrieval_mode=retrieval_mode_override or settings.mcp_retrieval_mode,
            index_name=index_name_override or settings.mcp_index_name,
            embedding_model=settings.mcp_embedding_model,
            reranker_enabled=settings.mcp_reranker_enabled,
            reranker_model=settings.mcp_reranker_model,
            reranker_top_n=settings.mcp_reranker_top_n,
            python_versions=settings.python_versions,
            snapshot_caps=SnapshotFileCaps(
                max_files=settings.snapshot_max_files,
                max_bytes_per_file=settings.snapshot_max_bytes_per_file,
                max_total_bytes=settings.snapshot_max_total_bytes,
            ),
            memory_store=memory_store,
        )

    def _load_snapshot_case(self, package: str, version_window: str) -> IngestedCase | None:
        if self._snapshot_dir is None:
            raise MCPToolError(
                "invalid_input",
                "DATA_SOURCE=snapshot requires MCP_SNAPSHOT_DIR to be configured.",
                hint="Set MCP_SNAPSHOT_DIR or pass --snapshot-dir to repo-analyst mcp.",
            )
        if not self._snapshot_dir.is_dir():
            raise MCPToolError(
                "not_found",
                f"Snapshot directory not found: {self._snapshot_dir}.",
                hint="Export snapshots with 'repo-analyst snapshot' or check MCP_SNAPSHOT_DIR.",
            )

        if self._snapshot_cache is None:
            cache: dict[tuple[str, str], IngestedCase] = {}
            for path in sorted(self._snapshot_dir.glob("*.jsonl")):
                case = load_case_from_snapshot(path)
                key = (case.sync_state.package.lower(), case.sync_state.version_window)
                cache[key] = case
            self._snapshot_cache = cache

        return self._snapshot_cache.get((package.lower(), version_window))

    def _load_db_case(self, package: str, version_window: str) -> IngestedCase | None:
        if self._ingestion_store is None:
            return None
        return self._ingestion_store.load_case_data(package, version_window)

    async def _fetch_live_case(
        self,
        package: str,
        from_version: str,
        to_version: str,
        *,
        repo_override: str | None = None,
    ) -> IngestedCase:
        key = (package.lower(), f"{from_version}..{to_version}", repo_override)
        cached = self._live_case_cache.get(key)
        if cached is not None:
            return cached

        from app.db.repository import InMemoryIngestionStore

        ephemeral_store = InMemoryIngestionStore()
        async with self._pypi_factory() as pypi, self._github_factory() as github:
            service = SyncService(
                pypi=pypi,
                github=github,
                store=ephemeral_store,
                limits=self._live_limits,
                memory_store=self._memory_store,
            )
            await service.sync(package, from_version, to_version, repo_override=repo_override)
        loaded = ephemeral_store.load_case_data(package, f"{from_version}..{to_version}")
        if loaded is None:
            raise MCPToolError(
                "not_found",
                f"Unable to fetch live evidence for {package} {from_version}..{to_version}.",
            )
        self._live_case_cache[key] = loaded
        return loaded

    async def get_case(
        self,
        package: str,
        from_version: str,
        to_version: str,
        *,
        repo_override: str | None = None,
    ) -> tuple[IngestedCase, DataSourceMode]:
        pkg = validate_package_name(package)
        v_from = validate_version(from_version)
        v_to = validate_version(to_version)
        if repo_override is not None:
            validate_repo_slug(repo_override)
        window = f"{v_from}..{v_to}"

        if self.mode == "snapshot":
            snap = self._load_snapshot_case(pkg, window)
            if snap is None:
                raise MCPToolError(
                    "not_found",
                    f"No frozen snapshot found for {pkg} {window} in {self._snapshot_dir}.",
                    hint=(
                        "Export the snapshot with 'repo-analyst snapshot' or check the version "
                        "window."
                    ),
                )
            return snap, "snapshot"

        if self.mode == "db":
            stored = self._load_db_case(pkg, window)
            if stored is not None:
                return stored, "db"
            if self.allow_live_fallback:
                live = await self._fetch_live_case(pkg, v_from, v_to, repo_override=repo_override)
                return live, "live"
            raise MCPToolError(
                "not_found",
                f"Case {pkg} {window} is not ingested in the database.",
                hint=(
                    f"Run 'repo-analyst ingest {pkg} --from {v_from} --to {v_to}' "
                    "or enable DATA_SOURCE=live / MCP_ALLOW_LIVE_FALLBACK=true."
                ),
            )

        live = await self._fetch_live_case(pkg, v_from, v_to, repo_override=repo_override)
        return live, "live"

    async def resolve_package(
        self,
        package: str,
        from_version: str,
        to_version: str,
        *,
        repo_override: str | None = None,
    ) -> ResolvedPackageData:
        pkg = validate_package_name(package)
        v_from = validate_version(from_version)
        v_to = validate_version(to_version)
        if repo_override is not None:
            validate_repo_slug(repo_override)
        window = f"{v_from}..{v_to}"

        if self.mode == "snapshot":
            case, used = await self.get_case(pkg, v_from, v_to, repo_override=repo_override)
            return _resolved_from_case(case, used)

        if self.mode == "db":
            stored = self._load_db_case(pkg, window)
            if stored is not None:
                return _resolved_from_case(stored, "db")
            if not self.allow_live_fallback:
                raise MCPToolError(
                    "not_found",
                    f"Package case {pkg} {window} is not ingested in the database.",
                    hint=(
                        f"Run 'repo-analyst ingest {pkg} --from {v_from} --to {v_to}' "
                        "or enable DATA_SOURCE=live / MCP_ALLOW_LIVE_FALLBACK=true."
                    ),
                )

        # Live resolution: only PyPI + GitHub tags/releases (lighter than full sync).
        notes: list[str] = []
        async with self._pypi_factory() as pypi, self._github_factory() as github:
            from_meta, to_meta = await pypi.fetch_version_pair(pkg, v_from, v_to)
            repo: RepoRef | None = None
            try:
                repo = resolve_github_repo_cached(
                    to_meta,
                    cache=self._memory_store,
                    repo_override=repo_override,
                )
            except Exception as exc:
                notes.append(str(exc))

            if repo is None:
                unmatched_from = TagMatch(
                    version=v_from,
                    matched=False,
                    confidence="none",
                    strategy="unmatched",
                    reason="GitHub repository could not be resolved.",
                )
                unmatched_to = TagMatch(
                    version=v_to,
                    matched=False,
                    confidence="none",
                    strategy="unmatched",
                    reason="GitHub repository could not be resolved.",
                )
                return ResolvedPackageData(
                    package=pkg,
                    from_version=v_from,
                    to_version=v_to,
                    version_window=window,
                    source_mode_used="live",
                    from_meta=from_meta,
                    to_meta=to_meta,
                    repo=None,
                    from_tag=unmatched_from,
                    to_tag=unmatched_to,
                    notes=notes,
                )

            tag_names, _ = await github.list_tags(repo.owner, repo.name)
            releases_res = await github.list_releases(repo.owner, repo.name)
            release_tags = [str(r["tag_name"]) for r in releases_res.items if r.get("tag_name")]
            from_tag, to_tag = map_version_window(
                pkg,
                v_from,
                v_to,
                tag_names,
                release_tags=release_tags,
            )

        return ResolvedPackageData(
            package=pkg,
            from_version=v_from,
            to_version=v_to,
            version_window=window,
            source_mode_used="live",
            from_meta=from_meta,
            to_meta=to_meta,
            repo=repo,
            from_tag=from_tag,
            to_tag=to_tag,
            notes=notes,
        )

    async def get_file_at_tag(
        self,
        package: str,
        from_version: str,
        to_version: str,
        *,
        path: str,
        ref: str,
        repo_override: str | None = None,
    ) -> FileAtTagData:
        pkg = validate_package_name(package)
        v_from = validate_version(from_version)
        v_to = validate_version(to_version)
        clean_path = validate_repo_file_path(path)
        clean_ref = validate_git_ref(ref)
        if repo_override is not None:
            validate_repo_slug(repo_override)
        window = f"{v_from}..{v_to}"

        # In db/snapshot mode, look for stored changelog files or compare file patches first.
        if self.mode in ("db", "snapshot"):
            local_case: IngestedCase | None
            used: DataSourceMode
            if self.mode == "snapshot":
                local_case, used = await self.get_case(
                    pkg, v_from, v_to, repo_override=repo_override
                )
            else:
                local_case = self._load_db_case(pkg, window)
                used = "db"

            if local_case is not None:
                matching_changelogs = [
                    sec
                    for sec in local_case.changelog_sections
                    if sec.source_path.strip("/").lower() == clean_path.lower()
                ]
                if matching_changelogs:
                    combined = "\n\n".join(
                        f"{sec.heading}\n{sec.body}".strip() for sec in matching_changelogs
                    )
                    return FileAtTagData(
                        package=pkg,
                        version_window=window,
                        ref=clean_ref,
                        path=clean_path,
                        url=matching_changelogs[0].url,
                        content=sanitize_upstream_text(combined),
                        source_mode_used=used,
                        note=(
                            "Returned stored changelog sections for this file from local evidence."
                        ),
                    )

                if local_case.compare_result is not None:
                    for changed in local_case.compare_result.files:
                        if changed.filename.strip("/").lower() == clean_path.lower():
                            repo_owner = local_case.sync_state.repo_owner or ""
                            repo_name = local_case.sync_state.repo_name or ""
                            url = (
                                f"https://github.com/{repo_owner}/{repo_name}/blob/{clean_ref}/{clean_path}"
                                if repo_owner and repo_name
                                else local_case.compare_result.url
                            )
                            patch_text = sanitize_upstream_text(changed.patch)
                            if patch_text:
                                return FileAtTagData(
                                    package=pkg,
                                    version_window=window,
                                    ref=clean_ref,
                                    path=clean_path,
                                    url=url,
                                    content=patch_text,
                                    source_mode_used=used,
                                    note=(
                                        "Full file content is not cached locally; returned stored "
                                        "compare patch from local evidence."
                                    ),
                                )

            if self.mode == "snapshot" or not self.allow_live_fallback:
                raise MCPToolError(
                    "not_found",
                    f"File {clean_path!r} at ref {clean_ref!r} is not present in {used} evidence.",
                    hint=(
                        "In snapshot/db mode only stored changelog and compare patches are "
                        "available locally; enable DATA_SOURCE=live or "
                        "MCP_ALLOW_LIVE_FALLBACK=true to fetch arbitrary files from "
                        "api.github.com."
                    ),
                )

        # Live fetch via allowlisted api.github.com client.
        if repo_override is not None:
            owner, name = validate_repo_slug(repo_override)
        else:
            resolved = await self.resolve_package(pkg, v_from, v_to)
            if resolved.repo is None:
                raise MCPToolError(
                    "not_found",
                    f"Cannot fetch {clean_path!r}: GitHub repository for {pkg!r} is unresolved.",
                    hint="Pass repo_override='owner/name' to specify the GitHub repository.",
                )
            owner, name = resolved.repo.owner, resolved.repo.name

        async with self._github_factory() as github:
            fetched = await github.get_file_at_tag(owner, name, clean_path, ref=clean_ref)
        if fetched is None:
            raise MCPToolError(
                "not_found",
                f"File {clean_path!r} was not found at ref {clean_ref!r} in {owner}/{name}.",
                hint="Verify the repository-relative path and tag/ref name.",
            )
        content, html_url = fetched
        return FileAtTagData(
            package=pkg,
            version_window=window,
            ref=clean_ref,
            path=clean_path,
            url=html_url,
            content=sanitize_upstream_text(content),
            source_mode_used="live",
        )

    def _get_retriever(self) -> Retriever:
        if self._retriever_override is not None:
            return self._retriever_override
        if self._built_retriever is not None:
            return self._built_retriever
        if self._chunk_store is None:
            raise MCPToolError(
                "not_found",
                "No retrieval chunk store is configured.",
                hint="Configure DATABASE_URL and run 'repo-analyst index' first.",
            )

        embedder = self._embedder or SentenceTransformerEmbedder(model_name=self._embedding_model)
        self._embedder = embedder

        base: Retriever
        if self.retrieval_mode == "vector":
            base = VectorRetriever(
                embedder=embedder,
                store=self._chunk_store,
                index_name=self.index_name,
            )
        elif self.retrieval_mode == "keyword":
            base = KeywordRetriever(store=self._chunk_store, index_name=self.index_name)
        else:
            base = HybridRetriever(
                vector_retriever=VectorRetriever(
                    embedder=embedder,
                    store=self._chunk_store,
                    index_name=self.index_name,
                ),
                keyword_retriever=KeywordRetriever(
                    store=self._chunk_store,
                    index_name=self.index_name,
                ),
            )

        if self._reranker_enabled:
            reranker = self._reranker or CrossEncoderReranker(model_name=self._reranker_model)
            self._reranker = reranker
            base = RerankingRetriever(
                base_retriever=base,
                reranker=reranker,
                candidate_top_n=self._reranker_top_n,
            )

        self._built_retriever = base
        return base

    def search_code_context(
        self,
        query: str,
        *,
        package: str,
        from_version: str,
        to_version: str,
        top_k: int,
        source_types: Sequence[str] | None = None,
    ) -> list[RetrievedChunk]:
        pkg = validate_package_name(package)
        v_from = validate_version(from_version)
        v_to = validate_version(to_version)
        cleaned_query = query.strip()
        if not cleaned_query:
            raise MCPToolError("invalid_input", "Search query must not be empty.")
        window = f"{v_from}..{v_to}"

        retriever = self._get_retriever()
        t0 = time.perf_counter()
        hits = retriever.retrieve(
            cleaned_query,
            top_k=top_k,
            package=pkg,
            version_window=window,
            source_types=source_types,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        get_current_tracer().record_retrieval(
            query=cleaned_query,
            mode=self.retrieval_mode,
            index_name=self.index_name,
            package=pkg,
            version_window=window,
            chunks=[
                {
                    "rank": idx + 1,
                    "chunk_id": hit.chunk.chunk_id,
                    "source_type": hit.chunk.source_type,
                    "url": hit.chunk.url,
                    "score": round(float(hit.score), 6),
                }
                for idx, hit in enumerate(hits)
            ],
            elapsed_ms=elapsed_ms,
        )
        return hits

    async def get_upgrade_signals(
        self,
        package: str,
        from_version: str,
        to_version: str,
        *,
        include_metadata: bool = True,
        include_api_diff: bool = True,
        repo_override: str | None = None,
        limits: "APIDiffLimits | None" = None,
    ) -> UpgradeSignalsData:
        from app.signals.api_diff import APIDiffLimits, diff_public_api
        from app.signals.metadata_diff import diff_package_metadata

        case, used = await self.get_case(
            package,
            from_version,
            to_version,
            repo_override=repo_override,
        )
        window = case.sync_state.version_window
        by_ver = {v.version: v for v in case.versions}

        metadata_batch = (
            diff_package_metadata(
                by_ver.get(case.sync_state.from_version),
                by_ver.get(case.sync_state.to_version),
                version_window=window,
                python_versions=self._python_versions,
            )
            if include_metadata
            else SignalBatch(complete=True)
        )

        if not include_api_diff:
            api_batch = SignalBatch(complete=True)
        else:
            file_contents = list(case.changed_file_contents)
            extra_notes: list[str] = []
            if case.file_contents_note:
                extra_notes.append(case.file_contents_note)
            resolved_limits = limits or APIDiffLimits(
                max_files=self._snapshot_caps.max_files,
                max_bytes_per_file=self._snapshot_caps.max_bytes_per_file,
                max_total_bytes=self._snapshot_caps.max_total_bytes,
            )
            if (
                not file_contents
                and case.compare_result is not None
                and (used == "live" or self.allow_live_fallback)
            ):
                caps = SnapshotFileCaps(
                    max_files=resolved_limits.max_files,
                    max_bytes_per_file=resolved_limits.max_bytes_per_file,
                    max_total_bytes=resolved_limits.max_total_bytes,
                )
                async with self._github_factory() as github:
                    file_contents, _, fetch_note = await fetch_changed_py_file_contents(
                        case, github, caps=caps
                    )
                if fetch_note:
                    extra_notes.append(fetch_note)

            api_batch = diff_public_api(
                file_contents,
                version_window=window,
                compare_result=case.compare_result,
                limits=resolved_limits,
            )
            if extra_notes or case.file_contents_truncated:
                merged_notes = [*api_batch.coverage_notes]
                for note in extra_notes:
                    if note not in merged_notes:
                        merged_notes.append(note)
                api_batch = api_batch.model_copy(
                    update={
                        "coverage_notes": merged_notes,
                        "truncated": api_batch.truncated or case.file_contents_truncated,
                        "complete": api_batch.complete and not case.file_contents_truncated,
                    }
                )

        return UpgradeSignalsData(
            package=case.sync_state.package,
            version_window=window,
            source_mode_used=used,
            metadata_batch=metadata_batch,
            api_batch=api_batch,
        )


def _resolved_from_case(case: IngestedCase, used: DataSourceMode) -> ResolvedPackageData:
    st = case.sync_state
    by_ver = {v.version: v for v in case.versions}
    repo = (
        RepoRef(
            owner=st.repo_owner,
            name=st.repo_name,
            source="project_urls",
            url=f"https://github.com/{st.repo_owner}/{st.repo_name}",
        )
        if st.repo_owner and st.repo_name
        else None
    )
    from_conf = (
        st.from_tag_confidence if st.from_tag_confidence in ("high", "medium", "none") else "none"
    )
    to_conf = st.to_tag_confidence if st.to_tag_confidence in ("high", "medium", "none") else "none"
    from_tag = TagMatch(
        version=st.from_version,
        tag=st.from_tag,
        matched=st.from_tag is not None,
        confidence=from_conf,  # type: ignore[arg-type]
        strategy="stored" if st.from_tag else "unmatched",
    )
    to_tag = TagMatch(
        version=st.to_version,
        tag=st.to_tag,
        matched=st.to_tag is not None,
        confidence=to_conf,  # type: ignore[arg-type]
        strategy="stored" if st.to_tag else "unmatched",
    )
    return ResolvedPackageData(
        package=st.package,
        from_version=st.from_version,
        to_version=st.to_version,
        version_window=st.version_window,
        source_mode_used=used,
        from_meta=by_ver.get(st.from_version),
        to_meta=by_ver.get(st.to_version),
        repo=repo,
        from_tag=from_tag,
        to_tag=to_tag,
        notes=list(st.notes),
    )


__all__ = [
    "DataSourceMode",
    "EvidenceDataSource",
    "FileAtTagData",
    "ResolvedPackageData",
    "RetrievalMode",
]
