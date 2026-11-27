/***************************************************************
 * REPLACEMENT for saveOrderLogForCurrentEnquiry() in your existing script.
 *
 * Replace ONLY this one function (from "function saveOrderLogForCurrentEnquiry() {"
 * to its closing "}") with the code below. Everything else stays as it is.
 *
 * What changed, nothing else:
 *   1. The AEE/ORD number is now taken INSIDE a script lock, right before writing,
 *      and the lock is held until the rows are written. The platform uses the same
 *      lock, so the button and the platform can never get the same number.
 *   2. The "Saved ..." message is shown after the lock is released, so an open
 *      message box never blocks the platform.
 *   (Before, the number was taken at the very start, outside any lock.)
 ***************************************************************/
function saveOrderLogForCurrentEnquiry() {
  const ss = SpreadsheetApp.getActive();
  const sheet = ss.getSheetByName(S_ENTRY);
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

    out.push([
      new Date(),
      null,          // order number: filled in below, inside the lock
      topOrderDate,
      topCustomer,
      topPONumber,
      topPODate,
      (col_itemDesc ? r[col_itemDesc - 1] : ''),
      (col_sku ? r[col_sku - 1] : ''),
      (col_partNo ? r[col_partNo - 1] : ''),
      (col_make ? r[col_make - 1] : ''),
      (col_quotedQty ? r[col_quotedQty - 1] : ''),   // Quoted Qty
      (col_orderRec ? r[col_orderRec - 1] : ''),     // Order Received QTY (user input)
      (col_unitPrice ? r[col_unitPrice - 1] : ''),
      topEnquiry
    ]);
  }

  const logName = 'Order_Log';
  if (out.length === 0) {
    SpreadsheetApp.getUi().alert('No item rows found to log for Enquiry ' + topEnquiry + '.');
    return;
  }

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
