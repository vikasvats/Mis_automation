-- Import purchase history: every import line we know of, one row per sheet row.
--   source 'FY2025-26 register': the previous year's import register (a Google Sheet loaded once, then no longer
--                                needed; a frozen CSV copy is kept in the backups folder).
--   source 'IMPORT IN':           the current year's IMPORT IN tab, refreshed read-only (never written from here).
-- `raw` keeps every cell exactly as written in the sheet; the typed columns are the cleaned values used for
-- searching and sums. A value that could not be read cleanly is left NULL and explained in `problems`.
CREATE TABLE IF NOT EXISTS import_history (
    id             BIGSERIAL PRIMARY KEY,
    source         TEXT        NOT NULL,
    source_row     INT         NOT NULL,            -- line in the sheet's CSV export (1 = header)
    raw            JSONB       NOT NULL,            -- {"header": "cell as written", ...}
    sku_written    TEXT,                            -- the SKU as written in the sheet (may be empty)
    product_id     BIGINT,                          -- linked product, or NULL = not linked yet
    sku            TEXT,                            -- the linked product's SKU
    link           TEXT CHECK (link IN ('sku', 'part number', 'approved')),
    link_note      TEXT,                            -- why it is not linked, or how it was linked
    month_label    TEXT,
    invoice_date   DATE,
    invoice_no     TEXT,
    supplier       TEXT,
    description    TEXT,
    part_number    TEXT,
    make           TEXT,
    quantity       NUMERIC(14,3),
    currency       TEXT,
    unit_price     NUMERIC(16,4),                   -- in `currency`
    weight_kg      NUMERIC(14,3),                   -- per piece
    factor         NUMERIC(12,4),
    inr_unit       NUMERIC(16,4),                   -- landed cost per piece in INR (unit price x factor)
    received_date  DATE,
    location       TEXT,
    boe_no         TEXT,
    problems       TEXT[]      NOT NULL DEFAULT '{}',
    loaded_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (source, source_row)
);
CREATE INDEX IF NOT EXISTS import_history_sku      ON import_history (upper(sku));
CREATE INDEX IF NOT EXISTS import_history_product  ON import_history (product_id);
CREATE INDEX IF NOT EXISTS import_history_supplier ON import_history (upper(supplier));
CREATE INDEX IF NOT EXISTS import_history_date     ON import_history (invoice_date);
