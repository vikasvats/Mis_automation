-- Reorder page: "Ordered" marks. What was ordered from a supplier for stock (not yet in), so the Reorder page counts it
-- as on order and does not suggest it again. Platform only (the sheets are not changed). A mark closes by itself
-- ('received', closed_how 'came In') when In rows for its full quantity have come since it was ordered.
CREATE TABLE IF NOT EXISTS reorder_orders (
    id             BIGSERIAL     PRIMARY KEY,
    sku            TEXT          NOT NULL,                 -- upper case
    qty            NUMERIC(14,3) NOT NULL CHECK (qty > 0),
    kind           TEXT          NOT NULL CHECK (kind IN ('local', 'import')),
    supplier       TEXT          NOT NULL DEFAULT '',
    expected_date  DATE,
    note           TEXT          NOT NULL DEFAULT '',
    status         TEXT          NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'received', 'cancelled')),
    ordered_by     TEXT          NOT NULL DEFAULT '',
    ordered_at     TIMESTAMPTZ   NOT NULL DEFAULT now(),
    closed_how     TEXT          NOT NULL DEFAULT '',      -- 'came In' | 'by hand'
    closed_by      TEXT          NOT NULL DEFAULT '',
    closed_at      TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS reorder_orders_open ON reorder_orders (status, sku);
