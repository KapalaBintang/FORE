from datetime import UTC, date, datetime

import psycopg
import pytest
from psycopg import sql

from app.config import Settings
from app.db.chunk_store import PostgresChunkStore, hnsw_index_name_for
from app.db.llm_store import LLMUsageRecord, PostgresLLMStore
from app.db.migrations import run_migrations
from app.db.repository import PostgresIngestionStore
from app.ingestion.models import (
    ChangedFile,
    ChangelogSection,
    CommitSummary,
    CompareResult,
    Issue,
    PackageVersion,
    PullRequest,
    Release,
    RepoRef,
    SyncState,
)
from app.retrieval.embedder import HashEmbedder
from app.retrieval.exceptions import EmbeddingModelMismatchError
from app.retrieval.keyword import KeywordRetriever
from app.retrieval.models import Chunk
from app.retrieval.vector import VectorRetriever


def _postgres_url_or_skip() -> str:
    url = Settings().database_url
    try:
        with psycopg.connect(url, connect_timeout=2):
            return url
    except psycopg.OperationalError:
        pytest.skip("Postgres is not reachable at DATABASE_URL")


def test_migrations_and_idempotent_upserts_against_postgres() -> None:
    url = _postgres_url_or_skip()

    run_migrations(url)
    assert run_migrations(url) == []

    store = PostgresIngestionStore(url)
    pkg = "__test_idempotent_pkg__"
    window = "1.0.0..2.0.0"
    now = datetime(2026, 2, 1, 12, 0, tzinfo=UTC)

    repo = RepoRef(
        owner="org",
        name="demo",
        source="project_urls",
        url="https://github.com/org/demo",
    )
    v1 = PackageVersion(
        package=pkg,
        version="1.0.0",
        requires_python=">=3.10",
        requires_dist=["httpx>=0.27"],
        upload_time=now,
        pypi_url=f"https://pypi.org/project/{pkg}/1.0.0/",
    )
    rel = Release(
        package=pkg,
        version_window=window,
        tag_name="v2.0.0",
        name="2.0.0",
        body="Breaking release",
        url="https://github.com/org/demo/releases/tag/v2.0.0",
        published_at=now,
    )
    sec = ChangelogSection(
        package=pkg,
        version_window=window,
        source_path="CHANGELOG.md",
        heading="2.0.0",
        version="2.0.0",
        body="Removed old API",
        url="https://github.com/org/demo/blob/v2.0.0/CHANGELOG.md",
    )
    cmp_res = CompareResult(
        package=pkg,
        version_window=window,
        base_tag="v1.0.0",
        head_tag="v2.0.0",
        url="https://github.com/org/demo/compare/v1.0.0...v2.0.0",
        total_commits=1,
        commits=[
            CommitSummary(
                sha="deadbeef",
                message="Break it",
                url="https://github.com/org/demo/commit/deadbeef",
            )
        ],
        files=[ChangedFile(filename="demo.py", status="modified", changes=5)],
    )
    pr = PullRequest(
        package=pkg,
        version_window=window,
        number=11,
        title="Breaking PR",
        url="https://github.com/org/demo/pull/11",
        merged_at=now,
        labels=["breaking"],
    )
    issue = Issue(
        package=pkg,
        version_window=window,
        number=22,
        title="Regression report",
        url="https://github.com/org/demo/issues/22",
        state="open",
        created_at=now,
    )
    state = SyncState(
        package=pkg,
        from_version="1.0.0",
        to_version="2.0.0",
        version_window=window,
        repo_owner="org",
        repo_name="demo",
        from_tag="v1.0.0",
        to_tag="v2.0.0",
        from_tag_confidence="high",
        to_tag_confidence="high",
        status="complete",
        truncated={"commits": False},
        etags={"https://api.github.com/repos/org/demo/releases": '"e1"'},
        synced_at=now,
    )

    try:
        for _ in range(2):
            store.upsert_package(pkg, repo)
            store.upsert_version(v1, window)
            store.upsert_releases([rel])
            store.upsert_changelog_sections([sec])
            store.upsert_compare_result(cmp_res)
            store.upsert_pull_requests([pr])
            store.upsert_issues([issue])
            store.upsert_sync_state(state)

        loaded = store.load_case_data(pkg, window)
        assert loaded is not None
        assert len(loaded.versions) == 1
        assert len(loaded.releases) == 1
        assert len(loaded.changelog_sections) == 1
        assert loaded.compare_result is not None
        assert loaded.compare_result.total_commits == 1
        assert len(loaded.pull_requests) == 1
        assert len(loaded.issues) == 1
        assert loaded.sync_state.etags == state.etags
    finally:
        with psycopg.connect(url) as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM packages WHERE name = %s", (pkg,))
            conn.commit()


def test_llm_store_quota_cache_and_usage_against_postgres() -> None:
    url = _postgres_url_or_skip()
    run_migrations(url)

    store = PostgresLLMStore(url)
    test_day = date(2099, 12, 31)
    test_key = "__test_llm_cache_key__"
    test_model = "__test_model__:free"

    try:
        assert store.get_daily_count(test_day) == 0
        assert store.increment_daily_count(test_day) == 1
        assert store.increment_daily_count(test_day) == 2
        assert store.get_daily_count(test_day) == 2

        assert store.get_cached_response(test_key) is None
        store.put_cached_response(test_key, test_model, {"text": "OK", "model": test_model})
        assert store.get_cached_response(test_key) == {"text": "OK", "model": test_model}

        store.record_usage(
            LLMUsageRecord(
                utc_date=test_day,
                model=test_model,
                prompt_tokens=10,
                completion_tokens=4,
                latency_ms=123.4,
                cache_hit=False,
            )
        )
        with psycopg.connect(url) as conn, conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM llm_usage WHERE model = %s", (test_model,))
            row = cur.fetchone()
            assert row is not None and row[0] == 1
    finally:
        with psycopg.connect(url) as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM llm_daily_quota WHERE utc_date = %s", (test_day,))
            cur.execute("DELETE FROM llm_cache WHERE cache_key = %s", (test_key,))
            cur.execute("DELETE FROM llm_usage WHERE model = %s", (test_model,))
            conn.commit()


def test_chunk_store_hnsw_search_and_model_mismatch_against_postgres() -> None:
    url = _postgres_url_or_skip()
    run_migrations(url)

    store = PostgresChunkStore(url)
    embedder = HashEmbedder(model_name="test/hash-8", dimension=8)
    idx = "__test_hnsw_8__"
    idx_sql_name = hnsw_index_name_for(idx)
    pkg = "__test_chunk_pkg__"
    window = "1.0.0..2.0.0"

    chunks = [
        Chunk(
            chunk_id="__test_chunk_1__",
            package=pkg,
            version_window=window,
            source_type="changelog",
            source_id="CHANGELOG.md#2.0.0",
            url="https://github.com/org/demo/blob/v2.0.0/CHANGELOG.md",
            normalized_url="https://github.com/org/demo/blob/v2.0.0/CHANGELOG.md",
            content="Removed proxies argument from Client constructor.",
            token_count=6,
            chunk_index=0,
        ),
        Chunk(
            chunk_id="__test_chunk_2__",
            package=pkg,
            version_window=window,
            source_type="issue",
            source_id="issue-42",
            url="https://github.com/org/demo/issues/42",
            normalized_url="https://github.com/org/demo/issues/42",
            content="Documentation typo in quickstart README.",
            token_count=5,
            chunk_index=0,
        ),
    ]
    embeddings = embedder.embed_texts([c.content for c in chunks])

    try:
        store.ensure_index(
            embedding_model=embedder.model_name,
            embedding_dim=embedder.dimension,
            chunker_name="fixed_300_50",
            index_name=idx,
            embedder_max_seq_length=512,
            chunks_exceeding_max_length=1,
            rebuild=True,
        )
        meta = store.get_index_metadata(index_name=idx)
        assert meta is not None
        assert meta.embedder_max_seq_length == 512
        assert meta.chunks_exceeding_max_length == 1
        # Idempotent upsert twice produces no duplicates.
        store.upsert_chunks(
            chunks,
            embeddings,
            embedding_model=embedder.model_name,
            embedding_dim=embedder.dimension,
            index_name=idx,
        )
        store.upsert_chunks(
            chunks,
            embeddings,
            embedding_model=embedder.model_name,
            embedding_dim=embedder.dimension,
            index_name=idx,
        )
        assert store.count_chunks(package=pkg, version_window=window, index_name=idx) == 2

        q_vec = embedder.embed_query("Removed proxies argument from Client")
        hits = store.search_vector(
            q_vec,
            embedding_model=embedder.model_name,
            embedding_dim=embedder.dimension,
            top_k=2,
            package=pkg,
            version_window=window,
            index_name=idx,
        )
        assert len(hits) == 2
        assert hits[0].chunk.chunk_id == "__test_chunk_1__"
        assert hits[0].score >= hits[1].score

        with pytest.raises(EmbeddingModelMismatchError):
            store.search_vector(
                q_vec,
                embedding_model="different/model",
                embedding_dim=embedder.dimension,
                index_name=idx,
            )
    finally:
        with psycopg.connect(url) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("DROP INDEX IF EXISTS {}").format(sql.Identifier(idx_sql_name)))
            cur.execute("DELETE FROM chunks WHERE index_name = %s", (idx,))
            cur.execute("DELETE FROM chunk_indexes WHERE index_name = %s", (idx,))
            conn.commit()


def test_vector_query_explain_matches_hnsw_index_expression() -> None:
    url = _postgres_url_or_skip()
    run_migrations(url)

    store = PostgresChunkStore(url)
    embedder = HashEmbedder(model_name="test/explain-8", dimension=8)
    idx = "__test_explain_8__"
    idx_sql_name = hnsw_index_name_for(idx)
    pkg = "__test_explain_pkg__"
    window = "1.0.0..2.0.0"
    chunks = [
        Chunk(
            chunk_id=f"__test_explain_{i}__",
            package=pkg,
            version_window=window,
            source_type="changelog",
            source_id=f"sec-{i}",
            url=f"https://github.com/org/demo/issues/{i}",
            normalized_url=f"https://github.com/org/demo/issues/{i}",
            content=f"Breaking change number {i} removing API symbol_{i}",
            token_count=7,
            chunk_index=0,
        )
        for i in range(10)
    ]
    embeddings = embedder.embed_texts([c.content for c in chunks])

    try:
        store.ensure_index(
            embedding_model=embedder.model_name,
            embedding_dim=embedder.dimension,
            chunker_name="fixed_300_50",
            index_name=idx,
            rebuild=True,
        )
        store.upsert_chunks(
            chunks,
            embeddings,
            embedding_model=embedder.model_name,
            embedding_dim=embedder.dimension,
            index_name=idx,
        )

        q_vec = embedder.embed_query("Breaking change removing API")
        query, params = store.build_vector_search_query(
            q_vec,
            embedding_dim=embedder.dimension,
            top_k=5,
            index_name=idx,
        )

        with psycopg.connect(url) as conn, conn.cursor() as cur:
            cur.execute("ANALYZE chunks")
            cur.execute(
                "SELECT indexdef FROM pg_indexes WHERE indexname = %s",
                (idx_sql_name,),
            )
            idx_row = cur.fetchone()
            assert idx_row is not None
            indexdef = str(idx_row[0])
            assert "USING hnsw" in indexdef
            assert "vector(8)" in indexdef
            assert "vector_cosine_ops" in indexdef

            # On tiny corpora Postgres's cost planner may prefer a sequential/btree scan + sort
            # over traversing the HNSW graph; disabling seqscan/bitmapscan/sort proves the query
            # expression is structurally eligible for the cosine HNSW expression index.
            cur.execute("SET LOCAL enable_seqscan = off")
            cur.execute("SET LOCAL enable_bitmapscan = off")
            cur.execute("SET LOCAL enable_sort = off")
            explain_sql = sql.SQL("EXPLAIN ") + query
            cur.execute(explain_sql, params)
            plan_lines = [str(row[0]) for row in cur.fetchall()]
            plan_text = "\n".join(plan_lines)

        assert f"Index Scan using {idx_sql_name}" in plan_text
        assert "((embedding)::vector(8) <=>" in plan_text
    finally:
        with psycopg.connect(url) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("DROP INDEX IF EXISTS {}").format(sql.Identifier(idx_sql_name)))
            cur.execute("DELETE FROM chunks WHERE index_name = %s", (idx,))
            cur.execute("DELETE FROM chunk_indexes WHERE index_name = %s", (idx,))
            conn.commit()


def test_filtered_search_returns_k_results_when_filter_drops_most_candidates() -> None:
    url = _postgres_url_or_skip()
    run_migrations(url)

    store = PostgresChunkStore(url)
    idx = "__test_filter_8__"
    idx_sql_name = hnsw_index_name_for(idx)
    target_pkg = "__test_filter_pkg__"
    distractor_pkg = "__test_distractor_pkg__"
    target_window = "1.0.0..2.0.0"

    class _FixedDimEmbedder:
        model_name = "test/filter-8"
        dimension = 8
        max_seq_length = 512

        def count_tokens(self, text: str) -> int:
            return len(text.split())

        def embed_texts(self, texts: list[str]) -> list[list[float]]:
            return [[1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0] for _ in texts]

        def embed_query(self, query: str) -> list[float]:
            _ = query
            return [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]

    chunks: list[Chunk] = []
    vectors: list[list[float]] = []

    # 153 distractors clustered near the query vector (far beyond hnsw.ef_search = 40).
    for i in range(153):
        pkg_name = distractor_pkg if i % 3 != 0 else target_pkg
        window = target_window if i % 3 != 1 else "0.9.0..1.0.0"
        src_type = "issue" if pkg_name == target_pkg and window == target_window else "changelog"
        chunks.append(
            Chunk(
                chunk_id=f"__test_filt_dist_{i}__",
                package=pkg_name,
                version_window=window,
                source_type=src_type,
                source_id=f"dist-{i}",
                url=f"https://github.com/org/other/issues/{i}",
                normalized_url=f"https://github.com/org/other/issues/{i}",
                content=f"Distractor chunk {i}",
                token_count=3,
                chunk_index=0,
            )
        )
        vectors.append([1.0, 0.001 * (i + 1), 0.0, 0.0, 0.0, 0.0, 0.0, 0.0])

    # 7 matching targets farther from the query than all 153 distractors.
    for i in range(7):
        chunks.append(
            Chunk(
                chunk_id=f"__test_filt_target_{i}__",
                package=target_pkg,
                version_window=target_window,
                source_type="changelog",
                source_id=f"target-{i}",
                url=f"https://github.com/org/demo/blob/v2.0.0/CHANGELOG.md#{i}",
                normalized_url="https://github.com/org/demo/blob/v2.0.0/CHANGELOG.md",
                content=f"Target breaking change {i}",
                token_count=4,
                chunk_index=i,
            )
        )
        vectors.append([0.3, 0.9 - 0.05 * i, 0.1 * i, 0.0, 0.0, 0.0, 0.0, 0.0])

    try:
        store.ensure_index(
            embedding_model=_FixedDimEmbedder.model_name,
            embedding_dim=_FixedDimEmbedder.dimension,
            chunker_name="fixed_300_50",
            index_name=idx,
            rebuild=True,
        )
        store.upsert_chunks(
            chunks,
            vectors,
            embedding_model=_FixedDimEmbedder.model_name,
            embedding_dim=_FixedDimEmbedder.dimension,
            index_name=idx,
        )

        # Verify retriever returns all k=5 filtered results in descending score order.
        retriever = VectorRetriever(embedder=_FixedDimEmbedder(), store=store, index_name=idx)
        hits = retriever.retrieve(
            "breaking",
            top_k=5,
            package=target_pkg,
            version_window=target_window,
            source_types=["changelog"],
        )
        assert len(hits) == 5
        assert all(h.chunk.package == target_pkg for h in hits)
        assert all(h.chunk.version_window == target_window for h in hits)
        assert all(h.chunk.source_type == "changelog" for h in hits)
        assert [h.score for h in hits] == sorted((h.score for h in hits), reverse=True)

        # Also verify the forced HNSW path (ef_search=10 < 153 distractors) still returns k=5
        # when hnsw.iterative_scan = strict_order is active.
        q_vec = _FixedDimEmbedder().embed_query("breaking")
        query, params = store.build_vector_search_query(
            q_vec,
            embedding_dim=8,
            top_k=5,
            package=target_pkg,
            version_window=target_window,
            source_types=["changelog"],
            index_name=idx,
        )
        with psycopg.connect(url) as conn, conn.cursor() as cur:
            cur.execute("ANALYZE chunks")
            cur.execute("SET LOCAL enable_seqscan = off")
            cur.execute("SET LOCAL enable_bitmapscan = off")
            cur.execute("SET LOCAL hnsw.ef_search = 10")
            cur.execute("SET LOCAL hnsw.iterative_scan = strict_order")
            cur.execute(query, params)
            iterative_rows = cur.fetchall()
        assert len(iterative_rows) == 5
    finally:
        with psycopg.connect(url) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("DROP INDEX IF EXISTS {}").format(sql.Identifier(idx_sql_name)))
            cur.execute("DELETE FROM chunks WHERE index_name = %s", (idx,))
            cur.execute("DELETE FROM chunk_indexes WHERE index_name = %s", (idx,))
            conn.commit()


def test_postgres_fts_simple_preserves_identifiers_and_named_indexes_stay_isolated() -> None:
    url = _postgres_url_or_skip()
    run_migrations(url)

    store = PostgresChunkStore(url)
    emb_a = HashEmbedder(model_name="test/fts-8", dimension=8)
    emb_b = HashEmbedder(model_name="test/fts-16", dimension=16)
    pkg = "__test_fts_pkg__"
    window = "0.27.0..0.28.0"

    chunks = [
        Chunk(
            chunk_id="__test_fts_1__",
            package=pkg,
            version_window=window,
            source_type="changelog",
            source_id="sec-1",
            url="https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md",
            normalized_url="https://github.com/encode/httpx/blob/0.28.0/CHANGELOG.md",
            title="0.28.0",
            content=(
                "Removed proxies from httpx.AsyncClient and dropped Python 3.8 in 0.28.0. "
                "Also renamed pydantic.BaseModel.model_validate helper."
            ),
            token_count=16,
            chunk_index=0,
        ),
        Chunk(
            chunk_id="__test_fts_2__",
            package=pkg,
            version_window=window,
            source_type="issue",
            source_id="issue-2",
            url="https://github.com/encode/httpx/issues/2",
            normalized_url="https://github.com/encode/httpx/issues/2",
            title="Docs",
            content="Typo fix in contributing guide.",
            token_count=5,
            chunk_index=0,
        ),
    ]

    idx_a = "__test_idx_a__"
    idx_b = "__test_idx_b__"

    try:
        store.ensure_index(
            embedding_model=emb_a.model_name,
            embedding_dim=emb_a.dimension,
            chunker_name="fixed_300_50",
            config={"name": "exp_a"},
            rebuild=True,
            index_name=idx_a,
        )
        store.upsert_chunks(
            chunks,
            emb_a.embed_texts([c.content for c in chunks]),
            embedding_model=emb_a.model_name,
            embedding_dim=emb_a.dimension,
            index_name=idx_a,
        )

        # Second named index with a DIFFERENT dimension coexists without overwriting idx_a.
        store.ensure_index(
            embedding_model=emb_b.model_name,
            embedding_dim=emb_b.dimension,
            chunker_name="semantic_t0.72_m512",
            config={"name": "exp_b"},
            rebuild=True,
            index_name=idx_b,
        )
        store.upsert_chunks(
            [chunks[1]],
            emb_b.embed_texts([chunks[1].content]),
            embedding_model=emb_b.model_name,
            embedding_dim=emb_b.dimension,
            index_name=idx_b,
        )

        assert store.count_chunks(package=pkg, index_name=idx_a) == 2
        assert store.count_chunks(package=pkg, index_name=idx_b) == 1
        meta_a = store.get_index_metadata(idx_a)
        assert meta_a is not None and meta_a.config == {"name": "exp_a"}

        # Postgres 'simple' FTS finds dotted identifiers and version strings unstemmed.
        kw = KeywordRetriever(store=store, index_name=idx_a)
        hits_ident = kw.retrieve(
            "httpx.AsyncClient pydantic.BaseModel.model_validate 0.28.0",
            top_k=5,
            package=pkg,
            version_window=window,
        )
        assert len(hits_ident) == 1
        assert hits_ident[0].chunk.chunk_id == "__test_fts_1__"
        assert hits_ident[0].score > 0.0

        # Version string alone ('3.8') is preserved by 'simple' config.
        hits_ver = kw.retrieve("3.8", top_k=5, package=pkg)
        assert [h.chunk.chunk_id for h in hits_ver] == ["__test_fts_1__"]
    finally:
        with psycopg.connect(url) as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM chunks WHERE index_name IN (%s, %s)", (idx_a, idx_b))
            cur.execute("DELETE FROM chunk_indexes WHERE index_name IN (%s, %s)", (idx_a, idx_b))
            conn.commit()


def test_async_postgres_checkpointer_persists_and_resumes_on_windows() -> None:
    url = _postgres_url_or_skip()
    run_migrations(url)

    from app.agent.checkpointer import make_thread_id, open_checkpointer, run_async
    from app.agent.graph import build_agent_graph, build_run_config
    from app.agent.state import initial_agent_state
    from tests.test_agent_graph import FakeToolGateway, _happy_responses

    tid = make_thread_id("httpx", "0.27.0", "0.28.0", session_id="pg_checkpoint_test")

    async def _run() -> None:
        gw = FakeToolGateway(_happy_responses())
        async with open_checkpointer(mode="postgres", database_url=url) as saver:
            assert saver is not None
            compiled = build_agent_graph(gw, checkpointer=saver)
            config = build_run_config(recursion_limit=30, checkpointer=saver, thread_id=tid)
            init = initial_agent_state("httpx", "0.27.0", "0.28.0", thread_id=tid)

            final = await compiled.ainvoke(init, config=config)
            assert final["stop_reason"] == "collected_evidence_only"

            persisted = await compiled.aget_state(config)
            assert persisted.values["package"] == "httpx"
            assert persisted.values["stop_reason"] == "collected_evidence_only"

            calls_before = len(gw.calls)
            resumed = await compiled.ainvoke(None, config=config)
            assert len(gw.calls) == calls_before
            assert resumed["stop_reason"] == "collected_evidence_only"

    run_async(_run())


def test_postgres_memory_store_repo_cache_expiry_and_session_cleanup() -> None:
    from datetime import timedelta

    from app.memory.policy import SessionProjectProfile, make_repo_cache_entry
    from app.memory.store import PostgresMemoryStore

    url = _postgres_url_or_skip()
    run_migrations(url)

    store = PostgresMemoryStore(url)
    pkg = "__test_memory_pkg__"
    sid = "__test_memory_session__"
    t0 = datetime(2026, 3, 1, 0, 0, tzinfo=UTC)

    try:
        entry = make_repo_cache_entry(
            package=pkg,
            repo_owner="acme",
            repo_name="demo",
            source="project_urls",
            ttl_days=5,
            now=t0,
        )
        store.put_repo_cache(entry)

        fresh = store.get_repo_cache(pkg, now=t0 + timedelta(days=2))
        assert fresh is not None
        assert fresh.repo_owner == "acme"
        assert fresh.unverified_context is True
        assert fresh.citable_as_evidence is False

        expired = store.get_repo_cache(pkg, now=t0 + timedelta(days=6))
        assert expired is None

        with store.session_scope(sid):
            store.put_session_profile(
                SessionProjectProfile(
                    session_id=sid,
                    python_version="3.12",
                    pinned_packages={"httpx": "==0.27.0"},
                )
            )
            loaded = store.get_session_profile(sid)
            assert loaded is not None
            assert loaded.python_version == "3.12"
            assert loaded.pinned_packages == {"httpx": "==0.27.0"}

        assert store.get_session_profile(sid) is None
    finally:
        with psycopg.connect(url) as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM package_repo_cache WHERE package = %s", (pkg,))
            cur.execute("DELETE FROM session_project_profiles WHERE session_id = %s", (sid,))
            conn.commit()
