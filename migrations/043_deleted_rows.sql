-- Delete item / Delete whole order (the user's decision of 2026-12-08): rows are really deleted from Order_Log and
-- (the item's Out rows) from In/Out (Manual)1. A full copy of every deleted row is kept here, and of the platform's
-- own records removed with them (the punched order, its picklist, a "won't deliver" decision).
CREATE TABLE IF NOT EXISTS deleted_rows (
    id          BIGSERIAL     PRIMARY KEY,
    at          TIMESTAMPTZ   NOT NULL DEFAULT now(),
    username    TEXT          NOT NULL,
    request_id  UUID          NOT NULL,           -- the Delete it belongs to
    what        TEXT          NOT NULL,           -- 'Order_Log' | 'In/Out (Manual)1' | 'orders' | 'picklists' | 'order_line_decisions'
    sheet_row   INT,                              -- the row it had in the sheet when deleted
    ref         TEXT          NOT NULL DEFAULT '', -- the order number
    sku         TEXT          NOT NULL DEFAULT '',
    data        JSONB         NOT NULL,           -- the whole row as it was
    reason      TEXT          NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS deleted_rows_ref ON deleted_rows (upper(ref));
