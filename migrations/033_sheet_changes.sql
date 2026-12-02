-- What changed in the Google Sheets between two reads by the platform (the user's choice, 2026-12-02: the Sheets page
-- is view-only, with a "Changes" tab). Each read of Order_Log / In/Out (Manual)1 / IMPORT IN is compared with the
-- copy it replaces: rows are matched by their contents (not their row number, so rows that only moved don't count).
--   removed: a row that is no longer in the sheet     changed: a row whose cells changed     added: a new row
-- Who changed the sheet is not known (Google doesn't say); "via" says when it came from the platform itself.
CREATE TABLE IF NOT EXISTS sheet_changes (
    id          BIGSERIAL PRIMARY KEY,
    at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    tab         TEXT        NOT NULL,              -- 'Order_Log' | 'In/Out (Manual)1' | 'IMPORT IN'
    kind        TEXT        NOT NULL CHECK (kind IN ('changed', 'removed', 'added')),
    sheet_row   INT,                               -- the row now (changed / added) or where it was (removed)
    ref         TEXT        NOT NULL DEFAULT '',   -- order no. / party, to find it
    sku         TEXT        NOT NULL DEFAULT '',
    summary     TEXT        NOT NULL DEFAULT '',   -- "Qty 2 → 4; Rate 1950 → 2000" / the removed row's contents
    via         TEXT        NOT NULL DEFAULT '',   -- 'platform' when the platform wrote it (Punch Order, Edit history ...)
    old_row     JSONB,
    new_row     JSONB
);
CREATE INDEX IF NOT EXISTS sheet_changes_at ON sheet_changes (at DESC, id DESC);
CREATE INDEX IF NOT EXISTS sheet_changes_tab ON sheet_changes (tab, kind, at DESC);
