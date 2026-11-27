-- Local Purchase: "bought" set by the platform when the full quantity came In (In/Out rows), or by hand.
-- auto_off: someone put the item back on the list by hand, so the platform must not close it again by itself.
ALTER TABLE purchase_requests ADD COLUMN IF NOT EXISTS bought_how TEXT NOT NULL DEFAULT '';
ALTER TABLE purchase_requests ADD COLUMN IF NOT EXISTS auto_off BOOLEAN NOT NULL DEFAULT false;
