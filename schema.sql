CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    auth_version INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS password_resets (
    user_id INTEGER PRIMARY KEY REFERENCES users(id),
    token_hash TEXT NOT NULL UNIQUE,
    issued INTEGER NOT NULL,
    expires INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS revoked_dj_sessions (
    token_hash TEXT PRIMARY KEY,
    expires INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS revoked_dj_sessions_expiry ON revoked_dj_sessions(expires);

CREATE TABLE IF NOT EXISTS sets (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('open', 'readonly', 'closed')),
    owner_id INTEGER REFERENCES users(id)
);

CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY,
    set_id TEXT NOT NULL REFERENCES sets(id),
    guest TEXT NOT NULL,
    created INTEGER NOT NULL,
    spotify_id TEXT NOT NULL,
    title TEXT NOT NULL,
    artists TEXT NOT NULL,
    art TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'played', 'dismissed', 'withdrawn'))
);

CREATE UNIQUE INDEX IF NOT EXISTS queued_track
ON requests (set_id, spotify_id) WHERE status = 'queued';

CREATE INDEX IF NOT EXISTS requests_by_set ON requests(set_id);

CREATE TABLE IF NOT EXISTS cooldowns (
    set_id TEXT NOT NULL REFERENCES sets(id),
    guest TEXT NOT NULL,
    next_at INTEGER NOT NULL,
    PRIMARY KEY (set_id, guest)
);

CREATE TABLE IF NOT EXISTS votes (
    request_id INTEGER NOT NULL REFERENCES requests(id),
    guest TEXT NOT NULL,
    value INTEGER NOT NULL CHECK (value IN (-1, 1)),
    PRIMARY KEY (request_id, guest)
);
