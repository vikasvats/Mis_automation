-- Return Order + Replacement Order (Sales Order page, the user's design of 2026-12-07).
--
-- A return: items of a punched order coming back from the client, with a reason. Saved = "in transit" (platform only,
-- nothing in the sheets). "Received" (any staff) appends one "In" row per item to In/Out (Manual)1 through the Local
-- Purchase form's script: J (P.O. NUMBER) = RETURN-<order number>, K = the client. Only then does stock go up.
CREATE TABLE IF NOT EXISTS order_returns (
    id             BIGSERIAL     PRIMARY KEY,
    order_number   TEXT          NOT NULL,
    customer       TEXT          NOT NULL DEFAULT '',
    po_number      TEXT          NOT NULL DEFAULT '',
    items          JSONB         NOT NULL,                 -- [{sheet_row, sku, part_number, description, qty, unit_price, reason, note}]
    note           TEXT          NOT NULL DEFAULT '',      -- e.g. transport / LR no.
    status         TEXT          NOT NULL DEFAULT 'transit'
                                 CHECK (status IN ('transit', 'receiving', 'received', 'cancelled')),
    request_id     UUID          NOT NULL UNIQUE,          -- the save (a double click saves once)
    created_by     TEXT          NOT NULL DEFAULT '',
    created_at     TIMESTAMPTZ   NOT NULL DEFAULT now(),
    -- Received: the In rows written
    receive_request_id UUID      UNIQUE,                   -- the In rows (a retry after a lost answer writes nothing twice)
    received_date  DATE,
    sheet_party    TEXT          NOT NULL DEFAULT '',      -- the client name written in column K
    received_by    TEXT          NOT NULL DEFAULT '',
    received_at    TIMESTAMPTZ,
    first_row      INTEGER,
    rows           INTEGER,
    warning        TEXT,
    error          TEXT,
    cancelled_by   TEXT          NOT NULL DEFAULT '',
    cancelled_at   TIMESTAMPTZ,
    cancel_note    TEXT          NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS order_returns_order ON order_returns (upper(order_number));
CREATE INDEX IF NOT EXISTS order_returns_status ON order_returns (status, created_at DESC);

-- A replacement: items sent to the client again for a punched order (free, against the old order: no new order, no
-- Order_Log rows). Saved = one "Out" row per item in In/Out (Manual)1 through the PICKLIST sheet's script, like a
-- picklist: J (P.O. NUMBER) = REPLACE-<order number>, K = the client. The SKU may differ from the order's (wrong part).
CREATE TABLE IF NOT EXISTS order_replacements (
    id             BIGSERIAL     PRIMARY KEY,
    order_number   TEXT          NOT NULL,
    customer       TEXT          NOT NULL DEFAULT '',
    po_number      TEXT          NOT NULL DEFAULT '',
    return_id      BIGINT        REFERENCES order_returns (id),
    items          JSONB         NOT NULL,                 -- [{sku, was_sku, part_number, description, qty, unit_price, note}]
    rep_date       DATE          NOT NULL,
    note           TEXT          NOT NULL DEFAULT '',
    sheet_client   TEXT          NOT NULL DEFAULT '',      -- the client name written in column K
    status         TEXT          NOT NULL DEFAULT 'sending' CHECK (status IN ('sending', 'sent', 'failed')),
    request_id     UUID          NOT NULL UNIQUE,
    first_row      INTEGER,
    rows           INTEGER,
    warning        TEXT,
    error          TEXT,
    attempts       INTEGER       NOT NULL DEFAULT 0,
    created_by     TEXT          NOT NULL DEFAULT '',
    created_at     TIMESTAMPTZ   NOT NULL DEFAULT now(),
    sent_at        TIMESTAMPTZ,
    updated_at     TIMESTAMPTZ   NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS order_replacements_order ON order_replacements (upper(order_number));
