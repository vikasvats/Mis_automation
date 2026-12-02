-- AEE Agent learns from the products people choose (the user's choices 2026-12-02):
--   * part_aliases: "this client writes KM-14530989-A for our AE1449" - used again at once (this client first; another
--     client's only when that text was only ever one SKU);
--   * aee_rules: prefixes / suffixes seen again and again ("KM" in front, "A" at the end). A rule is offered after 3
--     different examples and is used only after an admin approves it (one click). Rejected rules are never offered again.

CREATE TABLE IF NOT EXISTS part_aliases (
    party_key   TEXT        NOT NULL DEFAULT '',     -- '' = no client known (Orders & IMS Multiple search)
    party       TEXT        NOT NULL DEFAULT '',     -- the client's name as typed (shown)
    alias_norm  TEXT        NOT NULL,                -- the text as the client wrote it, only letters and digits
    alias       TEXT        NOT NULL,
    sku         TEXT        NOT NULL,
    times       INT         NOT NULL DEFAULT 1,
    first_by    TEXT        NOT NULL DEFAULT '',
    last_by     TEXT        NOT NULL DEFAULT '',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (party_key, alias_norm, sku)
);
CREATE INDEX IF NOT EXISTS part_aliases_norm ON part_aliases (alias_norm);

CREATE TABLE IF NOT EXISTS aee_rules (
    id          BIGSERIAL   PRIMARY KEY,
    kind        TEXT        NOT NULL CHECK (kind IN ('prefix', 'suffix')),
    value       TEXT        NOT NULL,                -- normalized: "KM", "A", "OEM"
    status      TEXT        NOT NULL DEFAULT 'learning' CHECK (status IN ('learning', 'approved', 'rejected')),
    decided_by  TEXT        NOT NULL DEFAULT '',
    decided_at  TIMESTAMPTZ,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (kind, value)
);

CREATE TABLE IF NOT EXISTS aee_rule_examples (
    rule_id      BIGINT      NOT NULL REFERENCES aee_rules (id) ON DELETE CASCADE,
    alias_norm   TEXT        NOT NULL,
    alias        TEXT        NOT NULL,
    party        TEXT        NOT NULL DEFAULT '',
    part_number  TEXT        NOT NULL,
    sku          TEXT        NOT NULL,
    at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (rule_id, alias_norm)
);
