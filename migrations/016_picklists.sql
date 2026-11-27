-- Picklists saved from the platform: "Out" rows in In/Out (Manual)1 through the PICKLIST sheet's script
-- (apps_script/PicklistApi.gs). Also the history for transport / city suggestions per customer, and for the
-- dashboard alert "picklist saved with more than the stock". request_id makes a retry safe.
CREATE TABLE IF NOT EXISTS picklists (
    id                BIGSERIAL PRIMARY KEY,
    request_id        UUID        NOT NULL UNIQUE,
    status            TEXT        NOT NULL DEFAULT 'pending'
                      CHECK (status IN ('pending', 'sending', 'sent', 'failed')),
    order_number      TEXT        NOT NULL,
    customer          TEXT        NOT NULL,
    po_number         TEXT        NOT NULL DEFAULT '',
    customer_req      TEXT        NOT NULL DEFAULT '',
    transport         TEXT        NOT NULL DEFAULT '',
    city              TEXT        NOT NULL DEFAULT '',
    manual_transport  TEXT        NOT NULL DEFAULT '',
    message           TEXT        NOT NULL DEFAULT '',   -- custom message for WhatsApp
    pick_date         DATE        NOT NULL,
    items             JSONB       NOT NULL,   -- [{sku, qty, unit_price, location, remark, order_qty, stock, over}]
    over_stock        BOOLEAN     NOT NULL DEFAULT false,
    first_row         INTEGER,
    rows              INTEGER,
    error             TEXT,
    warning           TEXT,
    attempts          INTEGER     NOT NULL DEFAULT 0,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    sent_at           TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS picklists_order ON picklists (order_number, created_at DESC);
CREATE INDEX IF NOT EXISTS picklists_created ON picklists (created_at DESC);
