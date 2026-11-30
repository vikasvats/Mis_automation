-- "Take kit apart" (the user's answers, 2026-11-30): the parent goes Out and its child items come back In, all in
-- In/Out (Manual)1, with "REVERSE BOM" in P.O. NUMBER (column J). Kept in bom_kits like a kit made.
ALTER TABLE bom_kits ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'make';   -- make | apart
