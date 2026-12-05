-- Why a change was made (the user's decision 2026-12-05): the cancel reason ("Client cancelled the PO") and note, and the
-- note typed with a Save (required when a rate goes down or an SKU changes). Shown on the Edit history card.
ALTER TABLE sheet_edits ADD COLUMN IF NOT EXISTS note TEXT NOT NULL DEFAULT '';
