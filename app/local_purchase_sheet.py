"""Connection to the "Local Purchase Entry Form" spreadsheet, through its own Apps Script web app
(apps_script/LocalPurchaseApi.gs). The platform never writes to Google directly: the script appends "In"
rows to In/Out (Manual)1 (after the last SKU, never over a filled cell) under the same lock as the form's
own "SAVE INVOICE TO IN/OUT MANUAL" button, with the same columns."""

from __future__ import annotations

import re
from typing import Any

import requests

from app.config import get_settings


class LocalPurchaseSheetError(RuntimeError):
    """The script could not be reached or refused the request. Retrying a save is safe (same request_id)."""


class LocalPurchaseSheetNotConfigured(LocalPurchaseSheetError):
    pass


class LocalPurchaseSheet:
    label = "The Local Purchase form"

    def __init__(self, url: str, token: str | None = None, timeout: tuple[float, float] = (10, 120)):
        self.url = url
        self.token = token
        self.timeout = timeout

    def _answer(self, response: requests.Response) -> dict[str, Any]:
        if response.status_code != 200:
            raise LocalPurchaseSheetError(f"{self.label} script answered with HTTP {response.status_code}.")
        try:
            data = response.json()
        except ValueError:
            raise LocalPurchaseSheetError(
                f"{self.label} script did not answer properly. Check it is deployed as a web app with "
                "'Execute as: Me' and 'Who has access: Anyone'.") from None
        if not isinstance(data, dict) or "status" not in data:
            raise LocalPurchaseSheetError(f"{self.label} script gave an unexpected answer.")
        if data["status"] == "error":
            raise LocalPurchaseSheetError(str(data.get("message") or f"{self.label} script reported an error."))
        return data

    def parties(self) -> list[str]:
        """The form's Client / Party Name dropdown (B1)."""
        params = {"action": "options", **({"token": self.token} if self.token else {})}
        try:
            data = self._answer(requests.get(self.url, params=params, timeout=self.timeout))
        except requests.RequestException as exc:
            raise LocalPurchaseSheetError(f"Could not reach {self.label[0].lower() + self.label[1:]}: {exc}") from None
        if not isinstance(data.get("parties"), list):
            raise LocalPurchaseSheetError("The Local Purchase form script gave no party list.")
        self.k_checked = data.get("k_checked") is True   # new script: checks column K of In/Out before writing
        return [str(p) for p in data["parties"]]

    def save(self, request_id: str, entry: dict[str, Any], confirm_duplicate: bool, check_only: bool = False) -> dict[str, Any]:
        """Append to In/Out (Manual)1. Returns {"status": "ok", "first_row", "rows", "warning"?, "check_only"?}
        or {"status": "duplicate_invoice", "rows", "first_row"}."""
        body = {"action": "save", "request_id": request_id, "entry": entry, "confirm_duplicate": bool(confirm_duplicate),
                "check_only": bool(check_only), **({"token": self.token} if self.token else {})}
        try:
            return self._answer(requests.post(self.url, json=body, timeout=self.timeout))
        except requests.RequestException as exc:
            raise LocalPurchaseSheetError(f"Could not reach {self.label[0].lower() + self.label[1:]}: {exc}") from None


    def edit(self, request_id: str, tab: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
        """Change cells of checked rows of In/Out (Manual)1 / IMPORT IN: [{row, expect: {B: SKU, ...}, set: {...}}].
        {"status": "ok", "cells"} or {"status": "changed", "mismatches"} (nothing written)."""
        body = {"action": "edit", "request_id": request_id, "tab": tab, "rows": rows,
                **({"token": self.token} if self.token else {})}
        try:
            return self._answer(requests.post(self.url, json=body, timeout=self.timeout))
        except requests.RequestException as exc:
            raise LocalPurchaseSheetNoAnswer(f"Could not reach {self.label[0].lower() + self.label[1:]}: {exc}") from None
        except LocalPurchaseSheetError as exc:
            if "unknown action" in str(exc).lower():
                raise LocalPurchaseSheetError(
                    "The Local Purchase form's script (LocalPurchaseApi.gs) must be updated before invoice numbers can be "
                    "typed from the platform: paste the new LocalPurchaseApi.gs and deploy a New version (same link).") from None
            if re.search(r"Column [BD] of In/Out \(Manual\)1 is not changed from the platform", str(exc)):
                raise LocalPurchaseSheetError(OLD_FOR_EDIT) from None
            raise

    def delete_rows(self, request_id: str, rows: list[dict[str, Any]], check_only: bool = False) -> dict[str, Any]:
        """DELETE whole In rows of In/Out (Manual)1 (Delete purchase): [{row, expect: {B, C, D, E, J, K}}], each checked
        first; {"status": "ok", "rows"} or {"status": "changed", "mismatches"} (nothing deleted)."""
        body = {"action": "delete_rows", "request_id": request_id, "rows": rows, "check_only": bool(check_only),
                **({"token": self.token} if self.token else {})}
        try:
            return self._answer(requests.post(self.url, json=body, timeout=self.timeout))
        except requests.RequestException as exc:
            raise LocalPurchaseSheetNoAnswer(f"Could not reach {self.label[0].lower() + self.label[1:]}: {exc}") from None
        except LocalPurchaseSheetError as exc:
            if "unknown action" in str(exc).lower():
                raise LocalPurchaseSheetError(OLD_FOR_EDIT) from None
            raise


OLD_FOR_EDIT = ("Nothing was changed: the Local Purchase form's script (LocalPurchaseApi.gs) is an older version, which "
                "can't change the date or SKU of a purchase or delete its rows. Paste the new LocalPurchaseApi.gs and "
                "deploy a New version (same link), then try again.")


class LocalPurchaseSheetNoAnswer(LocalPurchaseSheetError):
    """Sent, but no answer came back: it may or may not have been written (a retry with the same request_id is safe)."""


def get_local_purchase_sheet() -> LocalPurchaseSheet:
    s = get_settings()
    if not s.local_purchase_script_url:
        raise LocalPurchaseSheetNotConfigured(
            "The Local Purchase form is not connected yet: set LOCAL_PURCHASE_SCRIPT_URL in .env (the web app link "
            "of LocalPurchaseApi.gs) and restart the server.")
    return LocalPurchaseSheet(s.local_purchase_script_url, s.local_purchase_script_token)
