-- The BOM sheet is read and written through its own script (apps_script/BomApi.gs; the user's decision 2026-12-04,
-- option a): a saved BOM is written at once (old rows of a changed BOM cleared, its rows appended), every cell in the
-- Edit history (sheet_edits, tabs "BOM Raw" / "BOM FG" / "BOM Raw Material") so it can be undone.
ALTER TABLE bom_imports ADD COLUMN IF NOT EXISTS content_hash TEXT;      -- a read that changed nothing is not stored again
ALTER TABLE bom_imports ADD COLUMN IF NOT EXISTS last_row INT;           -- the last Raw row with A or C typed
ALTER TABLE bom_changes ADD COLUMN IF NOT EXISTS apply_request UUID;     -- the write to the sheet (same id on a retry)
ALTER TABLE bom_changes ADD COLUMN IF NOT EXISTS applied_by TEXT NOT NULL DEFAULT '';
ALTER TABLE bom_changes ADD COLUMN IF NOT EXISTS applied_at TIMESTAMPTZ;
ALTER TABLE bom_changes ADD COLUMN IF NOT EXISTS apply_rows TEXT NOT NULL DEFAULT '';    -- "Raw rows 257–259"
ALTER TABLE bom_changes ADD COLUMN IF NOT EXISTS apply_error TEXT NOT NULL DEFAULT '';
