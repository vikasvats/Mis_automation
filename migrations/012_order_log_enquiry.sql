-- Out rows often carry the enquiry number (AEE/ENQ/26-27/6352) instead of the PO: keep it to match them.
ALTER TABLE order_log_lines ADD COLUMN IF NOT EXISTS enquiry_number TEXT NOT NULL DEFAULT '';
