-- A BOM written more than once in the Raw tab (the same parent in two separate groups of rows, often with different
-- child items) is not merged any more: each group keeps its number, the BOM is marked "to fix", and
-- "Can make" is not worked out until only one is left in the sheet.
ALTER TABLE bom_lines ADD COLUMN IF NOT EXISTS block INT NOT NULL DEFAULT 1;
