CREATE TABLE IF NOT EXISTS packages (
    name TEXT PRIMARY KEY,
    repo_owner TEXT,
    repo_name TEXT,
    repo_url TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS versions (
    package TEXT NOT NULL REFERENCES packages(name) ON DELETE CASCADE,
    version TEXT NOT NULL,
    version_window TEXT NOT NULL,
    requires_python TEXT,
    requires_dist JSONB NOT NULL DEFAULT '[]'::jsonb,
    upload_time TIMESTAMPTZ,
    yanked BOOLEAN NOT NULL DEFAULT FALSE,
    yanked_reason TEXT,
    project_urls JSONB NOT NULL DEFAULT '{}'::jsonb,
    home_page TEXT,
    pypi_url TEXT NOT NULL,
    PRIMARY KEY (package, version, version_window)
);

CREATE TABLE IF NOT EXISTS releases (
    package TEXT NOT NULL REFERENCES packages(name) ON DELETE CASCADE,
    version_window TEXT NOT NULL,
    tag_name TEXT NOT NULL,
    name TEXT,
    body TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL,
    published_at TIMESTAMPTZ,
    prerelease BOOLEAN NOT NULL DEFAULT FALSE,
    draft BOOLEAN NOT NULL DEFAULT FALSE,
    PRIMARY KEY (package, version_window, tag_name)
);

CREATE TABLE IF NOT EXISTS changelog_sections (
    package TEXT NOT NULL REFERENCES packages(name) ON DELETE CASCADE,
    version_window TEXT NOT NULL,
    source_path TEXT NOT NULL,
    heading TEXT NOT NULL,
    version TEXT,
    body TEXT NOT NULL,
    url TEXT NOT NULL,
    PRIMARY KEY (package, version_window, source_path, heading)
);

CREATE TABLE IF NOT EXISTS compare_results (
    package TEXT NOT NULL REFERENCES packages(name) ON DELETE CASCADE,
    version_window TEXT NOT NULL,
    base_tag TEXT NOT NULL,
    head_tag TEXT NOT NULL,
    url TEXT NOT NULL,
    total_commits INTEGER NOT NULL DEFAULT 0,
    commits JSONB NOT NULL DEFAULT '[]'::jsonb,
    files JSONB NOT NULL DEFAULT '[]'::jsonb,
    commits_truncated BOOLEAN NOT NULL DEFAULT FALSE,
    files_truncated BOOLEAN NOT NULL DEFAULT FALSE,
    PRIMARY KEY (package, version_window)
);

CREATE TABLE IF NOT EXISTS pull_requests (
    package TEXT NOT NULL REFERENCES packages(name) ON DELETE CASCADE,
    version_window TEXT NOT NULL,
    number INTEGER NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL,
    merged_at TIMESTAMPTZ,
    labels JSONB NOT NULL DEFAULT '[]'::jsonb,
    author TEXT,
    PRIMARY KEY (package, version_window, number)
);

CREATE TABLE IF NOT EXISTS issues (
    package TEXT NOT NULL REFERENCES packages(name) ON DELETE CASCADE,
    version_window TEXT NOT NULL,
    number INTEGER NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL,
    state TEXT NOT NULL,
    created_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ,
    labels JSONB NOT NULL DEFAULT '[]'::jsonb,
    comments INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (package, version_window, number)
);

CREATE TABLE IF NOT EXISTS sync_state (
    package TEXT NOT NULL REFERENCES packages(name) ON DELETE CASCADE,
    version_window TEXT NOT NULL,
    from_version TEXT NOT NULL,
    to_version TEXT NOT NULL,
    repo_owner TEXT,
    repo_name TEXT,
    from_tag TEXT,
    to_tag TEXT,
    from_tag_confidence TEXT NOT NULL DEFAULT 'none',
    to_tag_confidence TEXT NOT NULL DEFAULT 'none',
    status TEXT NOT NULL,
    truncated JSONB NOT NULL DEFAULT '{}'::jsonb,
    etags JSONB NOT NULL DEFAULT '{}'::jsonb,
    notes JSONB NOT NULL DEFAULT '[]'::jsonb,
    synced_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (package, version_window)
);
