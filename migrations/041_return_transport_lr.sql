-- Return Order: the transport (courier / lorry company) and the LR number get their own boxes (the user's request of
-- 2026-12-07); the note stays for anything else. Old returns keep everything in the note.
ALTER TABLE order_returns ADD COLUMN IF NOT EXISTS transport TEXT NOT NULL DEFAULT '';
ALTER TABLE order_returns ADD COLUMN IF NOT EXISTS lr_no TEXT NOT NULL DEFAULT '';
