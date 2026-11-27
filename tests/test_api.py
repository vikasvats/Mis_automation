from fastapi.testclient import TestClient

from app import api
from app.config import Settings

client = TestClient(api.app)


def test_health():
    assert client.get("/health").json() == {"status": "ok"}


def test_import_returns_503_when_sheet_not_connected(monkeypatch):
    empty = Settings(database_url=None, google_sheet_id=None, google_credentials_file=None)
    monkeypatch.setattr("app.sheet_import.get_settings", lambda: empty)
    resp = client.post("/import")
    assert resp.status_code == 503
    assert "not connected" in resp.json()["detail"]
