-- Accounts: "entered in Tally" for each dispatch (sales) and each local purchase. Platform only: the sheets are
-- not changed. A dispatch / purchase is found again by its key (date | party | PO or invoice), built from In/Out rows.
ALTER TABLE users DROP CONSTRAINT IF EXISTS users_role_check;
ALTER TABLE users ADD CONSTRAINT users_role_check CHECK (role IN ('admin', 'staff', 'accounts'));

CREATE TABLE IF NOT EXISTS tally_entries (
    kind        TEXT        NOT NULL CHECK (kind IN ('sale', 'purchase')),
    entry_key   TEXT        NOT NULL,
    voucher     TEXT        NOT NULL DEFAULT '',
    entered_by  TEXT        NOT NULL,
    entered_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    party       TEXT        NOT NULL DEFAULT '',
    value       NUMERIC(16,2),
    PRIMARY KEY (kind, entry_key)
);
