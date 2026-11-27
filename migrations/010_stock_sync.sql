-- Live stock: the "Closing Stock" of the IMS tab (AEE FINAL IMS V3.0), read-only, refreshed every few minutes.
-- One row per SKU; the whole table is replaced on each read, in one transaction.
CREATE TABLE IF NOT EXISTS product_stock (
    sku            TEXT          PRIMARY KEY,      -- upper case, as in the IMS tab
    closing_stock  NUMERIC(14,3),                  -- NULL = blank in the sheet
    synced_at      TIMESTAMPTZ   NOT NULL DEFAULT now()
);

-- When each automatic read last ran (stock, product list), for the "as of" label and for skipping unchanged sheets.
CREATE TABLE IF NOT EXISTS sync_status (
    name           TEXT          PRIMARY KEY,      -- 'stock' | 'products'
    last_ok_at     TIMESTAMPTZ,
    last_try_at    TIMESTAMPTZ,
    rows           INT,
    content_hash   TEXT,                           -- of the sheet as last read: unchanged -> nothing to do
    message        TEXT                            -- last problem, or a short summary
);
