-- Import Stock Entry: every supplier invoice is saved here FIRST, then sent to IMPORT IN (AEE FINAL
-- IMS V3.0) through the Import Shipment Entry Form's Apps Script, which also creates the location
-- tab. If Google can't be reached the entry stays here as 'failed' and can be retried; request_id
-- makes a retry safe (the script remembers it, so rows are never added twice).
CREATE TABLE IF NOT EXISTS import_entries (
    id                 BIGSERIAL PRIMARY KEY,
    request_id         UUID        NOT NULL UNIQUE,
    status             TEXT        NOT NULL DEFAULT 'pending'
                       CHECK (status IN ('pending', 'sending', 'sent', 'failed', 'cancelled')),
    party              TEXT        NOT NULL,
    invoice_no         TEXT        NOT NULL,
    invoice_date       DATE        NOT NULL,
    eway_bill          TEXT        NOT NULL,
    source             TEXT,                    -- e.g. the uploaded file name; empty = typed
    sheet_first_row    INT,                     -- IMPORT IN row of the first item
    location_tab       TEXT,                    -- tab created in the location spreadsheet
    location_error     TEXT,                    -- saved to IMPORT IN, but the location tab failed
    duplicate_invoice  BOOLEAN     NOT NULL DEFAULT false,  -- last answer: invoice already in IMPORT IN
    error              TEXT,
    warning            TEXT,
    attempts           INT         NOT NULL DEFAULT 0,
    is_test            BOOLEAN     NOT NULL DEFAULT false,
    test_note          TEXT,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    sent_at            TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS import_entries_created_at ON import_entries (created_at DESC);
CREATE INDEX IF NOT EXISTS import_entries_invoice ON import_entries (upper(invoice_no));

-- One row per item: a snapshot of the product as it was when saved.
CREATE TABLE IF NOT EXISTS import_lines (
    id            BIGSERIAL PRIMARY KEY,
    entry_id      BIGINT        NOT NULL REFERENCES import_entries(id) ON DELETE CASCADE,
    line_no       INT           NOT NULL,
    product_id    BIGINT,
    sku           TEXT          NOT NULL,
    part_number   TEXT          NOT NULL DEFAULT '',
    repl_no       TEXT          NOT NULL DEFAULT '',
    description   TEXT          NOT NULL DEFAULT '',
    make          TEXT          NOT NULL DEFAULT '',
    location      TEXT          NOT NULL DEFAULT '',
    received_date DATE          NOT NULL,
    quantity      NUMERIC(14,3) NOT NULL CHECK (quantity > 0),
    unit_price    NUMERIC(16,4) NOT NULL CHECK (unit_price >= 0),
    currency      TEXT          NOT NULL,
    UNIQUE (entry_id, line_no)
);
