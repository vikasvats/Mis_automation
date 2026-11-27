-- Part number finder: part numbers you APPROVED for an item written without one
-- ("JCB345 carrier roller assy" -> 333/C6345). Written only when a person clicks "Use";
-- reused next time as a suggestion (free, no AI call). The AI never writes here by itself.
CREATE TABLE IF NOT EXISTS part_lookups (
    id              BIGSERIAL PRIMARY KEY,
    query_key       TEXT        NOT NULL UNIQUE,   -- normalised description, e.g. "jcb345 carrier roller assy"
    query_text      TEXT        NOT NULL,          -- as written the first time
    part_number     TEXT        NOT NULL,
    brand           TEXT,
    source_url      TEXT,
    times_approved  INT         NOT NULL DEFAULT 1 CHECK (times_approved >= 0),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_used_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
