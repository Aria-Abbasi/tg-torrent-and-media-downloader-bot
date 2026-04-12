-- Schema for the download console. Every statement is idempotent so the
-- application can safely initialize an existing database on every boot.

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS downloads (
    id              TEXT PRIMARY KEY,
    user_id         INTEGER NOT NULL,
    chat_id         INTEGER NOT NULL,
    message_id      INTEGER,
    source_url      TEXT NOT NULL,
    kind            TEXT NOT NULL CHECK (kind IN ('http_file', 'magnet', 'torrent', 'media')),
    engine          TEXT NOT NULL CHECK (engine IN ('aria2', 'ytdlp')),
    title           TEXT NOT NULL,
    format_key      TEXT,
    format_label    TEXT,
    state           TEXT NOT NULL CHECK (
        state IN ('queued', 'active', 'paused', 'completed', 'failed', 'cancelled')
    ),
    engine_gid      TEXT,
    total_bytes     INTEGER NOT NULL DEFAULT 0 CHECK (total_bytes >= 0),
    completed_bytes INTEGER NOT NULL DEFAULT 0 CHECK (completed_bytes >= 0),
    speed_bps       INTEGER NOT NULL DEFAULT 0 CHECK (speed_bps >= 0),
    connections     INTEGER NOT NULL DEFAULT 0 CHECK (connections >= 0),
    file_path       TEXT,
    error           TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    started_at      TEXT,
    finished_at     TEXT
);

CREATE INDEX IF NOT EXISTS idx_downloads_user_created
    ON downloads (user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_downloads_state
    ON downloads (state, updated_at);
CREATE INDEX IF NOT EXISTS idx_downloads_gid
    ON downloads (engine_gid);

CREATE TABLE IF NOT EXISTS download_links (
    link_id     TEXT PRIMARY KEY,
    download_id TEXT NOT NULL REFERENCES downloads (id) ON DELETE CASCADE,
    user_id     INTEGER NOT NULL,
    expires_at  TEXT NOT NULL,
    max_uses    INTEGER NOT NULL DEFAULT 1 CHECK (max_uses >= 1),
    uses        INTEGER NOT NULL DEFAULT 0 CHECK (uses >= 0),
    revoked     INTEGER NOT NULL DEFAULT 0 CHECK (revoked IN (0, 1)),
    created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_links_download
    ON download_links (download_id);
CREATE INDEX IF NOT EXISTS idx_links_expiry
    ON download_links (expires_at);
