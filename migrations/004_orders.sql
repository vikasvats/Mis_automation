-- Punch Order: every order is saved here FIRST, then sent to Order_Log in the
-- "Order Mgmt System" sheet (through its Apps Script). If Google can't be reached the
-- order stays here as 'failed' and can be retried; request_id makes a retry safe
-- (the script remembers it, so the rows are never added twice).
CREATE TABLE IF NOT EXISTS orders (
    id               BIGSERIAL PRIMARY KEY,
    request_id       UUID        NOT NULL UNIQUE,
    status           TEXT        NOT NULL DEFAULT 'pending'
                     CHECK (status IN ('pending', 'sending', 'sent', 'failed', 'cancelled')),
    order_number     TEXT,                    -- AEE/ORD/656, given by the sheet when sent
    order_date       DATE        NOT NULL,
    customer         TEXT        NOT NULL,
    po_number        TEXT        NOT NULL,
    po_date          DATE        NOT NULL,
    enquiry_number   TEXT        NOT NULL,
    source           TEXT,                    -- e.g. "email THR-03082"; empty = typed on the form
    sheet_first_row  INT,                     -- Order_Log row of the first item
    duplicate_po     BOOLEAN     NOT NULL DEFAULT false,  -- last answer: PO already in Order_Log
    error            TEXT,                    -- last problem, shown to the user
    warning          TEXT,                    -- sent, but something to check
    attempts         INT         NOT NULL DEFAULT 0,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    sent_at          TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS orders_created_at ON orders (created_at DESC);
CREATE INDEX IF NOT EXISTS orders_po_number  ON orders (po_number);
CREATE INDEX IF NOT EXISTS orders_order_number ON orders (order_number);

-- One row per item, a snapshot of the product as it was when punched.
CREATE TABLE IF NOT EXISTS order_lines (
    id            BIGSERIAL PRIMARY KEY,
    order_id      BIGINT        NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    line_no       INT           NOT NULL,
    product_id    BIGINT,                     -- products.id at the time (products are never deleted)
    sku           TEXT          NOT NULL,
    part_number   TEXT          NOT NULL,
    description   TEXT          NOT NULL DEFAULT '',
    make          TEXT          NOT NULL DEFAULT '',
    quoted_qty    NUMERIC(14,3) NOT NULL CHECK (quoted_qty > 0),
    received_qty  NUMERIC(14,3) NOT NULL CHECK (received_qty > 0),
    unit_price    NUMERIC(14,2) NOT NULL CHECK (unit_price >= 0),
    UNIQUE (order_id, line_no)
);
