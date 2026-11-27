-- Staff login: accounts, sessions, login log and an activity log ("who did what").
-- Passwords are stored only as Argon2 hashes; session cookies are stored only as SHA-256 hashes.

CREATE TABLE IF NOT EXISTS users (
    id                   SERIAL PRIMARY KEY,
    username             TEXT        NOT NULL UNIQUE CHECK (username = lower(username) AND username ~ '^[a-z0-9._-]{3,40}$'),
    full_name            TEXT        NOT NULL DEFAULT '',
    role                 TEXT        NOT NULL DEFAULT 'staff' CHECK (role IN ('admin', 'staff')),
    password_hash        TEXT        NOT NULL,
    must_change_password BOOLEAN     NOT NULL DEFAULT true,    -- set by an admin: changed at the first login
    totp_secret          TEXT,                                 -- two-step code secret (set up at the first login)
    totp_enabled         BOOLEAN     NOT NULL DEFAULT false,
    totp_last_step       BIGINT,                               -- a code can't be used twice
    is_active            BOOLEAN     NOT NULL DEFAULT true,
    failed_count         INT         NOT NULL DEFAULT 0,
    locked_until         TIMESTAMPTZ,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_by           TEXT        NOT NULL DEFAULT '',
    last_login_at        TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash    TEXT        PRIMARY KEY,                     -- sha256 of the cookie value
    user_id       INT         NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    stage         TEXT        NOT NULL DEFAULT 'ok' CHECK (stage IN ('totp', 'setup', 'ok')),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at    TIMESTAMPTZ NOT NULL,
    ip            TEXT        NOT NULL DEFAULT '',
    user_agent    TEXT        NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS sessions_user ON sessions (user_id);

CREATE TABLE IF NOT EXISTS auth_log (
    id        BIGSERIAL   PRIMARY KEY,
    at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    username  TEXT        NOT NULL DEFAULT '',
    event     TEXT        NOT NULL,          -- login_ok, login_bad, totp_bad, locked, logout, password_changed, ...
    ip        TEXT        NOT NULL DEFAULT '',
    detail    TEXT        NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS auth_log_at ON auth_log (at DESC);
CREATE INDEX IF NOT EXISTS auth_log_ip ON auth_log (ip, at DESC);

CREATE TABLE IF NOT EXISTS activity_log (
    id        BIGSERIAL   PRIMARY KEY,
    at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    username  TEXT        NOT NULL,
    method    TEXT        NOT NULL,
    path      TEXT        NOT NULL,
    status    INT         NOT NULL,
    ms        INT         NOT NULL DEFAULT 0,
    ip        TEXT        NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS activity_log_at ON activity_log (at DESC);
