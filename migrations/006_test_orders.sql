-- Test / demo orders: kept for the record but hidden from "Recent orders" and never used as sales
-- history (price memory). The row in Order_Log may already be deleted, as for the demo order of
-- 2026-11-19 (DEMO/0000), whose order number AEE/ORD/663 was then given to a real order.

ALTER TABLE orders ADD COLUMN IF NOT EXISTS is_test boolean NOT NULL DEFAULT false;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS test_note text;
