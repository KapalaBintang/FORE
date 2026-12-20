ALTER TABLE chunk_indexes
    ADD COLUMN IF NOT EXISTS embedder_max_seq_length INTEGER,
    ADD COLUMN IF NOT EXISTS chunks_exceeding_max_length INTEGER NOT NULL DEFAULT 0;
