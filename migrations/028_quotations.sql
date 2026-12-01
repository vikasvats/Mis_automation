-- Quotations (step 1, the user's rules 2026-12-01): saved in the platform only (no Google Sheet is written).
-- Numbers AEE/Q/<FY>/001, 002 ... one series per financial year (April-March). A number is given only when the
-- quotation is SAVED: two people writing at the same time get the next numbers in the order they save. The counter
-- row is locked by the save, and (fy, seq) / quote_no are unique, so a number can never be used twice. A failed save
-- uses no number (the counter is rolled back with it).

CREATE TABLE IF NOT EXISTS quote_counters (
    fy    TEXT PRIMARY KEY,                       -- "26-27"
    last  INT  NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS quotations (
    id             BIGSERIAL PRIMARY KEY,
    request_id     UUID        NOT NULL UNIQUE,   -- the page's id for the first save: the same id twice = one quotation
    quote_no       TEXT        NOT NULL UNIQUE,   -- AEE/Q/26-27/001
    fy             TEXT        NOT NULL,
    seq            INT         NOT NULL,
    status         TEXT        NOT NULL DEFAULT 'draft',   -- draft (step 1); approval, sent, won / lost come later
    party          TEXT        NOT NULL,
    city           TEXT        NOT NULL DEFAULT '',
    quote_date     DATE        NOT NULL,
    valid_until    DATE,
    ref            TEXT        NOT NULL DEFAULT '',        -- the client's indent / enquiry no.
    pay_terms      TEXT        NOT NULL DEFAULT '',
    price_terms    TEXT        NOT NULL DEFAULT '',
    freight_terms  TEXT        NOT NULL DEFAULT '',
    disc_pct       NUMERIC(6, 2)  NOT NULL DEFAULT 0,
    gst_on         BOOLEAN     NOT NULL DEFAULT TRUE,
    freight        NUMERIC(14, 2) NOT NULL DEFAULT 0,
    subtotal       NUMERIC(16, 2) NOT NULL DEFAULT 0,
    total          NUMERIC(16, 2) NOT NULL DEFAULT 0,
    source         TEXT        NOT NULL DEFAULT '',        -- where the items came from (Multiple search, a document ...)
    created_by     TEXT        NOT NULL DEFAULT '',
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_by     TEXT        NOT NULL DEFAULT '',
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (fy, seq)
);
CREATE INDEX IF NOT EXISTS quotations_party ON quotations (upper(party));
CREATE INDEX IF NOT EXISTS quotations_date ON quotations (quote_date DESC, id DESC);

CREATE TABLE IF NOT EXISTS quotation_lines (
    id             BIGSERIAL PRIMARY KEY,
    quotation_id   BIGINT      NOT NULL REFERENCES quotations (id) ON DELETE CASCADE,
    line_no        INT         NOT NULL,
    sku            TEXT        NOT NULL,
    part_number    TEXT        NOT NULL DEFAULT '',
    description    TEXT        NOT NULL DEFAULT '',
    make           TEXT        NOT NULL DEFAULT '',
    client_part    TEXT        NOT NULL DEFAULT '',
    hsn            TEXT        NOT NULL DEFAULT '',
    qty            NUMERIC(14, 3) NOT NULL,
    rate           NUMERIC(14, 2),                         -- the quoted rate (frozen in the quotation)
    delivery       TEXT        NOT NULL DEFAULT '',        -- "Ready" or days
    stock_then     NUMERIC(14, 3),                         -- what the platform knew when it was saved
    cost_then      NUMERIC(14, 2),
    last_rate_then NUMERIC(14, 2)                          -- the last rate this client ordered at, then
);
CREATE INDEX IF NOT EXISTS quotation_lines_q ON quotation_lines (quotation_id, line_no);
CREATE INDEX IF NOT EXISTS quotation_lines_sku ON quotation_lines (upper(sku));

CREATE TABLE IF NOT EXISTS quotation_events (
    id            BIGSERIAL PRIMARY KEY,
    quotation_id  BIGINT      NOT NULL REFERENCES quotations (id) ON DELETE CASCADE,
    at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    username      TEXT        NOT NULL DEFAULT '',
    action        TEXT        NOT NULL,                    -- created / changed
    detail        TEXT        NOT NULL DEFAULT ''
);

-- What the platform remembers per client: terms, city, and the client's own part no. for our SKUs
CREATE TABLE IF NOT EXISTS quote_party_terms (
    party_key      TEXT PRIMARY KEY,
    party          TEXT        NOT NULL,
    city           TEXT        NOT NULL DEFAULT '',
    pay_terms      TEXT        NOT NULL DEFAULT '',
    price_terms    TEXT        NOT NULL DEFAULT '',
    freight_terms  TEXT        NOT NULL DEFAULT '',
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS quote_client_parts (
    party_key      TEXT NOT NULL,
    sku            TEXT NOT NULL,
    client_part    TEXT NOT NULL,
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (party_key, sku)
);
