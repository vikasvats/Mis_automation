-- "Make kit" on the BOM page (the user's process, 2026-11-30): the child items go Out in In/Out (Manual)1 with "BOM"
-- in P.O. NUMBER (column J), then the BOM parent comes In through In/Out (Form), as the staff do it by hand today.
-- Written through the PICKLIST sheet's own script (apps_script/PicklistApi.gs, action "kit"). Staff may take another
-- make of a child (e.g. AE12308 LJ bolts for AE11566); what was really taken out is kept here.

CREATE TABLE IF NOT EXISTS bom_kits (
    id           BIGSERIAL PRIMARY KEY,
    request_id   UUID        NOT NULL UNIQUE,      -- the page's id for this save: the same id twice = saved once
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    sent_at      TIMESTAMPTZ,
    username     TEXT        NOT NULL DEFAULT '',
    parent_sku   TEXT        NOT NULL,
    parent_name  TEXT        NOT NULL DEFAULT '',
    quantity     NUMERIC(14, 3) NOT NULL,          -- kits made
    kit_date     DATE        NOT NULL,
    party        TEXT        NOT NULL DEFAULT '',  -- In/Out (Manual)1 K / In/Out (Form) J (may be empty)
    po_number    TEXT        NOT NULL DEFAULT '',  -- In/Out (Form) P.O. NUMBER of the parent row (may be empty)
    children     JSONB       NOT NULL,             -- [{bom_sku, sku, qty, per_kit, other_make, stock}]
    status       TEXT        NOT NULL DEFAULT 'sending',   -- sending | sent | failed
    attempts     INT         NOT NULL DEFAULT 1,
    out_first_row INT,                             -- In/Out (Manual)1: the first child Out row
    out_rows     INT,
    in_row       INT,                              -- In/Out (Form): the parent In row
    warning      TEXT,
    error        TEXT
);
CREATE INDEX IF NOT EXISTS bom_kits_created ON bom_kits (created_at DESC);
CREATE INDEX IF NOT EXISTS bom_kits_parent ON bom_kits (parent_sku, created_at DESC);
