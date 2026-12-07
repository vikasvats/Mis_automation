"""Settings loaded from environment variables (.env). No secrets in code."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

from dotenv import load_dotenv

load_dotenv()

# Everything (today's date, the 9:00-20:00 sheet reads, times on records) is meant in India time, also on a server
# whose clock is UTC (a VPS). Linux / Mac only (time.tzset): Windows does not understand "Asia/Kolkata" in TZ and
# would fall back to UTC (the sheet reads then paused, "outside 9-20"); the office PC is already in IST.
if hasattr(__import__("time"), "tzset"):
    os.environ["TZ"] = (os.getenv("APP_TIMEZONE") or "Asia/Kolkata").strip()
    __import__("time").tzset()


def _env(name: str, default: str | None = None) -> str | None:
    value = os.getenv(name, default)
    return value.strip() if isinstance(value, str) and value.strip() else default


def _sheet_id(value: str | None) -> str | None:
    """Accept either a bare sheet ID or a full https://docs.google.com/spreadsheets/d/<ID>/... link."""
    if not value:
        return None
    m = re.search(r"/spreadsheets/d/([A-Za-z0-9_-]+)", value)
    return m.group(1) if m else value


def _env_float(name: str, default: float) -> float:
    raw = _env(name)
    try:
        return float(raw) if raw is not None else default
    except ValueError:
        raise ValueError(f"{name} must be a number, got {raw!r}") from None


def _env_int(name: str, default: int) -> int:
    raw = _env(name)
    try:
        return int(raw) if raw is not None else default
    except ValueError:
        raise ValueError(f"{name} must be a whole number, got {raw!r}") from None


@dataclass(frozen=True)
class Settings:
    database_url: str | None = field(default_factory=lambda: _env("DATABASE_URL"))

    # Google Sheet (read-only). Leave empty until you connect the sheet.
    # GOOGLE_SHEET_ID may be the bare ID or the full sheet link.
    google_sheet_id: str | None = field(default_factory=lambda: _sheet_id(_env("GOOGLE_SHEET_ID")))
    # "public_link": sheet shared as "Anyone with the link: Viewer", downloaded as CSV.
    # "service_account": private sheet, read through the Sheets API with a key file.
    google_sheet_access: str = field(default_factory=lambda: _env("GOOGLE_SHEET_ACCESS", "public_link"))
    google_sheet_gid: str = field(default_factory=lambda: _env("GOOGLE_SHEET_GID", "0"))  # tab id (public_link)
    google_sheet_range: str = field(default_factory=lambda: _env("GOOGLE_SHEET_RANGE", "Sheet1"))  # tab name (service_account)
    google_credentials_file: str | None = field(
        default_factory=lambda: _env("GOOGLE_APPLICATION_CREDENTIALS")
    )

    # Header names in the sheet (matched case-insensitively).
    col_part_number: str = field(default_factory=lambda: _env("SHEET_COL_PART_NUMBER", "Part Number"))
    col_description: str = field(default_factory=lambda: _env("SHEET_COL_DESCRIPTION", "Description"))
    col_sku: str = field(default_factory=lambda: _env("SHEET_COL_SKU", "SKU"))
    col_unit: str = field(default_factory=lambda: _env("SHEET_COL_UNIT", "Unit"))

    # Matching (step 2). Scores are 0..1.
    match_auto_fill_threshold: float = field(default_factory=lambda: _env_float("MATCH_AUTO_FILL_THRESHOLD", 0.97))
    match_suggest_threshold: float = field(default_factory=lambda: _env_float("MATCH_SUGGEST_THRESHOLD", 0.60))
    # If the 2nd best is within this margin of the best, don't auto-fill (ambiguous).
    match_ambiguity_margin: float = field(default_factory=lambda: _env_float("MATCH_AMBIGUITY_MARGIN", 0.03))
    match_max_candidates: int = field(default_factory=lambda: _env_int("MATCH_MAX_CANDIDATES", 3))
    # pg_trgm pre-filter: how loose the database search is before RapidFuzz re-scores.
    match_trgm_min_similarity: float = field(default_factory=lambda: _env_float("MATCH_TRGM_MIN_SIMILARITY", 0.2))
    # A saved correction is applied automatically after this many confirmations.
    correction_auto_apply_count: int = field(default_factory=lambda: _env_int("CORRECTION_AUTO_APPLY_COUNT", 3))

    # Search page: when an exact part number / SKU is found, only show others scoring at least this.
    search_min_score_when_exact: float = field(
        default_factory=lambda: _env_float("SEARCH_MIN_SCORE_WHEN_EXACT", 0.80))

    # Multiple search / documents: a "did you mean" for a typed part number must be this close
    # (edit-distance ratio). All-digit numbers are stricter: 0.875 = one wrong digit in 8.
    bulk_part_min_similarity: float = field(default_factory=lambda: _env_float("BULK_PART_MIN_SIMILARITY", 0.80))
    bulk_numeric_part_min_similarity: float = field(
        default_factory=lambda: _env_float("BULK_NUMERIC_PART_MIN_SIMILARITY", 0.875))

    # Your own company, so document reading reports the OTHER party (client / supplier), not you.
    own_company_name: str | None = field(default_factory=lambda: _env("OWN_COMPANY_NAME"))
    own_gstin: str | None = field(default_factory=lambda: _env("OWN_GSTIN"))
    # Brand prefixes that may or may not be written in front of a part number (VOE14723460 == 14723460).
    part_number_prefixes: tuple[str, ...] = field(default_factory=lambda: tuple(
        p.strip().upper() for p in (_env("PART_NUMBER_PREFIXES", "VOE") or "").split(",") if p.strip()))

    # Punch Order: the Apps Script web app inside the "Order Mgmt System" sheet (apps_script/PlatformApi.gs).
    order_script_url: str | None = field(default_factory=lambda: _env("ORDER_SCRIPT_URL"))
    # Optional password: only needed if PLATFORM_TOKEN is set in the script's Script Properties.
    order_script_token: str | None = field(default_factory=lambda: _env("ORDER_SCRIPT_TOKEN"))
    # Import Stock Entry: the Apps Script web app of the "Import Shipment Entry Form" (apps_script/ImportApi.gs).
    import_script_url: str | None = field(default_factory=lambda: _env("IMPORT_SCRIPT_URL"))
    import_script_token: str | None = field(default_factory=lambda: _env("IMPORT_SCRIPT_TOKEN"))
    # Local Purchase: the Apps Script web app of the "Local Purchase Entry Form" (apps_script/LocalPurchaseApi.gs).
    local_purchase_script_url: str | None = field(default_factory=lambda: _env("LOCAL_PURCHASE_SCRIPT_URL"))
    local_purchase_script_token: str | None = field(default_factory=lambda: _env("LOCAL_PURCHASE_SCRIPT_TOKEN"))
    # Picklist: the Apps Script web app of the "PICKLIST" spreadsheet (apps_script/PicklistApi.gs).
    picklist_script_url: str | None = field(default_factory=lambda: _env("PICKLIST_SCRIPT_URL"))
    picklist_script_token: str | None = field(default_factory=lambda: _env("PICKLIST_SCRIPT_TOKEN"))
    # BOM: the Apps Script web app of the "AEE BOM/Full Kitting Sheet v3" (apps_script/BomApi.gs): reads the BOM
    # list and writes BOMs saved on the platform (the user's decision 2026-12-04, option a).
    bom_script_url: str | None = field(default_factory=lambda: _env("BOM_SCRIPT_URL"))
    bom_script_token: str | None = field(default_factory=lambda: _env("BOM_SCRIPT_TOKEN"))
    # The user's decision (2026-11-25): allow saving picklists through the OLD PicklistApi.gs (it doesn't check
    # column K before writing) until the new one is deployed. The team makes sure the client name is in K's list.
    picklist_allow_old_script: bool = field(
        default_factory=lambda: (_env("PICKLIST_ALLOW_OLD_SCRIPT") or "").strip().lower() in ("1", "yes", "true", "on"))
    # WhatsApp group invite links (https://chat.whatsapp.com/...): "WhatsApp to Office group / Godown" opens that
    # group in WhatsApp Web with the message copied (Ctrl+V, Enter). Private: anyone with the link can join.
    wa_office_group_link: str | None = field(default_factory=lambda: _env("WA_OFFICE_GROUP_LINK"))
    wa_godown_group_link: str | None = field(default_factory=lambda: _env("WA_GODOWN_GROUP_LINK"))
    # Currencies offered in Import Stock Entry (fixed list; add one here AND in the form's Currency dropdown,
    # because the form's script still checks against its own dropdown).
    import_currencies: tuple[str, ...] = field(default_factory=lambda: tuple(
        c.strip().upper() for c in (_env("IMPORT_CURRENCIES", "USD,SGD,RMB,EUR") or "").split(",") if c.strip()))

    # Accounts page ("entered in Tally"): dispatches and purchases dated from this day (YYYY-MM-DD) are listed;
    # older ones count as already in Tally. Empty: the last 30 days.
    accounts_start_date: str | None = field(default_factory=lambda: _env("ACCOUNTS_START_DATE"))

    # ---------- staff login ----------
    # on (default): every page and action needs a login. "off" only for automated tests.
    auth_required: bool = field(default_factory=lambda: (_env("AUTH_REQUIRED", "on") or "on").lower() not in ("off", "0", "no", "false"))
    # two-step code (Google Authenticator) for: all (default) / admin / none
    require_2fa: str = field(default_factory=lambda: (_env("REQUIRE_2FA", "all") or "all").lower())
    session_idle_hours: float = field(default_factory=lambda: _env_float("SESSION_IDLE_HOURS", 12))
    session_max_days: float = field(default_factory=lambda: _env_float("SESSION_MAX_DAYS", 7))
    # auto (default): the cookie is "Secure" (HTTPS only) when the page is served over HTTPS
    cookie_secure: str = field(default_factory=lambda: (_env("COOKIE_SECURE", "auto") or "auto").lower())
    # yes: behind Caddy / Nginx on the VPS - take the visitor's IP from X-Forwarded-For (for login limits)
    trust_proxy: bool = field(default_factory=lambda: (_env("TRUST_PROXY") or "").lower() in ("1", "yes", "true", "on"))
    # yes: a TEST COPY (the VPS before moving day) - logging in, looking and searching work, every save is refused
    # (to the Google Sheets and to this platform's own database), so nothing is done twice or lost at the move
    read_only: bool = field(default_factory=lambda: (_env("READ_ONLY") or "").lower() in ("1", "yes", "true", "on"))
    # Optional key for another program (e.g. Supplier Hub) to call the document reader without a login
    service_token: str | None = field(default_factory=lambda: _env("SERVICE_TOKEN"))

    def __post_init__(self) -> None:
        if not 0 <= self.match_suggest_threshold <= self.match_auto_fill_threshold <= 1:
            raise ValueError(
                "Need 0 <= MATCH_SUGGEST_THRESHOLD <= MATCH_AUTO_FILL_THRESHOLD <= 1, got "
                f"{self.match_suggest_threshold} and {self.match_auto_fill_threshold}"
            )

    @property
    def sheet_configured(self) -> bool:
        if self.google_sheet_access == "service_account":
            return bool(self.google_sheet_id and self.google_credentials_file)
        return bool(self.google_sheet_id)


def get_settings() -> Settings:
    return Settings()
