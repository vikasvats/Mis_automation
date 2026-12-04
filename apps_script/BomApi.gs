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
 *                         1. a changed BOM: its old rows in the Raw tab are CLEARED (columns A, C, F only; rows are
 *                            never deleted, so nothing below moves);
 *                         2. its rows are APPENDED to the Raw tab after the last filled row: A Used In FG, C Item
 *                            Name, F Quantity. Columns B, D, E, G, H are never written: each is ONE formula in row 1
 *                            that fills the whole column from A / C (a typed value would break it for every row);
 *                         3. the parent SKU is APPENDED to column B of the FG tab, the child SKUs (+ unit) to
 *                            columns B / D of the Raw Material tab, when not there yet (column A of both tabs is
 *                            a formula: never written).
 *                         Checked first: the old rows must still show what the platform read (Used In FG, Item
 *                         Name, Quantity), the rows to write must be empty, and the parent must not be in the Raw tab
 *                         anywhere else ({"status":"changed"}); the names must lead the sheet's lookups to the right
 *                         SKUs (no other SKU with the same name first) and the column formulas must reach the rows
 *                         ({"status":"problem"}). If anything is wrong, NOTHING is written.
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
const BAPI_LOCK_WAIT_MS = 30000;
const BAPI_MAX_ROWS = 100;          // rows of one BOM
const BAPI_KEEP_REQUESTS = 300;
// cells "edit" (undo) may change: tab -> columns
const BAPI_EDIT_COLS = { 'Raw': ['A', 'C', 'F'], 'FG': ['B'], 'Raw Material': ['B', 'D'] };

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
// In the Raw tab only A (Used In FG), C (Item Name) and F (Quantity) are typed. B, D, E, G, H are ONE formula each in
// row 1 that fills the whole column (by looking up A in the FG tab and C in the Raw Material tab): a value typed there
// would break the formula for the whole column, so they are never written. The names written in A / C are taken
// from the FG / Raw Material tabs themselves (column A there is the ITEM LIST part no.), so the lookups match.
// body: {request_id, parent_sku, parent_name, clear: [{row, expect: {A, C, F}}], start_row,
//        children: [{sku, name, qty, unit}]}
function BAPI_apply_(body) {
  const requestId = BAPI_requestId_(body);
  const parent = String(body.parent_sku || '').trim().toUpperCase();
  if (!parent) throw new Error('The parent SKU is missing.');
  const kids = body.children;
  if (!Array.isArray(kids) || !kids.length) throw new Error('No child items to write.');
  if (kids.length > BAPI_MAX_ROWS) throw new Error('Too many child items for one BOM.');
  const clear = Array.isArray(body.clear) ? body.clear : [];
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(BAPI_LOCK_WAIT_MS)) throw new Error('The BOM sheet is busy. Please retry in a moment.');
  try {
    const props = PropertiesService.getScriptProperties();
    const seen = props.getProperty('req:' + requestId);
    if (seen) return JSON.parse(seen).result;          // already done: same answer, nothing written again
    const ss = SpreadsheetApp.getActive();
    const raw = BAPI_tab_(ss, BAPI_RAW), fg = BAPI_tab_(ss, BAPI_FG), rm = BAPI_tab_(ss, BAPI_RM);
    const mismatches = [], problems = [];
    // 1) the old rows still show what the platform read
    const clearRows = {};
    clear.forEach(function (c) {
      const row = parseInt(c.row, 10);
      if (!(row >= 2)) throw new Error('Bad Raw row ' + c.row + '.');
      clearRows[row] = true;
      const shown = raw.getRange(row, 1, 1, 6).getDisplayValues()[0];
      const ex = c.expect || {};
      [['A', 0], ['C', 2], ['F', 5]].forEach(function (k) {
        if (k[0] in ex && !BAPI_same_(shown[k[1]], ex[k[0]])) {
          mismatches.push('Raw row ' + row + ' column ' + k[0] + ': the sheet has "' + shown[k[1]] + '", expected "' + ex[k[0]] + '"');
        }
      });
    });
    // 2) the parent is nowhere else in the Raw tab (it would be there twice)
    const last = BAPI_lastFilled_(raw);
    if (last >= 2) {
      raw.getRange(2, 1, last - 1, 2).getDisplayValues().forEach(function (v, i) {
        const row = i + 2;
        if (!clearRows[row] && String(v[0]).trim() && String(v[1]).trim().toUpperCase() === parent) {
          mismatches.push('Raw row ' + row + ' already has ' + parent + ' (not in the platform\'s copy of the sheet)');
        }
      });
    }
    // 3) the rows to write are empty (the platform read the sheet just before)
    const start = parseInt(body.start_row, 10);
    if (!(start >= 2)) throw new Error('Bad start row.');
    if (start <= last) mismatches.push('Raw row ' + start + ' is not empty any more (someone added rows meanwhile)');
    if (mismatches.length) return { status: 'changed', mismatches: mismatches.slice(0, 20) };

    // 4) the names: as the FG / Raw Material tabs show them; another SKU with the same name first = the wrong code
    const fgTab = BAPI_nameTab_(fg), rmTab = BAPI_nameTab_(rm);
    const pName = BAPI_nameFor_(fgTab, parent, body.parent_name, 'FG', problems);
    const used = {};
    const rows = kids.map(function (k) {
      const sku = String(k.sku || '').trim().toUpperCase();
      if (!sku) throw new Error('A child item has no SKU.');
      const name = BAPI_nameFor_(rmTab, sku, k.name, 'Raw Material', problems);
      const key = BAPI_key_(name);
      if (used[key] && used[key] !== sku) problems.push(sku + ' and ' + used[key] + ' have the same name "' + name + '": the sheet can\'t tell them apart');
      used[key] = sku;
      return { sku: sku, name: name, qty: BAPI_number_(k.qty), unit: String(k.unit || '').trim(), inRm: rmTab.bySku[sku] !== undefined };
    });
    // 5) the column formulas reach far enough
    const rawEnd = BAPI_formulaEnd_(raw.getRange('B1').getFormula());
    if (rawEnd && start + rows.length - 1 > rawEnd) problems.push('The Raw tab\'s formulas (columns B, D, E) end at row ' + rawEnd + ': extend them in the sheet first');
    const rmNew = rows.filter(function (r) { return !r.inRm; }).length;
    const rmEnd = BAPI_formulaEnd_(rm.getRange('A2').getFormula());
    if (rmEnd && rmNew && BAPI_lastInColumn_(rm, 2) + rmNew > rmEnd) problems.push('The Raw Material tab\'s formula (column A) ends at row ' + rmEnd + ': extend it first');
    const fgEnd = BAPI_formulaEnd_(fg.getRange('A2').getFormula());
    if (fgEnd && fgTab.bySku[parent] === undefined && BAPI_lastInColumn_(fg, 2) + 1 > fgEnd) problems.push('The FG tab\'s formula (column A) ends at row ' + fgEnd + ': extend it first');
    if (problems.length) return { status: 'problem', problems: problems.slice(0, 20) };

    // 6) write; each cell's old content is kept to undo it
    const cells = [], done = [];
    const put = function (tab, sheet, row, col, value) {
      const rng = sheet.getRange(row, col);
      if (rng.getFormula()) throw new Error(tab + ' row ' + row + ' column ' + BAPI_letter_(col) + ' is a formula: not written.');
      const old = rng.getValue();
      done.push({ rng: rng, old: old });
      rng.setValue(value);
      cells.push({ tab: tab, row: row, col: BAPI_letter_(col), old: BAPI_text_out_(old), new: BAPI_text_out_(value).replace(/^'/, '') });
    };
    try {
      Object.keys(clearRows).forEach(function (r) {
        const row = parseInt(r, 10);
        [1, 3, 6].forEach(function (col) {          // A, C, F only: B D E G H are the column formulas
          const rng = raw.getRange(row, col);
          if (!rng.getFormula() && String(rng.getValue()) !== '') put(BAPI_RAW, raw, row, col, '');
        });
      });
      if (start + rows.length - 1 > raw.getMaxRows()) raw.insertRowsAfter(raw.getMaxRows(), start + rows.length - 1 - raw.getMaxRows());
      rows.forEach(function (r, i) {
        put(BAPI_RAW, raw, start + i, 1, pName);
        put(BAPI_RAW, raw, start + i, 3, r.name);
        put(BAPI_RAW, raw, start + i, 6, r.qty);
      });
      if (fgTab.bySku[parent] === undefined) put(BAPI_FG, fg, BAPI_lastInColumn_(fg, 2) + 1, 2, parent);
      let next = BAPI_lastInColumn_(rm, 2) + 1;
      rows.forEach(function (r) {
        if (r.inRm) return;
        put(BAPI_RM, rm, next, 2, r.sku);
        if (r.unit) put(BAPI_RM, rm, next, 4, BAPI_text_(r.unit));
        next++;
      });
      SpreadsheetApp.flush();
    } catch (err) {
      for (let i = done.length - 1; i >= 0; i--) done[i].rng.setValue(done[i].old);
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

// FG / Raw Material: column A (the name, a formula from the ITEM LIST) and B (SKU), in row order
function BAPI_nameTab_(sheet) {
  const n = sheet.getLastRow();
  const out = { rows: [], bySku: {} };
  if (n < 2) return out;
  const vals = sheet.getRange(2, 1, n - 1, 2).getValues(), shown = sheet.getRange(2, 1, n - 1, 2).getDisplayValues();
  for (let i = 0; i < vals.length; i++) {
    const sku = String(shown[i][1]).trim().toUpperCase();
    if (!sku) continue;
    out.rows.push({ sku: sku, value: vals[i][0], name: String(shown[i][0]).trim() });
    if (out.bySku[sku] === undefined) out.bySku[sku] = out.rows.length - 1;
  }
  return out;
}
// The name to write for this SKU: the one its row shows (same value and type, so the lookup matches), else the
// platform's (the ITEM LIST part no.: the row is added now and its formula gives that name). Problems: no name, or
// another SKU with the same name comes first (the lookup would give that SKU).
function BAPI_nameFor_(tab, sku, platformName, label, problems) {
  const i = tab.bySku[sku];
  let value = i === undefined ? BAPI_text_(String(platformName || '').trim()) : tab.rows[i].value;
  const name = i === undefined ? String(platformName || '').trim() : tab.rows[i].name;
  if (!name || /not found/i.test(name) || name.charAt(0) === '#') {
    problems.push(sku + ' has no name in the ' + label + ' tab ("' + name + '"): check it is in the ITEM LIST');
    return value;
  }
  const key = BAPI_key_(name);
  for (let j = 0; j < tab.rows.length; j++) {
    if (BAPI_key_(tab.rows[j].name) !== key) continue;
    if (tab.rows[j].sku !== sku) {
      problems.push('In the ' + label + ' tab, ' + tab.rows[j].sku + ' (row ' + (j + 2) + ') has the same name "' + name + '" as ' + sku +
                    ' and comes first: the sheet would show ' + tab.rows[j].sku + '. Make the part no. different in the ITEM LIST first');
    }
    break;
  }
  return value;
}
function BAPI_key_(name) { return String(name === null || name === undefined ? '' : name).replace(/\s+/g, ' ').trim().toUpperCase(); }
// The last row a column formula covers: "...$A$2:$A994..." / "B2:B997" -> 994 / 997 (0 = not known)
function BAPI_formulaEnd_(formula) {
  const m = /:\$?[A-Z]+\$?(\d+)/.exec(String(formula || ''));
  return m ? parseInt(m[1], 10) : 0;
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
