CREATE TABLE IF NOT EXISTS package_repo_cache (
    package TEXT PRIMARY KEY,
    repo_owner TEXT NOT NULL,
    repo_name TEXT NOT NULL,
    repo_url TEXT NOT NULL,
    source TEXT NOT NULL,
    last_verified_at TIMESTAMPTZ NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_package_repo_cache_expires_at
    ON package_repo_cache (expires_at);

CREATE TABLE IF NOT EXISTS session_project_profiles (
    session_id TEXT PRIMARY KEY,
    python_version TEXT,
    pinned_packages JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
