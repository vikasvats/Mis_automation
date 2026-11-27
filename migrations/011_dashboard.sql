-- Dashboard: copies of the stock movement tabs and of Order_Log, read-only from Google, replaced on each read.
-- Only the management decision "don't deliver the rest" is the platform's own data (never written to Google).

-- Every row of "In/Out (Manual)1" (source 'manual') and "IMPORT IN" (source 'import') of AEE FINAL IMS V3.0.
CREATE TABLE IF NOT EXISTS stock_moves (
    id           BIGSERIAL PRIMARY KEY,
    source       TEXT          NOT NULL CHECK (source IN ('manual', 'import')),
    sheet_row    INT           NOT NULL,           -- row number in the tab, to find it in the sheet
    sku          TEXT          NOT NULL,           -- upper case
    direction    TEXT          NOT NULL,           -- 'In' | 'Out' | '' (blank in the sheet)
    move_date    DATE,                             -- NULL = blank or not a valid dd/mm/yyyy date
    date_text    TEXT          NOT NULL DEFAULT '',
    qty          NUMERIC(14,3),                    -- NULL = blank or not a number
    qty_text     TEXT          NOT NULL DEFAULT '',
    part_number  TEXT          NOT NULL DEFAULT '',
    description  TEXT          NOT NULL DEFAULT '',
    make         TEXT          NOT NULL DEFAULT '',
    ref          TEXT          NOT NULL DEFAULT '', -- manual: column J (P.O. NUMBER / supplier invoice); import: Invoice No.
    party        TEXT          NOT NULL DEFAULT '',
    invoice_no   TEXT          NOT NULL DEFAULT '', -- manual: column L (INVOICE NUMBER)
    unit_price   NUMERIC(14,2),                    -- in rupees (IMPORT IN: the INR-RS column)
    location     TEXT          NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS stock_moves_sku ON stock_moves (sku, move_date);

-- Every item row of Order_Log ("Order Mgmt System").
CREATE TABLE IF NOT EXISTS order_log_lines (
    sheet_row     INT           PRIMARY KEY,
    order_number  TEXT          NOT NULL,
    order_date    DATE,
    customer      TEXT          NOT NULL DEFAULT '',
    po_number     TEXT          NOT NULL DEFAULT '',
    sku           TEXT          NOT NULL DEFAULT '',  -- upper case
    part_number   TEXT          NOT NULL DEFAULT '',
    description   TEXT          NOT NULL DEFAULT '',
    make          TEXT          NOT NULL DEFAULT '',
    ordered_qty   NUMERIC(14,3),
    unit_price    NUMERIC(14,2)
);
CREATE INDEX IF NOT EXISTS order_log_lines_sku ON order_log_lines (sku);

-- Management: "the rest of this item / order will not be delivered". Kept by order number + SKU, so it
-- stays right even if rows move in Order_Log. Removing the row = open again.
CREATE TABLE IF NOT EXISTS order_line_decisions (
    order_number  TEXT          NOT NULL,
    sku           TEXT          NOT NULL,
    decision      TEXT          NOT NULL CHECK (decision IN ('closed')),
    note          TEXT          NOT NULL DEFAULT '',
    decided_at    TIMESTAMPTZ   NOT NULL DEFAULT now(),
    PRIMARY KEY (order_number, sku)
);
