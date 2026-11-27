-- Edits from the platform (the user's decision of 2026-11-26): punched orders (Order_Log) and the invoice no. of a
-- NEED INVOICE purchase (In/Out (Manual)1) can be changed from the platform, through the sheets' own scripts, which
-- check every row first. Nothing is ever deleted: an item is cancelled with "CANCELLED ..." in the Status column.
-- Every changed cell is kept here: who, when, old value, new value (the "who edited what" history).

-- Order_Log column O "Status" ("CANCELLED by ramesh on 26/11/2026"); blank = normal.
ALTER TABLE order_log_lines ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT '';

CREATE TABLE IF NOT EXISTS sheet_edits (
    id          BIGSERIAL PRIMARY KEY,
    at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    username    TEXT        NOT NULL,
    request_id  UUID        NOT NULL,          -- one change (Save) = one request to the sheet's script
    tab         TEXT        NOT NULL,          -- 'Order_Log' | 'In/Out (Manual)1'
    sheet_row   INT         NOT NULL,
    col         TEXT        NOT NULL,          -- column letter ('L'); '' for an added row
    field       TEXT        NOT NULL,          -- what it is ('qty', 'unit_price', 'cancel', 'added', 'invoice_no' ...)
    ref         TEXT        NOT NULL DEFAULT '', -- order number / party, to find it again
    sku         TEXT        NOT NULL DEFAULT '',
    old_value   TEXT        NOT NULL DEFAULT '',
    new_value   TEXT        NOT NULL DEFAULT '',
    -- pending: sent, no answer yet | written | changed: the sheet had other values, nothing written |
    -- failed: refused / not reached (nothing written) | unknown: no answer (look at the next sheet read)
    status      TEXT        NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'written', 'changed', 'failed', 'unknown')),
    reason      TEXT        NOT NULL DEFAULT '',
    undo_of     BIGINT      REFERENCES sheet_edits (id),   -- this cell change puts back the old value of that one
    undone_by   BIGINT      REFERENCES sheet_edits (id)
);
CREATE INDEX IF NOT EXISTS sheet_edits_at ON sheet_edits (at DESC);
CREATE INDEX IF NOT EXISTS sheet_edits_cell ON sheet_edits (tab, sheet_row);
CREATE INDEX IF NOT EXISTS sheet_edits_request ON sheet_edits (request_id);
