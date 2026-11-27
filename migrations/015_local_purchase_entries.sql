-- Local purchases saved from the platform to In/Out (Manual)1 through the Local Purchase Entry Form's script
-- (apps_script/LocalPurchaseApi.gs). request_id makes a retry safe: the script remembers it.
CREATE TABLE IF NOT EXISTS local_purchase_entries (
    id                BIGSERIAL PRIMARY KEY,
    request_id        UUID        NOT NULL UNIQUE,
    status            TEXT        NOT NULL DEFAULT 'pending'
                      CHECK (status IN ('pending', 'sending', 'sent', 'failed', 'cancelled')),
    party             TEXT        NOT NULL,
    invoice_no        TEXT        NOT NULL,
    invoice_date      DATE        NOT NULL,
    items             JSONB       NOT NULL,   -- [{sku, qty, unit_price, request_ids: [purchase_requests.id]}]
    first_row         INTEGER,                -- In/Out (Manual)1 rows written
    rows              INTEGER,
    duplicate_invoice BOOLEAN     NOT NULL DEFAULT false,
    error             TEXT,
    warning           TEXT,
    attempts          INTEGER     NOT NULL DEFAULT 0,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    sent_at           TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS local_purchase_entries_created ON local_purchase_entries (created_at DESC);
