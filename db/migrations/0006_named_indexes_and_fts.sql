ALTER TABLE chunk_indexes
    ADD COLUMN IF NOT EXISTS config_json JSONB NOT NULL DEFAULT '{}'::jsonb;

ALTER TABLE chunks
    ADD COLUMN IF NOT EXISTS index_name TEXT NOT NULL DEFAULT 'default';

ALTER TABLE chunks
    DROP CONSTRAINT IF EXISTS chunks_pkey;

ALTER TABLE chunks
    ADD CONSTRAINT chunks_pkey PRIMARY KEY (index_name, chunk_id);

ALTER TABLE chunks
    ADD COLUMN IF NOT EXISTS fts_vector TSVECTOR
    GENERATED ALWAYS AS (
        to_tsvector('simple', coalesce(title, '') || ' ' || content)
    ) STORED;

CREATE INDEX IF NOT EXISTS idx_chunks_fts
    ON chunks USING gin (fts_vector);

CREATE INDEX IF NOT EXISTS idx_chunks_index_pkg_window
    ON chunks (index_name, package, version_window);

DROP INDEX IF EXISTS idx_chunks_embedding_hnsw;

CREATE INDEX IF NOT EXISTS idx_chunks_embedding_hnsw
    ON chunks USING hnsw ((embedding::vector(384)) vector_cosine_ops)
    WHERE index_name = 'default';
