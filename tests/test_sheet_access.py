"""Google Sheet access (no real network calls)."""

import pytest
import requests

from app import sheet_import
from app.config import Settings

LINK = "https://docs.google.com/spreadsheets/d/AbC_123-xyz/edit?usp=sharing"


class FakeResponse:
    def __init__(self, status=200, content_type="text/csv; charset=utf-8", text=""):
        self.status_code, self.headers, self.text, self.encoding = status, {"Content-Type": content_type}, text, None


def test_full_link_is_accepted_as_sheet_id(monkeypatch):
    monkeypatch.setenv("GOOGLE_SHEET_ID", LINK)
    assert Settings().google_sheet_id == "AbC_123-xyz"


def test_public_link_downloads_csv_read_only(monkeypatch):
    calls = []

    def fake_get(url, params=None, timeout=None):
        calls.append((url, params))
        return FakeResponse(text="﻿PART NO.,DESCRIPTION\n9J5498.CTP,Spring\n")

    monkeypatch.setattr(requests, "get", fake_get)
    s = Settings(google_sheet_id="AbC", google_sheet_access="public_link", google_sheet_gid="0")
    rows = sheet_import.fetch_sheet_rows(s)
    assert rows == [["PART NO.", "DESCRIPTION"], ["9J5498.CTP", "Spring"]]
    url, params = calls[0]
    assert url == "https://docs.google.com/spreadsheets/d/AbC/export"
    assert params == {"format": "csv", "gid": "0"}


def test_public_link_not_shared_gives_clear_error(monkeypatch):
    # Google returns an HTML login page when the sheet isn't shared publicly.
    monkeypatch.setattr(requests, "get", lambda *a, **k: FakeResponse(content_type="text/html", text="<html>"))
    s = Settings(google_sheet_id="AbC", google_sheet_access="public_link")
    with pytest.raises(RuntimeError, match="Anyone with the link"):
        sheet_import.fetch_sheet_rows(s)


def test_unknown_access_mode_rejected():
    s = Settings(google_sheet_id="AbC", google_sheet_access="write_please")
    with pytest.raises(sheet_import.SheetNotConfigured, match="public_link"):
        sheet_import.fetch_sheet_rows(s)


def test_no_write_methods_in_importer():
    source = open(sheet_import.__file__, encoding="utf-8").read()
    for forbidden in (".post(", ".put(", ".patch(", ".delete(", "batchUpdate", ":append", "auth/spreadsheets\""):
        assert forbidden not in source, f"importer must stay read-only, found {forbidden!r}"
