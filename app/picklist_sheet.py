"""Connection to the "PICKLIST" spreadsheet, through its own Apps Script web app (apps_script/PicklistApi.gs).
The platform never writes to Google directly: the script appends "Out" rows to In/Out (Manual)1 (after the last
SKU, never over a filled cell) with the same columns as the sheet's SAVE PICKLIST button."""

from __future__ import annotations

from typing import Any

import requests

from app.config import get_settings
from app.local_purchase_sheet import LocalPurchaseSheet, LocalPurchaseSheetError, LocalPurchaseSheetNotConfigured


class PicklistSheet(LocalPurchaseSheet):
    label = "The PICKLIST sheet"

    def options(self) -> dict[str, Any]:
        """{"customer_reqs": CUSTOMER REQ. dropdown (B2), "clients": the names column K of In/Out accepts (None =
        any name, or an old script), "k_checked": the script checks K before writing (new version)}."""
        params = {"action": "options", **({"token": self.token} if self.token else {})}
        try:
            data = self._answer(requests.get(self.url, params=params, timeout=self.timeout))
        except requests.RequestException as exc:
            raise LocalPurchaseSheetError(f"Could not reach the PICKLIST sheet: {exc}") from None
        clients = data.get("clients")
        return {"customer_reqs": [str(x) for x in data.get("customer_reqs") or []],
                "clients": [str(x) for x in clients] if isinstance(clients, list) else None,
                "k_checked": data.get("k_checked") is True,
                "features": [str(x) for x in data.get("features") or []]}   # "kit": this version can make kits

    def customer_reqs(self) -> list[str]:
        """The CUSTOMER REQ. dropdown (B2 of the PICKLIST tab)."""
        return self.options()["customer_reqs"]

    def save_picklist(self, request_id: str, picklist: dict[str, Any], check_only: bool = False) -> dict[str, Any]:
        """Append Out rows. Returns {"status": "ok", "first_row", "rows", "warning"?, "check_only"?}."""
        body = {"action": "save", "request_id": request_id, "picklist": picklist, "check_only": bool(check_only),
                **({"token": self.token} if self.token else {})}
        try:
            return self._answer(requests.post(self.url, json=body, timeout=self.timeout))
        except requests.RequestException as exc:
            raise LocalPurchaseSheetError(f"Could not reach the PICKLIST sheet: {exc}") from None

    def save_kit(self, request_id: str, kit: dict[str, Any], check_only: bool = False, apart: bool = False) -> dict[str, Any]:
        """Make kit: child Out rows in In/Out (Manual)1 ("BOM" in J), then the parent In row in In/Out (Form).
        apart=True ("Take kit apart"): the parent Out, then the children back In, all in In/Out (Manual)1 ("REVERSE BOM").
        {"status": "ok", "out_first_row", "out_rows", "in_row"?, "warning"?} or {"status": "client_not_in_list", ...}."""
        body = {"action": "unkit" if apart else "kit", "request_id": request_id, "kit": kit, "check_only": bool(check_only),
                **({"token": self.token} if self.token else {})}
        try:
            return self._answer(requests.post(self.url, json=body, timeout=self.timeout))
        except requests.RequestException as exc:
            raise KitSheetNoAnswer(f"Could not reach the PICKLIST sheet: {exc}") from None


    def delete_rows(self, request_id: str, rows: list[dict[str, Any]], check_only: bool = False) -> dict[str, Any]:
        """Delete whole Out rows of In/Out (Manual)1: [{row, expect: {B, C: "Out", E, J, K}}]. Every row is checked
        first. {"status": "ok", "rows"} or {"status": "changed", "mismatches"} (nothing deleted)."""
        body = {"action": "delete_rows", "request_id": request_id, "rows": rows, "check_only": bool(check_only),
                **({"token": self.token} if self.token else {})}
        try:
            return self._answer(requests.post(self.url, json=body, timeout=self.timeout))
        except requests.RequestException as exc:
            raise KitSheetNoAnswer(f"Could not reach the PICKLIST sheet: {exc}") from None
        except LocalPurchaseSheetError as exc:
            if "unknown action" in str(exc).lower():
                raise LocalPurchaseSheetError(
                    "The PICKLIST sheet's script (PicklistApi.gs) must be updated before Out rows can be deleted: paste "
                    "the new PicklistApi.gs and deploy a New version (same link). Nothing was deleted.") from None
            raise


class KitSheetNoAnswer(LocalPurchaseSheetError):
    """Sent, but no clear answer came back: the kit may or may not be in the sheet (a retry with the same id is safe)."""


def get_picklist_sheet() -> PicklistSheet:
    s = get_settings()
    if not s.picklist_script_url:
        raise LocalPurchaseSheetNotConfigured(
            "The PICKLIST sheet is not connected yet: set PICKLIST_SCRIPT_URL in .env (the web app link of "
            "PicklistApi.gs) and restart the server.")
    return PicklistSheet(s.picklist_script_url, s.picklist_script_token)
