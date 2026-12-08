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
 *   POST action=kit       -> "Make kit" on the platform's BOM page (the user's process, 2026-11-30). Two appends:
 *                              1) one "Out" row per CHILD item in In/Out (Manual)1, after the last SKU:
 *                                 A Timestamp, B SKU, C "Out", D Date, E Qty, J "BOM", K Party (only if given);
 *                              2) then the PARENT "In" row in In/Out (Form), after its last SKU:
 *                                 A Timestamp, B SKU, C "In", D Date, E Quantity, I P.O. NUMBER, J PARTY NAME.
 *                                 Part No. / Description / Make (F-H) are never written: if the row above has a
 *                                 formula there and the new cell is empty, that formula is copied down.
 *                            The header of every written column is checked first (a moved column writes nothing),
 *                            every target cell must be empty, and the dropdowns are checked BEFORE anything is
 *                            written. If the sheet refuses a value, every cell this save wrote (in both tabs) is
 *                            emptied again. check_only: true -> everything is checked, nothing is written.
 *   POST action=unkit     -> "Take kit apart" (the user's answers, 2026-11-30): ALL in In/Out (Manual)1, after the last
 *                            SKU: first the PARENT "Out", then one "In" row per CHILD item put back:
 *                              A Timestamp, B SKU, C Out / In, D Date, E Qty, J "REVERSE BOM", K Party (only if given).
 *                            Same checks and undo as "kit". check_only works the same.
 *   POST action=delete_rows -> DELETES whole "Out" rows of In/Out (Manual)1: the Out rows of an order item deleted on
 *                            the platform ("Delete item" / "Delete whole order", the user's decision of 2026-12-08; the
 *                            platform keeps a copy of every deleted row). Every row is checked first: column C must be
 *                            "Out" and B (SKU), D (Date), E (Qty), J (PO) and K (Client) must still be what the platform expects;
 *                            if ANY row differs, NOTHING is deleted. Rows are deleted from the bottom up. Refused
 *                            (nothing deleted) when the row under a deleted row has a formula using the row above.
 *                            check_only: true -> everything is checked, nothing is deleted.
 *   GET  ?action=ping / options -> also "features": ["kit", "unkit", "delete"]: what this version can do.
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
  COL: { ts: 1, sku: 2, inout: 3, date: 4, qty: 5, po: 10, client: 11, price: 14 },
  // "Make kit": the parent comes In through this tab (columns 1 = A), and the headers each column must have.
  KIT_TAB: 'In/Out (Form)',
  KIT_COL: { ts: 1, sku: 2, inout: 3, date: 4, qty: 5, po: 9, party: 10 },
  KIT_HEAD: { 2: 'SKU', 3: 'IN/OUT', 5: 'QUANTITY', 9: 'P.O. NUMBER', 10: 'PARTY NAME' },
  KIT_LOOKUP_COLS: [6, 7, 8],                              // Part No., Description, Make: filled by the sheet
  OUT_HEAD: { 2: 'SKU', 3: 'IN/OUT', 5: 'QTY', 10: 'P.O. NUMBER', 11: 'PARTY NAME' },
  MAX_KIT_CHILDREN: 60
};

function doGet(e) {
  return PKAPI_respond_(function () {
    const p = (e && e.parameter) || {};
    PKAPI_checkToken_(p.token);
    if (p.action === 'ping') return { status: 'ok', features: ['kit', 'unkit', 'delete'] };
    if (p.action === 'options') {
      // customer_reqs: CUSTOMER REQ. dropdown (B2); clients: the names column K of In/Out (Manual)1 accepts
      let clients = null;
      try {
        const dest = SpreadsheetApp.openById(PKAPI.IMS_ID).getSheetByName(PKAPI.TAB);
        if (dest) clients = PKAPI_clientList_(dest, PKAPI_rowAfterLastSku_(dest));
      } catch (err) { clients = null; }
      // k_checked: this version checks column K before writing (the platform only saves through such a version)
      return { status: 'ok', customer_reqs: PKAPI_dropdown_('B2'), clients: clients, k_checked: true, features: ['kit', 'unkit', 'delete'] };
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
    if (body.action === 'kit') return PKAPI_kit_(body);
    if (body.action === 'unkit') return PKAPI_unkit_(body);
    if (body.action === 'delete_rows') return PKAPI_deleteRows_(body);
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

/* ---------- "Make kit": children Out in In/Out (Manual)1 ("BOM" in J), then the parent In in In/Out (Form) ---------- */
function PKAPI_kit_(body) {
  const requestId = String(body.request_id || '');
  if (!/^[0-9a-fA-F-]{36}$/.test(requestId)) throw new Error('Missing request_id.');
  const checkOnly = body.check_only === true;

  const lock = LockService.getScriptLock();
  if (!lock.tryLock(PKAPI.LOCK_WAIT_MS)) {
    throw new Error('Another save is in progress. Please retry in a moment.');
  }
  try {
    const props = PropertiesService.getScriptProperties();
    const key = 'kit:' + requestId;
    const seen = props.getProperty(key);
    if (seen && !checkOnly) return JSON.parse(seen).result;   // already saved: same answer, nothing added

    const kit = PKAPI_checkKit_(body.kit);
    const book = SpreadsheetApp.openById(PKAPI.IMS_ID);
    const out = book.getSheetByName(PKAPI.TAB);
    if (!out) throw new Error('Tab "' + PKAPI.TAB + '" was not found.');
    const form = book.getSheetByName(PKAPI.KIT_TAB);
    if (!form) throw new Error('Tab "' + PKAPI.KIT_TAB + '" was not found.');
    PKAPI_checkHeads_(out, PKAPI.TAB, PKAPI.OUT_HEAD);
    PKAPI_checkHeads_(form, PKAPI.KIT_TAB, PKAPI.KIT_HEAD);
    const tz = book.getSpreadsheetTimeZone();

    // 1) In/Out (Manual)1: one Out row per child, after the last SKU
    const C = PKAPI.COL;
    const n = kit.children.length;
    const outRow = PKAPI_rowAfterLastSku_(out);
    PKAPI_checkEmpty_(out, PKAPI.TAB, outRow, n, [C.ts, C.sku, C.inout, C.date, C.qty, C.po, C.client]);
    if (kit.party) {
      const clients = PKAPI_clientList_(out, outRow);
      if (clients) {
        const same = clients.indexOf(kit.party) >= 0 ? kit.party
          : clients.filter(function (c) { return PKAPI_key_(c) === PKAPI_key_(kit.party); })[0];
        if (!same) return { status: 'client_not_in_list', client: kit.party, clients: clients };
        kit.party = same;
      }
    }
    // 2) In/Out (Form): the parent In row, after its last SKU
    const K = PKAPI.KIT_COL;
    const inRow = PKAPI_rowAfterLastSku_(form);
    PKAPI_checkEmpty_(form, PKAPI.KIT_TAB, inRow, 1, [K.ts, K.sku, K.inout, K.date, K.qty, K.po, K.party]);

    const now = new Date();
    const date = Utilities.parseDate(kit.date, tz, 'yyyy-MM-dd');
    const outCols = [
      [C.ts, kit.children.map(function () { return [now]; })],
      [C.sku, kit.children.map(function (c) { return [PKAPI_text_(c.sku)]; })],
      [C.inout, kit.children.map(function () { return ['Out']; })],
      [C.date, kit.children.map(function () { return [date]; })],
      [C.qty, kit.children.map(function (c) { return [c.quantity]; })],
      [C.po, kit.children.map(function () { return ['BOM']; })]
    ];
    if (kit.party) outCols.unshift([C.client, kit.children.map(function () { return [kit.party]; })]);
    const inCols = [
      [K.ts, [[now]]], [K.sku, [[PKAPI_text_(kit.parent_sku)]]], [K.inout, [['In']]], [K.date, [[date]]],
      [K.qty, [[kit.quantity]]], [K.po, [[PKAPI_text_(kit.po_number)]]], [K.party, [[PKAPI_text_(kit.party)]]]
    ];
    PKAPI_checkDropdownsIn_(out, PKAPI.TAB, outRow, outCols.filter(function (c) { return c[0] !== C.client; }));
    PKAPI_checkDropdownsIn_(form, PKAPI.KIT_TAB, inRow, inCols);
    if (checkOnly) return { status: 'ok', check_only: true, out_first_row: outRow, out_rows: n, in_row: inRow };

    if (outRow + n - 1 > out.getMaxRows()) out.insertRowsAfter(out.getMaxRows(), outRow + n - 1 - out.getMaxRows());
    if (inRow > form.getMaxRows()) form.insertRowsAfter(form.getMaxRows(), inRow - form.getMaxRows());
    const done = [];   // [sheet, row, col, rows]: emptied again if the sheet refuses anything
    try {
      outCols.forEach(function (c) { out.getRange(outRow, c[0], n, 1).setValues(c[1]); done.push([out, outRow, c[0], n]); });
      SpreadsheetApp.flush();
      inCols.forEach(function (c) {
        if (c[1][0][0] === '') return;   // an empty P.O. / party stays empty
        form.getRange(inRow, c[0], 1, 1).setValues(c[1]); done.push([form, inRow, c[0], 1]);
      });
      // Part No. / Description / Make: the sheet's own formula of the row above, when the new cell is still empty
      if (inRow > PKAPI.FIRST_DATA_ROW) {
        PKAPI.KIT_LOOKUP_COLS.forEach(function (col) {
          const above = form.getRange(inRow - 1, col).getFormulaR1C1();
          const cell = form.getRange(inRow, col);
          if (above && !cell.getFormula() && cell.getValue() === '') { cell.setFormulaR1C1(above); done.push([form, inRow, col, 1]); }
        });
      }
      SpreadsheetApp.flush();
    } catch (err) {
      done.forEach(function (d) { d[0].getRange(d[1], d[2], d[3], 1).clearContent(); });
      SpreadsheetApp.flush();
      throw new Error('The sheet refused the kit: ' + ((err && err.message) || err) +
                      ' Nothing was kept (the cells this save had written were emptied again).');
    }

    const result = { status: 'ok', out_first_row: outRow, out_rows: n, in_row: inRow, party: kit.party };
    const backOut = out.getRange(outRow, C.sku, n, 1).getDisplayValues();
    const backIn = form.getRange(inRow, K.sku).getDisplayValue();
    const ok = backOut.every(function (r, i) { return String(r[0]).trim() === String(kit.children[i].sku); }) &&
               String(backIn).trim() === kit.parent_sku;
    if (!ok) result.warning = 'In/Out (Manual)1 rows ' + outRow + '-' + (outRow + n - 1) + ' or In/Out (Form) row ' + inRow +
                              ' do not read back as saved. Please check them.';
    PKAPI_remember_(props, key, { at: Date.now(), result: result });
    return result;
  } finally {
    lock.releaseLock();
  }
}

/* ---------- "Take kit apart": the parent Out, then its child items back In, all in In/Out (Manual)1 ---------- */
function PKAPI_unkit_(body) {
  const requestId = String(body.request_id || '');
  if (!/^[0-9a-fA-F-]{36}$/.test(requestId)) throw new Error('Missing request_id.');
  const checkOnly = body.check_only === true;

  const lock = LockService.getScriptLock();
  if (!lock.tryLock(PKAPI.LOCK_WAIT_MS)) {
    throw new Error('Another save is in progress. Please retry in a moment.');
  }
  try {
    const props = PropertiesService.getScriptProperties();
    const key = 'unkit:' + requestId;
    const seen = props.getProperty(key);
    if (seen && !checkOnly) return JSON.parse(seen).result;   // already saved: same answer, nothing added

    const kit = PKAPI_checkKit_(body.kit);
    const book = SpreadsheetApp.openById(PKAPI.IMS_ID);
    const out = book.getSheetByName(PKAPI.TAB);
    if (!out) throw new Error('Tab "' + PKAPI.TAB + '" was not found.');
    PKAPI_checkHeads_(out, PKAPI.TAB, PKAPI.OUT_HEAD);
    const tz = book.getSpreadsheetTimeZone();

    // the parent first, then each child item: one block of rows after the last SKU
    const lines = [{ sku: kit.parent_sku, quantity: kit.quantity, dir: 'Out' }].concat(
      kit.children.map(function (c) { return { sku: c.sku, quantity: c.quantity, dir: 'In' }; }));
    const C = PKAPI.COL;
    const n = lines.length;
    const row = PKAPI_rowAfterLastSku_(out);
    PKAPI_checkEmpty_(out, PKAPI.TAB, row, n, [C.ts, C.sku, C.inout, C.date, C.qty, C.po, C.client]);
    if (kit.party) {
      const clients = PKAPI_clientList_(out, row);
      if (clients) {
        const same = clients.indexOf(kit.party) >= 0 ? kit.party
          : clients.filter(function (c) { return PKAPI_key_(c) === PKAPI_key_(kit.party); })[0];
        if (!same) return { status: 'client_not_in_list', client: kit.party, clients: clients };
        kit.party = same;
      }
    }
    const now = new Date();
    const date = Utilities.parseDate(kit.date, tz, 'yyyy-MM-dd');
    const cols = [
      [C.ts, lines.map(function () { return [now]; })],
      [C.sku, lines.map(function (l) { return [PKAPI_text_(l.sku)]; })],
      [C.inout, lines.map(function (l) { return [l.dir]; })],
      [C.date, lines.map(function () { return [date]; })],
      [C.qty, lines.map(function (l) { return [l.quantity]; })],
      [C.po, lines.map(function () { return ['REVERSE BOM']; })]
    ];
    if (kit.party) cols.unshift([C.client, lines.map(function () { return [kit.party]; })]);
    PKAPI_checkDropdownsIn_(out, PKAPI.TAB, row, cols.filter(function (c) { return c[0] !== C.client; }));
    if (checkOnly) return { status: 'ok', check_only: true, out_first_row: row, out_rows: n };

    if (row + n - 1 > out.getMaxRows()) out.insertRowsAfter(out.getMaxRows(), row + n - 1 - out.getMaxRows());
    const done = [];
    try {
      cols.forEach(function (c) { out.getRange(row, c[0], n, 1).setValues(c[1]); done.push(c[0]); });
      SpreadsheetApp.flush();
    } catch (err) {
      done.forEach(function (col) { out.getRange(row, col, n, 1).clearContent(); });
      SpreadsheetApp.flush();
      throw new Error('The sheet refused it: ' + ((err && err.message) || err) +
                      ' Nothing was kept (the cells this save had written were emptied again).');
    }
    const result = { status: 'ok', out_first_row: row, out_rows: n, party: kit.party };
    const back = out.getRange(row, C.sku, n, 1).getDisplayValues();
    if (!back.every(function (r, i) { return String(r[0]).trim() === String(lines[i].sku); })) {
      result.warning = 'In/Out (Manual)1 rows ' + row + '-' + (row + n - 1) + ' do not read back as saved. Please check them.';
    }
    PKAPI_remember_(props, key, { at: Date.now(), result: result });
    return result;
  } finally {
    lock.releaseLock();
  }
}

/* ---------- delete_rows: delete checked "Out" rows of In/Out (Manual)1 (the user's decision of 2026-12-08) ---------- */
// body: {request_id, rows: [{row, expect: {B: "AE1", C: "Out", E: 4, J: "PO-1", K: "CLIENT"}}], check_only}
function PKAPI_deleteRows_(body) {
  const requestId = String(body.request_id || '');
  if (!/^[0-9a-fA-F-]{36}$/.test(requestId)) throw new Error('Missing request_id.');
  const checkOnly = body.check_only === true;
  const rows = body.rows;
  if (!Array.isArray(rows) || !rows.length) throw new Error('Nothing to delete.');
  if (rows.length > PKAPI.MAX_ITEMS) throw new Error('Too many rows in one delete.');
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(PKAPI.LOCK_WAIT_MS)) throw new Error('Another save is in progress. Please retry in a moment.');
  try {
    const props = PropertiesService.getScriptProperties();
    const key = 'del:' + requestId;
    const seen = props.getProperty(key);
    if (seen && !checkOnly) return JSON.parse(seen).result;   // already deleted: same answer, nothing deleted again
    const out = SpreadsheetApp.openById(PKAPI.IMS_ID).getSheetByName(PKAPI.TAB);
    if (!out) throw new Error('Tab "' + PKAPI.TAB + '" was not found.');
    PKAPI_checkHeads_(out, PKAPI.TAB, PKAPI.OUT_HEAD);
    const last = out.getLastRow();
    const mismatches = [], numbers = [];
    rows.forEach(function (r) {
      const row = parseInt(r.row, 10);
      if (!(row >= PKAPI.FIRST_DATA_ROW && row <= last)) throw new Error('Row ' + r.row + ' is not a row of ' + PKAPI.TAB + '.');
      if (numbers.indexOf(row) >= 0) throw new Error('Row ' + row + ' is twice in this delete.');
      numbers.push(row);
      const expect = r.expect || {};
      if (!expect.B || PKAPI_key_(expect.C) !== 'OUT') throw new Error('Row ' + row + ': only Out rows are deleted from the platform.');
      const shown = out.getRange(row, 1, 1, PKAPI.COL.price).getDisplayValues()[0];
      Object.keys(expect).forEach(function (c) {
        const i = String(c).toUpperCase().charCodeAt(0) - 65;
        if (!(i >= 0 && i < PKAPI.COL.price)) throw new Error('Bad column "' + c + '".');
        if (!PKAPI_same_(shown[i], expect[c])) {
          mismatches.push('row ' + row + ' column ' + c + ': the sheet has "' + shown[i] + '", expected "' + expect[c] + '"');
        }
      });
    });
    if (mismatches.length) return { status: 'changed', mismatches: mismatches.slice(0, 20) };
    const broken = PKAPI_formulaBelow_(out, numbers, last);
    if (broken) throw new Error(broken);
    if (checkOnly) return { status: 'ok', check_only: true, rows: numbers.length };
    numbers.sort(function (a, b) { return b - a; });   // from the bottom up: the rows above keep their numbers
    let i = 0;
    while (i < numbers.length) {
      let j = i;
      while (j + 1 < numbers.length && numbers[j + 1] === numbers[j] - 1) j++;
      out.deleteRows(numbers[j], j - i + 1);
      i = j + 1;
    }
    SpreadsheetApp.flush();
    const result = { status: 'ok', rows: numbers.length };
    PKAPI_remember_(props, key, { at: Date.now(), result: result });
    return result;
  } finally {
    lock.releaseLock();
  }
}

// Same value? Spaces and capitals don't count; numbers compare as numbers ("1,250.00" = 1250).
function PKAPI_same_(a, b) {
  const x = PKAPI_key_(a), y = PKAPI_key_(b);
  if (x === y) return true;
  const n = function (v) { const t = v.replace(/[,₹\s]/g, ''); return /^-?\d+(\.\d+)?$/.test(t) ? Number(t) : null; };
  const nx = n(x), ny = n(y);
  return nx !== null && ny !== null && Math.abs(nx - ny) < 1e-9;
}

function PKAPI_checkKit_(o) {
  if (!o || typeof o !== 'object') throw new Error('Missing kit.');
  const out = {
    parent_sku: PKAPI_required_(o.parent_sku, 'Parent SKU').toUpperCase(),
    quantity: PKAPI_number_(o.quantity, 'Kits to make', true),
    date: PKAPI_iso_(o.date, 'Date'),
    party: String(o.party || '').replace(/\s+/g, ' ').trim(),
    po_number: String(o.po_number || '').replace(/\s+/g, ' ').trim(),
    children: []
  };
  if (!Array.isArray(o.children) || !o.children.length) throw new Error('The kit has no child items.');
  if (o.children.length > PKAPI.MAX_KIT_CHILDREN) throw new Error('Too many child items (max ' + PKAPI.MAX_KIT_CHILDREN + ').');
  o.children.forEach(function (c, i) {
    const n = 'Child ' + (i + 1) + ': ';
    const sku = PKAPI_required_(c.sku, n + 'SKU').toUpperCase();
    if (sku === out.parent_sku) throw new Error(n + 'the parent cannot be its own child.');
    out.children.push({ sku: sku, quantity: PKAPI_number_(c.quantity, n + 'Qty', true) });
  });
  return out;
}

// Row 1 of the tab must still have these headers (a moved or renamed column writes nothing).
function PKAPI_checkHeads_(sheet, tab, heads) {
  const last = Math.max.apply(null, Object.keys(heads).map(Number));
  const row = sheet.getRange(1, 1, 1, last).getDisplayValues()[0];
  Object.keys(heads).forEach(function (col) {
    if (PKAPI_key_(row[col - 1]) !== heads[col]) {
      throw new Error('Column ' + String.fromCharCode(64 + Number(col)) + ' of ' + tab + ' is "' + row[col - 1] +
                      '", not "' + heads[col] + '". Nothing was saved.');
    }
  });
}

// The cells about to be written must be empty (no value, no formula).
function PKAPI_checkEmpty_(sheet, tab, startRow, n, cols) {
  const existing = Math.min(startRow + n - 1, sheet.getMaxRows()) - startRow + 1;
  if (existing <= 0) return;
  const width = Math.max.apply(null, cols);
  const range = sheet.getRange(startRow, 1, existing, width);
  const vals = range.getValues(), formulas = range.getFormulas();
  vals.forEach(function (row, i) {
    cols.forEach(function (c) {
      if ((row[c - 1] !== '' && row[c - 1] !== null) || formulas[i][c - 1]) {
        throw new Error(tab + ' row ' + (startRow + i) + ' is not empty below the last SKU. Nothing was saved; ' +
                        'please check that row in the sheet.');
      }
    });
  });
}

// Like PKAPI_checkDropdowns_, for any tab.
function PKAPI_checkDropdownsIn_(sheet, tab, row, cols) {
  cols.forEach(function (c) {
    let rule = null;
    for (let r = row; r >= Math.max(PKAPI.FIRST_DATA_ROW, row - 1) && !rule; r--) {
      if (r <= sheet.getMaxRows()) rule = sheet.getRange(r, c[0]).getDataValidation();
    }
    if (!rule || rule.getAllowInvalid()) return;
    const list = PKAPI_ruleValues_(rule);
    if (!list.length) return;
    const keys = list.map(PKAPI_key_);
    c[1].forEach(function (v) {
      if (v[0] === '' || v[0] instanceof Date) return;
      const at = keys.indexOf(PKAPI_key_(v[0]));
      if (at === -1) {
        throw new Error('Column ' + String.fromCharCode(64 + c[0]) + ' of ' + tab + ' only accepts the values of its dropdown, ' +
                        'and "' + v[0] + '" is not one of them. Nothing was saved.');
      }
      v[0] = String(list[at]).trim();
    });
  });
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
// Deleting a row breaks a formula in the row under it that uses the row above (a running total: #REF!). The row under
// every deleted run is looked at; such a formula -> the reason (nothing is deleted), else ''.
function PKAPI_formulaBelow_(sheet, numbers, last) {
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

function PKAPI_remember_(props, key, value) {
  try {
    props.setProperty(key, JSON.stringify(value));
    const all = props.getProperties();
    // every remembered request (picklists, kits, take aparts, deletes): the oldest go, the newest KEEP_REQUESTS stay
    const keys = Object.keys(all).filter(function (k) { return /^(pick|kit|unkit|del):/.test(k); });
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
