-- "Entered in Tally" remembers WHAT was entered (the items: SKU x qty @ rate), so
--   * items added / changed in the sheet afterwards bring the line back as "changed after entry";
--   * a line whose key changed (e.g. our invoice no. typed in column L later) keeps its mark (same date, party, items).
ALTER TABLE tally_entries ADD COLUMN IF NOT EXISTS signature  TEXT NOT NULL DEFAULT '';
ALTER TABLE tally_entries ADD COLUMN IF NOT EXISTS items      INT  NOT NULL DEFAULT 0;
ALTER TABLE tally_entries ADD COLUMN IF NOT EXISTS entry_date DATE;
ALTER TABLE tally_entries ADD COLUMN IF NOT EXISTS party_key  TEXT NOT NULL DEFAULT '';
