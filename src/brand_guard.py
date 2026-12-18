"""Warn when campaign/script text names a brand that is not COMPANY_NAME."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from src.paths import runtime_base

# Bundled defaults live in config/watched_brands.json (operators may overlay under runtime data/).
_FALLBACK_BRANDS = (
    "AT&T",
    "Verizon",
    "Comcast",
    "Xfinity",
    "T-Mobile",
    "FedEx",
    "UPS",
    "Amazon",
    "Google",
    "Microsoft",
)


def _bundled_brands_path() -> Path:
    return Path(__file__).resolve().parents[1] / "config" / "watched_brands.json"


def watched_brands() -> list[str]:
    raw = os.getenv("VOXYRN_WATCHED_BRANDS", "").strip()
    if raw:
        return [part.strip() for part in raw.split(",") if part.strip()]
    for path in (runtime_base() / "data" / "watched_brands.json", _bundled_brands_path()):
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, list):
            return [str(item).strip() for item in data if str(item).strip()]
        if isinstance(data, dict) and isinstance(data.get("brands"), list):
            return [str(item).strip() for item in data["brands"] if str(item).strip()]
    return list(_FALLBACK_BRANDS)


def brand_impersonation_warnings(text: str, company_name: str = "") -> list[str]:
    """Return warning strings when script text names another well-known brand."""
    body = text or ""
    if not body.strip():
        return []
    company = (company_name or os.getenv("COMPANY_NAME", "")).strip()
    company_lower = company.lower()
    warnings: list[str] = []
    for brand in watched_brands():
        if not brand:
            continue
        if company_lower and brand.lower() in company_lower:
            continue
        if re.search(rf"\b{re.escape(brand)}\b", body, flags=re.IGNORECASE):
            warnings.append(
                f"Script mentions '{brand}' but COMPANY_NAME is "
                f"'{company or '(empty)'}'. The agent must only represent the configured caller."
            )
    return warnings
