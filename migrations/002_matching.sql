-- Step 2: part number matching.

-- Fuzzy search on the part number with O->0 and I->1 folded.
-- This is only an index expression; the stored key (part_number_norm) is unchanged.
CREATE INDEX IF NOT EXISTS products_pn_fold_trgm
    ON products USING gin (translate(part_number_norm, 'OI', '01') gin_trgm_ops);

-- Saved mappings "client typed X -> it was really part Y".
-- Read by /match now; written when you accept/change suggestions (step 5).
-- client_id gets a foreign key to clients in step 4.
CREATE TABLE IF NOT EXISTS corrections (
    id                    BIGSERIAL PRIMARY KEY,
    client_id             BIGINT,
    typed_value_norm      TEXT        NOT NULL,   -- normalize_part_number(what was typed)
    confirmed_part_number TEXT        NOT NULL,   -- products.part_number_norm
    times_confirmed       INT         NOT NULL DEFAULT 1 CHECK (times_confirmed >= 0),
    last_used_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE NULLS NOT DISTINCT (client_id, typed_value_norm)
);
