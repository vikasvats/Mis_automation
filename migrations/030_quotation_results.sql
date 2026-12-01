-- Quotations step 3 (2026-12-01): the result of a quotation that went to the client.
--   approved / sent --(an order punched from it reaches Order_Log, or an order no. is linked)--> won
--   approved / sent --(Lost: a reason, the competitor's rate if known)--> lost
--   won / lost --(admin: Reopen)--> back to sent (or approved when it was never sent)
-- Follow-up: a sent quotation with no result is listed again 3 days after it was sent / last followed up.
ALTER TABLE quotations ADD COLUMN IF NOT EXISTS won_at TIMESTAMPTZ;
ALTER TABLE quotations ADD COLUMN IF NOT EXISTS won_by TEXT NOT NULL DEFAULT '';
ALTER TABLE quotations ADD COLUMN IF NOT EXISTS won_order_no TEXT NOT NULL DEFAULT '';   -- the first order (others are in the events)
ALTER TABLE quotations ADD COLUMN IF NOT EXISTS lost_at TIMESTAMPTZ;
ALTER TABLE quotations ADD COLUMN IF NOT EXISTS lost_by TEXT NOT NULL DEFAULT '';
ALTER TABLE quotations ADD COLUMN IF NOT EXISTS lost_reason TEXT NOT NULL DEFAULT '';
ALTER TABLE quotations ADD COLUMN IF NOT EXISTS lost_note TEXT NOT NULL DEFAULT '';
ALTER TABLE quotations ADD COLUMN IF NOT EXISTS lost_rate NUMERIC(14, 2);                -- the rate the client got elsewhere
ALTER TABLE quotations ADD COLUMN IF NOT EXISTS followup_at TIMESTAMPTZ;
ALTER TABLE quotations ADD COLUMN IF NOT EXISTS followups INT NOT NULL DEFAULT 0;
ALTER TABLE quotations ADD COLUMN IF NOT EXISTS followup_note TEXT NOT NULL DEFAULT '';

-- An order punched from a quotation ("Convert to order"): when it reaches Order_Log the quotation is won.
ALTER TABLE orders ADD COLUMN IF NOT EXISTS quote_id BIGINT REFERENCES quotations (id) ON DELETE SET NULL;
CREATE INDEX IF NOT EXISTS orders_quote ON orders (quote_id) WHERE quote_id IS NOT NULL;
