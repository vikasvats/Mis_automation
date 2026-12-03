-- Order_Log column K "quoted qty" in the platform's copy, so an order edit can change K together with L
-- ("Order Received Qty") when the two were the same. NULL = not read yet, or blank in the sheet.
ALTER TABLE order_log_lines ADD COLUMN IF NOT EXISTS quoted_qty NUMERIC(14,3);
