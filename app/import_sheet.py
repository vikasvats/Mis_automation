"""Connection to the "Import Shipment Entry Form" spreadsheet, through its own Apps Script web app
(apps_script/ImportApi.gs). The platform never writes to Google directly: the script appends rows
to IMPORT IN (after the last SKU, never over a filled cell) under the same lock as the form's own
save button, then creates the location tab, like the form's "Save new sheet" button."""

from __future__ import annotations

from typing import Any

import requests

from app.config import get_settings


class ImportSheetError(RuntimeError):
    """The script could not be reached or refused the request. Retrying a save is safe (same request_id)."""


class ImportSheetNotConfigured(ImportSheetError):
    pass


class ImportSheet:
    def __init__(self, url: str, token: str | None = None, timeout: tuple[float, float] = (10, 120)):
        self.url = url
        self.token = token
        self.timeout = timeout

    def _answer(self, response: requests.Response) -> dict[str, Any]:
        if response.status_code != 200:
            raise ImportSheetError(f"The Import form script answered with HTTP {response.status_code}.")
        try:
            data = response.json()
        except ValueError:
            raise ImportSheetError(
                "The Import form script did not answer properly. Check it is deployed as a web app with "
                "'Execute as: Me' and 'Who has access: Anyone'.") from None
        if not isinstance(data, dict) or "status" not in data:
            raise ImportSheetError("The Import form script gave an unexpected answer.")
        if data["status"] == "error":
            raise ImportSheetError(str(data.get("message") or "The Import form script reported an error."))
        return data

    def options(self) -> dict[str, list[str]]:
        """{"parties": [...], "currencies": [...]} from the form's B1 and I8 dropdowns."""
        params = {"action": "options", **({"token": self.token} if self.token else {})}
        try:
            data = self._answer(requests.get(self.url, params=params, timeout=self.timeout))
        except requests.RequestException as exc:
            raise ImportSheetError(f"Could not reach the Import form: {exc}") from None
        parties, currencies = data.get("parties"), data.get("currencies")
        if not isinstance(parties, list) or not isinstance(currencies, list):
            raise ImportSheetError("The Import form script gave no party / currency list.")
        features = data.get("features") if isinstance(data.get("features"), list) else []
        return {"parties": [str(p) for p in parties], "currencies": [str(c).upper() for c in currencies],
                "features": [str(f) for f in features]}

    def save(self, request_id: str, entry: dict[str, Any], confirm_duplicate: bool) -> dict[str, Any]:
        """Append to IMPORT IN and create the location tab. Returns {"status": "ok", "first_row", "rows",
        "location": {"status", "tab" | "message"}, "warning"?} or {"status": "duplicate_invoice", ...}."""
        body = {"action": "import", "request_id": request_id, "entry": entry,
                "confirm_duplicate": bool(confirm_duplicate), **({"token": self.token} if self.token else {})}
        try:
            return self._answer(requests.post(self.url, json=body, timeout=self.timeout))
        except requests.RequestException as exc:
            raise ImportSheetError(f"Could not reach the Import form: {exc}") from None


def get_import_sheet() -> ImportSheet:
    s = get_settings()
    if not s.import_script_url:
        raise ImportSheetNotConfigured(
            "The Import form is not connected yet: set IMPORT_SCRIPT_URL in .env (the web app link of "
            "ImportApi.gs) and restart the server.")
    return ImportSheet(s.import_script_url, s.import_script_token)
