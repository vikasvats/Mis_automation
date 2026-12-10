# Quotation Platform

AI-assisted quotation filling. Products come from a Google Sheet (read-only import) into PostgreSQL.
Orders can be punched into the Order_Log of the "Order Mgmt System" sheet (append-only, see Punch Order).
The part number is the join key between my catalogue and my clients' requests.

## Project layout

```
app/
  utils.py         normalize_part_number() - the single source of truth for part number keys
  config.py        settings from .env
  db.py            PostgreSQL connection (psycopg 3)
  sheet_import.py  READ-ONLY Google Sheet -> PostgreSQL import (also CLI)
  matching.py      part number matching (POST /match)
  migrate.py       applies migrations/*.sql in order
  api.py           FastAPI app
migrations/        numbered SQL migrations (001_initial.sql, 002_matching.sql, ...)
tests/             pytest tests (database tests use a separate quotations_test DB)
docker-compose.yml PostgreSQL 16
```

## Requirements

- Python 3.11 or newer: https://www.python.org/downloads/ (tick "Add python.exe to PATH")
- Docker Desktop (for PostgreSQL): https://www.docker.com/products/docker-desktop/

## Setup (Windows PowerShell)

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env      # then edit .env and set a password
docker compose up -d             # starts PostgreSQL (Docker Desktop must be running)
python -m app.migrate            # creates/updates the tables; run again after every update
```

If `Activate.ps1` is blocked, run once: `Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned`,
or skip activation and prefix commands with `.\.venv\Scripts\python.exe -m` (e.g. `.\.venv\Scripts\python.exe -m pytest`).

## Run tests

```powershell
pytest -v
```

Database tests create and use a separate `quotations_test` database, so your real data is never touched.
They are skipped if PostgreSQL isn't running.

## Run the API

```powershell
python -m uvicorn app.api:app --reload    # while developing, in a visible terminal

# Running in the background (daily use): start / restart with
#   powershell -ExecutionPolicy Bypass -File scripts\restart-server.ps1        # this PC only
#   powershell -ExecutionPolicy Bypass -File scripts\restart-server.ps1 -Lan   # teammates on the office Wi-Fi
# (no --reload there: on Windows a hidden server never gets the reload's Ctrl+C and keeps old code)
```

**Test copy:** `READ_ONLY=yes` in `.env` makes the server a look-only copy. This is for the VPS before moving day.
Logging in, viewing, searching, reading documents and refreshing from the sheets still work. Every save is refused
with a clear message, whether to the Google Sheets or to this platform's own database. The page shows a "TEST COPY" banner.

Open http://localhost:8000/docs to try the endpoints:

| Endpoint | What it does |
|---|---|
| `GET /health` | Health check |
| `POST /import` | Import from the Google Sheet. Returns 503 with a clear message until the sheet is connected |
| `POST /import/csv` | Upload a CSV with the same columns as the sheet. Use it to test before the sheet is connected |
| `POST /match` | Find the product for a typed part number. Body: `{"part_number": "AB-1236", "description": "...", "client_id": 1}` (all optional, but give a part number or a description) |

Import result example: `{"run_id": 1, "rows_read": 6, "inserted": 4, "updated": 0, "skipped": 0, "deactivated": 0, "errors": [...]}`

You can also run the import from the command line:

```powershell
python -m app.sheet_import --csv tests\data\sample_sheet.csv   # local CSV
python -m app.sheet_import                                     # Google Sheet
```

## Product search page

Start the API and open **http://localhost:8000**. Type a part number, SKU code or description.
Typos are fine. If there's no exact part number or SKU match, the results are shown as "Did you mean…?".
When an exact match is found, other results are only shown if they score at least 80% (`SEARCH_MIN_SCORE_WHEN_EXACT`).
The **Import / Refresh from Google Sheet** button re-imports the sheet and shows how many rows were new, updated or unchanged.

API: `GET /products/search?q=9J5498&limit=20`

## Upload invoice

On the search page, open the **Upload invoice** tab and drop an invoice **PDF** (max 20 MB).
It reads the **company, invoice number, date, supplier GSTIN, buyer, grand total** and every line (**part number, description, qty, unit, rate, amount**).
Each line is then matched to your products, using the same green/yellow/red statuses as Multiple search.
The header fields can be edited on screen before you **Copy results for Excel**.

**Default reader: free and offline** (`INVOICE_READER=local`, in [app/pdf_reader.py](app/pdf_reader.py)):
- Works on **digital PDFs**, the ones created by the supplier's billing software (Tally, Busy, ERP…). It uses no AI and needs no API key, and the file never leaves this computer.
- It finds the item table by its column headers (Part No., Description/Particulars, Qty, Rate, Amount), and skips Total, GST and Freight rows.
- If there's no table, it reads any text line that contains a part number from your product list. Qty and Rate are told apart using Qty × Rate = Amount.
- If a part number is written inside the description, for example `O RING 140-30-16220`, it's found there.
- If Qty × Rate doesn't match the printed Amount, the line is flagged with ⚠.
- **It can't read** scanned PDFs or photos, because they contain no text. You get a clear message asking for the original PDF.
- The company name is a best guess (the first company-like line above "Buyer/Bill to"). Check it on screen.
- It also reads **purchase orders and quotations/enquiries** from clients. The document type is detected, and "Company" and "GSTIN"
  show the **other party**: your own company (`OWN_COMPANY_NAME`, `OWN_GSTIN` in `.env`) is skipped.
- A **client material code** printed above the description (e.g. `1300044516`) is kept separately as the client code, not as the part number.
- Part numbers inside descriptions are found after `OEM:` / `REF:` / a dash, e.g. `SCREW;OEM:14880552,VOLVO` and `BOTTOM ROLLER-14743649`.
- Brand prefixes in `PART_NUMBER_PREFIXES` (default `VOE`) are optional when matching, so `VOE24585907` is an exact match for `24585907`.
- If a document repeats its items in a second unpriced table (e.g. "Delivery Schedule"), that table is ignored.
- For document and Multiple-search lines, "Did you mean" only suggests close spellings, about one typo
  (`BULK_PART_MIN_SIMILARITY` 0.80, all-digit numbers `BULK_NUMERIC_PART_MIN_SIMILARITY` 0.875).
  A different number is shown as **not found** rather than as a misleading suggestion.

**Email text (no attachment), free:** `POST /documents/extract-text` reads items typed in an email with the
free text reader ([app/text_reader.py](app/text_reader.py)): tables (`1 | BEARING | 06040-06208 | 2`, with or
without a header row) and lines like `5D9344 seal 10 pcs @ 2.36`. Signatures, phones and addresses are ignored.
The AI is used for text only if a key is set and the free reader found nothing.
It also reads labelled items from purchase-order portals (`Item Description: - X(47680438) - Item Price: - 8700 -
Item Quantity: - 5`, repeated on one line), the PO number (SAP Order ID / PO No) and the sender's company.

**Choosing the reader per request:** `/invoices/extract` (form field) and `/documents/extract-text` (JSON) take an
optional `reader`: `free`, `gemini`, `claude` or `both` (free first, AI if needed). Without it, `INVOICE_READER` applies.
The Supplier Hub sends its "Who Reads" setting this way.

**Replacement numbers:** a part number that is not a product's own part number but is listed in its
`REPL. NO.` column (e.g. `01010-81865 / 14X-30-78671 / 47636548`) counts as found. Each number in the cell is
compared whole.

**Part number finder** for items written without one ("JCB345 CARRIER ROLLER ASSY"), [app/part_lookup.py](app/part_lookup.py),
`POST /parts/suggest` and `POST /parts/approve`. Order: (1) part numbers you approved before (table `part_lookups`),
(2) your product list by machine model + part name (JCB345 = JS345 = JS-345, column MODEL), free, (3) Gemini with
Google Search (needs billing enabled on the Google project: the free tier allows no Google Search). Suggestions only;
a part number is remembered only when a person clicks Use.

**Optional AI reader (Gemini or Claude)** for scanned PDFs and photos. It's off by default. Set `INVOICE_READER` in `.env`:

| `INVOICE_READER` | Digital PDF | Scanned PDF / photo |
|---|---|---|
| `local` (default) | free local reader | refused with a clear message |
| `auto` (recommended with a key) | free local reader (nothing leaves the PC) | AI from `INVOICE_AI` (`gemini` or `claude`) |
| `gemini` / `claude` | that AI | that AI |

- Gemini: `GEMINI_API_KEY` (free key from aistudio.google.com → Get API key), `GEMINI_MODEL`, `GEMINI_THINKING`.
  On the free tier Google may use the data to improve its products, and the daily limit is small.
- Claude: `ANTHROPIC_API_KEY`, `ANTHROPIC_MODEL`, `ANTHROPIC_EFFORT`.
- Restart the server after changing `.env`. The results header shows **Read by** (Free reader / Gemini AI / Claude AI),
  and AI results start with a note to check every part number and quantity.

The code is in [app/extraction.py](app/extraction.py).

API: `POST /invoices/extract` (multipart form field `file`). Nothing is saved, and no product is created or changed.

## Punch Order

On the search page, open the **Punch Order** tab. Fill in the order like the Sales Entry Form:
- **Client Name:** choose from the Client Name dropdown list of the Sales Entry Form, which is read from the sheet.
- **PO Number** and **PO Date**.
- **Order Date:** today by default.
- **Enquiry Number:** AEE/ENQ/NA by default.

For each item, type a SKU, part number, replacement number or name, then pick the product. SKU, Part No., Description and Make come from
your item list. Then type **Order Received Qty** and **Unit Price**. **Quoted Qty** copies the received qty unless you type it.
**PUNCH ORDER** asks you to confirm, then adds one row per item to **Order_Log** in *Order Mgmt System*, with a new
**AEE/ORD/xxx** number.

**Safety:**

- **Writing to the sheet.** The platform never writes to Google itself. The sheet's own Apps Script ([apps_script/PlatformApi.gs](apps_script/PlatformApi.gs)) adds the rows, and it can only **append** to Order_Log.
- **Order numbers.** Numbers come from the sheet's `generateOrderNumber()`, under the same lock as the PUNCH ORDER button ([apps_script/saveOrderLogForCurrentEnquiry.gs](apps_script/saveOrderLogForCurrentEnquiry.gs)). Two punches can never get the same number.
- **Checks before saving.** The client must be in the list. Every item must be in your item list and have a SKU. Qty must be > 0 and price ≥ 0. The same item can't appear twice. The PO Date can't be after the Order Date, and the Order Date can't be in the future.
- **Same PO already in Order_Log.** You get a warning and nothing is added. Choose **Punch anyway** or **Cancel**.
- **Saved locally first.** Every order is saved in PostgreSQL first (tables `orders`, `order_lines`). If Google can't be reached, it shows **Not sent** with **Retry**.
- **No double punching.** Each order has a request id. A double-click, or a retry after a lost answer, never adds rows twice.

API: `GET /orders/clients`, `POST /orders`, `POST /orders/{id}/send` (Retry / Punch anyway), `POST /orders/{id}/cancel`,
`GET /orders`, `GET /orders/{id}`.

**Setting up the script** (once per spreadsheet; do it on a copy first):
1. Open the sheet → **Extensions → Apps Script**. Search the project for `function doGet` and `function doPost`. There
   must be none, because a project can only have one of each.
2. **+ (Add a file) → Script**, name it `PlatformApi`, and paste [apps_script/PlatformApi.gs](apps_script/PlatformApi.gs).
3. In the file that has `saveOrderLogForCurrentEnquiry`, replace that one function with
   [apps_script/saveOrderLogForCurrentEnquiry.gs](apps_script/saveOrderLogForCurrentEnquiry.gs).
4. **Save**, then **Deploy → New deployment → Web app**, with **Execute as: Me** and **Who has access: Anyone**. Copy the web app
   link (`https://script.google.com/macros/s/…/exec`).
5. In `.env`, set `ORDER_SCRIPT_URL=<that link>` and restart the server.
6. After changing the script later, use **Deploy → Manage deployments → Edit → Version: New version**. This keeps the same link.

**Optional password:** in Apps Script, open **Project Settings → Script Properties** and add `PLATFORM_TOKEN` with a long random value. Put the same value in
`.env` as `ORDER_SCRIPT_TOKEN`. Without it, anyone who has the web app link can add rows.

## Delete item / Delete whole order (Edit order window)

This was the user's decision of 2026-12-08. **🗑 delete** on an item, or **🗑 Delete whole order**, really deletes rows from the sheets:
- **Order_Log:** the item's row (or every row of the order).
- **In/Out (Manual)1:** the item's **Out rows**, so the stock goes back up by their quantity. These are the rows the platform counts as
  the item's delivery: first matched by PO number + SKU, then by client name + SKU.

Who can delete follows the same rule as editing: staff may delete orders dated today or yesterday, and an admin may delete any order.
A reason is required.

**Safety:**
- **You see the rows first.** The window lists every Order_Log row and every In/Out row found for the items, and the stock that comes
  back. Delete then removes exactly those rows. If anything changed in the meantime, nothing is deleted and the list is shown again.
- **Only ticked Out rows go.** An Out row starts ticked only when it is surely this order's delivery: found by the PO number, or
  written by this order's picklist, and counted whole for these items. A row found by the client name only, or only partly
  counted, is shown unticked with "check: …"; tick it after checking. A row that also counts for another order's item can't be
  ticked: it stays, and then counts for that other item. Unticked rows stay in In/Out.
- **Some deletes are blocked.** Nothing is deleted when the item has an open return or a replacement.
- **Order_Log is checked before anything goes.** The Order_Log rows are checked first (check only). If PlatformApi.gs is old or a row
  changed, nothing at all is deleted, not even the Out rows.
- **Both scripts check before deleting.** The two Apps Scripts check every row (order no., SKU, qty / Out, date, PO, client) before
  deleting any. They also refuse when the row under a deleted row has a formula that uses the row above (a running total would
  break): delete that row by hand then. The Out rows are deleted first, then the Order_Log rows, each from the bottom up. Pressing
  Delete again after a lost answer, or after "the Out rows were deleted but the Order_Log rows were NOT", finishes the job and never
  deletes twice.
- **No sheet read runs during a Delete.** The platform's sync waits (up to a minute; otherwise Delete says "try again in a minute"),
  so the copies are moved up exactly once.
- **A copy is kept.** Each deleted row is saved whole in `deleted_rows`, and Edit history shows who deleted what and why. There is
  **no Undo**: to bring an item back, add it again.
- **The platform's own records follow.** The punched order and its lines, the picklist items, any "won't deliver" decision, and the row
  numbers of the rows below all update to match (picklists, returns, replacements, local purchases, kits, Edit history). An earlier
  change made on a deleted row loses its Undo button.
- **Order numbers can be reused.** Deleting the newest order's rows lets the sheet's own numbering give its number again.

**Before Delete works, update both scripts** (in each project: paste the new file, then **Deploy → Manage deployments → Edit →
Version: New version**, which keeps the same link):
- `apps_script/PlatformApi.gs`, in the Order Mgmt System sheet (`delete_rows` for Order_Log).
- `apps_script/PicklistApi.gs`, in the PICKLIST sheet (`delete_rows` for In/Out (Manual)1).

Until then, Delete says which script is old and deletes nothing.

`POST /orders/delete/preview` (read only) and `POST /orders/delete`.

## Edit / Delete a local purchase (Local Purchase page)

This was the user's decision of 2026-12-09. Every purchase in the **Local purchases** list (saved here or typed with the Local
Purchase form) has **✎ Edit** and **🗑 Delete**. A purchase is the In rows of In/Out (Manual)1 for one supplier, one invoice and
one date.

- **Edit** changes the whole purchase's **party** (column K), **invoice no.** (J, or L when it was typed there) and **invoice date**
  (D), and each item's **SKU** (B), **qty** (E) and **unit price** (N). Only the cells that change are written. Every change is in
  Edit history, and **Undo** is there.
- **Delete** removes the ticked items, or the whole purchase, from In/Out. It needs a reason: entered twice / by mistake / the goods
  did not come / other. A copy of every row is kept in `deleted_rows`, and Edit history shows it. There is **no Undo**: enter the
  purchase again.
- **Who:** any staff or admin, any date. An Accounts login can't.
- **Entered in Tally:** a purchase marked "entered in Tally" on the Accounts page can't be edited or deleted (Undo is blocked too).
  Press Undo on the Accounts page first, and correct Tally.
- **Stock below 0:** the window shows the stock after the change. Below 0 is shown in red but allowed, for example when the
  purchase was entered twice.

**Safety:** this works the same way as Delete item.
- **You see the purchase first.** The window reads the purchase as In/Out has it now and sends back what it showed. If anything
  changed in the meantime (a row added, changed or moved), nothing is written.
- **The script checks every row first.** It checks the SKU, In, date, qty, invoice no. and party of every row. If any row differs,
  nothing is written or deleted.
- **Formulas are protected.** Delete is refused when the row under a deleted row has a formula that uses the row above.
- **No double writes.** Pressing Save or Delete again after a lost answer never writes or deletes twice.
- **No sheet read runs during a Delete.** The rows below move up exactly once in the platform's copies.
- **The platform's own records follow.** Saved purchases (`local_purchase_entries`) keep only their remaining items. A Local purchase
  item that the platform marked "received" opens again when its In rows are gone.

**Before date / SKU edits and Delete work, update `apps_script/LocalPurchaseApi.gs`** in the Local Purchase Entry Form's Apps Script:
paste the new file, then **Deploy → Manage deployments → Edit → Version: New version**. Its ping then says
`features: ["edit", "edit_bd", "delete"]`. Until then:
- party, invoice no., qty and price edits work;
- date / SKU edits and Delete say the script is old and write nothing.

`POST /purchase/change/preview` (read only), `POST /purchase/edit` and `POST /purchase/delete`.

## Picklist: the client name in column K

On 10/12/2026, 788 (GRN) was saved as PRA INDIA, the client of the order before it. The "Client name in In/Out (column K)"
box kept the last order's name while the new one loaded (8-10 s: the platform reads the sheet), and Save was pressed then.
Now:
- Opening another order empties the box at once ("Loading the client name…"). **Save waits** until this order's name is in.
- A name that is not the order's client (another spelling of the same client is fine) is **asked once** before saving.
- The server refuses such a name unless the page says the user confirmed it, so a tab still showing the old page can't
  write the wrong client: it is told to reload (Ctrl+F5).

A saved picklist keeps the row number it was written at, but rows deleted / moved by hand in the sheet shift the rows
under them (10/12/2026: 63 of 79 saved picklists were no longer at their rows; 789's row 24290 was inside 788). So:
- **Edit / Delete on a saved picklist** finds the dispatch by what it is (PO, client or K name, SKUs, date) in the
  Dispatches list, not by its row number; none or two found: it says so and points to the Dispatches list.
- The dialog checks once more that the rows it read are that picklist's; if not, nothing can be changed from there.
- A dispatch edit changes a saved picklist's items only where the row still has the picklist's SKU, and a new client /
  PO / date is copied into it. The "saved from the platform" mark needs the same SKU too.

## Edit / Delete a dispatch (Picklist tab)

This was the user's decision of 2026-12-09. The **Dispatches** list at the bottom of the Picklist tab shows every dispatch in
In/Out (Manual)1. That includes dispatches saved from the Picklist here **and** ones typed with the sheet's own SAVE PICKLIST
button. A dispatch is the Out rows for one client, one PO (J), one invoice no. (L) and one date, the same grouping as the Accounts
page. Kits (BOM), returns / replacements (RETURN- / REPLACE-) and internal rows (stock correction, transfers) are not listed.

Every dispatch has **✎ Edit** and **🗑 Delete**. So does each picklist under "Picklists saved for this order". The code is in
[app/dispatch_edit.py](app/dispatch_edit.py).

- **Edit** changes the whole dispatch's **client** (K), **PO** (J), **our invoice no.** (L) and **date** (D), and each item's **SKU**
  (B), **qty** (E) and **unit price** (N). Only the cells that change are written. Every change is in Edit history (the
  "Dispatches" filter), and **Undo** is there.
  - **Client:** must be a name from column K's dropdown list. It is written in the list's spelling. A name not in the list is
    refused, and the closest name is offered.
  - **Changing the client or PO** can move the dispatch to another order: it then counts as sent for the order with that PO (or
    client). The window shows which order item each row counts for now.
- **Delete** removes the ticked items, or the whole dispatch, from In/Out. It needs a reason: entered twice / by mistake / the goods
  did not go / other. The stock goes back up, and the order shows the items as still to send. A copy of every row is kept in
  `deleted_rows`, and Edit history shows it. There is **no Undo**.
- **Who:** any staff or admin, any date. An Accounts login can't.
- **Entered in Tally:** a sale marked "entered in Tally" on the Accounts page can't be edited or deleted (Undo is blocked too).
  Press Undo on the Accounts page first, and correct Tally. A dispatch dated before the Accounts page's start date shows a warning:
  it is probably in Tally already.
- **Return / replacement:** for an item of an order with a return or a replacement, only the price and the invoice no. can change.
  Its qty, SKU, client, PO and date can't, and it can't be deleted.
- **Stock below 0:** the window shows the stock after the change. Below 0 (a higher qty, or another SKU) is shown in red but allowed.
- **WhatsApp:** a message already sent can't be taken back. After an edit or delete, a correction message is ready above the list,
  with 📲 Godown / 📲 Office group / Copy buttons.

**Safety** is the same as Edit / Delete purchase: you see the dispatch first, and the page sends back what it showed. Every row is
checked by the script first (SKU, Out, date, qty, PO, client). There are no double writes, and no sheet read runs during a Delete.
The platform's picklists follow: their items' SKU / qty / price change with an edit, and deleted items go, so "WhatsApp again"
sends the right items.

**No script update is needed.** Edit uses `LocalPurchaseApi.gs` "edit"; Delete uses `PicklistApi.gs` "delete_rows". Both are live
since 2026-12-09.

`GET /dispatch/history?days=&q=`, `POST /dispatch/change/preview` (read only), `POST /dispatch/edit` and `POST /dispatch/delete`.

## Return Order and Replacement Order

These two tabs come after **Picklist** on the **Sales Order** page. **Recent orders punched here** has **Return ›** and
**Create replacement ›** buttons on every order that has goods sent. Any staff login can use them. The code is in
[app/returns.py](app/returns.py).

**Return Order:** goods coming back from the client.
1. Find the order by order no. or PO number.
2. Tick the items coming back, type the qty, and choose a reason: Wrong part / SKU, Extra quantity sent,
   Damaged / defective, Client cancelled / not needed, or Other (with a note).
3. **Save** puts the return **In transit**. It is saved on the platform only: nothing goes to the sheets and stock
   doesn't change. Transport, LR no. and Note are three separate (optional) boxes; the Returns list shows them and its
   search finds a return by any of them.
4. When the goods reach the store, press **Received**. This appends one **In** row per item to In/Out (Manual)1 through the
   Local Purchase form's script, with P.O. NUMBER `RETURN-AEE/ORD/766`, the client in column K and the order's unit price.
   The client must be in that form's Client / Party Name list; if it isn't, the page asks you to choose the name from that list.

**Limits:** the qty can't be more than was ordered minus earlier returns. If In/Out shows less was sent, the page asks
you to confirm. A return can only be cancelled while it is in transit.

**Replacement Order:** goods sent to the client again, free against the old order. It gets no new order number and adds
nothing to Order_Log.
1. Start it from an order, or from a return with **Create replacement ›**, which fills in the returned items.
2. To send another item instead (the right part), press **change**.
3. **Send** appends one **Out** row per item to In/Out (Manual)1 through the PICKLIST sheet's script, like a picklist, with
   P.O. NUMBER `REPLACE-AEE/ORD/766`.

**How the dashboard counts these rows:**
- Out rows whose J starts with `REPLACE-` never count as delivering an order.
- In and Out rows whose J starts with `RETURN` or `REPLAC` are never a purchase or a "last supplier", whether the platform
  wrote them or staff typed them, e.g. "RETURN" or "REPLACMENT".
- The Accounts lists still show them, because they may need a Tally entry.

**Retries are safe:** every save carries a request id, so a retry after a lost answer never writes rows twice.

API: `GET /returns/order?order=`, `GET /returns`, `POST /returns`, `POST /returns/{id}/receive`, `POST /returns/{id}/cancel`,
`GET /replacements`, `POST /replacements`, `GET /returns/by-order?orders=`.
The tables `order_returns` and `order_replacements` are created by migration 040: run `python -m app.migrate`.

## Costing (Quotation page)

The **Costing** tab (after Upload document; **Open in new tab ↗** opens `/#costing`) lists every item that was ever bought,
with its **latest rate**: the newest purchase, whatever the year. Click a row for every purchase of the item. Any staff
login can see it (not the Accounts-only login). It is read only.

| Source | Period | Kept as |
|---|---|---|
| Import register (sheet `1_EKHQ…`), tabs FY23-24, FY24-25, FY25-26 | Feb 2023 – Oct 2025 | `import_history`, read once |
| FY 2025-26 IMS file (`1oXHTrk9…`), IMPORT IN | Nov 2025 – Mar 2026 | `import_history`, read once |
| FY 2025-26 IMS file, In/Out (Manual)1: In rows with a unit price | Jul 2025 – Mar 2026 | `past_stock_moves`, read once |
| Current IMPORT IN | Apr 2026 – today | `import_history`, refreshed with the stock |
| Current In/Out (Manual)1: In rows with a unit price | Apr 2026 – today | `stock_moves` (the stock copy) |

- **Imports:** price in the supplier's money (column N) and the money (O), FACTOR, and the landed rupee rate (P = N × FACTOR).
- **Local purchases:** the unit price. Rows from STOCK CORRECTION, kits, returns etc. are not purchases (`not_a_supplier`).
- **No ₹ rate on the latest purchase** (IMPORT IN column P still empty, or 0 because the FACTOR is missing): the ₹ rate
  of the purchase before is shown, marked "rate of <date>". A 0 price or ₹ is never a rate. Search puts the SKU or
  part number typed exactly first.
- **No SKU (old registers):** a row is linked by part number only when exactly one item has that part number (a
  missing make suffix like .ETP is allowed; sample pieces never). Otherwise it stays under its part number as
  **no SKU**, with the items that share the part number listed. Nothing is guessed.
- **Dates:** "-" dates are day first. "/" dates are written both ways in the old registers, so the Month column
  decides (an invoice is in its month or up to 2 months before); in IMPORT IN the date received decides. A date that
  still reads two ways is left empty and noted. A typing slip (12/12/2024 in the month "Jan-24") is placed by its month.

Reading a closed year again (each keeps a CSV copy in `Ims_automations_backups/history` first):

    python -m app.import_history fy2324 --save              # also fy2425, fy2526-import-in (--dry-run to look first)
    python -m app.costing load-fy2526 --save                 # the FY 2025-26 In/Out (Manual)1 local purchases

API: `GET /costing?q=&sort=latest|sku|item&kind=import|local&offset=&limit=`, `GET /costing/item?key=`.
Migration 042 creates `past_stock_moves`.

## Database backup

[scripts/backup-db.ps1](scripts/backup-db.ps1) dumps the database to `D:\Ims_automations_backups\db`. It keeps the newest 14 and checks
each dump can be read back. The log is in `backup.log` in the same folder. Restore instructions are at the top of the script.

**VPS backups, copied off the server:** [scripts/pull-vps-backup.ps1](scripts/pull-vps-backup.ps1) runs daily from Task Scheduler
("AEE VPS backup copy", 10:00, or as soon as the PC is on). It downloads the VPS's nightly dumps to
`D:\Ims_automations_backups\vps-db`, checks each one's SHA-256 against the VPS, keeps the newest 14, and logs to
`copy.log` there (with a warning when the VPS's newest backup is over 2 days old). It uses the `aee-vps-backup` SSH entry,
whose key can only list and download the dumps.

## Connecting the Google Sheet

The import is **read-only** in both modes. It only sends GET requests and can never change the sheet.

**Mode 1: link sharing (current setup).** `GOOGLE_SHEET_ACCESS=public_link`
1. In Google Sheets, click **Share**, then **General access**, and set it to **Anyone with the link: Viewer**.
2. In `.env`, set `GOOGLE_SHEET_ID` to the sheet link or just its ID.
3. Set `GOOGLE_SHEET_GID` to the tab to import: the number after `gid=` in the URL when that tab is open. `0` is the ITEM LIST tab.

**Mode 2: private sheet with a service account.** `GOOGLE_SHEET_ACCESS=service_account`
1. In Google Cloud Console, create a project, enable the **Google Sheets API**, create a **service account**, and download its JSON key.
2. Save the key as `secrets/service-account.json`. The `secrets/` folder is in `.gitignore`.
3. Share the sheet with the service account's email address as **Viewer**. Then you can turn link sharing off.
4. In `.env`, set `GOOGLE_SHEET_RANGE` to the tab name, for example `ITEM LIST`.

**Column mapping** (current): `SHEET_COL_PART_NUMBER=PART NO.`, `SHEET_COL_SKU=SKU CODE`, `SHEET_COL_DESCRIPTION=DESCRIPTION`, `SHEET_COL_UNIT=UOM`.
All other columns (MAKE, LOCATION, MODEL, SIZE, REPL. NO., …) are stored in `products.extra` and shown in search results.

## Import rules

- The first row holds the headers. Header names are matched case-insensitively.
- Part numbers are normalized with `normalize_part_number()`: uppercase, separators removed (space `-` `_` `.` `/` `\`), leading zeros kept, no O/0 or I/1 changes.
- Rows without a part number, and duplicate part numbers, are logged in `import_errors`. The first occurrence of a duplicate wins.
- Unchanged rows are skipped using `row_hash`.
- Products no longer in the sheet are set to `is_active = false`, never deleted.
- If the sheet has no valid products, the import aborts and changes nothing.
- Each import runs in one database transaction and is logged in `import_runs`. Raw rows are kept in `raw_import`.

## Matching rules (`POST /match`)

Matching only reads data. It suggests a product and never changes anything. Only active products are searched.

1. **Saved correction** for this client. If it's been confirmed `CORRECTION_AUTO_APPLY_COUNT` times (default 3), it's applied automatically. Before that, it's shown as the top suggestion.
2. **Exact match** on the normalized part number.
3. **Fuzzy match:** pg_trgm finds candidates and RapidFuzz scores them. O/0 and I/1 mix-ups are treated as the same here only. The stored key is never changed.
4. **Description match**, if a description is given. A description match is only ever suggested, never auto-filled.

| Status | Meaning |
|---|---|
| `exact` | Same part number after normalization |
| `auto_fill` | One clear candidate scoring at least `MATCH_AUTO_FILL_THRESHOLD` (0.97), or a fully confirmed correction |
| `suggest` | Up to 3 candidates scoring at least `MATCH_SUGGEST_THRESHOLD` (0.60), each with a score |
| `not_found` | Nothing scored high enough |

Example scores: `AB-1OO2` vs `AB1002` scores 0.99 (only an O/0 mix-up), so it's auto-filled. `AB1236` vs `AB1234` scores 0.83 (one digit different), so it's suggested only.
If the top two candidates are within `MATCH_AMBIGUITY_MARGIN` of each other, the result is always `suggest`.
