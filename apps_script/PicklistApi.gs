/***************************************************************
 * PicklistApi.gs: lets the platform save a picklist like the "SAVE PICKLIST" button
 * (savePicklistToLog): one "Out" row per item in In/Out (Manual)1 of AEE FINAL IMS V3.0.
 *
 * Paste this as a NEW file in the Apps Script project of the "PICKLIST" spreadsheet
 * (Extensions -> Apps Script -> + -> Script, name it PicklistApi) and deploy it as a Web app
 * (Deploy -> New deployment -> Web app, Execute as: Me, Who has access: Anyone).
 * Your savePicklistToLog code and the buttons on the PICKLIST tab are NOT changed.
 *
 * What it can do (nothing else):
 *   GET  ?action=ping     -> {"status":"ok"}
 *   GET  ?action=options  -> the CUSTOMER REQ. dropdown of the PICKLIST tab (B2)
 *   POST action=save      -> APPENDS "Out" rows to In/Out (Manual)1, after the last SKU (never into gaps,
 *                            never over a filled cell). Same columns as savePicklistToLog:
 *                              A Timestamp, B SKU, C "Out", D Date, E Qty, J PO Number, K Client Name,
 *                              N Unit Price. Only these columns are written.
 *                            The LOG tab is not written (the platform keeps the picklist history itself).
 *                            check_only: true -> everything is checked, nothing is written.
 *                            When column K's dropdown is set to "Reject the input", the Client Name is checked
 *                            against that list BEFORE anything is written ("Show a warning" = any name is fine). Not in the list -> nothing is written and the
 *                            answer is {"status":"client_not_in_list","clients":[...]} (the platform asks which name).
 *                            Every other written column with a strict dropdown (C In/Out ...) is checked too. If the
 *                            sheet still refuses a value, the cells this save wrote (checked empty just before) are
 *                            emptied again: a half-written row is never left.
 *
 * Safety:
 *   - Same script lock as the sheet's own buttons in this project, so two saves never mix.
 *   - Every save carries a request_id. A repeated request_id gets the first answer back and adds
 *     nothing (safe retry after a lost connection, or a double click).
 *   - Optional password: Script Property PLATFORM_TOKEN (and PICKLIST_SCRIPT_TOKEN in the platform's .env).
 ***************************************************************/

const PKAPI = {
  IMS_ID: '18aogx3t0PRD8bcfPuE9OG8spj8V-LJX5Orcbt7MkWo0',   // AEE FINAL IMS V3.0
  TAB: 'In/Out (Manual)1',
  FIRST_DATA_ROW: 2,                                       // headers in row 1
  FORM_TAB: 'PICKLIST',
  LOCK_WAIT_MS: 30000,
  MAX_ITEMS: 200,
  KEEP_REQUESTS: 500,
  // In/Out (Manual)1 columns written (1 = A). Nothing else is touched.
  COL: { ts: 1, sku: 2, inout: 3, date: 4, qty: 5, po: 10, client: 11, price: 14 }
};

function doGet(e) {
  return PKAPI_respond_(function () {
    const p = (e && e.parameter) || {};
    PKAPI_checkToken_(p.token);
    if (p.action === 'ping') return { status: 'ok' };
    if (p.action === 'options') {
      // customer_reqs: CUSTOMER REQ. dropdown (B2); clients: the names column K of In/Out (Manual)1 accepts
      let clients = null;
      try {
        const dest = SpreadsheetApp.openById(PKAPI.IMS_ID).getSheetByName(PKAPI.TAB);
        if (dest) clients = PKAPI_clientList_(dest, PKAPI_rowAfterLastSku_(dest));
      } catch (err) { clients = null; }
      // k_checked: this version checks column K before writing (the platform only saves through such a version)
      return { status: 'ok', customer_reqs: PKAPI_dropdown_('B2'), clients: clients, k_checked: true };
    }
    throw new Error('Unknown action.');
  });
}

function doPost(e) {
  return PKAPI_respond_(function () {
    let body;
    try {
      body = JSON.parse((e && e.postData && e.postData.contents) || '');
    } catch (err) {
      throw new Error('The request is not valid JSON.');
    }
    PKAPI_checkToken_(body.token);
    if (body.action === 'save') return PKAPI_save_(body);
    throw new Error('Unknown action.');
  });
}

function PKAPI_save_(body) {
  const requestId = String(body.request_id || '');
  if (!/^[0-9a-fA-F-]{36}$/.test(requestId)) throw new Error('Missing request_id.');
  const checkOnly = body.check_only === true;

  const lock = LockService.getScriptLock();
  if (!lock.tryLock(PKAPI.LOCK_WAIT_MS)) {
    throw new Error('Another save is in progress. Please retry in a moment.');
  }
  try {
    const props = PropertiesService.getScriptProperties();
    const key = 'pick:' + requestId;
    const seen = props.getProperty(key);
    if (seen && !checkOnly) return JSON.parse(seen).result;   // already saved: same answer, nothing added

    const pick = PKAPI_checkPicklist_(body.picklist);
    const book = SpreadsheetApp.openById(PKAPI.IMS_ID);
    const dest = book.getSheetByName(PKAPI.TAB);
    if (!dest) throw new Error('Tab "' + PKAPI.TAB + '" was not found.');
    const tz = book.getSpreadsheetTimeZone();

    // Always after the last SKU in column B. Never into gaps, never over a filled cell.
    const n = pick.items.length;
    const startRow = PKAPI_rowAfterLastSku_(dest);
    const endRow = startRow + n - 1;
    const existing = Math.min(endRow, dest.getMaxRows()) - startRow + 1;   // our rows that exist already: all checked
    if (existing > 0) {
      const target = dest.getRange(startRow, 1, existing, PKAPI.COL.price);
      const block = target.getValues(), formulas = target.getFormulas();
      const cols = Object.keys(PKAPI.COL).map(function (k) { return PKAPI.COL[k]; });
      block.forEach(function (row, i) {
        cols.forEach(function (c) {
          if ((row[c - 1] !== '' && row[c - 1] !== null) || formulas[i][c - 1]) {
            throw new Error('In/Out (Manual)1 row ' + (startRow + i) + ' is not empty below the last SKU. Nothing was saved; ' +
                            'please check that row in the sheet.');
          }
        });
      });
    }
    // Column K only accepts the names of its dropdown. Checked BEFORE anything is written: a name that is not in
    // the list writes nothing and sends the list back (the platform asks which name to use).
    const clients = PKAPI_clientList_(dest, startRow);
    if (clients) {
      const exact = clients.indexOf(pick.client) >= 0;
      const same = exact ? pick.client : clients.filter(function (c) { return PKAPI_key_(c) === PKAPI_key_(pick.client); })[0];
      if (!same) return { status: 'client_not_in_list', client: pick.client, clients: clients };
      pick.client = same;   // the list's own spelling (only capitals / spaces differed)
    }
    const now = new Date();
    const date = Utilities.parseDate(pick.date, tz, 'yyyy-MM-dd');   // the day only, in the IMS sheet's time zone
    const C = PKAPI.COL;
    // What goes in each column, K first (if the sheet ever refuses a value it is most likely the client).
    const cols = [
      [C.client, pick.items.map(function () { return [pick.client]; })],
      [C.ts, pick.items.map(function () { return [now]; })],
      [C.sku, pick.items.map(function (it) { return [PKAPI_text_(it.sku)]; })],
      [C.inout, pick.items.map(function () { return ['Out']; })],
      [C.date, pick.items.map(function () { return [date]; })],
      [C.qty, pick.items.map(function (it) { return [it.quantity]; })],
      [C.po, pick.items.map(function () { return [PKAPI_text_(pick.po_number)]; })],
      [C.price, pick.items.map(function (it) { return [it.unit_price === null ? '' : it.unit_price]; })]
    ];
    // Every other column with a strict dropdown (e.g. C "In / Out") is checked too, before anything is written.
    PKAPI_checkDropdowns_(dest, startRow, cols.slice(1));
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
    const allOurs = written.every(function (r, i) { return String(r[0]).trim() === String(pick.items[i].sku); });
    if (!allOurs) result.warning = 'Rows ' + startRow + '-' + endRow + ' of In/Out (Manual)1 do not read back as saved. Please check them.';
    PKAPI_remember_(props, key, { at: Date.now(), result: result });
    return result;
  } finally {
    lock.releaseLock();
  }
}

function PKAPI_checkPicklist_(o) {
  if (!o || typeof o !== 'object') throw new Error('Missing picklist.');
  const out = {
    client: PKAPI_required_(o.client, 'Client Name'),
    po_number: PKAPI_required_(o.po_number, 'PO Number'),
    date: PKAPI_iso_(o.date, 'Date'),
    items: []
  };
  if (!Array.isArray(o.items) || !o.items.length) throw new Error('The picklist has no items.');
  if (o.items.length > PKAPI.MAX_ITEMS) throw new Error('Too many items (max ' + PKAPI.MAX_ITEMS + ').');
  o.items.forEach(function (it, i) {
    const n = 'Item ' + (i + 1) + ': ';
    out.items.push({
      sku: PKAPI_required_(it.sku, n + 'SKU').toUpperCase(),
      quantity: PKAPI_number_(it.quantity, n + 'Qty', true),
      unit_price: (it.unit_price === null || it.unit_price === undefined || it.unit_price === '') ? null
        : PKAPI_number_(it.unit_price, n + 'Unit Price', false)
    });
  });
  return out;
}

function PKAPI_rowAfterLastSku_(dest) {
  const max = dest.getMaxRows();
  if (max < PKAPI.FIRST_DATA_ROW) return PKAPI.FIRST_DATA_ROW;
  const skus = dest.getRange(PKAPI.FIRST_DATA_ROW, PKAPI.COL.sku, max - PKAPI.FIRST_DATA_ROW + 1, 1).getDisplayValues();
  for (let i = skus.length - 1; i >= 0; i--) {
    if (String(skus[i][0]).trim() !== '') return PKAPI.FIRST_DATA_ROW + i + 1;
  }
  return PKAPI.FIRST_DATA_ROW;
}

/* ---------- the names column K (Client) of In/Out (Manual)1 accepts: its dropdown; null = any name ---------- */
function PKAPI_clientList_(dest, row) {
  for (let r = row; r >= Math.max(PKAPI.FIRST_DATA_ROW, row - 1); r--) {   // the new row, else the last row
    if (r > dest.getMaxRows()) continue;
    const rule = dest.getRange(r, PKAPI.COL.client).getDataValidation();
    if (!rule) continue;
    if (rule.getAllowInvalid()) return null;   // "If the data is invalid: Show a warning": the sheet accepts any name
    const v = PKAPI_ruleValues_(rule);
    return v.length ? v : null;                // not a list rule: any name
  }
  return null;
}
function PKAPI_key_(s) { return String(s || '').replace(/\s+/g, ' ').trim().toUpperCase(); }

// cols: [[column, [[value], ...]], ...]. A column whose dropdown REJECTS other values must get only listed values.
function PKAPI_checkDropdowns_(dest, row, cols) {
  cols.forEach(function (c) {
    let rule = null;
    for (let r = row; r >= Math.max(PKAPI.FIRST_DATA_ROW, row - 1) && !rule; r--) {
      if (r <= dest.getMaxRows()) rule = dest.getRange(r, c[0]).getDataValidation();
    }
    if (!rule || rule.getAllowInvalid()) return;
    const list = PKAPI_ruleValues_(rule);
    if (!list.length) return;   // another kind of rule (date, number...): the safety net covers it
    const keys = list.map(PKAPI_key_);
    c[1].forEach(function (v) {
      if (v[0] === '') return;   // an empty price is not checked against a list
      const at = keys.indexOf(PKAPI_key_(v[0]));
      if (at === -1) {
        throw new Error('Column ' + String.fromCharCode(64 + c[0]) + ' of In/Out (Manual)1 only accepts the values of its dropdown, ' +
                        'and "' + v[0] + '" is not one of them. Nothing was saved.');
      }
      v[0] = String(list[at]).trim();   // written in the dropdown's own spelling ("Out" -> "OUT" if the list says OUT)
    });
  });
}

/* ---------- a dropdown on the PICKLIST tab ---------- */
function PKAPI_dropdown_(a1) {
  const form = SpreadsheetApp.getActive().getSheetByName(PKAPI.FORM_TAB);
  if (!form) throw new Error('Tab "' + PKAPI.FORM_TAB + '" was not found.');
  const rule = form.getRange(a1).getDataValidation();
  return rule ? PKAPI_ruleValues_(rule) : [];
}
function PKAPI_ruleValues_(rule) {
  if (!rule) return [];
  const type = rule.getCriteriaType();
  const args = rule.getCriteriaValues();
  let values;
  if (type === SpreadsheetApp.DataValidationCriteria.VALUE_IN_RANGE) {
    values = args[0].getValues().reduce(function (a, r) { return a.concat(r); }, []);
  } else if (type === SpreadsheetApp.DataValidationCriteria.VALUE_IN_LIST) {
    values = args[0];
  } else {
    return [];
  }
  const seen = {};
  return values.map(function (v) { return String(v).replace(/\s+/g, ' ').trim(); })
    .filter(function (v) { if (!v || seen[v]) return false; seen[v] = true; return true; });
}

/* ---------- helpers ---------- */
function PKAPI_remember_(props, key, value) {
  try {
    props.setProperty(key, JSON.stringify(value));
    const all = props.getProperties();
    const keys = Object.keys(all).filter(function (k) { return k.indexOf('pick:') === 0; });
    if (keys.length > PKAPI.KEEP_REQUESTS + 50) {
      const at = function (k) { try { return JSON.parse(all[k]).at || 0; } catch (e) { return 0; } };
      keys.sort(function (a, b) { return at(a) - at(b); });
      keys.slice(0, keys.length - PKAPI.KEEP_REQUESTS).forEach(function (k) { props.deleteProperty(k); });
    }
  } catch (err) {
    console.error('Could not remember request ' + key + ': ' + err);
  }
}

function PKAPI_checkToken_(token) {
  const want = PropertiesService.getScriptProperties().getProperty('PLATFORM_TOKEN');
  if (want && token !== want) throw new Error('Wrong or missing password.');
}

function PKAPI_required_(v, label) {
  const s = String(v === null || v === undefined ? '' : v).replace(/\s+/g, ' ').trim();
  if (!s) throw new Error(label + ' is required.');
  return s;
}

function PKAPI_number_(v, label, positive) {
  if (typeof v !== 'number' || !isFinite(v)) throw new Error(label + ' must be a number.');
  if (positive ? v <= 0 : v < 0) throw new Error(label + (positive ? ' must be more than 0.' : " can't be negative."));
  return v;
}

function PKAPI_iso_(v, label) {
  const s = String(v || '');
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(s);
  if (!m) throw new Error(label + ' must be a date (YYYY-MM-DD).');
  const d = new Date(Date.UTC(Number(m[1]), Number(m[2]) - 1, Number(m[3])));
  if (d.getUTCMonth() !== Number(m[2]) - 1 || d.getUTCDate() !== Number(m[3])) throw new Error(label + ' is not a real date.');
  return s;
}

// Text that Sheets would read as a formula (=, +, -, @) or a number losing leading zeros is kept as typed.
function PKAPI_text_(v) {
  const s = String(v === null || v === undefined ? '' : v);
  if (/^[=+\-@]/.test(s) && !/^-?\d+(\.\d+)?$/.test(s)) return "'" + s;
  if (/^0\d+$/.test(s)) return "'" + s;
  return s;
}

function PKAPI_respond_(fn) {
  let out;
  try {
    out = fn();
  } catch (err) {
    out = { status: 'error', message: String((err && err.message) || err) };
  }
  return ContentService.createTextOutput(JSON.stringify(out)).setMimeType(ContentService.MimeType.JSON);
}
