/***************************************************************
 * BomApi.gs: lets the AEE Platform read and write the BOM list of the "AEE BOM/Full Kitting Sheet v3".
 *
 * Paste this as a NEW file in THIS sheet's Apps Script project (Extensions > Apps Script) and deploy it as a
 * Web app (Execute as: Me, Who has access: Anyone). Put the web app link in the platform's .env as BOM_SCRIPT_URL.
 *
 * What it can do (nothing else):
 *   GET  ?action=ping  -> {"status":"ok","features":["read","apply","edit"]}
 *   GET  ?action=read  -> READS the Raw tab (row 1 headers + every filled row, as shown), the SKUs of the FG tab
 *                         (column B) and of the Raw Material tab (column B). Read-only.
 *   POST action=apply  -> writes ONE BOM saved on the platform (the user's decision of 2026-12-04, option a):
 *                         1. a changed BOM: its old rows in the Raw tab are CLEARED (the typed cells of columns A-F;
 *                            formula cells are never touched, rows are never deleted, so nothing below moves);
 *                         2. its rows are APPENDED to the Raw tab, columns A-F, after the last filled row
 *                            (Used In FG, FG Code, Item Name, Item Code, Unit, Quantity: the codes as values);
 *                         3. the parent SKU is APPENDED to column B of the FG tab, the child SKUs (+ unit) to
 *                            columns B / D of the Raw Material tab, when not there yet (column A of both tabs is
 *                            a formula: never written).
 *                         Checked first: the old rows must still show what the platform read (Used In FG, Item
 *                         Name, Quantity), the rows to write must be empty, and the parent must not be in the Raw tab
 *                         anywhere else. If anything differs, NOTHING is written ({"status":"changed"}).
 *                         The answer lists every cell written with its old content, for the platform's Edit history.
 *   POST action=edit   -> UNDO from the platform's Edit history: puts old contents back into cells of these three
 *                         tabs, each cell checked first (it must still show what the platform wrote).
 *
 * Safety:
 *   - One change at a time (script lock). Every request carries a request_id: a repeated one gets the first answer
 *     back and writes nothing again (safe retry after a lost connection).
 *   - If the sheet refuses one cell while writing, the cells already written by this request get their old contents
 *     back.
 *   - Optional password: Script Property PLATFORM_TOKEN (and BOM_SCRIPT_TOKEN in the platform's .env).
 ***************************************************************/
const BAPI_RAW = 'Raw';
const BAPI_FG = 'FG';
const BAPI_RM = 'Raw Material';
const BAPI_RAW_COLS = 8;            // A..H read (Used In FG .. Total Cost)
const BAPI_WRITE_COLS = 6;          // A..F written
const BAPI_LOCK_WAIT_MS = 30000;
const BAPI_MAX_ROWS = 100;          // rows of one BOM
const BAPI_KEEP_REQUESTS = 300;
// cells "edit" (undo) may change: tab -> columns
const BAPI_EDIT_COLS = { 'Raw': ['A', 'B', 'C', 'D', 'E', 'F'], 'FG': ['B'], 'Raw Material': ['B', 'D'] };

function doGet(e) {
  return BAPI_respond_(function () {
    const p = (e && e.parameter) || {};
    BAPI_checkToken_(p.token);
    if (p.action === 'ping') return { status: 'ok', features: ['read', 'apply', 'edit'] };
    if (p.action === 'read') return BAPI_read_();
    throw new Error('Unknown action.');
  });
}

function doPost(e) {
  return BAPI_respond_(function () {
    let body;
    try {
      body = JSON.parse((e && e.postData && e.postData.contents) || '');
    } catch (err) {
      throw new Error('The request is not valid JSON.');
    }
    BAPI_checkToken_(body.token);
    if (body.action === 'apply') return BAPI_apply_(body);
    if (body.action === 'edit') return BAPI_edit_(body);
    throw new Error('Unknown action.');
  });
}

/* ---------- read ---------- */
function BAPI_read_() {
  const ss = SpreadsheetApp.getActive();
  const raw = BAPI_tab_(ss, BAPI_RAW);
  const last = BAPI_lastFilled_(raw);
  const header = raw.getRange(1, 1, 1, BAPI_RAW_COLS).getDisplayValues()[0];
  const rows = last >= 2 ? raw.getRange(2, 1, last - 1, BAPI_RAW_COLS).getDisplayValues() : [];
  return { status: 'ok', header: header, rows: rows, first_row: 2,
           fg: BAPI_column_(BAPI_tab_(ss, BAPI_FG), 2), rm: BAPI_column_(BAPI_tab_(ss, BAPI_RM), 2) };
}

/* ---------- apply: one BOM from the platform ---------- */
// body: {request_id, parent_sku, clear: [{row, expect: {A, C, F}}], start_row, rows: [[A..F]], fg_sku, rm: [[sku, unit]]}
function BAPI_apply_(body) {
  const requestId = BAPI_requestId_(body);
  const parent = String(body.parent_sku || '').trim().toUpperCase();
  if (!parent) throw new Error('The parent SKU is missing.');
  const rows = body.rows;
  if (!Array.isArray(rows) || !rows.length) throw new Error('No BOM rows to write.');
  if (rows.length > BAPI_MAX_ROWS) throw new Error('Too many rows for one BOM.');
  const clear = Array.isArray(body.clear) ? body.clear : [];
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(BAPI_LOCK_WAIT_MS)) throw new Error('The BOM sheet is busy. Please retry in a moment.');
  try {
    const props = PropertiesService.getScriptProperties();
    const seen = props.getProperty('req:' + requestId);
    if (seen) return JSON.parse(seen).result;          // already done: same answer, nothing written again
    const ss = SpreadsheetApp.getActive();
    const raw = BAPI_tab_(ss, BAPI_RAW), fg = BAPI_tab_(ss, BAPI_FG), rm = BAPI_tab_(ss, BAPI_RM);
    const mismatches = [];
    // 1) check: the old rows still show what the platform read
    const clearRows = {};
    clear.forEach(function (c) {
      const row = parseInt(c.row, 10);
      if (!(row >= 2)) throw new Error('Bad Raw row ' + c.row + '.');
      clearRows[row] = true;
      const shown = raw.getRange(row, 1, 1, BAPI_WRITE_COLS).getDisplayValues()[0];
      const ex = c.expect || {};
      [['A', 0], ['C', 2], ['F', 5]].forEach(function (k) {
        if (k[0] in ex && !BAPI_same_(shown[k[1]], ex[k[0]])) {
          mismatches.push('Raw row ' + row + ' column ' + k[0] + ': the sheet has "' + shown[k[1]] + '", expected "' + ex[k[0]] + '"');
        }
      });
    });
    // 2) check: the parent is nowhere else in the Raw tab (it would be there twice)
    const last = BAPI_lastFilled_(raw);
    if (last >= 2) {
      const ab = raw.getRange(2, 1, last - 1, 2).getDisplayValues();
      ab.forEach(function (v, i) {
        const row = i + 2;
        if (!clearRows[row] && String(v[1]).trim().toUpperCase() === parent && String(v[0]).trim()) {
          mismatches.push('Raw row ' + row + ' already has ' + parent + ' (not in the platform\'s copy of the sheet)');
        }
      });
    }
    // 3) check: the rows to write are empty (the platform read the sheet just before)
    const start = parseInt(body.start_row, 10);
    if (!(start >= 2)) throw new Error('Bad start row.');
    if (start <= last) mismatches.push('Raw row ' + start + ' is not empty any more (someone added rows meanwhile)');
    if (mismatches.length) return { status: 'changed', mismatches: mismatches.slice(0, 20) };

    // 4) write; each cell's old content is kept (a formula as its formula) to undo it
    const cells = [], done = [];
    // shown = the value as the sheet will show it (no leading ' of a text kept as typed), for the undo check
    const put = function (tab, sheet, row, col, value, shown) {
      const rng = sheet.getRange(row, col);
      const old = rng.getFormula() || rng.getValue();
      done.push({ sheet: sheet, row: row, col: col, old: old });
      rng.setValue(value);
      cells.push({ tab: tab, row: row, col: BAPI_letter_(col), old: BAPI_text_out_(old),
                   new: BAPI_text_out_(shown === undefined ? value : shown) });
    };
    try {
      Object.keys(clearRows).forEach(function (r) {
        const row = parseInt(r, 10);
        const rng = raw.getRange(row, 1, 1, BAPI_WRITE_COLS);
        const f = rng.getFormulas()[0], v = rng.getValues()[0];
        for (let i = 0; i < BAPI_WRITE_COLS; i++) {
          if (!f[i] && v[i] !== '' && v[i] !== null) put(BAPI_RAW, raw, row, i + 1, '');   // formulas stay
        }
      });
      if (start + rows.length - 1 > raw.getMaxRows()) raw.insertRowsAfter(raw.getMaxRows(), start + rows.length - 1 - raw.getMaxRows());
      rows.forEach(function (r, i) {
        if (!Array.isArray(r) || r.length !== BAPI_WRITE_COLS) throw new Error('A BOM row needs 6 values (A-F).');
        for (let c = 0; c < BAPI_WRITE_COLS; c++) {
          const value = c === 5 ? BAPI_number_(r[c]) : BAPI_text_(r[c]);
          put(BAPI_RAW, raw, start + i, c + 1, value, c === 5 ? value : String(r[c] === null || r[c] === undefined ? '' : r[c]).trim());
        }
      });
      const fgSku = String(body.fg_sku || '').trim().toUpperCase();
      if (fgSku) {
        const have = BAPI_column_(fg, 2);
        if (have.indexOf(fgSku) === -1) put(BAPI_FG, fg, BAPI_lastInColumn_(fg, 2) + 1, 2, fgSku);
      }
      const rmRows = Array.isArray(body.rm) ? body.rm : [];
      if (rmRows.length) {
        const have = BAPI_column_(rm, 2);
        let next = BAPI_lastInColumn_(rm, 2) + 1;
        rmRows.forEach(function (x) {
          const sku = String(x[0] || '').trim().toUpperCase();
          if (!sku || have.indexOf(sku) >= 0) return;
          have.push(sku);
          if (next > rm.getMaxRows()) rm.insertRowsAfter(rm.getMaxRows(), 1);
          put(BAPI_RM, rm, next, 2, sku);
          if (String(x[1] || '').trim()) put(BAPI_RM, rm, next, 4, BAPI_text_(String(x[1]).trim()), String(x[1]).trim());
          next++;
        });
      }
      SpreadsheetApp.flush();
    } catch (err) {
      for (let i = done.length - 1; i >= 0; i--) BAPI_restore_(done[i].sheet.getRange(done[i].row, done[i].col), done[i].old);
      SpreadsheetApp.flush();
      throw new Error('The sheet refused the change: ' + ((err && err.message) || err) + ' Nothing was kept.');
    }
    const result = { status: 'ok', first_row: start, rows: rows.length, cleared: Object.keys(clearRows).length, cells: cells };
    BAPI_remember_(props, requestId, result);
    return result;
  } finally {
    lock.releaseLock();
  }
}

/* ---------- edit (undo from the platform's Edit history) ---------- */
// body: {request_id, cells: [{tab, row, col, expect, set}]}  (a value starting with "=" is a formula)
function BAPI_edit_(body) {
  const requestId = BAPI_requestId_(body);
  const list = body.cells;
  if (!Array.isArray(list) || !list.length) throw new Error('Nothing to change.');
  if (list.length > 2000) throw new Error('Too many cells in one change.');
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(BAPI_LOCK_WAIT_MS)) throw new Error('The BOM sheet is busy. Please retry in a moment.');
  try {
    const props = PropertiesService.getScriptProperties();
    const seen = props.getProperty('req:' + requestId);
    if (seen) return JSON.parse(seen).result;
    const ss = SpreadsheetApp.getActive();
    const plan = [], mismatches = [];
    list.forEach(function (c) {
      const cols = BAPI_EDIT_COLS[c.tab];
      if (!cols) throw new Error('Tab "' + c.tab + '" is not changed from the platform.');
      const col = String(c.col || '').toUpperCase();
      if (cols.indexOf(col) === -1) throw new Error('Column ' + col + ' of ' + c.tab + ' is not changed from the platform.');
      const row = parseInt(c.row, 10);
      if (!(row >= 2)) throw new Error('Bad row ' + c.row + '.');
      const rng = BAPI_tab_(ss, c.tab).getRange(row, BAPI_colIndex_(col));
      const exp = String(c.expect === null || c.expect === undefined ? '' : c.expect);
      const now = exp.charAt(0) === '=' ? rng.getFormula() : (rng.getFormula() ? '=' : rng.getDisplayValue());
      if (!BAPI_same_(now, exp)) mismatches.push(c.tab + ' row ' + row + ' column ' + col + ': the sheet has "' + now + '", expected "' + exp + '"');
      plan.push({ rng: rng, old: rng.getFormula() || rng.getValue(), set: c.set });
    });
    if (mismatches.length) return { status: 'changed', mismatches: mismatches.slice(0, 20) };
    const done = [];
    try {
      plan.forEach(function (p) { BAPI_restore_(p.rng, p.set); done.push(p); });
      SpreadsheetApp.flush();
    } catch (err) {
      for (let i = done.length - 1; i >= 0; i--) BAPI_restore_(done[i].rng, done[i].old);
      SpreadsheetApp.flush();
      throw new Error('The sheet refused the change: ' + ((err && err.message) || err) + ' Nothing was kept.');
    }
    const result = { status: 'ok', cells: plan.length };
    BAPI_remember_(props, requestId, result);
    return result;
  } finally {
    lock.releaseLock();
  }
}

/* ---------- helpers ---------- */
function BAPI_tab_(ss, name) {
  const t = ss.getSheetByName(name);
  if (!t) throw new Error('Tab "' + name + '" not found in the BOM sheet.');
  return t;
}
// The last Raw row with Used In FG (A) or Item Name (C) typed: formulas further down that show nothing don't count.
function BAPI_lastFilled_(raw) {
  const n = raw.getLastRow();
  if (n < 2) return 1;
  const v = raw.getRange(2, 1, n - 1, 3).getDisplayValues();
  for (let i = v.length - 1; i >= 0; i--) if (String(v[i][0]).trim() || String(v[i][2]).trim()) return i + 2;
  return 1;
}
function BAPI_lastInColumn_(sheet, col) {
  const n = sheet.getLastRow();
  if (n < 2) return 1;
  const v = sheet.getRange(2, col, n - 1, 1).getDisplayValues();
  for (let i = v.length - 1; i >= 0; i--) if (String(v[i][0]).trim()) return i + 2;
  return 1;
}
function BAPI_column_(sheet, col) {
  const n = sheet.getLastRow();
  if (n < 2) return [];
  return sheet.getRange(2, col, n - 1, 1).getDisplayValues()
    .map(function (r) { return String(r[0]).trim().toUpperCase(); })
    .filter(function (s) { return s && s.charAt(0) !== '#'; });
}
function BAPI_restore_(rng, v) {
  const s = v === null || v === undefined ? '' : v;
  if (typeof s === 'string' && s.charAt(0) === '=') rng.setFormula(s); else rng.setValue(s);
}
function BAPI_letter_(col) { return String.fromCharCode(64 + col); }
function BAPI_colIndex_(letter) {
  const s = String(letter || '').toUpperCase();
  if (!/^[A-Z]$/.test(s)) throw new Error('Bad column "' + letter + '".');
  return s.charCodeAt(0) - 64;
}
function BAPI_same_(a, b) {
  const s = function (v) { return String(v === null || v === undefined ? '' : v).replace(/\s+/g, ' ').trim().toUpperCase(); };
  const x = s(a), y = s(b);
  if (x === y) return true;
  const n = function (v) { const t = v.replace(/[,\s]/g, ''); return /^-?\d+(\.\d+)?$/.test(t) ? Number(t) : null; };
  const nx = n(x), ny = n(y);
  return nx !== null && ny !== null && Math.abs(nx - ny) < 1e-9;
}
function BAPI_number_(v) {
  const n = typeof v === 'number' ? v : Number(String(v).replace(/,/g, ''));
  if (!isFinite(n) || n <= 0) throw new Error('A quantity must be a number more than 0.');
  return n;
}
// Text Sheets would read as a formula (=, +, -, @) is stored exactly as typed.
function BAPI_text_(v) {
  const s = String(v === null || v === undefined ? '' : v).trim();
  if (/^[=+\-@]/.test(s) && !/^-?\d+(\.\d+)?$/.test(s)) return "'" + s;
  return s;
}
function BAPI_text_out_(v) {
  if (v instanceof Date) return Utilities.formatDate(v, Session.getScriptTimeZone(), 'dd/MM/yyyy');
  return String(v === null || v === undefined ? '' : v);
}
function BAPI_requestId_(body) {
  const id = String(body.request_id || '');
  if (!/^[0-9a-fA-F-]{36}$/.test(id)) throw new Error('Missing request_id.');
  return id;
}
function BAPI_remember_(props, requestId, result) {
  try {
    props.setProperty('req:' + requestId, JSON.stringify({ at: Date.now(), result: result }));
    const all = props.getProperties();
    const keys = Object.keys(all).filter(function (k) { return k.indexOf('req:') === 0; });
    if (keys.length > BAPI_KEEP_REQUESTS + 50) {
      keys.sort(function (a, b) { return BAPI_at_(all[a]) - BAPI_at_(all[b]); });
      keys.slice(0, keys.length - BAPI_KEEP_REQUESTS).forEach(function (k) { props.deleteProperty(k); });
    }
  } catch (err) {
    console.error('Could not remember request ' + requestId + ': ' + err);
  }
}
function BAPI_at_(json) { try { return JSON.parse(json).at || 0; } catch (e) { return 0; } }
function BAPI_checkToken_(token) {
  const want = PropertiesService.getScriptProperties().getProperty('PLATFORM_TOKEN');
  if (want && token !== want) throw new Error('Wrong or missing password.');
}
function BAPI_respond_(fn) {
  let out;
  try { out = fn(); } catch (err) { out = { status: 'error', message: String((err && err.message) || err) }; }
  return ContentService.createTextOutput(JSON.stringify(out)).setMimeType(ContentService.MimeType.JSON);
}
