-- ONE live picklist link for all warehouses (the user's decision of 2026-12-12): staff of the office and the godown
-- open the same link without a login and see every order as a sheet; after logging in there they mark items as picked.
-- The secret part of its address; an admin can replace it (the old address stops at once).
CREATE TABLE IF NOT EXISTS picklist_share (
    id          INT         PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    token       TEXT        NOT NULL UNIQUE,
    changed_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    changed_by  TEXT        NOT NULL DEFAULT ''
);
INSERT INTO picklist_share (id, token) VALUES (1, replace(gen_random_uuid()::text, '-', '')) ON CONFLICT (id) DO NOTHING;
