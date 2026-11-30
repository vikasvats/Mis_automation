-- When the last successful read STARTED (the stock read: what it can already contain). Make kit / Take kit apart
-- count only the kits saved after it, so a kit is never taken off the stock twice.
ALTER TABLE sync_status ADD COLUMN IF NOT EXISTS ok_started_at TIMESTAMPTZ;
