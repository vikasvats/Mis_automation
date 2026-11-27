-- Save Picklist: the client name written to column K of In/Out (Manual)1. K only takes the names of its own
-- dropdown, which can be spelled differently from Order_Log ("NISHTHA EARTHMOVERS" vs "NISHTHA EARTHMOVERS LLP").
-- The name the user approved is kept, so the next picklist for that client uses it again.
ALTER TABLE picklists ADD COLUMN IF NOT EXISTS sheet_client TEXT;
