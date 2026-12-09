/***************************************************************
 * LocalPurchaseApi.gs: lets the platform save a local purchase exactly like the
 * "SAVE INVOICE TO IN/OUT MANUAL" button (saveLocalPurchase).
 *
 * Paste this as a NEW file in the Apps Script project of the "Local Purchase Entry Form"
 * spreadsheet (Extensions -> Apps Script -> + -> Script, name it LocalPurchaseApi) and deploy it as a
 * Web app (Deploy -> New deployment -> Web app, Execute as: Me, Who has access: Anyone).
 * Your existing saveLocalPurchase code and the button on the form are NOT changed.
 *
 * What it can do (nothing else):
 *   GET  ?action=ping     -> {"status":"ok"}
 *   GET  ?action=options  -> the Client / Party Name dropdown of the form (B1): add a new party there
 *   POST action=save      -> APPENDS "In" rows to In/Out (Manual)1 of AEE FINAL IMS V3.0, after the last
 *                            SKU (never into gaps, never over a filled cell). Same columns as saveLocalPurchase:
 *                              A Timestamp, B SKU, C "In", D Date (= invoice date), E Qty,
 *                              J Invoice No. (or NEED INVOICE), K Party Name, N Unit Price.
 *                            Only these columns are written; Part No., Description, Make, Location stay
 *                            as the sheet fills them.
 *                            check_only: true -> everything is checked, nothing is written.
 *                            Every written column with a strict dropdown (K Party, C In/Out ...) is checked BEFORE
 *                            anything is written (a dropdown set to "Show a warning" accepts any value). If the sheet
 *                            still refuses a value, the cells this save wrote (checked empty just before) are emptied
 *                            again: a half-written row is never left.
 *
 *   POST action=edit      -> CHANGES cells of In/Out (Manual)1 or IMPORT IN rows (the platform's "Edit", the user's
 *                            decision of 2026-11-26): e.g. the invoice no. of a NEED INVOICE purchase, or a
 *                            cancelled row (qty 0 + "CANCELLED (was 5) ..." in In/Out column Q). Each row is checked
 *                            first (SKU and the old value of every cell to change); if ANY row differs, NOTHING is
 *                            written. Only listed columns, never a formula, never a row deleted.
 *                            Since 2026-12-09 (Edit purchase) also column B (SKU) and D (Date: "YYYY-MM-DD" or
 *                            "dd/mm/yyyy", written as a date in the IMS sheet's time zone).
 *   POST action=delete_rows -> DELETES whole "In" rows of In/Out (Manual)1 (Delete purchase, the user's decision of
 *                            2026-12-09; the platform keeps a copy of every deleted row). Every row is checked first:
 *                            column C must be In and K a party, and SKU, date, qty, J must be as the platform expects;
 *                            if ANY row differs, NOTHING is deleted. Rows are deleted from the bottom up. Refused
 *                            (nothing deleted) when the row under a deleted row has a formula using the row above.
 *                            check_only: true -> everything is checked, nothing is deleted.
 *   GET  ?action=ping / options -> also "features": ["edit", "edit_bd", "delete"]: what this version can do.
 *
 * Safety:
 *   - Same script lock as the form's own save button, so two saves never mix.
 *   - Same Party + Invoice No. already in In/Out: nothing is written, the platform asks first
 *     (not for NEED INVOICE).
 *   - Every save carries a request_id. A repeated request_id gets the first answer back and adds
 *     nothing (safe retry after a lost connection).
 *   - Optional password: Script Property PLATFORM_TOKEN (and LOCAL_PURCHASE_SCRIPT_TOKEN in the platform's .env).
 ***************************************************************/

const LPAPI = {
  IMS_ID: '18aogx3t0PRD8bcfPuE9OG8spj8V-LJX5Orcbt7MkWo0',   // AEE FINAL IMS V3.0
  TAB: 'In/Out (Manual)1',
  FIRST_DATA_ROW: 2,                                       // headers in row 1
  FORM_TAB: 'Local Purchase Form',
  LOCK_WAIT_MS: 30000,
  MAX_ITEMS: 100,
  KEEP_REQUESTS: 500,
  // In/Out (Manual)1 columns written (1 = A). Nothing else is touched.
  COL: { ts: 1, sku: 2, inout: 3, date: 4, qty: 5, invNo: 10, party: 11, price: 14 },
  // "edit": the columns that may change per tab (letters), which hold numbers, and the Status column (made if needed)
  EDIT: {
    'In/Out (Manual)1': { cols: ['B', 'D', 'E', 'J', 'K', 'L', 'N', 'Q'], numbers: ['E', 'N'], dates: ['D'], upper: ['B'], status: 'Q' },
    'IMPORT IN': { cols: ['E', 'G', 'M', 'N', 'O', 'S'], numbers: ['E', 'N', 'S'], dates: [], upper: [], status: null }
  },
  MAX_EDIT_ROWS: 300
};

function doGet(e) {
  return LPAPI_respond_(function () {
    const p = (e && e.parameter) || {};
    LPAPI_checkToken_(p.token);
    if (p.action === 'ping') return { status: 'ok', features: ['edit', 'edit_bd', 'delete'] };
    // k_checked: this version checks column K before writing (the platform only saves through such a version)
    if (p.action === 'options') return { status: 'ok', parties: LPAPI_parties_(), k_checked: true, features: ['edit', 'edit_bd', 'delete'] };
    throw new Error('Unknown action.');
  });
}

function doPost(e) {
  return LPAPI_respond_(function () {
    let body;
    try {
      body = JSON.parse((e && e.postData && e.postData.contents) || '');
    } catch (err) {
      throw new Error('The request is not valid JSON.');
    }
    LPAPI_checkToken_(body.token);
    if (body.action === 'save') return LPAPI_save_(body);
    if (body.action === 'edit') return LPAPI_edit_(body);
    if (body.action === 'delete_rows') return LPAPI_deleteRows_(body);
    throw new Error('Unknown action.');
  });
}

/* ---------- edit: change cells of checked rows (nothing is ever deleted) ---------- */
// body: {request_id, tab, rows: [{row, expect: {B: "AE1", J: "NEED INVOICE"}, set: {J: "SE/77"}}]}
// Answer: {status: "ok", cells} | {status: "changed", mismatches: [...]} (nothing written)
function LPAPI_edit_(body) {
  const requestId = String(body.request_id || '');
  if (!/^[0-9a-fA-F-]{36}$/.test(requestId)) throw new Error('Missing request_id.');
  const rule = LPAPI.EDIT[String(body.tab || '')];
  if (!rule) throw new Error('Tab "' + body.tab + '" is not changed from the platform.');
  const rows = body.rows;
  if (!Array.isArray(rows) || !rows.length) throw new Error('Nothing to change.');
  if (rows.length > LPAPI.MAX_EDIT_ROWS) throw new Error('Too many rows in one change.');
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(LPAPI.LOCK_WAIT_MS)) throw new Error('Another save is in progress. Please retry in a moment.');
  try {
    const props = PropertiesService.getScriptProperties();
    const key = 'edit:' + requestId;
    const seen = props.getProperty(key);
    if (seen) return JSON.parse(seen).result;          // already done: same answer, nothing changed again
    const book = SpreadsheetApp.openById(LPAPI.IMS_ID);
    const sheet = book.getSheetByName(String(body.tab));
    if (!sheet) throw new Error('Tab "' + body.tab + '" was not found.');
    const tz = book.getSpreadsheetTimeZone();
    const last = sheet.getLastRow();
    const statusCol = rule.status ? LPAPI_colIndex_(rule.status) : 0;
    const plan = [], mismatches = [];
    let needStatus = false;
    rows.forEach(function (r) {                        // 1) check EVERY row before anything is written
      const row = parseInt(r.row, 10);
      if (!(row >= LPAPI.FIRST_DATA_ROW && row <= last)) throw new Error('Row ' + r.row + ' is not a row of ' + body.tab + '.');
      const expect = r.expect || {}, set = r.set || {};
      if (!Object.keys(set).length) throw new Error('Row ' + row + ': nothing to change.');
      if (!expect.B) throw new Error('Row ' + row + ': the SKU to check is missing.');
      const letters = Object.keys(expect).concat(Object.keys(set));
      const width = Math.max.apply(null, letters.map(LPAPI_colIndex_));
      const have = Math.min(width, sheet.getMaxColumns());
      const rng = sheet.getRange(row, 1, 1, have);
      const shown = rng.getDisplayValues()[0], raw = rng.getValues()[0], formulas = rng.getFormulas()[0];
      Object.keys(expect).forEach(function (c) {
        const i = LPAPI_colIndex_(c) - 1;
        const now = i < have ? shown[i] : '';
        if (!LPAPI_same_(now, expect[c])) mismatches.push('row ' + row + ' column ' + c + ': the sheet has "' + now + '", expected "' + expect[c] + '"');
      });
      Object.keys(set).forEach(function (c) {
        if (rule.cols.indexOf(c) === -1) throw new Error('Column ' + c + ' of ' + body.tab + ' is not changed from the platform.');
        const col = LPAPI_colIndex_(c);
        if (col <= have && formulas[col - 1]) throw new Error('Row ' + row + ' column ' + c + ' is a formula: not changed.');
        if (col === statusCol) needStatus = true;
        plan.push({ row: row, col: col, old: col <= have ? raw[col - 1] : '', value: LPAPI_cellValue_(rule, c, set[c], tz) });
      });
    });
    if (mismatches.length) return { status: 'changed', mismatches: mismatches.slice(0, 20) };
    if (needStatus) {                                  // 2) the Status column exists and has its header
      if (sheet.getMaxColumns() < statusCol) sheet.insertColumnsAfter(sheet.getMaxColumns(), statusCol - sheet.getMaxColumns());
      const h = sheet.getRange(1, statusCol);
      if (!String(h.getDisplayValue()).trim()) h.setValue('Status');
    }
    const done = [];                                   // 3) write; if one cell is refused, this change is undone
    try {
      plan.forEach(function (p) { sheet.getRange(p.row, p.col).setValue(p.value); done.push(p); });
      SpreadsheetApp.flush();
    } catch (err) {
      done.forEach(function (p) { sheet.getRange(p.row, p.col).setValue(p.old); });
      SpreadsheetApp.flush();
      throw new Error('The sheet refused the change: ' + ((err && err.message) || err) + ' Nothing was kept.');
    }
    const result = { status: 'ok', cells: plan.length, rows: rows.length };
    LPAPI_remember_(props, key, { at: Date.now(), result: result });
    return result;
  } finally {
    lock.releaseLock();
  }
}

/* ---------- delete_rows: delete checked "In" rows of In/Out (Manual)1 (Delete purchase, 2026-12-09) ---------- */
// body: {request_id, rows: [{row, expect: {B: "AE1", C: "In", D: "08/12/2026", E: 4, J: "INV/1", K: "SUPPLIER"}}], check_only}
function LPAPI_deleteRows_(body) {
  const requestId = String(body.request_id || '');
  if (!/^[0-9a-fA-F-]{36}$/.test(requestId)) throw new Error('Missing request_id.');
  const checkOnly = body.check_only === true;
  const rows = body.rows;
  if (!Array.isArray(rows) || !rows.length) throw new Error('Nothing to delete.');
  if (rows.length > LPAPI.MAX_ITEMS) throw new Error('Too many rows in one delete.');
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(LPAPI.LOCK_WAIT_MS)) throw new Error('Another save is in progress. Please retry in a moment.');
  try {
    const props = PropertiesService.getScriptProperties();
    const key = 'del:' + requestId;
    const seen = props.getProperty(key);
    if (seen && !checkOnly) return JSON.parse(seen).result;   // already deleted: same answer, nothing deleted again
    const dest = SpreadsheetApp.openById(LPAPI.IMS_ID).getSheetByName(LPAPI.TAB);
    if (!dest) throw new Error('Tab "' + LPAPI.TAB + '" was not found.');
    const last = dest.getLastRow();
    const width = LPAPI.COL.price;
    const mismatches = [], numbers = [];
    rows.forEach(function (r) {
      const row = parseInt(r.row, 10);
      if (!(row >= LPAPI.FIRST_DATA_ROW && row <= last)) throw new Error('Row ' + r.row + ' is not a row of ' + LPAPI.TAB + '.');
      if (numbers.indexOf(row) >= 0) throw new Error('Row ' + row + ' is twice in this delete.');
      numbers.push(row);
      const expect = r.expect || {};
      if (!expect.B || LPAPI_key_(expect.C) !== 'IN' || !String(expect.K || '').trim()) {
        throw new Error('Row ' + row + ': only In rows of a party (purchases) are deleted from the platform.');
      }
      const shown = dest.getRange(row, 1, 1, width).getDisplayValues()[0];
      Object.keys(expect).forEach(function (c) {
        const i = LPAPI_colIndex_(c) - 1;
        if (i >= width) throw new Error('Bad column "' + c + '".');
        if (!LPAPI_same_(shown[i], expect[c])) {
          mismatches.push('row ' + row + ' column ' + c + ': the sheet has "' + shown[i] + '", expected "' + expect[c] + '"');
        }
      });
    });
    if (mismatches.length) return { status: 'changed', mismatches: mismatches.slice(0, 20) };
    const broken = LPAPI_formulaBelow_(dest, numbers, last);
    if (broken) throw new Error(broken);
    if (checkOnly) return { status: 'ok', check_only: true, rows: numbers.length };
    numbers.sort(function (a, b) { return b - a; });   // from the bottom up: the rows above keep their numbers
    let i = 0;
    while (i < numbers.length) {
      let j = i;
      while (j + 1 < numbers.length && numbers[j + 1] === numbers[j] - 1) j++;
      dest.deleteRows(numbers[j], j - i + 1);
      i = j + 1;
    }
    SpreadsheetApp.flush();
    const result = { status: 'ok', rows: numbers.length };
    LPAPI_remember_(props, key, { at: Date.now(), result: result });
    return result;
  } finally {
    lock.releaseLock();
  }
}

// Deleting a row breaks a formula in the row under it that uses the row above (a running total: #REF!). The row under
// every deleted run is looked at; such a formula -> the reason (nothing is deleted), else ''.
function LPAPI_formulaBelow_(sheet, numbers, last) {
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

function LPAPI_colIndex_(letter) {
  const s = String(letter || '').toUpperCase();
  if (!/^[A-Z]$/.test(s)) throw new Error('Bad column "' + letter + '".');
  return s.charCodeAt(0) - 64;
}

// Same value? Spaces and capitals don't count; numbers compare as numbers ("1,250.00" = 1250).
function LPAPI_same_(a, b) {
  const s = function (v) { return String(v === null || v === undefined ? '' : v).replace(/\s+/g, ' ').trim().toUpperCase(); };
  const x = s(a), y = s(b);
  if (x === y) return true;
  const n = function (v) { const t = v.replace(/[,₹\s]/g, ''); return /^-?\d+(\.\d+)?$/.test(t) ? Number(t) : null; };
  const nx = n(x), ny = n(y);
  if (nx !== null && ny !== null) return Math.abs(nx - ny) < 1e-9;
  const dx = LPAPI_dayIso_(x), dy = LPAPI_dayIso_(y);
  return dx !== '' && dx === dy;
}

function LPAPI_cellValue_(rule, letter, v, tz) {
  if (rule.numbers.indexOf(letter) >= 0) {
    if (v === '' || v === null) return '';
    if (typeof v !== 'number' || !isFinite(v) || v < 0) throw new Error('Column ' + letter + ' needs a number (0 or more).');
    return v;
  }
  if ((rule.dates || []).indexOf(letter) >= 0) {        // "2026-12-08" or "08/12/2026" -> that day, as a date
    const iso = LPAPI_dayIso_(v);
    if (!iso) throw new Error('Column ' + letter + ' needs a date (got "' + v + '").');
    return LPAPI_toDate_(iso, tz);
  }
  const s = String(v === null || v === undefined ? '' : v).trim();
  if ((rule.upper || []).indexOf(letter) >= 0) {
    if (!s) throw new Error('Column ' + letter + ' can\'t be made empty.');
    return LPAPI_text_(s.toUpperCase());
  }
  return LPAPI_text_(s);
}

// "2026-12-08" / "08/12/2026" / "8/12/2026" -> "2026-12-08"; anything else -> '' (a real date only)
function LPAPI_dayIso_(v) {
  const s = String(v === null || v === undefined ? '' : v).trim();
  let m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(s), y, mo, d;
  if (m) { y = +m[1]; mo = +m[2]; d = +m[3]; }
  else if ((m = /^(\d{1,2})\/(\d{1,2})\/(\d{4})$/.exec(s))) { y = +m[3]; mo = +m[2]; d = +m[1]; }
  else return '';
  const t = new Date(Date.UTC(y, mo - 1, d));
  if (t.getUTCMonth() !== mo - 1 || t.getUTCDate() !== d) return '';
  return y + '-' + ('0' + mo).slice(-2) + '-' + ('0' + d).slice(-2);
}

function LPAPI_save_(body) {
  const requestId = String(body.request_id || '');
  if (!/^[0-9a-fA-F-]{36}$/.test(requestId)) throw new Error('Missing request_id.');
  const checkOnly = body.check_only === true;

  const lock = LockService.getScriptLock();
  if (!lock.tryLock(LPAPI.LOCK_WAIT_MS)) {
    throw new Error('Another save is in progress. Please retry in a moment.');
  }
  try {
    const props = PropertiesService.getScriptProperties();
    const key = 'lp:' + requestId;
    const seen = props.getProperty(key);
    if (seen && !checkOnly) return JSON.parse(seen).result;   // already saved: same answer, nothing added

    const entry = LPAPI_checkEntry_(body.entry);
    const book = SpreadsheetApp.openById(LPAPI.IMS_ID);
    const dest = book.getSheetByName(LPAPI.TAB);
    if (!dest) throw new Error('Tab "' + LPAPI.TAB + '" was not found.');
    const tz = book.getSpreadsheetTimeZone();  // dates are made in the IMS sheet's own time zone

    // Same party + invoice already saved? Ask first (nothing is written). NEED INVOICE is not an invoice number.
    if (!body.confirm_duplicate && !/^\s*NEED\s*INV/i.test(entry.invoice_no)) {
      const found = LPAPI_invoiceRows_(dest, entry.party, entry.invoice_no);
      if (found.length) return { status: 'duplicate_invoice', rows: found.length, first_row: found[0] };
    }

    // Always after the last SKU in column B. Never into gaps, never over a filled cell.
    const n = entry.items.length;
    const startRow = LPAPI_rowAfterLastSku_(dest);
    const endRow = startRow + n - 1;
    const existing = Math.min(endRow, dest.getMaxRows()) - startRow + 1;   // our rows that exist already: all checked
    if (existing > 0) {
      const target = dest.getRange(startRow, 1, existing, LPAPI.COL.price);
      const block = target.getValues(), formulas = target.getFormulas();
      const cols = Object.keys(LPAPI.COL).map(function (k) { return LPAPI.COL[k]; });
      block.forEach(function (row, i) {
        cols.forEach(function (c) {
          if ((row[c - 1] !== '' && row[c - 1] !== null) || formulas[i][c - 1]) {
            throw new Error('In/Out (Manual)1 row ' + (startRow + i) + ' is not empty below the last SKU. Nothing was saved; ' +
                            'please check that row in the sheet.');
          }
        });
      });
    }
    // Column K of In/Out only accepts the names of its own dropdown (it can differ from the form's B1 list).
    // Checked BEFORE anything is written: a name not in it writes nothing.
    const kList = LPAPI_kList_(dest, startRow);
    if (kList && kList.indexOf(entry.party) === -1) {
      const same = kList.filter(function (c) { return LPAPI_key_(c) === LPAPI_key_(entry.party); })[0];
      if (!same) {
        throw new Error('Party "' + entry.party + '" is not in the Party dropdown of column K of In/Out (Manual)1 ' +
                        '(the sheet would refuse it). Nothing was saved. Add the party to that list, then save again.');
      }
      entry.party = same;   // the list's own spelling (only capitals / spaces differed)
    }
    const now = new Date();
    const date = LPAPI_toDate_(entry.invoice_date, tz);
    const C = LPAPI.COL;
    // What goes in each column, K first (if the sheet ever refuses a value it is most likely the party).
    const cols = [
      [C.party, entry.items.map(function () { return [entry.party]; })],
      [C.ts, entry.items.map(function () { return [now]; })],
      [C.sku, entry.items.map(function (it) { return [LPAPI_text_(it.sku)]; })],
      [C.inout, entry.items.map(function () { return ['In']; })],
      [C.date, entry.items.map(function () { return [date]; })],
      [C.qty, entry.items.map(function (it) { return [it.quantity]; })],
      [C.invNo, entry.items.map(function () { return [LPAPI_text_(entry.invoice_no)]; })],
      [C.price, entry.items.map(function (it) { return [it.unit_price]; })]
    ];
    // Every other column with a strict dropdown (e.g. C "In / Out") is checked too, before anything is written.
    LPAPI_checkDropdowns_(dest, startRow, cols.slice(1));
    if (checkOnly) return { status: 'ok', check_only: true, first_row: startRow, rows: n };
    if (endRow > dest.getMaxRows()) dest.insertRowsAfter(dest.getMaxRows(), endRow - dest.getMaxRows());

    // Safety net: if the sheet still refuses a value, the cells written in THIS save (checked empty just before)
    // are emptied again, so a half-written row is never left. Nothing else is ever touched.
    const done = [];
    try {
      cols.forEach(function (c) { dest.getRange(startRow, c[0], n, 1).setValues(c[1]); done.push(c[0]); });
      SpreadsheetApp.flush();
    } catch (err) {
      done.forEach(function (col) { dest.getRange(startRow, col, n, 1).clearContent(); });
      SpreadsheetApp.flush();
      throw new Error('The sheet refused the save: ' + ((err && err.message) || err) +
                      ' Nothing was kept (the cells this save had written were emptied again).');
    }

    // Read back: our SKUs must be in our rows.
    const result = { status: 'ok', first_row: startRow, rows: n };
    const written = dest.getRange(startRow, C.sku, n, 1).getDisplayValues();
    const allOurs = written.every(function (r, i) { return String(r[0]).trim() === String(entry.items[i].sku); });
    if (!allOurs) result.warning = 'Rows ' + startRow + '-' + endRow + ' of In/Out (Manual)1 do not read back as saved. Please check them.';
    LPAPI_remember_(props, key, { at: Date.now(), result: result });
    return result;
  } finally {
    lock.releaseLock();
  }
}

function LPAPI_checkEntry_(o) {
  if (!o || typeof o !== 'object') throw new Error('Missing entry.');
  const out = {
    party: LPAPI_required_(o.party, 'Client / Party Name'),
    invoice_date: LPAPI_iso_(o.invoice_date, 'Invoice Date'),
    invoice_no: LPAPI_required_(o.invoice_no, 'Invoice No.'),
    items: []
  };
  if (LPAPI_parties_().indexOf(out.party) === -1) {
    throw new Error('Party "' + out.party + '" is not in the Client / Party Name dropdown of the form.');
  }
  if (!Array.isArray(o.items) || !o.items.length) throw new Error('The invoice has no items.');
  if (o.items.length > LPAPI.MAX_ITEMS) throw new Error('Too many items (max ' + LPAPI.MAX_ITEMS + ').');
  o.items.forEach(function (it, i) {
    const n = 'Item ' + (i + 1) + ': ';
    out.items.push({
      sku: LPAPI_required_(it.sku, n + 'SKU').toUpperCase(),
      quantity: LPAPI_number_(it.quantity, n + 'Quantity', true),
      unit_price: LPAPI_number_(it.unit_price, n + 'Unit Price', false)
    });
  });
  return out;
}

// Rows of In/Out (Manual)1 (1-based) with this party (K) and invoice no. (J).
function LPAPI_invoiceRows_(dest, party, invoiceNo) {
  const last = dest.getLastRow();
  if (last < LPAPI.FIRST_DATA_ROW) return [];
  const vals = dest.getRange(LPAPI.FIRST_DATA_ROW, LPAPI.COL.invNo, last - LPAPI.FIRST_DATA_ROW + 1, 2).getDisplayValues();
  const inv = String(invoiceNo).trim().toUpperCase(), pty = String(party).trim().toUpperCase();
  const rows = [];
  vals.forEach(function (r, i) {
    if (String(r[0]).trim().toUpperCase() === inv && String(r[1]).trim().toUpperCase() === pty) {
      rows.push(LPAPI.FIRST_DATA_ROW + i);
    }
  });
  return rows;
}

function LPAPI_rowAfterLastSku_(dest) {
  const max = dest.getMaxRows();
  if (max < LPAPI.FIRST_DATA_ROW) return LPAPI.FIRST_DATA_ROW;
  const skus = dest.getRange(LPAPI.FIRST_DATA_ROW, LPAPI.COL.sku, max - LPAPI.FIRST_DATA_ROW + 1, 1).getDisplayValues();
  for (let i = skus.length - 1; i >= 0; i--) {
    if (String(skus[i][0]).trim() !== '') return LPAPI.FIRST_DATA_ROW + i + 1;
  }
  return LPAPI.FIRST_DATA_ROW;
}

/* ---------- the names column K (Party) of In/Out (Manual)1 accepts: its dropdown; null = any name ---------- */
function LPAPI_kList_(dest, row) {
  for (let r = row; r >= Math.max(LPAPI.FIRST_DATA_ROW, row - 1); r--) {   // the new row, else the last row
    if (r > dest.getMaxRows()) continue;
    const rule = dest.getRange(r, LPAPI.COL.party).getDataValidation();
    if (!rule) continue;
    if (rule.getAllowInvalid()) return null;   // "If the data is invalid: Show a warning": the sheet accepts any name
    const type = rule.getCriteriaType(), args = rule.getCriteriaValues();
    let values = null;
    if (type === SpreadsheetApp.DataValidationCriteria.VALUE_IN_RANGE) {
      values = args[0].getValues().reduce(function (a, x) { return a.concat(x); }, []);
    } else if (type === SpreadsheetApp.DataValidationCriteria.VALUE_IN_LIST) {
      values = args[0];
    }
    if (!values) return null;   // not a list rule: any name
    const out = values.map(function (v) { return String(v).replace(/\s+/g, ' ').trim(); }).filter(Boolean);
    return out.length ? out : null;
  }
  return null;
}
function LPAPI_key_(s) { return String(s || '').replace(/\s+/g, ' ').trim().toUpperCase(); }

// cols: [[column, [[value], ...]], ...]. A column whose dropdown REJECTS other values must get only listed values.
function LPAPI_checkDropdowns_(dest, row, cols) {
  cols.forEach(function (c) {
    let rule = null;
    for (let r = row; r >= Math.max(LPAPI.FIRST_DATA_ROW, row - 1) && !rule; r--) {
      if (r <= dest.getMaxRows()) rule = dest.getRange(r, c[0]).getDataValidation();
    }
    if (!rule || rule.getAllowInvalid()) return;
    const type = rule.getCriteriaType(), args = rule.getCriteriaValues();
    let list = null;
    if (type === SpreadsheetApp.DataValidationCriteria.VALUE_IN_RANGE) {
      list = args[0].getValues().reduce(function (a, x) { return a.concat(x); }, []);
    } else if (type === SpreadsheetApp.DataValidationCriteria.VALUE_IN_LIST) {
      list = args[0];
    }
    if (!list) return;   // another kind of rule (date, number...): the safety net covers it
    const keys = list.map(LPAPI_key_);
    c[1].forEach(function (v) {
      const at = keys.indexOf(LPAPI_key_(v[0]));
      if (at === -1) {
        throw new Error('Column ' + String.fromCharCode(64 + c[0]) + ' of In/Out (Manual)1 only accepts the values of its dropdown, ' +
                        'and "' + v[0] + '" is not one of them. Nothing was saved.');
      }
      v[0] = String(list[at]).trim();   // written in the dropdown's own spelling ("In" -> "IN" if the list says IN)
    });
  });
}

/* ---------- the party dropdown on the form (B1) ---------- */
function LPAPI_parties_() {
  const form = SpreadsheetApp.getActive().getSheetByName(LPAPI.FORM_TAB);
  if (!form) throw new Error('Tab "' + LPAPI.FORM_TAB + '" was not found.');
  const rule = form.getRange('B1').getDataValidation();
  if (!rule) throw new Error('The Client / Party Name cell (B1) has no dropdown.');
  const type = rule.getCriteriaType();
  const args = rule.getCriteriaValues();
  let values;
  if (type === SpreadsheetApp.DataValidationCriteria.VALUE_IN_RANGE) {
    values = args[0].getValues().reduce(function (a, r) { return a.concat(r); }, []);
  } else if (type === SpreadsheetApp.DataValidationCriteria.VALUE_IN_LIST) {
    values = args[0];
  } else {
    throw new Error('The Client / Party Name dropdown is not a list or a range.');
  }
  const seen = {};
  return values.map(function (v) { return String(v).replace(/\s+/g, ' ').trim(); })
    .filter(function (v) { if (!v || seen[v]) return false; seen[v] = true; return true; });
}

/* ---------- helpers ---------- */
function LPAPI_remember_(props, key, value) {
  try {
    props.setProperty(key, JSON.stringify(value));
    const all = props.getProperties();
    // every remembered request (saves, edits, deletes): the oldest go, the newest KEEP_REQUESTS stay
    const keys = Object.keys(all).filter(function (k) { return /^(lp|edit|del):/.test(k); });
    if (keys.length > LPAPI.KEEP_REQUESTS + 50) {
      const at = function (k) { try { return JSON.parse(all[k]).at || 0; } catch (e) { return 0; } };
      keys.sort(function (a, b) { return at(a) - at(b); });
      keys.slice(0, keys.length - LPAPI.KEEP_REQUESTS).forEach(function (k) { props.deleteProperty(k); });
    }
  } catch (err) {
    console.error('Could not remember request ' + key + ': ' + err);
  }
}

function LPAPI_checkToken_(token) {
  const want = PropertiesService.getScriptProperties().getProperty('PLATFORM_TOKEN');
  if (want && token !== want) throw new Error('Wrong or missing password.');
}

function LPAPI_required_(v, label) {
  const s = String(v === null || v === undefined ? '' : v).replace(/\s+/g, ' ').trim();
  if (!s) throw new Error(label + ' is required.');
  return s;
}

function LPAPI_number_(v, label, positive) {
  if (typeof v !== 'number' || !isFinite(v)) throw new Error(label + ' must be a number.');
  if (positive ? v <= 0 : v < 0) throw new Error(label + (positive ? ' must be more than 0.' : " can't be negative."));
  return v;
}

function LPAPI_iso_(v, label) {
  const s = String(v || '');
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(s);
  if (!m) throw new Error(label + ' must be a date (YYYY-MM-DD).');
  const d = new Date(Date.UTC(Number(m[1]), Number(m[2]) - 1, Number(m[3])));
  if (d.getUTCMonth() !== Number(m[2]) - 1 || d.getUTCDate() !== Number(m[3])) throw new Error(label + ' is not a real date.');
  return s;
}

// Midnight of that day in the time zone of the IMS sheet, so 23-11-2026 never shows as 22-11.
function LPAPI_toDate_(iso, tz) {
  return Utilities.parseDate(iso, tz, 'yyyy-MM-dd');
}

// Text that Sheets would read as a formula (=, +, -, @) or a number losing leading zeros is kept as typed.
function LPAPI_text_(v) {
  const s = String(v === null || v === undefined ? '' : v);
  if (/^[=+\-@]/.test(s) && !/^-?\d+(\.\d+)?$/.test(s)) return "'" + s;
  if (/^0\d+$/.test(s)) return "'" + s;
  return s;
}

function LPAPI_respond_(fn) {
  let out;
  try {
    out = fn();
  } catch (err) {
    out = { status: 'error', message: String((err && err.message) || err) };
  }
  return ContentService.createTextOutput(JSON.stringify(out)).setMimeType(ContentService.MimeType.JSON);
}
