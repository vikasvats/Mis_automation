-- Dropdown lists of the sheets that the platform learned (read-only copies), e.g. the names column K of
-- In/Out (Manual)1 accepts. Learned from the sheet's own refusal message ("Please enter one of the following
-- values: ...") or from the scripts; used to check a name BEFORE saving, so the sheet never has to refuse it.
CREATE TABLE IF NOT EXISTS sheet_dropdowns (
    name        TEXT        PRIMARY KEY,          -- e.g. 'inout_k'
    items       JSONB       NOT NULL,             -- ["AVTAR SINGH COMPANY", ...]
    source      TEXT,                             -- where it was learned
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
