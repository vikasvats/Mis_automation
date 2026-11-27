-- Local Purchase "to buy" list: items ticked in the Picklist that are short for an order.
-- Kept here only (the Google Sheets are never changed). One open request per order + SKU.
CREATE TABLE IF NOT EXISTS purchase_requests (
    id            BIGSERIAL PRIMARY KEY,
    order_number  TEXT          NOT NULL,
    customer      TEXT          NOT NULL DEFAULT '',
    po_number     TEXT          NOT NULL DEFAULT '',
    sku           TEXT          NOT NULL,
    part_number   TEXT          NOT NULL DEFAULT '',
    description   TEXT          NOT NULL DEFAULT '',
    make          TEXT          NOT NULL DEFAULT '',
    qty           NUMERIC(14,3) NOT NULL CHECK (qty > 0),
    note          TEXT          NOT NULL DEFAULT '',
    status        TEXT          NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'bought', 'cancelled')),
    created_at    TIMESTAMPTZ   NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ   NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS purchase_requests_one_open ON purchase_requests (order_number, sku) WHERE status = 'open';
CREATE INDEX IF NOT EXISTS purchase_requests_status ON purchase_requests (status, created_at DESC);
