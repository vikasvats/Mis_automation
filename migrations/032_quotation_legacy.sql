-- Old quotations imported from the teammate's quotation app (2026-12-02, the user's choice: read-only history).
-- They have status 'old' and their own numbers (AEE/ENQ/...), fy 'OLD': they never use an AEE/Q number, can't be
-- changed, and are not in Approvals, Follow-up or the win rate. legacy_status = their status in that app.
ALTER TABLE quotations ADD COLUMN IF NOT EXISTS legacy_status TEXT NOT NULL DEFAULT '';
