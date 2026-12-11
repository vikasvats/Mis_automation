-- The two live picklist links (office / godown) staff open from WhatsApp without a login (the user's decision of
-- 2026-12-11). The secret part of the address; an admin can replace it, which stops the old link.
CREATE TABLE IF NOT EXISTS picklist_links (
    kind        TEXT        PRIMARY KEY CHECK (kind IN ('office', 'godown')),
    token       TEXT        NOT NULL UNIQUE,
    changed_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    changed_by  TEXT        NOT NULL DEFAULT ''
);
INSERT INTO picklist_links (kind, token)
VALUES ('office', replace(gen_random_uuid()::text, '-', '')), ('godown', replace(gen_random_uuid()::text, '-', ''))
ON CONFLICT (kind) DO NOTHING;
