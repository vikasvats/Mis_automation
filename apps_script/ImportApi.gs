/***************************************************************
 * ImportApi.gs: lets the platform (localhost:8000) save an import invoice exactly like the
 * "SAVE INVOICE TO IMPORT IN" button (saveInvoiceToLog) followed by "Save new sheet"
 * (transferDataToSheetB).
 *
 * Paste this as a NEW file in the Apps Script project of the "Import Shipment Entry Form"
 * spreadsheet and deploy it as a Web app (Execute as: Me, Who has access: Anyone).
 * Your existing Code.gs and sheet_data.js.gs and the buttons on the form are NOT changed.
 *
 * What it can do (nothing else):
 *   GET  ?action=ping     -> {"status":"ok"}
 *   GET  ?action=options  -> the Party dropdown (form B1) and the Currency dropdown (form I8)
 *   POST action=import    -> 1) APPENDS rows to IMPORT IN, after the last SKU (never into gaps,
 *                               never over a filled cell). Same columns as saveInvoiceToLog:
 *                               A Timestamp, B SKU, C "In", D Date, E Qty, F Invoice Date,
 *                               G Invoice No., M Party, N Unit Price, O Currency, T E-Way Bill,
 *                               and S Weight when "Record weight" was ticked on the platform.
 *                            2) creates the location tab (named after the invoice no.) in the
 *                               location spreadsheet, like "Save new sheet". Existing tabs are
 *                               never changed.
 *
 * Safety:
 *   - Same script lock as the form's own save button, so two saves never mix.
 *   - Same Party + Invoice No. already in IMPORT IN: nothing is written, the platform asks first.
 *   - Every save carries a request_id. A repeated request_id gets the first answer back and adds
 *     nothing (safe retry after a lost connection). If only the location tab failed, a retry
 *     creates just the tab.
 *   - Optional password: Script Property PLATFORM_TOKEN (and IMPORT_SCRIPT_TOKEN in the platform's .env).
 ***************************************************************/

const IAPI = {
  IMPORT_IN_ID: '18aogx3t0PRD8bcfPuE9OG8spj8V-LJX5Orcbt7MkWo0',   // AEE FINAL IMS V3.0
  IMPORT_IN_TAB: 'IMPORT IN',
  FIRST_DATA_ROW: 3,                                               // headers in row 2 (as in Code.gs)
  FORM_TAB: 'Import Entry Form',
  LOCATION_BOOK_ID: '1Hw58Lb3vykIKXuGYyxj2IBN8EokKY0RRE9PtFDgOQXI', // as in sheet_data.js.gs
  LOCATION_HEADER: ['S.No', 'SKU', 'Date', 'Quantity', 'Part No.', 'Repl No.', 'Description', 'Make',
                    'Location', 'Updated Location'],
  LOCK_WAIT_MS: 30000,
  MAX_ITEMS: 100,
  KEEP_REQUESTS: 500,
  // IMPORT IN columns written (1 = A). Nothing else is touched.
  COL: { ts: 1, sku: 2, inout: 3, date: 4, qty: 5, invDate: 6, invNo: 7, party: 13, price: 14, cur: 15, weight: 19, eway: 20 }
};

function doGet(e) {
  return IAPI_respond_(function () {
    const p = (e && e.parameter) || {};
    IAPI_checkToken_(p.token);
    if (p.action === 'ping') return { status: 'ok' };
    // "features": what this version can save; the platform won't send weights to an older version.
    if (p.action === 'options') return { status: 'ok', parties: IAPI_parties_(), currencies: IAPI_currencies_(), features: ['weight'] };
    throw new Error('Unknown action.');
  });
}

function doPost(e) {
  return IAPI_respond_(function () {
    let body;
    try {
      body = JSON.parse((e && e.postData && e.postData.contents) || '');
    } catch (err) {
      throw new Error('The request is not valid JSON.');
    }
    IAPI_checkToken_(body.token);
    if (body.action === 'import') return IAPI_import_(body);
    throw new Error('Unknown action.');
  });
}

/* ---------- import ---------- */
function IAPI_import_(body) {
  const requestId = String(body.request_id || '');
  if (!/^[0-9a-fA-F-]{36}$/.test(requestId)) throw new Error('Missing request_id.');

  const lock = LockService.getScriptLock();
  if (!lock.tryLock(IAPI.LOCK_WAIT_MS)) {
    throw new Error('Another save is in progress. Please retry in a moment.');
  }
  try {
    const props = PropertiesService.getScriptProperties();
    const key = 'imp:' + requestId;
    const seen = props.getProperty(key);
    if (seen) {
      // Already saved to IMPORT IN. If the location tab failed last time, try only that again, with the
      // invoice the platform sends again (only the small result is stored here: Google allows 9 KB per value).
      const result = JSON.parse(seen).result;
      if (result.location && result.location.status !== 'ok') {
        result.location = IAPI_locationTab_(IAPI_checkEntry_(body.entry));
        IAPI_remember_(props, key, { at: Date.now(), result: result });
      }
      return result;
    }

    const entry = IAPI_checkEntry_(body.entry);
    const destBook = SpreadsheetApp.openById(IAPI.IMPORT_IN_ID);
    const dest = destBook.getSheetByName(IAPI.IMPORT_IN_TAB);
    if (!dest) throw new Error('Tab "' + IAPI.IMPORT_IN_TAB + '" was not found.');
    const tz = destBook.getSpreadsheetTimeZone();  // dates are made in IMPORT IN's own time zone

    // Same party + invoice already saved? Ask first (nothing is written).
    if (!body.confirm_duplicate) {
      const found = IAPI_invoiceRows_(dest, entry.party, entry.invoice_no);
      if (found.length) return { status: 'duplicate_invoice', rows: found.length, first_row: found[0] };
    }

    // Always after the last SKU in column B. Never into gaps, never over a filled cell.
    const n = entry.items.length;
    const startRow = IAPI_rowAfterLastSku_(dest);
    const endRow = startRow + n - 1;
    if (endRow > dest.getMaxRows()) dest.insertRowsAfter(dest.getMaxRows(), endRow - dest.getMaxRows());
    const target = dest.getRange(startRow, 1, n, IAPI.COL.eway);
    const block = target.getValues(), formulas = target.getFormulas();
    const cols = Object.keys(IAPI.COL).map(function (k) { return IAPI.COL[k]; });
    block.forEach(function (row, i) {
      cols.forEach(function (c) {
        if ((row[c - 1] !== '' && row[c - 1] !== null) || formulas[i][c - 1]) {
          throw new Error('IMPORT IN row ' + (startRow + i) + ' is not empty below the last SKU. Nothing was saved; ' +
                          'please check that row in the sheet.');
        }
      });
    });

    const now = new Date();
    const C = IAPI.COL;
    const put = function (col, values) { dest.getRange(startRow, col, n, 1).setValues(values); };
    put(C.ts, entry.items.map(function () { return [now]; }));
    put(C.sku, entry.items.map(function (it) { return [IAPI_text_(it.sku)]; }));
    put(C.inout, entry.items.map(function () { return ['In']; }));
    put(C.date, entry.items.map(function (it) { return [IAPI_toDate_(it.date, tz)]; }));
    put(C.qty, entry.items.map(function (it) { return [it.quantity]; }));
    put(C.invDate, entry.items.map(function () { return [IAPI_toDate_(entry.invoice_date, tz)]; }));
    put(C.invNo, entry.items.map(function () { return [IAPI_text_(entry.invoice_no)]; }));
    put(C.party, entry.items.map(function () { return [entry.party]; }));
    put(C.price, entry.items.map(function (it) { return [it.unit_price]; }));
    put(C.cur, entry.items.map(function (it) { return [it.currency]; }));
    if (entry.items.some(function (it) { return it.weight !== null; })) {
      put(C.weight, entry.items.map(function (it) { return [it.weight === null ? '' : it.weight]; }));
    }
    put(C.eway, entry.items.map(function () { return [IAPI_text_(entry.eway_bill)]; }));
    SpreadsheetApp.flush();

    // Read back: our SKUs must be in our rows.
    const result = { status: 'ok', first_row: startRow, rows: n };
    const written = dest.getRange(startRow, C.sku, n, 1).getDisplayValues();
    const allOurs = written.every(function (r, i) { return String(r[0]).trim() === String(entry.items[i].sku); });
    if (!allOurs) result.warning = 'Rows ' + startRow + '-' + endRow + ' of IMPORT IN do not read back as saved. Please check them.';

    // The location tab, like "Save new sheet". A failure here does not undo IMPORT IN.
    result.location = IAPI_locationTab_(entry);
    IAPI_remember_(props, key, { at: Date.now(), result: result });
    return result;
  } finally {
    lock.releaseLock();
  }
}

function IAPI_checkEntry_(o) {
  if (!o || typeof o !== 'object') throw new Error('Missing entry.');
  const out = {
    party: IAPI_required_(o.party, 'Client / Party Name'),
    invoice_date: IAPI_iso_(o.invoice_date, 'Invoice Date'),
    invoice_no: IAPI_required_(o.invoice_no, 'Invoice No.'),
    eway_bill: IAPI_required_(o.eway_bill, 'E-Way Bill No.'),
    items: []
  };
  const parties = IAPI_parties_();
  if (parties.indexOf(out.party) === -1) throw new Error('Party "' + out.party + '" is not in the Party dropdown of the form.');
  const currencies = IAPI_currencies_();
  if (!Array.isArray(o.items) || !o.items.length) throw new Error('The invoice has no items.');
  if (o.items.length > IAPI.MAX_ITEMS) throw new Error('Too many items (max ' + IAPI.MAX_ITEMS + ').');
  o.items.forEach(function (it, i) {
    const n = 'Item ' + (i + 1) + ': ';
    const cur = IAPI_required_(it.currency, n + 'Currency').toUpperCase();
    if (currencies.length && currencies.indexOf(cur) === -1) throw new Error(n + 'Currency "' + cur + '" is not in the form list.');
    out.items.push({
      sku: IAPI_required_(it.sku, n + 'SKU'),
      date: IAPI_iso_(it.date, n + 'Date'),
      quantity: IAPI_number_(it.quantity, n + 'Quantity', true),
      unit_price: IAPI_number_(it.unit_price, n + 'Unit Price', false),
      currency: cur,
      weight: (it.weight === null || it.weight === undefined || it.weight === '') ? null
        : IAPI_number_(it.weight, n + 'Weight', true),
      part_no: String(it.part_no || ''), repl_no: String(it.repl_no || ''), description: String(it.description || ''),
      make: String(it.make || ''), location: String(it.location || '')
    });
  });
  return out;
}

// Rows of IMPORT IN (1-based) with this party and invoice no. (G = invoice, M = party).
function IAPI_invoiceRows_(dest, party, invoiceNo) {
  const last = dest.getLastRow();
  if (last < IAPI.FIRST_DATA_ROW) return [];
  const vals = dest.getRange(IAPI.FIRST_DATA_ROW, IAPI.COL.invNo, last - IAPI.FIRST_DATA_ROW + 1,
                             IAPI.COL.party - IAPI.COL.invNo + 1).getDisplayValues();
  const inv = String(invoiceNo).trim().toUpperCase(), pty = String(party).trim().toUpperCase();
  const rows = [];
  vals.forEach(function (r, i) {
    if (String(r[0]).trim().toUpperCase() === inv && String(r[r.length - 1]).trim().toUpperCase() === pty) {
      rows.push(IAPI.FIRST_DATA_ROW + i);
    }
  });
  return rows;
}

function IAPI_rowAfterLastSku_(dest) {
  const max = dest.getMaxRows();
  if (max < IAPI.FIRST_DATA_ROW) return IAPI.FIRST_DATA_ROW;
  const skus = dest.getRange(IAPI.FIRST_DATA_ROW, IAPI.COL.sku, max - IAPI.FIRST_DATA_ROW + 1, 1).getDisplayValues();
  for (let i = skus.length - 1; i >= 0; i--) {
    if (String(skus[i][0]).trim() !== '') return IAPI.FIRST_DATA_ROW + i + 1;
  }
  return IAPI.FIRST_DATA_ROW;
}

/* ---------- location tab (same as transferDataToSheetB) ---------- */
function IAPI_locationTab_(entry) {
  try {
    const book = SpreadsheetApp.openById(IAPI.LOCATION_BOOK_ID);
    const tz = book.getSpreadsheetTimeZone();  // dates are made in the location spreadsheet's own time zone
    const base = String(entry.invoice_no).trim();
    let name = base, counter = 1;
    while (book.getSheetByName(name) !== null) { name = base + '_' + counter; counter++; }
    const rows = [IAPI.LOCATION_HEADER].concat(entry.items.map(function (it, i) {
      return [i + 1, IAPI_text_(it.sku), IAPI_toDate_(it.date, tz), it.quantity,
              IAPI_text_(it.part_no), IAPI_text_(it.repl_no), it.description, it.make, it.location, ''];
    }));
    const sheet = book.insertSheet(name);
    sheet.getRange(1, 1, rows.length, rows[0].length).setValues(rows);
    // Lock everything except "Updated Location" (last column, from row 2), like the form's button.
    const protection = sheet.protect().setDescription('Lock imported data; allow editing Updated Location only');
    protection.setUnprotectedRanges([sheet.getRange(2, rows[0].length, Math.max(rows.length - 1, 1), 1)]);
    protection.removeEditors(protection.getEditors());
    if (protection.canDomainEdit()) protection.setDomainEdit(false);
    return { status: 'ok', tab: name };
  } catch (err) {
    return { status: 'error', message: 'Location sheet not created: ' + String((err && err.message) || err) };
  }
}

/* ---------- dropdowns on the form ---------- */
function IAPI_parties_() { return IAPI_dropdown_('B1', 'Client / Party Name (B1)'); }
function IAPI_currencies_() {
  return IAPI_dropdown_('I8', 'Currency (I8)').map(function (c) { return c.toUpperCase(); });
}

function IAPI_dropdown_(a1, label) {
  const form = SpreadsheetApp.getActive().getSheetByName(IAPI.FORM_TAB);
  if (!form) throw new Error('Tab "' + IAPI.FORM_TAB + '" was not found.');
  const rule = form.getRange(a1).getDataValidation();
  if (!rule) throw new Error('The ' + label + ' cell has no dropdown.');
  const type = rule.getCriteriaType();
  const args = rule.getCriteriaValues();
  let values;
  if (type === SpreadsheetApp.DataValidationCriteria.VALUE_IN_RANGE) {
    values = args[0].getValues().reduce(function (a, r) { return a.concat(r); }, []);
  } else if (type === SpreadsheetApp.DataValidationCriteria.VALUE_IN_LIST) {
    values = args[0];
  } else {
    throw new Error('The ' + label + ' dropdown is not a list or a range.');
  }
  const seen = {};
  return values.map(function (v) { return String(v).trim(); })
    .filter(function (v) { if (!v || seen[v]) return false; seen[v] = true; return true; });
}

/* ---------- helpers ---------- */
// Remember a finished save, so a retry gets the same answer and adds nothing. Called AFTER the rows are
// written, so it must never fail the save: a storage problem is only logged (the platform's own duplicate
// invoice check still guards a retry).
function IAPI_remember_(props, key, value) {
  try {
    props.setProperty(key, JSON.stringify(value));
    IAPI_forgetOld_(props);
  } catch (err) {
    console.error('Could not remember request ' + key + ': ' + err);
  }
}
function IAPI_forgetOld_(props) {
  const all = props.getProperties();
  const keys = Object.keys(all).filter(function (k) { return k.indexOf('imp:') === 0; });
  if (keys.length <= IAPI.KEEP_REQUESTS + 50) return;
  const at = function (k) { try { return JSON.parse(all[k]).at || 0; } catch (e) { return 0; } };
  keys.sort(function (a, b) { return at(a) - at(b); });
  keys.slice(0, keys.length - IAPI.KEEP_REQUESTS).forEach(function (k) { props.deleteProperty(k); });
}

function IAPI_checkToken_(token) {
  const want = PropertiesService.getScriptProperties().getProperty('PLATFORM_TOKEN');
  if (want && token !== want) throw new Error('Wrong or missing password.');
}

function IAPI_required_(v, label) {
  const s = String(v === null || v === undefined ? '' : v).replace(/\s+/g, ' ').trim();
  if (!s) throw new Error(label + ' is required.');
  return s;
}

function IAPI_number_(v, label, positive) {
  if (typeof v !== 'number' || !isFinite(v)) throw new Error(label + ' must be a number.');
  if (positive ? v <= 0 : v < 0) throw new Error(label + (positive ? ' must be more than 0.' : " can't be negative."));
  return v;
}

// A checked date, kept as text "YYYY-MM-DD" until it is written.
function IAPI_iso_(v, label) {
  const s = String(v || '');
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(s);
  if (!m) throw new Error(label + ' must be a date (YYYY-MM-DD).');
  const d = new Date(Date.UTC(Number(m[1]), Number(m[2]) - 1, Number(m[3])));
  if (d.getUTCMonth() !== Number(m[2]) - 1 || d.getUTCDate() !== Number(m[3])) throw new Error(label + ' is not a real date.');
  return s;
}

// Midnight of that day in the time zone of the sheet being written, so 20-11-2026 never shows as 19-11.
function IAPI_toDate_(iso, tz) {
  return Utilities.parseDate(iso, tz, 'yyyy-MM-dd');
}

// Text that Sheets would read as a formula (=, +, -, @) or a number losing leading zeros is kept as typed.
function IAPI_text_(v) {
  const s = String(v === null || v === undefined ? '' : v);
  if (/^[=+\-@]/.test(s) && !/^-?\d+(\.\d+)?$/.test(s)) return "'" + s;
  if (/^0\d+$/.test(s)) return "'" + s;
  return s;
}

function IAPI_respond_(fn) {
  let out;
  try {
    out = fn();
  } catch (err) {
    out = { status: 'error', message: String((err && err.message) || err) };
  }
  return ContentService.createTextOutput(JSON.stringify(out)).setMimeType(ContentService.MimeType.JSON);
}
