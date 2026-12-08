"""Connection to the "Order Mgmt System" sheet, through its own Apps Script web app
(apps_script/PlatformApi.gs). The platform never writes to Google directly: the script
adds rows to Order_Log under the same lock as the sheet's PUNCH ORDER button, so two
punches can never get the same AEE/ORD number. The script can only append rows."""

from __future__ import annotations

import logging
from typing import Any

import requests

from app.config import get_settings

log = logging.getLogger("order_sheet")


class OrderSheetError(RuntimeError):
    """The sheet could not be reached or refused the request. Nothing is known to be written,
    except for a punch whose answer was lost: retrying that punch is safe (same request_id)."""


class OrderSheetNotConfigured(OrderSheetError):
    pass


class OrderSheetNoAnswer(OrderSheetError):
    """Sent, but no answer came back: it may or may not have been written (a retry with the same request_id is safe)."""


class OrderSheetRefused(OrderSheetError):
    """The script ran and answered with an error (e.g. 'Client X is not in the Client Name list'). Its checks run
    before anything is written, and a request_id it already saved is answered with that save, never an error."""


OLD_SCRIPT = ("The Order sheet's script (PlatformApi.gs) must be updated first (needed to edit orders and to add new "
              "clients): paste the new PlatformApi.gs and deploy a New version (Manage deployments > Edit > New version, "
              "same link).")


OLD_SCRIPT_DELETE = ("The Order sheet's script (PlatformApi.gs) must be updated before items can be deleted: paste the new "
                     "PlatformApi.gs and deploy a New version (Manage deployments > Edit > New version, same link). "
                     "Nothing was deleted.")


class OrderSheet:
    def __init__(self, url: str, token: str | None = None, timeout: tuple[float, float] = (10, 90)):
        self.url = url
        self.token = token
        self.timeout = timeout

    def _answer(self, response: requests.Response) -> dict[str, Any]:
        if response.status_code != 200:
            raise OrderSheetError(f"The Order sheet answered with HTTP {response.status_code}.")
        try:
            data = response.json()
        except ValueError:
            # A Google sign-in page instead of JSON: the web app isn't deployed with access "Anyone".
            raise OrderSheetError(
                "The Order sheet script did not answer properly. Check it is deployed as a web app "
                "with 'Execute as: Me' and 'Who has access: Anyone'.") from None
        if not isinstance(data, dict) or "status" not in data:
            raise OrderSheetError("The Order sheet script gave an unexpected answer.")
        if data["status"] == "error":
            raise OrderSheetRefused(str(data.get("message") or "The Order sheet script reported an error."))
        return data

    def _get(self, action: str, **extra: Any) -> dict[str, Any]:
        params = {"action": action, **extra}
        if self.token:
            params["token"] = self.token
        try:
            return self._answer(requests.get(self.url, params=params, timeout=self.timeout))
        except requests.RequestException as exc:
            raise OrderSheetError(f"Could not reach the Order sheet: {exc}") from None

    def clients(self) -> list[str]:
        """Client names: column A (from A2) of the client tab of the PICKLIST spreadsheet (via PlatformApi.gs)."""
        data = self._get("clients")
        names = data.get("clients")
        if not isinstance(names, list):
            raise OrderSheetError("The Order sheet script gave no client list.")
        return [str(n) for n in names]

    def order_log(self, max_pages: int = 40) -> dict[str, Any]:
        """Every Order_Log row (read-only), in blocks of up to 5,000: {"header", "rows", "first_row": 2}."""
        header, rows, start = None, [], 2
        for _ in range(max_pages):
            data = self._get("order_log", start=start)
            if not isinstance(data.get("rows"), list) or not isinstance(data.get("header"), list):
                raise OrderSheetError("The Order sheet script gave no Order_Log rows (is the read-only order_log "
                                      "action in the deployed version?).")
            if data.get("first_row") != start:
                raise OrderSheetError("Order_Log answered from an unexpected row; nothing was read.")
            header = header or data["header"]
            rows += data["rows"]
            if not data.get("next"):
                return {"header": header, "rows": rows, "first_row": 2}
            start = int(data["next"])
        raise OrderSheetError("Order_Log is too long to read.")

    def _post(self, body: dict[str, Any], old: str = OLD_SCRIPT) -> dict[str, Any]:
        if self.token:
            body = {**body, "token": self.token}
        try:
            return self._answer(requests.post(self.url, json=body, timeout=self.timeout))
        except requests.RequestException as exc:
            raise OrderSheetNoAnswer(f"Could not reach the Order sheet: {exc}") from None
        except OrderSheetError as exc:
            if "unknown action" in str(exc).lower():
                raise OrderSheetError(old) from None
            raise

    def delete_rows(self, request_id: str, rows: list[dict[str, Any]], check_only: bool = False) -> dict[str, Any]:
        """Delete whole Order_Log rows: [{row, expect: {B, H, L}}]. Every row is checked first.
        {"status": "ok", "rows"} or {"status": "changed", "mismatches"} (nothing deleted)."""
        return self._post({"action": "delete_rows", "request_id": request_id, "rows": rows, "check_only": bool(check_only)},
                          OLD_SCRIPT_DELETE)

    def edit(self, request_id: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
        """Change cells of Order_Log rows: [{row, expect: {B, H, <col>: old}, set: {<col>: new}}]. Every row is checked
        first. {"status": "ok", "cells"} or {"status": "changed", "mismatches"} (nothing written)."""
        return self._post({"action": "edit", "request_id": request_id, "rows": rows})

    def add_items(self, request_id: str, order_number: str, source_row: int, items: list[dict[str, Any]]) -> dict[str, Any]:
        """Append items to an existing order (header copied from source_row). {"status": "ok", "first_row", "rows"}."""
        return self._post({"action": "add_items", "request_id": request_id, "order_number": order_number,
                           "source_row": source_row, "items": items})

    def add_client(self, name: str) -> dict[str, Any]:
        """Append a client name under the client list (PICKLIST sheet, client tab, column A) unless it is there:
        {"status": "ok", "name": <as written in the list>, "added": bool}."""
        return self._post({"action": "add_client", "name": name})

    def punch(self, request_id: str, order: dict[str, Any], confirm_duplicate_po: bool) -> dict[str, Any]:
        """Add the order to Order_Log. Returns {"status": "ok", "order_number", "rows", "first_row",
        "warning"?} or {"status": "duplicate_po", "order_numbers": [...]} (nothing written)."""
        body = {"action": "punch", "request_id": request_id, "order": order,
                "confirm_duplicate_po": bool(confirm_duplicate_po)}
        if self.token:
            body["token"] = self.token
        try:
            # Apps Script answers a POST with a redirect to the result; requests follows it with a GET.
            return self._answer(requests.post(self.url, json=body, timeout=self.timeout))
        except requests.RequestException as exc:
            raise OrderSheetError(f"Could not reach the Order sheet: {exc}") from None


def get_order_sheet() -> OrderSheet:
    s = get_settings()
    if not s.order_script_url:
        raise OrderSheetNotConfigured(
            "The Order sheet is not connected yet: set ORDER_SCRIPT_URL in .env (the Apps Script web app "
            "link) and restart the server.")
    return OrderSheet(s.order_script_url, s.order_script_token)
