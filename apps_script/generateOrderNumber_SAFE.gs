/**
 * Replacement for generateOrderNumber() in your "Populate Entry Enquiry" file (Order Mgmt System).
 * Same answer format as before: "AEE/ORD/672".
 *
 * What changed: it NEVER gives the same number twice, even when the newest order's rows are deleted
 * from Order_Log. It remembers the last number it gave out (Script Property LAST_ORDER_NUMBER) and uses
 * the higher of that and the highest number in Order_Log, + 1. Deleting rows can leave a gap (e.g. 663
 * missing) but never a repeat.
 *
 * The first time, LAST_ORDER_NUMBER doesn't exist yet, so it starts from Order_Log's highest number:
 * nothing jumps.
 *
 * Called only inside the script lock, right before the rows are written (PUNCH ORDER button and the
 * platform both do this), so two punches can never get the same number.
 */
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
