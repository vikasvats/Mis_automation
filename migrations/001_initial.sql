-- Initial schema: products + import tracking.
CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE TABLE IF NOT EXISTS products (
    id               BIGSERIAL PRIMARY KEY,
    part_number      TEXT        NOT NULL,           -- as written in the sheet
    part_number_norm TEXT        NOT NULL UNIQUE,    -- app.utils.normalize_part_number()
    description      TEXT,
    sku              TEXT,                           -- MY sku (client sku is separate, step 4)
    unit             TEXT,                           -- MY unit
    extra            JSONB       NOT NULL DEFAULT '{}'::jsonb,  -- other sheet columns
    row_hash         TEXT        NOT NULL,
    is_active        BOOLEAN     NOT NULL DEFAULT true,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS products_pn_norm_trgm ON products USING gin (part_number_norm gin_trgm_ops);
CREATE INDEX IF NOT EXISTS products_desc_trgm    ON products USING gin (description gin_trgm_ops);

CREATE TABLE IF NOT EXISTS import_runs (
    id          BIGSERIAL PRIMARY KEY,
    source      TEXT        NOT NULL,
    status      TEXT        NOT NULL CHECK (status IN ('running', 'success', 'failed')),
    started_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ,
    rows_read   INT,
    inserted    INT,
    updated     INT,
    skipped     INT,
    deactivated INT,
    error_count INT,
    message     TEXT
);

CREATE TABLE IF NOT EXISTS import_errors (
    id         BIGSERIAL PRIMARY KEY,
    run_id     BIGINT NOT NULL REFERENCES import_runs(id) ON DELETE CASCADE,
    row_number INT    NOT NULL,
    message    TEXT   NOT NULL,
    data       JSONB
);

CREATE TABLE IF NOT EXISTS raw_import (
    id         BIGSERIAL PRIMARY KEY,
    run_id     BIGINT NOT NULL REFERENCES import_runs(id) ON DELETE CASCADE,
    row_number INT    NOT NULL,
    data       JSONB  NOT NULL
);
