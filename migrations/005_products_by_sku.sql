-- Products are identified by their SKU CODE, not by part number.
-- The item sheet has one row per SKU, while a part number can repeat (the same part kept at two
-- locations: AE4705.HYD and AE4705.DEL are both 14553243.HD.New) or be blank (fabricated items).
-- Before this, such rows were skipped by the import and could not be searched or punched.

ALTER TABLE products DROP CONSTRAINT IF EXISTS products_part_number_norm_key;
CREATE INDEX IF NOT EXISTS products_pn_norm ON products (part_number_norm);
CREATE INDEX IF NOT EXISTS products_sku_upper ON products (upper(sku));

-- One active product per SKU. If a SKU is active twice now (a sheet duplicate), keep the older
-- row; the next import decides by the sheet's own row order.
UPDATE products p SET is_active = false, updated_at = now()
WHERE p.is_active AND p.sku IS NOT NULL
  AND EXISTS (SELECT 1 FROM products q WHERE q.is_active AND upper(q.sku) = upper(p.sku) AND q.id < p.id);
CREATE UNIQUE INDEX IF NOT EXISTS products_active_sku_key ON products (upper(sku)) WHERE is_active AND sku IS NOT NULL;
