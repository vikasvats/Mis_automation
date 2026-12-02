-- Quotations step 4 (2026-12-02): a price list per client. One rate per client + our SKU (the client's own part
-- no. kept with it). Filled only by a person's click: an Excel / CSV import after its preview, a typed change, or
-- "save these rates to the price list" when an admin approves a quotation. Every change is kept in price_list_log.
CREATE TABLE IF NOT EXISTS price_list (
    party_key    TEXT        NOT NULL,
    party        TEXT        NOT NULL,
    sku          TEXT        NOT NULL,              -- upper case
    client_part  TEXT        NOT NULL DEFAULT '',
    rate         NUMERIC(14, 2) NOT NULL,
    valid_until  DATE,                              -- empty = no end date
    source       TEXT        NOT NULL DEFAULT '',   -- "Excel: file.xlsx" / "approved AEE/Q/26-27/004" / "typed"
    updated_by   TEXT        NOT NULL DEFAULT '',
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (party_key, sku)
);
CREATE INDEX IF NOT EXISTS price_list_sku ON price_list (sku);

CREATE TABLE IF NOT EXISTS price_list_log (
    id          BIGSERIAL PRIMARY KEY,
    at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    username    TEXT        NOT NULL DEFAULT '',
    party_key   TEXT        NOT NULL,
    party       TEXT        NOT NULL,
    sku         TEXT        NOT NULL,
    old_rate    NUMERIC(14, 2),                     -- empty = new in the list
    new_rate    NUMERIC(14, 2),                     -- empty = removed from the list
    source      TEXT        NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS price_list_log_party ON price_list_log (party_key, at DESC);
