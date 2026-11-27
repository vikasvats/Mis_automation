/***************************************************************
 * Sales Entry Form loader — fixed header row (row 9) version
 *
 * - Preserves top label rows (Enquiry Number, Order Date, etc.)
 * - Uses fixed table header row at ROW 9 (A9 = S NO.)
 * - Maps Enquiry_Log col15 -> Unit Price in table
 * - Maps Enquiry_Log qty (col16) -> "Quoted Qty" column in table
 * - Table columns expected (row 9):
 *   S NO. | SKU CODE | Part no. | Items Name / Description | Make | Quoted Qty | Order Received QTY | Unit Price | Status
 * - saveOrderLogForCurrentEnquiry() logs each item row (no >0 filter)
 * - Bal / Pendency logic left disabled
 ***************************************************************/

/* ---------- CONFIG / FIXED HEADER ---------- */
const S_ENTRY = 'Sales Entry Form';
const S_LOG   = 'Enquiry_Log';

// FIXED header row (you said table starts at A9)
const HEADER_ROW = 9;

// Top-field search area (we will not clear anything above HEADER_ROW)
const TOP_SEARCH_RANGE = { rows: 8, cols: 12 }; // search A1..L8 for top labels

// Toggles (left for future use)
const ENABLE_BAL_CALC = false;
const ENABLE_PENDENCY = false;

/* ---------- Helper: normalize text ---------- */
function _norm(txt) {
  return (txt || '').toString().trim().toLowerCase().replace(/[\s\.\-\/\\]+/g, '');
}

/* ---------- Find a top-field label cell by normalized label (search small area) ---------- */
function findTopLabelCell(sheet, labelNorm) {
  const rows = TOP_SEARCH_RANGE.rows;
  const cols = TOP_SEARCH_RANGE.cols;
  const data = sheet.getRange(1, 1, rows, cols).getValues();
  for (let r = 0; r < data.length; r++) {
    for (let c = 0; c < data[r].length; c++) {
      const cellNorm = _norm(data[r][c]);
      if (cellNorm.indexOf(labelNorm) !== -1) {
        return sheet.getRange(r + 1, c + 1); // return Range
      }
    }
  }
  // fallback: try B4 pattern
  try {
    const b4 = sheet.getRange('B4');
    if (_norm(b4.getA1Notation()) && _norm(b4.offset(0, -1).getValue()).indexOf(labelNorm) !== -1) return b4.offset(0, -1);
  } catch (e) {}
  return null;
}

/* ---------- Write top field value next to label found (cell to the right) ---------- */
function writeTopField(sheet, label, value) {
  if (value === undefined || value === null || value === '') return; // don't overwrite with blank
  const labelNorm = _norm(label);
  const found = findTopLabelCell(sheet, labelNorm);
  if (found) {
    const row = found.getRow();
    const col = found.getColumn();
    try {
      sheet.getRange(row, col + 1).setValue(value);
      return true;
    } catch (e) {
      try { sheet.getRange(row, col + 2).setValue(value); return true; } catch (e2) { return false; }
    }
  } else {
    // fallback: if label is Enquiry Number and B4 likely used, write into B4
    if (labelNorm.indexOf('enquirynumber') !== -1) {
      try { sheet.getRange('B4').setValue(value); return true; } catch (e) { return false; }
    }
    return false;
  }
}

/* ---------- Read Enquiry_Log and return top + items for a given enquiryId ---------- */
function fetchEnquiryFromLogById(enquiryId) {
  if (!enquiryId) return { error: 'No enquiryId provided' };
  const ss = SpreadsheetApp.getActive();
  const log = ss.getSheetByName(S_LOG);
  if (!log) return { error: 'Enquiry_Log not found' };
  const lr = log.getLastRow();
  if (lr < 2) return { error: 'Enquiry_Log contains no data' };

  const lc = Math.max(20, log.getLastColumn());
  const rows = log.getRange(2, 1, lr - 1, lc).getValues();
  const top = {};
  const items = [];

  for (let i = 0; i < rows.length; i++) {
    const row = rows[i];
    const id = (row[2] || '').toString().trim(); // column C = Enquiry ID
    if (id !== enquiryId) continue;

    if (!top.enquiryNumber) {
      top.enquiryNumber = id;
      top.enquiryDate = row[3] || '';      // D
      top.clientName  = row[4] || '';      // E
      top.paymentTerms= row[5] || '';      // F
      top.contactNo   = row[6] || '';      // G
      top.customerType= row[7] || '';      // H
      top.email       = row[8] || '';      // I
      top.orderReceivedVia = row[9] || ''; // J
    }

    // Enquiry_Log indexes (1-based): 11:PartNo,12:SKU,13:Desc,14:Make,15:UnitPrice,16:QtyOrdered
    const partNo    = (row[10] || '').toString();
    const sku       = (row[11] || '').toString();
    const desc      = (row[12] || '').toString();
    const make      = (row[13] || '').toString();
    const unitPrice = row[14] || '';
    // IMPORTANT: keep the raw value for qtyOrdered (may be number or string or blank)
    const rawQty    = row[15];
    const qtyOrdered = (rawQty === null || rawQty === undefined || rawQty === '') ? '' : rawQty;

    const status    = (row[16] || '').toString(); // optional

    if ((partNo || desc || sku).toString().trim() !== '') {
      items.push({
        partNo: partNo,
        sku: sku,
        itemDesc: desc,
        make: make,
        unitPrice: unitPrice,
        qtyOrdered: qtyOrdered,
        status: status
      });
    }
  }

  return { top: top, items: items };
}

/* ---------- Build header map from fixed HEADER_ROW (DO NOT TOUCH top rows) ---------- */
function buildHeaderMapForEntry(sheet) {
  const lastCol = Math.max(9, sheet.getLastColumn()); // table has at least 9 columns as per your structure
  const headerVals = sheet.getRange(HEADER_ROW, 1, 1, lastCol).getValues()[0] || [];
  const map = {};
  for (let c = 0; c < headerVals.length; c++) {
    const norm = _norm(headerVals[c]);
    if (norm) map[norm] = c + 1;
  }
  map._headerRow = HEADER_ROW;
  return map;
}

/* ---------- Populate Sales Entry Form (preserve top rows and header row) ---------- */
function populateEntryFromEnquiryForHeaders(enquiryId) {
  if (!enquiryId) return { error: 'No enquiry id provided' };
  const ss = SpreadsheetApp.getActive();
  const entry = ss.getSheetByName(S_ENTRY);
  if (!entry) return { error: 'Sales Entry Form sheet not found' };

  const data = fetchEnquiryFromLogById(enquiryId);
  if (data.error) return { error: data.error };

  const top = data.top || {};
  const items = data.items || [];
  if (!items.length) return { message: 'No items in Enquiry_Log for ' + enquiryId, written: 0 };

  // Use your existing buildHeaderMapForEntry to map header row (HEADER_ROW must remain defined)
  const hm = buildHeaderMapForEntry(entry);
  const headerRow = hm._headerRow;
  const lastCol = Math.max(9, entry.getLastColumn());

  // helper to find header by variants (normalized keys are in hm)
  function findHeader(keywords) {
    for (let k = 0; k < keywords.length; k++) {
      const kw = keywords[k];
      for (const key in hm) {
        if (key === '_headerRow') continue;
        if (key.indexOf(kw) !== -1) return hm[key];
      }
    }
    return null;
  }

  // columns (match your row9 headers)
  const col_sno              = findHeader(['sno','s.no','#','srno']);
  const col_sku              = findHeader(['skucode','sku']);
  const col_partNo           = findHeader(['partno','part no','part']);
  const col_itemDesc         = findHeader(['itemsname','items name','items name / description','itemsname/description','description']);
  const col_make             = findHeader(['make']);
  const col_quotedQty        = findHeader(['quotedqty','quoted qty','quoted']); // target column for qtyOrdered from log
  const col_orderReceivedQty = findHeader(['orderreceivedqty','order received qty','order received','orderreceived']); // user input column
  const col_unitPrice        = findHeader(['unitprice','unit price','price','Unit Price']);
  const col_status           = findHeader(['status']);

  // write top fields (search in the top area; won't touch header row)
  writeTopField(entry, 'Enquiry Number', top.enquiryNumber || enquiryId);
  writeTopField(entry, 'Order Date', top.enquiryDate || '');
  writeTopField(entry, 'Client Name', top.clientName || '');
  writeTopField(entry, 'Payment Terms', top.paymentTerms || '');
  writeTopField(entry, 'PO Date', top.orderPODate || '');
  writeTopField(entry, 'PO Number', top.orderPONumber || '');
  writeTopField(entry, 'Customer Type', top.customerType || '');
  writeTopField(entry, 'Total Order Value', top.totalOrderValue || '');

  // DATA start row (immediately below fixed header row)
  const dataStart = headerRow + 1;

  // Clear only used rows below header (preserves headerRow and top fields)
  const lastUsedRow = entry.getLastRow();
  if (lastUsedRow >= dataStart) {
    entry.getRange(dataStart, 1, lastUsedRow - dataStart + 1, lastCol).clearContent();
  }

  // Build rows to paste — write qtyOrdered exactly into quoted qty column
  const out = items.map((it, idx) => {
    const row = new Array(lastCol).fill('');
    if (col_sno) row[col_sno - 1] = idx + 1;
    if (col_sku) row[col_sku - 1] = it.sku || '';
    if (col_partNo) row[col_partNo - 1] = it.partNo || '';
    if (col_itemDesc) row[col_itemDesc - 1] = it.itemDesc || '';
    if (col_make) row[col_make - 1] = it.make || '';

    // CRITICAL: write the raw qtyOrdered into Quoted Qty column (preserve blank if blank)
    if (col_quotedQty) {
      if (it.qtyOrdered === '' || it.qtyOrdered === null || it.qtyOrdered === undefined) {
        row[col_quotedQty - 1] = '';
      } else {
        row[col_quotedQty - 1] = it.qtyOrdered;
      }
    }

    // Leave Order Received QTY (user input) blank
    if (col_orderReceivedQty) row[col_orderReceivedQty - 1] = '';

    if (col_unitPrice) row[col_unitPrice - 1] = it.unitPrice || '';
    if (col_status) row[col_status - 1] = it.status || '';
    return row;
  });

  // Ensure sheet has enough rows below header
  const rowsRequired = out.length;
  const rowsAvailable = entry.getMaxRows() - dataStart + 1;
  if (rowsAvailable < rowsRequired) {
    entry.insertRowsAfter(entry.getMaxRows(), rowsRequired - rowsAvailable);
  }

  if (rowsRequired > 0) {
    entry.getRange(dataStart, 1, rowsRequired, lastCol).setValues(out);
  }

  return { message: 'Loaded ' + items.length + ' rows into ' + S_ENTRY + ' for ' + enquiryId, written: items.length };
}

/* ---------- Convenience loader: reads Enquiry Number from top fields (A1..L8 area or B4) ---------- */
function loadEntryFromCurrentEnquiryCellForHeaders() {
  const ss = SpreadsheetApp.getActive();
  const entry = ss.getSheetByName(S_ENTRY);
  if (!entry) return { error: 'Sales Entry Form not found' };

  const labelCell = findTopLabelCell(entry, _norm('Enquiry Number'));
  let val = '';
  if (labelCell) {
    try { val = entry.getRange(labelCell.getRow(), labelCell.getColumn() + 1).getValue().toString().trim(); } catch (e) { val = ''; }
  }
  if (!val) {
    try { val = (entry.getRange('B4').getValue() || '').toString().trim(); } catch (e) { val = ''; }
  }
  if (!val) return { error: 'No Enquiry Number found in sheet (check top fields).' };
  return populateEntryFromEnquiryForHeaders(val);
}

/* ---------- Utility: list all enquiry numbers in Enquiry_Log ---------- */
function getAllEnquiryNumbers() {
  const ss = SpreadsheetApp.getActive();
  const log = ss.getSheetByName(S_LOG);
  if (!log) return [];
  const last = log.getLastRow();
  if (last < 2) return [];
  const vals = log.getRange(2, 3, last - 1, 1).getValues().flat();
  const uniq = Array.from(new Set(vals.filter(v => v !== '' && v !== null).map(v => v.toString().trim())));
  uniq.sort();
  return uniq;
}

/* ------------------ Disabled Bal auto-compute and Pendency (left commented) ------------------ */
function onEdit(e) {
  try {
    if (ENABLE_BAL_CALC) {
      // onEditComputeBal(e); // disabled by default
    }
  } catch (err) { console.error('onEdit error: ' + err); }
}

/* ------------------ Save Order Log: logs every item row (no >0 filter) ------------------ */
// Never gives the same number twice, even if the newest order's rows are deleted (see generateOrderNumber_SAFE.gs).
function generateOrderNumber() {
  const ss = SpreadsheetApp.getActive();
  const sheet = ss.getSheetByName("Order_Log");

  // Highest AEE/ORD number written in Order_Log column B (as before)
  let max = 0;
  if (sheet && sheet.getLastRow() > 1) {
    const values = sheet.getRange(2, 2, sheet.getLastRow() - 1, 1).getValues();
    values.forEach(r => {
      const m = String(r[0] || "").match(/AEE\/ORD\/(\d+)/);
      if (m) max = Math.max(max, Number(m[1]));
    });
  }

  // The last number given out, even if its rows were deleted since
  const props = PropertiesService.getScriptProperties();
  const last = Number(props.getProperty("LAST_ORDER_NUMBER") || 0);
  const next = Math.max(max, isFinite(last) ? last : 0) + 1;

  // Remembered BEFORE the rows are written: if writing then fails, the number is skipped (a gap), never reused.
  props.setProperty("LAST_ORDER_NUMBER", String(next));
  return "AEE/ORD/" + String(next).padStart(3, "0");
}

function saveOrderLogForCurrentEnquiry() {
  const ss = SpreadsheetApp.getActive();
  const sheet = ss.getSheetByName(S_ENTRY);
  // The order number is now taken further down, inside the lock, right before writing.
  if (!sheet) {
    SpreadsheetApp.getUi().alert('Sales Entry Form sheet not found.');
    return;
  }

  const topEnquiry = (function() {
    const labelCell = findTopLabelCell(sheet, _norm('Enquiry Number'));
    if (labelCell) {
      try { return sheet.getRange(labelCell.getRow(), labelCell.getColumn() + 1).getValue().toString().trim(); } catch (e) {}
    }
    try { return (sheet.getRange('B4').getValue() || '').toString().trim(); } catch (e) {}
    return '';
  })();

  if (!topEnquiry) {
    SpreadsheetApp.getUi().alert('No Enquiry Number found (check top fields).');
    return;
  }

  const topOrderDate = (function(){ const cell = findTopLabelCell(sheet, _norm('Order Date')); try { return cell ? sheet.getRange(cell.getRow(), cell.getColumn()+1).getValue() : ''; } catch(e){return '';} })();
  const topCustomer = (function(){ const cell = findTopLabelCell(sheet, _norm('Client Name')); try { return cell ? sheet.getRange(cell.getRow(), cell.getColumn()+1).getValue() : ''; } catch(e){return '';} })();
  const topPONumber = (function(){ const cell = findTopLabelCell(sheet, _norm('PO Number')); try { return cell ? sheet.getRange(cell.getRow(), cell.getColumn()+1).getValue() : ''; } catch(e){return '';} })();
  const topPODate = (function(){ const cell = findTopLabelCell(sheet, _norm('PO Date')); try { return cell ? sheet.getRange(cell.getRow(), cell.getColumn()+1).getValue() : ''; } catch(e){return '';} })();

  // header map for table (fixed row)
  const hm = buildHeaderMapForEntry(sheet);
  const headerRow = hm._headerRow;
  const dataStart = headerRow + 1;
  const lastCol = Math.max(sheet.getLastColumn(), 9);
  const lastUsedRow = sheet.getLastRow();
  const numRows = Math.max(0, lastUsedRow - dataStart + 1);
  const tableVals = numRows > 0 ? sheet.getRange(dataStart, 1, numRows, lastCol).getValues() : [];

  // find columns
  function findFirstInMapKeywords(map, keywords) {
    for (let k = 0; k < keywords.length; k++) {
      const kw = keywords[k];
      for (const key in map) {
        if (key === '_headerRow') continue;
        if (key.indexOf(kw) !== -1) return map[key];
      }
    }
    return null;
  }
  const col_itemDesc   = findFirstInMapKeywords(hm, ['itemsname','items name','description','itemdescription']);
  const col_sku        = findFirstInMapKeywords(hm, ['skucode','sku']);
  const col_partNo     = findFirstInMapKeywords(hm, ['partno','part no','part']);
  const col_make       = findFirstInMapKeywords(hm, ['make','brand','manufacturer']);
  const col_quotedQty  = findFirstInMapKeywords(hm, ['quotedqty','quoted qty','quoted']);
  const col_orderRec   = findFirstInMapKeywords(hm, ['orderreceivedqty','order received qty','order received','orderreceived']);
  const col_unitPrice  = findFirstInMapKeywords(hm, ['unitprice','unit price','price','Unit Price']);
  const col_status     = findFirstInMapKeywords(hm, ['status']);

  const out = [];
  for (let i = 0; i < tableVals.length; i++) {
    const r = tableVals[i];

    // consider a row an item if at least one key field exists
    const hasItem =
      ((col_partNo && (r[col_partNo - 1] || '').toString().trim() !== '') ||
       (col_itemDesc && (r[col_itemDesc - 1] || '').toString().trim() !== '') ||
       (col_sku && (r[col_sku - 1] || '').toString().trim() !== '') ||
       (col_quotedQty && (r[col_quotedQty - 1] !== '' && r[col_quotedQty - 1] !== null)));

    if (!hasItem) continue;

    const recVal = (col_quotedQty ? r[col_quotedQty - 1] : ''); // Quoted Qty (from Enquiry)
    const receivedVal = (col_orderRec ? r[col_orderRec - 1] : ''); // Order Received QTY (user input)
    const unitPriceVal = (col_unitPrice ? r[col_unitPrice - 1] : '');
    const descVal = (col_itemDesc ? r[col_itemDesc - 1] : '');
    const skuVal = (col_sku ? r[col_sku - 1] : '');
    const partVal = (col_partNo ? r[col_partNo - 1] : '');
    const makeVal = (col_make ? r[col_make - 1] : '');
    const statusVal = (col_status ? r[col_status - 1] : '');

    out.push([
      new Date(),
      null,                 // Order number: filled in below, inside the lock (same for every row)
      topOrderDate,
      topCustomer,
      topPONumber,
      topPODate,
      descVal,
      skuVal,
      partVal,
      makeVal,
      recVal,        // Quoted Qty saved as 'Order Received QTY' previously — kept as Quoted Qty here
      receivedVal,   // Order Received QTY (user input)
      unitPriceVal,
      topEnquiry
      //statusVal
    ]);
  }

  const logName = 'Order_Log';
  if (out.length === 0) {
    SpreadsheetApp.getUi().alert('No item rows found to log for Enquiry ' + topEnquiry + '.');
    return;
  }

  // The platform (localhost:8000) uses the same lock, so the button and the platform
  // can never get the same AEE/ORD number.
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(30000)) {
    SpreadsheetApp.getUi().alert('Someone else is punching an order right now. Nothing was saved. Please press PUNCH ORDER again.');
    return;
  }
  let orderNumber;
  try {
    let log = ss.getSheetByName(logName);
    if (!log) {
      log = ss.insertSheet(logName);
      const hdr = ['Timestamp','Order Number','Order Date','Customer Name / Company','PO Number','PO Date','Item Description','SKU Code','Part No.','Make / Brand','Quoted Qty','Order Received QTY','Unit Price','Status','Enquiry Number'];
      log.getRange(1,1,1,hdr.length).setValues([hdr]);
    }
    orderNumber = generateOrderNumber();
    out.forEach(function (row) { row[1] = orderNumber; });
    const insertAt = log.getLastRow() + 1;
    log.getRange(insertAt, 1, out.length, out[0].length).setValues(out);
    SpreadsheetApp.flush();
  } finally {
    lock.releaseLock();
  }
  SpreadsheetApp.getUi().alert('Saved ' + out.length + ' order row(s) to ' + logName + ' as ' + orderNumber + '.');
}

function onEditUpdateTotal(e) {
  const sheet = e.source.getActiveSheet();
  if (sheet.getName() !== S_ENTRY) return;

  const hm = buildHeaderMapForEntry(sheet);
  const headerRow = hm._headerRow;
  const dataStart = headerRow + 1;
  const lastCol = Math.max(sheet.getLastColumn(), 9);
  const lastUsedRow = sheet.getLastRow();
  const numRows = Math.max(0, lastUsedRow - dataStart + 1);
  if (numRows <= 0) return;

  const values = sheet.getRange(dataStart, 1, numRows, lastCol).getValues();

  // Identify columns dynamically
  const col_orderRec = (() => {
    for (const k in hm) if (k.includes('orderreceived')) return hm[k];
    return null;
  })();
  const col_unitPrice = (() => {
    for (const k in hm) if (k.includes('unitprice')) return hm[k];
    return null;
  })();

  if (!col_orderRec || !col_unitPrice) return;

  let total = 0;
  values.forEach(row => {
    const qty = parseFloat(row[col_orderRec - 1]) || 0;
    const price = parseFloat(row[col_unitPrice - 1]) || 0;
    total += qty * price;
  });

  writeTopField(sheet, 'Total Order Value', total);
}
