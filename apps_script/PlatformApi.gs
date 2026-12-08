/***************************************************************
 * PlatformApi.gs: lets the Quotation Platform (localhost:8000) punch orders.
 *
 * Paste this as a NEW file in the sheet's Apps Script project (Order Mgmt System)
 * and deploy it as a Web app (Execute as: Me, Who has access: Anyone).
 *
 * What it can do (nothing else):
 *   GET  ?action=ping     -> {"status":"ok"}
 *   GET  ?action=clients  -> the client names: column A (from A2 down) of the client tab of the PICKLIST
 *                            spreadsheet (PAPI_CLIENT_BOOK_ID / PAPI_CLIENT_TAB_GID below; the user's choice of
 *                            2026-11-27). A punch must use one of these names.
 *   POST action=add_client -> APPENDS one new client name under the last name of that column A (only when it is
 *                            not there yet, ignoring capitals / spaces / dots; nothing is ever overwritten or deleted).
 *   GET  ?action=order_log&start=2&limit=5000 -> READS Order_Log rows (sales history for price
 *                            memory). Read-only: it never changes a cell.
 *   POST action=punch     -> APPENDS rows to Order_Log.
 *   POST action=edit      -> CHANGES cells of Order_Log rows (the platform's "Edit punched order", the user's
 *                            decision of 2026-11-26). Each row is checked first: it must still have the values the
 *                            platform expects (order no., SKU, the old value of every cell to change); if ANY row
 *                            differs, NOTHING is written and the answer says which. Only columns D E G H I J K L M O,
 *                            never a formula: an item is cancelled with "CANCELLED ..." in the Status column O (created
 *                            when first needed). Rows are deleted only by delete_rows below.
 *   POST action=add_items -> APPENDS rows for an EXISTING order (order no., dates, client, PO, enquiry copied from
 *                            one of its rows, checked first).
 *   POST action=delete_rows -> DELETES whole rows of Order_Log (the platform's "Delete item" / "Delete whole order",
 *                            the user's decision of 2026-12-08; the platform keeps a copy of every deleted row). Each row
 *                            is checked first (order no. in B, SKU in H, qty in L ...): if ANY row differs, NOTHING is
 *                            deleted. Rows are deleted from the bottom up, under the same lock as a punch. Refused
 *                            (nothing deleted) when the row under a deleted row has a formula using the row above.
 *                            check_only: true -> everything is checked, nothing is deleted.
 *   GET  ?action=ping     -> also {"features": ["edit", "add_client", "delete"]}: what this version can do.
 *
 * NOTE: reading / adding clients opens the PICKLIST spreadsheet (another file): after "New version", Google asks
 * once to allow it (Review permissions -> your account -> Allow).
 *
 * Safety:
 *   - The order number comes from your own generateOrderNumber(), under the same
 *     script lock as the PUNCH ORDER button, so two punches never share a number.
 *   - Every punch carries a request_id. A repeated request_id gets the first answer
 *     back and adds nothing (safe retry after a lost connection).
 *   - Optional password: set Script Property PLATFORM_TOKEN (and ORDER_SCRIPT_TOKEN in
 *     the platform's .env). While it isn't set, no password is asked.
 *   - The column order below is the same as saveOrderLogForCurrentEnquiry().
 ***************************************************************/

const PAPI_LOG_SHEET = 'Order_Log';
const PAPI_ENTRY_SHEET = 'Sales Entry Form';
const PAPI_COLUMNS = 14; // Timestamp ... Enquiry Number
const PAPI_LOCK_WAIT_MS = 30000;
const PAPI_MAX_ITEMS = 200;
const PAPI_KEEP_REQUESTS = 500; // remembered request_ids (oldest are forgotten first)
const PAPI_HISTORY_MAX = 5000;  // Order_Log rows per read (the platform asks again for the next block)
const PAPI_STATUS_COL = 15;     // O: "Status" (CANCELLED ...), written only by "edit"
// Columns "edit" may change (letters). A Timestamp, B Order Number, C Order Date, F PO Date, N Enquiry: never.
const PAPI_EDIT_COLS = ['D', 'E', 'G', 'H', 'I', 'J', 'K', 'L', 'M', 'O'];
const PAPI_NUMBER_COLS = ['K', 'L', 'M'];
const PAPI_MAX_EDIT_ROWS = 300;
// The client list: PICKLIST spreadsheet, the tab of the link the user gave (gid), column A from row 2
const PAPI_CLIENT_BOOK_ID = '1QViw0sxTbi4iH_PZxObZK_TBl2t18j0k50yMhfcYTw8';
const PAPI_CLIENT_TAB_GID = 2094964616;
const PAPI_CLIENT_FIRST_ROW = 2;
const PAPI_CLIENT_MAX_LEN = 120;

function doGet(e) {
  return PAPI_respond_(function () {
    const p = (e && e.parameter) || {};
    PAPI_checkToken_(p.token);
    if (p.action === 'ping') return { status: 'ok', features: ['edit', 'add_client', 'delete'] };
    if (p.action === 'clients') return { status: 'ok', clients: PAPI_clientNames_() };
    if (p.action === 'order_log') return PAPI_orderLog_(p);
    throw new Error('Unknown action.');
  });
}

function doPost(e) {
  return PAPI_respond_(function () {
    let body;
    try {
      body = JSON.parse((e && e.postData && e.postData.contents) || '');
    } catch (err) {
      throw new Error('The request is not valid JSON.');
    }
    PAPI_checkToken_(body.token);
    if (body.action === 'punch') return PAPI_punch_(body);
    if (body.action === 'edit') return PAPI_edit_(body);
    if (body.action === 'add_items') return PAPI_addItems_(body);
    if (body.action === 'add_client') return PAPI_addClient_(body);
    if (body.action === 'delete_rows') return PAPI_deleteRows_(body);
    throw new Error('Unknown action.');
  });
}

/* ---------- edit: change cells of checked rows (nothing is ever deleted) ---------- */
// body: {request_id, rows: [{row, expect: {B: "AEE/ORD/696", H: "AE1", L: 4}, set: {L: 6}}]}
// Answer: {status: "ok", cells} | {status: "changed", mismatches: [...]} (nothing written)
function PAPI_edit_(body) {
  const requestId = String(body.request_id || '');
  if (!/^[0-9a-fA-F-]{36}$/.test(requestId)) throw new Error('Missing request_id.');
  const rows = body.rows;
  if (!Array.isArray(rows) || !rows.length) throw new Error('Nothing to change.');
  if (rows.length > PAPI_MAX_EDIT_ROWS) throw new Error('Too many rows in one change.');
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(PAPI_LOCK_WAIT_MS)) throw new Error('The sheet is busy (someone is punching an order). Please retry in a moment.');
  try {
    const props = PropertiesService.getScriptProperties();
    const seen = props.getProperty('req:' + requestId);
    if (seen) return JSON.parse(seen).result;          // already done: same answer, nothing changed again
    const log = SpreadsheetApp.getActive().getSheetByName(PAPI_LOG_SHEET);
    if (!log) throw new Error('Sheet "' + PAPI_LOG_SHEET + '" not found.');
    const last = log.getLastRow();
    const plan = [], mismatches = [];
    let needStatus = false;
    // 1) check EVERY row before anything is written
    rows.forEach(function (r) {
      const row = parseInt(r.row, 10);
      if (!(row >= 2 && row <= last)) throw new Error('Row ' + r.row + ' is not a row of Order_Log.');
      const expect = r.expect || {}, set = r.set || {};
      if (!Object.keys(set).length) throw new Error('Row ' + row + ': nothing to change.');
      if (!expect.B) throw new Error('Row ' + row + ': the order number to check is missing.');
      const letters = Object.keys(expect).concat(Object.keys(set));
      const width = Math.max.apply(null, letters.map(PAPI_colIndex_));
      const have = Math.min(width, log.getMaxColumns());
      const rng = log.getRange(row, 1, 1, have);
      const shown = rng.getDisplayValues()[0], raw = rng.getValues()[0], formulas = rng.getFormulas()[0];
      Object.keys(expect).forEach(function (c) {
        const i = PAPI_colIndex_(c) - 1;
        const now = i < have ? shown[i] : '';
        if (!PAPI_same_(now, expect[c])) mismatches.push('row ' + row + ' column ' + c + ': the sheet has "' + now + '", expected "' + expect[c] + '"');
      });
      Object.keys(set).forEach(function (c) {
        if (PAPI_EDIT_COLS.indexOf(c) === -1) throw new Error('Column ' + c + ' of Order_Log is not changed from the platform.');
        const col = PAPI_colIndex_(c);
        if (col <= have && formulas[col - 1]) throw new Error('Row ' + row + ' column ' + c + ' is a formula: not changed.');
        if (col === PAPI_STATUS_COL) needStatus = true;
        plan.push({ row: row, col: col, old: col <= have ? raw[col - 1] : '', value: PAPI_cellValue_(c, set[c]) });
      });
    });
    if (mismatches.length) return { status: 'changed', mismatches: mismatches.slice(0, 20) };
    // 2) the Status column (O) exists and has its header
    if (needStatus) {
      if (log.getMaxColumns() < PAPI_STATUS_COL) log.insertColumnsAfter(log.getMaxColumns(), PAPI_STATUS_COL - log.getMaxColumns());
      const h = log.getRange(1, PAPI_STATUS_COL);
      if (!String(h.getDisplayValue()).trim()) h.setValue('Status');
    }
    // 3) write; if the sheet refuses one cell, the cells written by THIS change get their old values back
    const done = [];
    try {
      plan.forEach(function (p) { log.getRange(p.row, p.col).setValue(p.value); done.push(p); });
      SpreadsheetApp.flush();
    } catch (err) {
      done.forEach(function (p) { log.getRange(p.row, p.col).setValue(p.old); });
      SpreadsheetApp.flush();
      throw new Error('The sheet refused the change: ' + ((err && err.message) || err) + ' Nothing was kept.');
    }
    const result = { status: 'ok', cells: plan.length, rows: rows.length };
    PAPI_remember_(props, requestId, result);
    return result;
  } finally {
    lock.releaseLock();
  }
}

/* ---------- delete_rows: delete checked rows of Order_Log (the user's decision of 2026-12-08) ---------- */
// body: {request_id, rows: [{row, expect: {B: "AEE/ORD/771", H: "AE1", L: 4}}], check_only}
// Answer: {status: "ok", rows} | {status: "changed", mismatches: [...]} (nothing deleted)
function PAPI_deleteRows_(body) {
  const requestId = String(body.request_id || '');
  if (!/^[0-9a-fA-F-]{36}$/.test(requestId)) throw new Error('Missing request_id.');
  const checkOnly = body.check_only === true;
  const rows = body.rows;
  if (!Array.isArray(rows) || !rows.length) throw new Error('Nothing to delete.');
  if (rows.length > PAPI_MAX_EDIT_ROWS) throw new Error('Too many rows in one delete.');
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(PAPI_LOCK_WAIT_MS)) throw new Error('The sheet is busy (someone is punching an order). Please retry in a moment.');
  try {
    const props = PropertiesService.getScriptProperties();
    const seen = props.getProperty('req:' + requestId);
    if (seen && !checkOnly) return JSON.parse(seen).result;   // already deleted: same answer, nothing deleted again
    const log = SpreadsheetApp.getActive().getSheetByName(PAPI_LOG_SHEET);
    if (!log) throw new Error('Sheet "' + PAPI_LOG_SHEET + '" not found.');
    const last = log.getLastRow();
    const mismatches = [], numbers = [];
    // 1) check EVERY row before anything is deleted
    rows.forEach(function (r) {
      const row = parseInt(r.row, 10);
      if (!(row >= 2 && row <= last)) throw new Error('Row ' + r.row + ' is not a row of Order_Log.');
      if (numbers.indexOf(row) >= 0) throw new Error('Row ' + row + ' is twice in this delete.');
      numbers.push(row);
      const expect = r.expect || {};
      if (!expect.B || !expect.H) throw new Error('Row ' + row + ': the order number and SKU to check are missing.');
      const width = Math.max.apply(null, Object.keys(expect).map(PAPI_colIndex_));
      const have = Math.min(width, log.getMaxColumns());
      const shown = log.getRange(row, 1, 1, have).getDisplayValues()[0];
      Object.keys(expect).forEach(function (c) {
        const i = PAPI_colIndex_(c) - 1;
        const now = i < have ? shown[i] : '';
        if (!PAPI_same_(now, expect[c])) mismatches.push('row ' + row + ' column ' + c + ': the sheet has "' + now + '", expected "' + expect[c] + '"');
      });
    });
    if (mismatches.length) return { status: 'changed', mismatches: mismatches.slice(0, 20) };
    const broken = PAPI_formulaBelow_(log, numbers, last);
    if (broken) throw new Error(broken);
    if (checkOnly) return { status: 'ok', check_only: true, rows: numbers.length };
    // 2) delete from the bottom up (the row numbers above stay right); runs of next rows in one go
    numbers.sort(function (a, b) { return b - a; });
    let i = 0;
    while (i < numbers.length) {
      let j = i;
      while (j + 1 < numbers.length && numbers[j + 1] === numbers[j] - 1) j++;
      log.deleteRows(numbers[j], j - i + 1);
      i = j + 1;
    }
    SpreadsheetApp.flush();
    const result = { status: 'ok', rows: numbers.length };
    PAPI_remember_(props, requestId, result);
    return result;
  } finally {
    lock.releaseLock();
  }
}

// body: {request_id, order_number, source_row, items: [{sku, part_no, description, make, quoted_qty, received_qty, unit_price}]}
function PAPI_addItems_(body) {
  const requestId = String(body.request_id || '');
  if (!/^[0-9a-fA-F-]{36}$/.test(requestId)) throw new Error('Missing request_id.');
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(PAPI_LOCK_WAIT_MS)) throw new Error('The sheet is busy (someone is punching an order). Please retry in a moment.');
  try {
    const props = PropertiesService.getScriptProperties();
    const seen = props.getProperty('req:' + requestId);
    if (seen) return JSON.parse(seen).result;
    const orderNumber = PAPI_required_(body.order_number, 'Order number');
    const log = SpreadsheetApp.getActive().getSheetByName(PAPI_LOG_SHEET);
    if (!log) throw new Error('Sheet "' + PAPI_LOG_SHEET + '" not found.');
    const src = parseInt(body.source_row, 10);
    if (!(src >= 2 && src <= log.getLastRow())) throw new Error('Row ' + body.source_row + ' is not a row of Order_Log.');
    const base = log.getRange(src, 1, 1, PAPI_COLUMNS).getValues()[0];
    const shownNo = log.getRange(src, 2).getDisplayValue();
    if (!PAPI_same_(shownNo, orderNumber)) {
      return { status: 'changed', mismatches: ['row ' + src + ' column B: the sheet has "' + shownNo + '", expected "' + orderNumber + '"'] };
    }
    if (!Array.isArray(body.items) || !body.items.length) throw new Error('No item to add.');
    if (body.items.length > PAPI_MAX_ITEMS) throw new Error('Too many items.');
    const now = new Date();
    const rows = body.items.map(function (it, i) {
      const n = 'Item ' + (i + 1) + ': ';
      const qty = PAPI_number_(it.received_qty, n + 'Qty', true);
      return [now, base[1], base[2], base[3], base[4], base[5], PAPI_text_(String(it.description || '').trim()),
              PAPI_text_(PAPI_required_(it.sku, n + 'SKU')), PAPI_text_(String(it.part_no || '').trim()),
              PAPI_text_(String(it.make || '').trim()),
              it.quoted_qty === undefined || it.quoted_qty === null ? qty : PAPI_number_(it.quoted_qty, n + 'Quoted Qty', true),
              qty, PAPI_number_(it.unit_price, n + 'Unit Price', false), base[13]];
    });
    const firstRow = log.getLastRow() + 1;
    log.getRange(firstRow, 1, rows.length, PAPI_COLUMNS).setValues(rows);
    SpreadsheetApp.flush();
    const result = { status: 'ok', first_row: firstRow, rows: rows.length };
    PAPI_remember_(props, requestId, result);
    return result;
  } finally {
    lock.releaseLock();
  }
}

function PAPI_colIndex_(letter) {
  const s = String(letter || '').toUpperCase();
  if (!/^[A-Z]$/.test(s)) throw new Error('Bad column "' + letter + '".');
  return s.charCodeAt(0) - 64;
}

// Same value? Spaces and capitals don't count; numbers compare as numbers ("1,250.00" = 1250).
function PAPI_same_(a, b) {
  const s = function (v) { return String(v === null || v === undefined ? '' : v).replace(/\s+/g, ' ').trim().toUpperCase(); };
  const x = s(a), y = s(b);
  if (x === y) return true;
  const n = function (v) { const t = v.replace(/[,₹\s]/g, ''); return /^-?\d+(\.\d+)?$/.test(t) ? Number(t) : null; };
  const nx = n(x), ny = n(y);
  return nx !== null && ny !== null && Math.abs(nx - ny) < 1e-9;
}

function PAPI_cellValue_(letter, v) {
  if (PAPI_NUMBER_COLS.indexOf(letter) >= 0) {
    if (v === '' || v === null) return '';
    if (typeof v !== 'number' || !isFinite(v) || v < 0) throw new Error('Column ' + letter + ' needs a number (0 or more).');
    return v;
  }
  return PAPI_text_(String(v === null || v === undefined ? '' : v).trim());
}

/* ---------- punch ---------- */
function PAPI_punch_(body) {
  const requestId = String(body.request_id || '');
  if (!/^[0-9a-fA-F-]{36}$/.test(requestId)) throw new Error('Missing request_id.');

  const lock = LockService.getScriptLock();
  if (!lock.tryLock(PAPI_LOCK_WAIT_MS)) {
    throw new Error('The sheet is busy (someone is punching an order). Please retry in a moment.');
  }
  try {
    const props = PropertiesService.getScriptProperties();
    const seen = props.getProperty('req:' + requestId);
    if (seen) return JSON.parse(seen).result; // already done: same answer, nothing added

    const order = PAPI_checkOrder_(body.order);
    const ss = SpreadsheetApp.getActive();
    const log = ss.getSheetByName(PAPI_LOG_SHEET);
    if (!log) throw new Error('Sheet "' + PAPI_LOG_SHEET + '" not found.');

    // Same PO already punched? Ask first (nothing is written).
    if (!body.confirm_duplicate_po) {
      const numbers = PAPI_ordersWithPo_(log, order.po_number);
      if (numbers.length) return { status: 'duplicate_po', order_numbers: numbers };
    }

    const orderNumber = generateOrderNumber(); // your function: highest AEE/ORD + 1
    const now = new Date();
    const rows = order.items.map(function (it) {
      return [
        now,
        orderNumber,
        order.order_date,
        PAPI_text_(order.customer),
        PAPI_text_(order.po_number),
        order.po_date,
        PAPI_text_(it.description),
        PAPI_text_(it.sku),
        PAPI_text_(it.part_no),
        PAPI_text_(it.make),
        it.quoted_qty,
        it.received_qty,
        it.unit_price,
        PAPI_text_(order.enquiry_number)
      ];
    });

    const firstRow = log.getLastRow() + 1;
    log.getRange(firstRow, 1, rows.length, PAPI_COLUMNS).setValues(rows);
    SpreadsheetApp.flush();

    // Read back: our rows must carry our number, and nobody else may have used it.
    const result = { status: 'ok', order_number: orderNumber, rows: rows.length, first_row: firstRow };
    const written = log.getRange(firstRow, 2, rows.length, 1).getValues();
    const allOurs = written.every(function (r) { return String(r[0]) === orderNumber; });
    const used = log.getRange(2, 2, log.getLastRow() - 1, 1).getValues()
      .filter(function (r) { return String(r[0]) === orderNumber; }).length;
    if (!allOurs || used !== rows.length) {
      result.warning = 'Order number ' + orderNumber + ' appears ' + used + ' times in Order_Log for ' +
        rows.length + ' items. Please check Order_Log.';
    }

    PAPI_remember_(props, requestId, result);
    return result;
  } finally {
    lock.releaseLock();
  }
}

function PAPI_checkOrder_(o) {
  if (!o || typeof o !== 'object') throw new Error('Missing order.');
  const out = {
    customer: PAPI_required_(o.customer, 'Client Name'),
    po_number: PAPI_required_(o.po_number, 'PO Number'),
    enquiry_number: PAPI_required_(o.enquiry_number, 'Enquiry Number'),
    order_date: PAPI_date_(o.order_date, 'Order Date'),
    po_date: PAPI_date_(o.po_date, 'PO Date'),
    items: []
  };
  const clients = PAPI_clientNames_();
  if (clients.indexOf(out.customer) === -1) {
    throw new Error('Client "' + out.customer + '" is not in the Client Name list.');
  }
  if (!Array.isArray(o.items) || !o.items.length) throw new Error('The order has no items.');
  if (o.items.length > PAPI_MAX_ITEMS) throw new Error('Too many items.');
  o.items.forEach(function (it, i) {
    const n = 'Item ' + (i + 1) + ': ';
    out.items.push({
      description: String(it.description || '').trim(),
      sku: PAPI_required_(it.sku, n + 'SKU'),
      part_no: String(it.part_no || '').trim(), // blank for items that have only a SKU
      make: String(it.make || '').trim(),
      quoted_qty: PAPI_number_(it.quoted_qty, n + 'Quoted Qty', true),
      received_qty: PAPI_number_(it.received_qty, n + 'Order Received Qty', true),
      unit_price: PAPI_number_(it.unit_price, n + 'Unit Price', false)
    });
  });
  return out;
}

/* ---------- order log (read-only) ---------- */
// Rows of Order_Log from row `start` (2 = first data row), at most PAPI_HISTORY_MAX per call.
// Dates come back as text in the sheet's own time zone, so 20-11-2026 never turns into 19-11.
function PAPI_orderLog_(p) {
  const ss = SpreadsheetApp.getActive();
  const log = ss.getSheetByName(PAPI_LOG_SHEET);
  if (!log) throw new Error('Sheet "' + PAPI_LOG_SHEET + '" not found.');
  const last = log.getLastRow();
  const start = Math.max(2, parseInt(p.start, 10) || 2);
  const limit = Math.min(PAPI_HISTORY_MAX, Math.max(1, parseInt(p.limit, 10) || PAPI_HISTORY_MAX));
  const width = Math.min(PAPI_STATUS_COL, log.getMaxColumns());   // A..N, plus O "Status" once it exists
  const header = log.getRange(1, 1, 1, width).getDisplayValues()[0];
  if (start > last) {
    return { status: 'ok', header: header, rows: [], first_row: start, last_row: last, next: null };
  }
  const count = Math.min(limit, last - start + 1);
  const tz = ss.getSpreadsheetTimeZone();
  const rows = log.getRange(start, 1, count, width).getValues().map(function (r) {
    return r.map(function (v) {
      return v instanceof Date ? Utilities.formatDate(v, tz, "yyyy-MM-dd'T'HH:mm:ss") : v;
    });
  });
  const end = start + count - 1;
  return { status: 'ok', header: header, rows: rows, first_row: start, last_row: last,
           next: end < last ? end + 1 : null };
}

/* ---------- helpers ---------- */
/* ---------- client list: PICKLIST spreadsheet, client tab, column A from row 2 ---------- */
function PAPI_clientSheet_() {
  const book = SpreadsheetApp.openById(PAPI_CLIENT_BOOK_ID);
  const tab = book.getSheets().filter(function (s) { return s.getSheetId() === PAPI_CLIENT_TAB_GID; })[0];
  if (!tab) throw new Error('The client tab (gid ' + PAPI_CLIENT_TAB_GID + ') of the PICKLIST sheet was not found.');
  return tab;
}

// column A from row 2: [{row, name}] of the filled cells, and the last filled row
function PAPI_clientCells_(tab) {
  const last = tab.getLastRow();
  if (last < PAPI_CLIENT_FIRST_ROW) return { cells: [], lastRow: PAPI_CLIENT_FIRST_ROW - 1 };
  const vals = tab.getRange(PAPI_CLIENT_FIRST_ROW, 1, last - PAPI_CLIENT_FIRST_ROW + 1, 1).getDisplayValues();
  const cells = [];
  let lastRow = PAPI_CLIENT_FIRST_ROW - 1;
  vals.forEach(function (r, i) {
    const name = String(r[0]).replace(/\s+/g, ' ').trim();
    if (name) { cells.push({ row: PAPI_CLIENT_FIRST_ROW + i, name: name }); lastRow = PAPI_CLIENT_FIRST_ROW + i; }
  });
  return { cells: cells, lastRow: lastRow };
}

function PAPI_clientNames_() {
  const seen = {};
  return PAPI_clientCells_(PAPI_clientSheet_()).cells.map(function (c) { return c.name; })
    .filter(function (v) { if (seen[v]) return false; seen[v] = true; return true; });
}

// the same client written a little differently ("ABC Pvt. Ltd" / "abc pvt ltd"): letters and digits only
function PAPI_clientKey_(s) {
  return String(s || '').toLowerCase().replace(/[^a-z0-9]/g, '');
}

// body: {name}. Answer: {status: "ok", name, added: true, row} | {status: "ok", name: <as already written>, added: false}
function PAPI_addClient_(body) {
  const name = String(body.name || '').replace(/\s+/g, ' ').trim();
  if (!name) throw new Error('Type the client name.');
  if (name.length > PAPI_CLIENT_MAX_LEN) throw new Error('The client name is too long (max ' + PAPI_CLIENT_MAX_LEN + ' characters).');
  if (/^[=+\-@]/.test(name)) throw new Error('A client name can\'t start with = + - or @.');
  if (!PAPI_clientKey_(name)) throw new Error('The client name needs letters or digits.');
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(PAPI_LOCK_WAIT_MS)) throw new Error('The sheet is busy. Please retry in a moment.');
  try {
    const tab = PAPI_clientSheet_();
    const now = PAPI_clientCells_(tab);
    const key = PAPI_clientKey_(name);
    const same = now.cells.filter(function (c) { return PAPI_clientKey_(c.name) === key; })[0];
    if (same) return { status: 'ok', name: same.name, added: false, row: same.row };
    const row = now.lastRow + 1;                        // right under the last name: nothing is overwritten
    if (row > tab.getMaxRows()) tab.insertRowsAfter(tab.getMaxRows(), row - tab.getMaxRows());
    const cell = tab.getRange(row, 1);
    if (String(cell.getDisplayValue()).trim() || cell.getFormula()) throw new Error('Row ' + row + ' of the client list is not empty: nothing written.');
    cell.setValue(name);
    SpreadsheetApp.flush();
    return { status: 'ok', name: name, added: true, row: row };
  } finally {
    lock.releaseLock();
  }
}

function PAPI_ordersWithPo_(log, poNumber) {
  const last = log.getLastRow();
  if (last < 2) return [];
  const want = String(poNumber).trim().toUpperCase();
  const vals = log.getRange(2, 2, last - 1, 4).getValues(); // B..E: Order Number .. PO Number
  const found = {};
  vals.forEach(function (r) {
    if (String(r[3]).trim().toUpperCase() === want && r[0]) found[String(r[0])] = true;
  });
  return Object.keys(found);
}

// Deleting a row breaks a formula in the row under it that uses the row above (a running total: #REF!). The row under
// every deleted run is looked at; such a formula -> the reason (nothing is deleted), else ''.
function PAPI_formulaBelow_(sheet, numbers, last) {
  const gone = {};
  numbers.forEach(function (n) { gone[n] = true; });
  const width = sheet.getLastColumn();
  for (let k = 0; k < numbers.length; k++) {
    const below = numbers[k] + 1;
    if (gone[below] || below > last || width < 1) continue;
    const f = sheet.getRange(below, 1, 1, width).getFormulasR1C1()[0];
    for (let c = 0; c < f.length; c++) {
      if (/R\[-\d+\]/.test(String(f[c] || ''))) {
        return 'Row ' + below + ' (under row ' + numbers[k] + ') has a formula in column ' + String.fromCharCode(65 + c) +
          ' that uses the row above: deleting would break it. Nothing was deleted: delete this row by hand.';
      }
    }
  }
  return '';
}

// Remember a finished punch, so a retry gets the same answer and adds nothing. Called AFTER the rows are
// written, so it must never fail the punch: a storage problem is only logged.
function PAPI_remember_(props, requestId, result) {
  try {
    props.setProperty('req:' + requestId, JSON.stringify({ at: Date.now(), result: result }));
    PAPI_forgetOld_(props);
  } catch (err) {
    console.error('Could not remember request ' + requestId + ': ' + err);
  }
}
function PAPI_forgetOld_(props) {
  const all = props.getProperties();
  const keys = Object.keys(all).filter(function (k) { return k.indexOf('req:') === 0; });
  if (keys.length <= PAPI_KEEP_REQUESTS + 50) return;
  keys.sort(function (a, b) { return PAPI_at_(all[a]) - PAPI_at_(all[b]); });
  keys.slice(0, keys.length - PAPI_KEEP_REQUESTS).forEach(function (k) { props.deleteProperty(k); });
}

function PAPI_at_(json) {
  try { return JSON.parse(json).at || 0; } catch (e) { return 0; }
}

function PAPI_checkToken_(token) {
  const want = PropertiesService.getScriptProperties().getProperty('PLATFORM_TOKEN');
  if (want && token !== want) throw new Error('Wrong or missing password.');
}

function PAPI_required_(v, label) {
  const s = String(v === null || v === undefined ? '' : v).replace(/\s+/g, ' ').trim();
  if (!s) throw new Error(label + ' is required.');
  return s;
}

function PAPI_number_(v, label, positive) {
  if (typeof v !== 'number' || !isFinite(v)) throw new Error(label + ' must be a number.');
  if (positive ? v <= 0 : v < 0) throw new Error(label + (positive ? ' must be more than 0.' : " can't be negative."));
  return v;
}

function PAPI_date_(v, label) {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(v || ''));
  if (!m) throw new Error(label + ' must be a date (YYYY-MM-DD).');
  const d = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
  if (d.getMonth() !== Number(m[2]) - 1) throw new Error(label + ' is not a real date.');
  return d;
}

// Text that Sheets would read as a formula (=, +, -, @) or a number losing leading zeros
// is stored exactly as typed.
function PAPI_text_(v) {
  const s = String(v === null || v === undefined ? '' : v);
  if (/^[=+\-@]/.test(s) && !/^-?\d+(\.\d+)?$/.test(s)) return "'" + s;
  if (/^0\d+$/.test(s)) return "'" + s;
  return s;
}

function PAPI_respond_(fn) {
  let out;
  try {
    out = fn();
  } catch (err) {
    out = { status: 'error', message: String((err && err.message) || err) };
  }
  return ContentService.createTextOutput(JSON.stringify(out)).setMimeType(ContentService.MimeType.JSON);
}
