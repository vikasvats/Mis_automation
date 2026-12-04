-- New BOMs and changed BOMs made on the platform (the user's answers, 2026-12-04):
--   * staff save them without an admin's approval;
--   * they must also be pasted into the AEE BOM / Full Kitting sheet (the platform shows the rows to paste: it cannot
--     write that sheet);
--   * a BOM from the sheet may be changed here too (to fix the "not clear" lines as well);
--   * Make kit uses only what is in the sheet: a change counts once an uploaded sheet shows the same child items
--     ("in the sheet"); until then Make kit still uses the sheet's own BOM.
CREATE TABLE IF NOT EXISTS bom_changes (
    id            BIGSERIAL PRIMARY KEY,
    parent_sku    TEXT        NOT NULL,              -- upper case, an ITEM LIST SKU
    sheet_key     TEXT        NOT NULL DEFAULT '',   -- the BOM in the sheet this replaces (parent SKU or name:...); '' = new
    kind          TEXT        NOT NULL CHECK (kind IN ('new', 'change')),
    lines         JSONB       NOT NULL,              -- [{"sku", "qty", "unit"}] in order
    note          TEXT        NOT NULL DEFAULT '',
    status        TEXT        NOT NULL DEFAULT 'waiting' CHECK (status IN ('waiting', 'in_sheet', 'cancelled')),
    created_by    TEXT        NOT NULL DEFAULT '',
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_by    TEXT        NOT NULL DEFAULT '',
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    closed_by     TEXT        NOT NULL DEFAULT '',   -- who uploaded the sheet that had it / who cancelled it
    closed_at     TIMESTAMPTZ,
    closed_import BIGINT REFERENCES bom_imports (id)
);
-- one open change per BOM product: saving again changes it
CREATE UNIQUE INDEX IF NOT EXISTS bom_changes_one_waiting ON bom_changes (parent_sku) WHERE status = 'waiting';

-- every save / cancel / "in the sheet", with the child items at that moment
CREATE TABLE IF NOT EXISTS bom_change_log (
    id         BIGSERIAL PRIMARY KEY,
    change_id  BIGINT      NOT NULL REFERENCES bom_changes (id),
    at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    username   TEXT        NOT NULL DEFAULT '',
    action     TEXT        NOT NULL,                 -- created / changed / cancelled / in the sheet
    lines      JSONB
);
CREATE INDEX IF NOT EXISTS bom_change_log_change ON bom_change_log (change_id);

-- the SKUs in the sheet's FG and Raw Material tabs at each upload (NULL = not read: uploaded before 2026-12-04),
-- to tell what still has to be added there
ALTER TABLE bom_imports ADD COLUMN IF NOT EXISTS fg_skus JSONB;
ALTER TABLE bom_imports ADD COLUMN IF NOT EXISTS rm_skus JSONB;
