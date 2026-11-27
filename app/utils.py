"""Shared helpers. normalize_part_number() is the single source of truth for
turning a part number into its lookup key (products.part_number_norm).
Every module that compares part numbers must import it from here."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from typing import Any

# Characters treated as separators and removed from the key:
# whitespace, hyphens (incl. unicode dashes), underscores, dots, slashes.
_SEPARATORS = re.compile(r"[\s\-_./\\‐-―−]+")


def normalize_part_number(value: Any) -> str | None:
    """Return the normalized lookup key for a part number, or None if empty.

    Rules:
      * Unicode NFKC normalization (full-width chars, odd dashes, NBSP).
      * Trim and uppercase.
      * Remove separators: spaces, '-', '_', '.', '/', '\\'.
      * Leading zeros are KEPT ("00123" != "123").
      * NO O/0 or I/1 substitution here; that belongs in fuzzy matching only.

    Examples:
      " ab-12 34 " -> "AB1234"
      "ab.12/34"  -> "AB1234"
      ""          -> None
    """
    if value is None:
        return None
    text = unicodedata.normalize("NFKC", str(value)).strip().upper()
    text = _SEPARATORS.sub("", text)
    return text or None


def prefix_variants(norm: str | None, prefixes: tuple[str, ...]) -> list[str]:
    """Spellings of a normalized part number with/without an optional brand prefix.

    prefix_variants("VOE24585907", ("VOE",)) -> ["VOE24585907", "24585907"]
    prefix_variants("24585907", ("VOE",))    -> ["24585907", "VOE24585907"]
    Used for matching only; stored keys are never changed.
    """
    if not norm:
        return []
    out = [norm]
    for p in prefixes:
        if norm.startswith(p) and len(norm) > len(p) + 3:
            out.append(norm[len(p):])
        elif any(c.isdigit() for c in norm):
            out.append(p + norm)
    return out


def clean_text(value: Any) -> str | None:
    """Trim a cell value; empty strings become None."""
    if value is None:
        return None
    text = unicodedata.normalize("NFKC", str(value)).strip()
    return text or None


def row_hash(fields: dict[str, Any]) -> str:
    """Stable SHA-256 of a product's data, used to skip unchanged rows."""
    payload = json.dumps(fields, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
