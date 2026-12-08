-- Costing (Quotation page, the user's request of 2026-12-08): what was paid for each item, every year.
--
-- Imports come from import_history (the old import register's FY23-24 / FY24-25 / FY25-26 tabs, the FY 2025-26 IMS
-- file's IMPORT IN and the current IMPORT IN). Local purchases come from the current In/Out (Manual)1 (stock_moves)
-- and, for the year before, from this table: the In rows of the FY 2025-26 IMS file's In/Out (Manual)1, read once
-- (the year is closed; a CSV copy is kept in Ims_automations_backups/history). Same columns as stock_moves.
CREATE TABLE IF NOT EXISTS past_stock_moves (
    id          BIGSERIAL PRIMARY KEY,
    source      TEXT NOT NULL,              -- e.g. "FY2025-26 In/Out (Manual)1"
    sheet_row   INTEGER NOT NULL,
    sku         TEXT NOT NULL,
    direction   TEXT NOT NULL,
    move_date   DATE,
    date_text   TEXT NOT NULL DEFAULT '',
    qty         NUMERIC(14, 3),
    qty_text    TEXT NOT NULL DEFAULT '',
    part_number TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    make        TEXT NOT NULL DEFAULT '',
    ref         TEXT NOT NULL DEFAULT '',
    party       TEXT NOT NULL DEFAULT '',
    invoice_no  TEXT NOT NULL DEFAULT '',
    unit_price  NUMERIC(14, 2),
    location    TEXT NOT NULL DEFAULT '',
    loaded_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (source, sheet_row)
);
CREATE INDEX IF NOT EXISTS past_stock_moves_sku ON past_stock_moves (upper(sku));
