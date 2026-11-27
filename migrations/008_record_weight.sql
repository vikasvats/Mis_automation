-- Import Stock Entry: "Record weight". When ticked, every row has a weight, written to IMPORT IN column S
-- (WEIGHT). The tick is remembered per party: the starting list below (parties that always need a weight,
-- given by the user on 2026-11-21) plus every party's last choice when an entry is saved.
ALTER TABLE import_entries ADD COLUMN IF NOT EXISTS record_weight BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE import_lines   ADD COLUMN IF NOT EXISTS weight NUMERIC(14,3) CHECK (weight IS NULL OR weight > 0);

CREATE TABLE IF NOT EXISTS party_settings (
    party          TEXT        PRIMARY KEY,   -- the party name; with is_prefix, the start of a name ("MTW")
    record_weight  BOOLEAN     NOT NULL,
    is_prefix      BOOLEAN     NOT NULL DEFAULT false,
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

INSERT INTO party_settings (party, record_weight, is_prefix) VALUES
    ('LUOYANG GUANZHUO', true, true),
    ('DAECHANG FORGING', true, true),
    ('MTW', true, true),
    ('KUNSHAN KENSETSU', true, true),
    ('JIAXING JMAN MECHANICAL DESIGN CO LTD', true, true),
    ('NINGBO FENGHUA ND MACHINERY CO LTD', true, true),
    ('CQC SUPPLY CHAIN MANAGEMENT', true, true)
ON CONFLICT (party) DO NOTHING;
