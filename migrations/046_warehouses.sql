-- Warehouses (the user's decisions of 2026-12-11): an admin creates them and assigns staff with the role "warehouse",
-- who log in from the live picklist link, see only their warehouse's picklists and mark them as picked.
CREATE TABLE IF NOT EXISTS warehouses (
    id          SERIAL      PRIMARY KEY,
    name        TEXT        NOT NULL,
    codes       TEXT[]      NOT NULL DEFAULT '{}',     -- an item is this warehouse's when its location has one of these
    is_default  BOOLEAN     NOT NULL DEFAULT false,    -- every other item (Office)
    wa_group    TEXT        NOT NULL DEFAULT '',       -- office / godown: its WhatsApp group
    token       TEXT        NOT NULL UNIQUE,           -- the secret part of its live link's address
    is_active   BOOLEAN     NOT NULL DEFAULT true,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_by  TEXT        NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS warehouses_name ON warehouses (lower(name));
CREATE UNIQUE INDEX IF NOT EXISTS warehouses_default ON warehouses (is_default) WHERE is_default;
INSERT INTO warehouses (name, is_default, wa_group, token)
SELECT 'Office', true, 'office', token FROM picklist_links WHERE kind = 'office';
INSERT INTO warehouses (name, codes, wa_group, token)
SELECT 'Godown Bhalaswa', '{BH,SN,NG}', 'godown', token FROM picklist_links WHERE kind = 'godown';
DROP TABLE picklist_links;

CREATE TABLE IF NOT EXISTS user_warehouses (
    user_id       INT NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    warehouse_id  INT NOT NULL REFERENCES warehouses (id) ON DELETE CASCADE,
    PRIMARY KEY (user_id, warehouse_id)
);
ALTER TABLE users DROP CONSTRAINT IF EXISTS users_role_check;
ALTER TABLE users ADD CONSTRAINT users_role_check CHECK (role IN ('admin', 'staff', 'accounts', 'warehouse'));

-- What was picked: one line each time (minus = put back). The picked qty of an item = the sum of the lines not undone.
-- Nothing here touches the stock or a Google Sheet. No link to picklists: what was picked of a deleted picklist must
-- still be shown as "put back".
CREATE TABLE IF NOT EXISTS warehouse_picks (
    id            BIGSERIAL     PRIMARY KEY,
    picklist_id   BIGINT        NOT NULL,
    order_number  TEXT          NOT NULL,
    customer      TEXT          NOT NULL DEFAULT '',
    sku           TEXT          NOT NULL,              -- upper case
    qty           NUMERIC(14,3) NOT NULL,
    user_id       INT,
    username      TEXT          NOT NULL DEFAULT '',
    at            TIMESTAMPTZ   NOT NULL DEFAULT now(),
    undone_at     TIMESTAMPTZ,
    undone_by     TEXT
);
CREATE INDEX IF NOT EXISTS warehouse_picks_picklist ON warehouse_picks (picklist_id);
