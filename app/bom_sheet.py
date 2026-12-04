"""Connection to the "AEE BOM/Full Kitting Sheet v3", through its own Apps Script web app (apps_script/BomApi.gs).

The platform never writes to Google directly. The script:
  * read  - the Raw tab (as shown), the SKUs of the FG and Raw Material tabs (no Excel upload needed);
  * apply - one BOM saved on the platform: the old rows of a changed BOM cleared (Raw A, C, F only, never a row
            deleted), its rows appended (Raw A, C, F: B, D, E, G, H are column formulas, never written), the parent /
            child SKUs added to FG / Raw Material when missing. Everything is checked first (the sheet unchanged, the
            names leading the sheet's lookups to the right SKUs); if anything is wrong, nothing is written;
  * edit  - undo from the Edit history (each cell checked first).
"""

from __future__ import annotations

from typing import Any

import requests

from app.config import get_settings


class BomSheetError(RuntimeError):
    """Not reached, or refused (the script checks before writing): nothing is known to be written."""


class BomSheetNotConfigured(BomSheetError):
    pass


class BomSheetNoAnswer(BomSheetError):
    """Sent, but no clear answer came back: it may or may not be written (a retry with the same request_id is safe)."""


class BomSheet:
    label = "The BOM sheet"

    def __init__(self, url: str, token: str | None = None, timeout: tuple[float, float] = (10, 120)):
        self.url = url
        self.token = token
        self.timeout = timeout

    def _answer(self, response: requests.Response) -> dict[str, Any]:
        if response.status_code != 200:
            raise BomSheetError(f"{self.label} script answered with HTTP {response.status_code}.")
        try:
            data = response.json()
        except ValueError:
            raise BomSheetError(f"{self.label} script did not answer properly. Check it is deployed as a web app with "
                                "'Execute as: Me' and 'Who has access: Anyone'.") from None
        if not isinstance(data, dict) or "status" not in data:
            raise BomSheetError(f"{self.label} script gave an unexpected answer.")
        if data["status"] == "error":
            raise BomSheetError(str(data.get("message") or f"{self.label} script reported an error."))
        return data

    def _get(self, action: str) -> dict[str, Any]:
        params = {"action": action, **({"token": self.token} if self.token else {})}
        try:
            return self._answer(requests.get(self.url, params=params, timeout=self.timeout))
        except requests.RequestException as exc:
            raise BomSheetError(f"Could not reach the BOM sheet: {exc}") from None

    def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        body = {**body, **({"token": self.token} if self.token else {})}
        try:
            return self._answer(requests.post(self.url, json=body, timeout=self.timeout))
        except requests.RequestException as exc:
            raise BomSheetNoAnswer(f"Could not reach the BOM sheet: {exc}") from None

    def read(self) -> dict[str, Any]:
        """{"header": [...], "rows": [[A..H], ...] (from row 2), "fg": [SKUs], "rm": [SKUs]}"""
        d = self._get("read")
        if not isinstance(d.get("rows"), list) or not isinstance(d.get("header"), list):
            raise BomSheetError("The BOM sheet script gave no Raw rows.")
        return d

    def apply(self, request_id: str, plan: dict[str, Any]) -> dict[str, Any]:
        return self._post({"action": "apply", "request_id": request_id, **plan})

    def edit(self, request_id: str, cells: list[dict[str, Any]]) -> dict[str, Any]:
        return self._post({"action": "edit", "request_id": request_id, "cells": cells})


def configured() -> bool:
    return bool(get_settings().bom_script_url)


def get_bom_sheet() -> BomSheet:
    s = get_settings()
    if not s.bom_script_url:
        raise BomSheetNotConfigured(
            "The BOM sheet is not connected yet: deploy apps_script/BomApi.gs in the BOM sheet, set BOM_SCRIPT_URL in "
            ".env (its web app link) and restart the server.")
    return BomSheet(s.bom_script_url, s.bom_script_token)
