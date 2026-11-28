-- BOM (bill of materials): which child items make one BOM parent (a kit / assembly AEE puts together).
-- Loaded from the "Raw" tab of the AEE BOM / Full Kitting sheet (an Excel copy uploaded on the BOM page by an
-- admin); the sheet itself is never changed. A new upload replaces the whole list (one bom_imports row each time).
-- In In/Out (Manual)1 a kit is made by taking its children Out with "BOM" in the reference column; the parent then
-- goes Out to the client.

CREATE TABLE IF NOT EXISTS bom_imports (
    id          BIGSERIAL PRIMARY KEY,
    at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    username    TEXT        NOT NULL DEFAULT '',
    file_name   TEXT        NOT NULL DEFAULT '',
    parents     INT         NOT NULL DEFAULT 0,
    lines       INT         NOT NULL DEFAULT 0,
    problems    INT         NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS bom_lines (
    id           BIGSERIAL PRIMARY KEY,
    import_id    BIGINT      NOT NULL REFERENCES bom_imports (id),
    parent_sku   TEXT        NOT NULL DEFAULT '',  -- upper case; '' = the sheet has no SKU for this parent (#N/A)
    parent_name  TEXT        NOT NULL,             -- "Used In FG" as written in the sheet
    line_no      INT         NOT NULL,             -- order of the children within the parent
    child_sku    TEXT        NOT NULL DEFAULT '',  -- upper case; '' = not clear (see candidates)
    child_name   TEXT        NOT NULL,             -- "Item Name" as written in the sheet
    qty          NUMERIC(14, 3),                   -- per 1 parent
    unit         TEXT        NOT NULL DEFAULT '',
    sheet_cost   NUMERIC(14, 4),                   -- "Cost Per Unit" in the sheet (often empty)
    sheet_row    INT         NOT NULL,             -- row in the Raw tab
    candidates   JSONB       NOT NULL DEFAULT '[]'::jsonb,  -- SKUs that could be meant when child_sku is ''
    problem      TEXT        NOT NULL DEFAULT '',  -- needs fixing in the sheet (child not clear, no quantity ...)
    note         TEXT        NOT NULL DEFAULT ''   -- fine, but good to know (the sheet shows #N/A, the SKU was found)
);
CREATE INDEX IF NOT EXISTS bom_lines_parent ON bom_lines (parent_sku);
CREATE INDEX IF NOT EXISTS bom_lines_child ON bom_lines (child_sku);
