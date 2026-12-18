"""TCPA / FCC-oriented pre-dial gates, openings, opt-out, and recording rules.

This module is operational support for operators who must obtain and honor
consent themselves. It is not legal advice.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, time, timezone
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

from src.paths import runtime_base

_LOCK = threading.Lock()

CONSENT_RANK = {
    "none": 0,
    "existing_business": 1,
    "express": 2,
    "written": 3,
}

OPT_OUT_PHRASES = (
    "stop",
    "stop calling",
    "stop calling me",
    "remove me",
    "take me off",
    "don't call",
    "dont call",
    "do not call",
    "don't call me",
    "dont call me",
    "don't keep calling",
    "dont keep calling",
    "never call",
    "take me off your list",
    "remove me from your list",
)

_DEFAULT_OPENING = (
    "Hi, this is an automated AI assistant calling on behalf of {company}. "
    "{recording_notice}"
    "You can say stop anytime to be removed from our list. "
    "If you need us later, the callback number is {callback}."
)

_AI_QUESTION_RE = re.compile(
    r"\b(are you (a |an )?(real )?person|are you (a |an )?(robot|ai|bot|human)|"
    r"am i talking to (a |an )?(real )?person|is this (a |an )?(robot|ai|bot)|"
    r"are you human)\b",
    re.IGNORECASE,
)


def _digits(phone: str) -> str:
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits


def compliance_dir() -> Path:
    return runtime_base() / "data" / "compliance"


def _bundled_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "data" / "compliance"


def _load_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def db_path() -> Path:
    return runtime_base() / "data" / "compliance.sqlite3"


def _connect() -> sqlite3.Connection:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS national_dnc (
            phone TEXT PRIMARY KEY,
            source TEXT,
            imported_at TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS compliance_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            phone TEXT,
            name TEXT,
            reason TEXT,
            campaign TEXT,
            created_at TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS compliance_meta (
            key TEXT PRIMARY KEY,
            value TEXT
        )
        """
    )
    conn.commit()
    return conn


def require_consent_level() -> str:
    raw = os.getenv("REQUIRE_CONSENT", "written").strip().lower() or "written"
    return raw if raw in CONSENT_RANK else "written"


def min_days_between_attempts() -> int:
    try:
        return max(0, int(os.getenv("MIN_DAYS_BETWEEN_ATTEMPTS", "7")))
    except ValueError:
        return 7


def max_attempts() -> int:
    try:
        return max(1, int(os.getenv("MAX_ATTEMPTS", "3")))
    except ValueError:
        return 3


def recording_mode() -> str:
    mode = os.getenv("RECORDING_MODE", "announce").strip().lower() or "announce"
    if mode not in {"off", "announce", "all_party_states_off"}:
        return "announce"
    return mode


def opening_template() -> str:
    override = os.getenv("COMPLIANCE_OPENING_TEMPLATE", "").strip()
    if override:
        return override
    path = compliance_dir() / "opening_template.txt"
    if path.is_file():
        try:
            return path.read_text(encoding="utf-8").strip()
        except OSError:
            pass
    return _DEFAULT_OPENING


def validate_opening_template(template: str, *, recording_on: bool = False) -> list[str]:
    text = template or ""
    errors: list[str] = []
    if "{company}" not in text:
        errors.append("Opening must include {company}")
    lower = text.lower()
    if "ai" not in lower and "automated" not in lower and "artificial" not in lower:
        errors.append("Opening must disclose that this is an automated/AI call")
    if "stop" not in lower and "do not call" not in lower and "opt out" not in lower:
        errors.append("Opening must include an opt-out phrase such as say stop")
    if recording_on and "record" not in lower:
        errors.append("Opening must mention recording when recording is enabled")
    return errors


def save_opening_template(template: str) -> None:
    recording_on = recording_mode() != "off"
    errors = validate_opening_template(template, recording_on=recording_on)
    if errors:
        raise ValueError("; ".join(errors))
    path = compliance_dir()
    path.mkdir(parents=True, exist_ok=True)
    (path / "opening_template.txt").write_text(template.strip() + "\n", encoding="utf-8")


def build_mandatory_opening(
    *,
    company_name: str,
    callback_number: str,
    recording: bool | None = None,
) -> str:
    company = (company_name or os.getenv("COMPANY_NAME", "")).strip() or "our company"
    callback = (callback_number or os.getenv("CALLBACK_NUMBER", "")).strip() or "the number on file"
    rec = recording_mode() != "off" if recording is None else bool(recording)
    notice = "This call may be recorded. " if rec else ""
    template = opening_template()
    errors = validate_opening_template(template, recording_on=rec)
    if errors:
        template = _DEFAULT_OPENING
    return (
        template.replace("{company}", company)
        .replace("{callback}", callback)
        .replace("{recording_notice}", notice)
        .strip()
    )


def is_opt_out_text(text: str) -> bool:
    lower = re.sub(r"\s+", " ", (text or "").lower()).strip()
    if not lower:
        return False
    # Ignore compliance echo that quotes the instruction.
    if any(
        phrase in lower
        for phrase in (
            "say stop",
            "say do not call",
            "if you want me to stop",
            "if you would like me to stop",
        )
    ):
        return False
    for phrase in OPT_OUT_PHRASES:
        if phrase == "stop":
            if re.search(r"(^|\b)stop(\b|$)", lower) and "nonstop" not in lower:
                return True
            continue
        if phrase in lower:
            return True
    return False


def honest_ai_disclosure(company_name: str = "") -> str:
    company = (company_name or os.getenv("COMPANY_NAME", "")).strip() or "our company"
    return f"I am an AI assistant calling on behalf of {company}."


def maybe_override_ai_identity(prospect_text: str, reply: str, company_name: str = "") -> str:
    if not _AI_QUESTION_RE.search(prospect_text or ""):
        return reply
    disclosure = honest_ai_disclosure(company_name)
    body = (reply or "").strip()
    if "ai assistant" in body.lower() or "artificial intelligence" in body.lower():
        return body
    if not body:
        return disclosure
    return f"{disclosure} {body}"


def detect_ai_identity_question(text: str) -> bool:
    return bool(_AI_QUESTION_RE.search(text or ""))


def area_code_timezone(phone: str) -> Optional[str]:
    data = _load_json(_bundled_dir() / "area_code_timezones.json", {})
    if not isinstance(data, dict):
        return None
    digits = _digits(phone)
    if len(digits) < 3:
        return None
    return str(data.get(digits[:3]) or "") or None


def state_from_contact(contact: dict) -> str:
    raw = str(contact.get("states") or contact.get("state") or "").strip().upper()
    if len(raw) == 2:
        return raw
    match = re.search(r"\b([A-Z]{2})\b", raw)
    return match.group(1) if match else ""


def calling_window_for(contact: dict) -> tuple[int, int, list[str]]:
    """Return (start_hour, end_hour, timezone_names) never wider than 8–21."""
    cfg = _load_json(_bundled_dir() / "calling_windows.json", {})
    start = int(cfg.get("default_start_hour", 8))
    end = int(cfg.get("default_end_hour", 21))
    start = max(8, min(start, 21))
    end = max(start, min(end, 21))
    state = state_from_contact(contact)
    overrides = cfg.get("state_overrides") if isinstance(cfg, dict) else {}
    if state and isinstance(overrides, dict) and state in overrides:
        row = overrides[state] or {}
        start = max(start, int(row.get("start_hour", start)))
        end = min(end, int(row.get("end_hour", end)))
        if end <= start:
            end = min(21, start + 1)
    zones: list[str] = []
    tz = area_code_timezone(str(contact.get("phone") or ""))
    if tz:
        zones.append(tz)
    if not zones:
        # Most restrictive across common US zones when unknown.
        zones = [
            "America/New_York",
            "America/Chicago",
            "America/Denver",
            "America/Los_Angeles",
            "America/Phoenix",
        ]
    return start, end, zones


def within_calling_hours(contact: dict, now: Optional[datetime] = None) -> tuple[bool, str]:
    stamp = now or datetime.now(timezone.utc)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    start_h, end_h, zones = calling_window_for(contact)
    cfg = _load_json(_bundled_dir() / "calling_windows.json", {})
    holidays = {str(item) for item in (cfg.get("holidays") or [])}
    known = area_code_timezone(str(contact.get("phone") or "")) is not None
    # Known TZ: that zone only. Unknown: every candidate zone must be inside (restrictive).
    check_zones = zones[:1] if known else zones
    failures: list[str] = []
    for zone_name in check_zones:
        try:
            local = stamp.astimezone(ZoneInfo(zone_name))
        except Exception:
            failures.append(f"{zone_name}: invalid")
            continue
        if local.date().isoformat() in holidays:
            failures.append(f"{zone_name}: holiday")
            continue
        if not (time(start_h, 0) <= local.time() < time(end_h, 0)):
            failures.append(f"{zone_name}: {local.strftime('%H:%M')}")
    if failures:
        if known:
            return False, "outside calling hours (" + ", ".join(failures) + ")"
        return False, "outside calling hours (timezone unresolved; restrictive window)"
    return True, "ok"


def consent_ok(contact: dict, required: str | None = None) -> tuple[bool, str]:
    need = required or require_consent_level()
    raw = str(contact.get("consent_type") or contact.get("consent") or "none").strip().lower()
    if raw not in CONSENT_RANK:
        raw = "none"
    if CONSENT_RANK[raw] < CONSENT_RANK.get(need, 3):
        return False, f"consent {raw} below required {need}"
    return True, "ok"


def national_dnc_imported_at() -> Optional[str]:
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT value FROM compliance_meta WHERE key = 'national_dnc_imported_at'"
            ).fetchone()
            return str(row["value"]) if row else None
        finally:
            conn.close()


def national_dnc_contains(phone: str) -> bool:
    digits = _digits(phone)
    if not digits:
        return False
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT 1 FROM national_dnc WHERE phone = ?", (digits,)
            ).fetchone()
            return row is not None
        finally:
            conn.close()


def import_national_dnc(text: str, *, source: str = "upload") -> int:
    """Import plain numbers or CSV; returns count stored."""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    phones: set[str] = set()
    for line in (text or "").splitlines():
        piece = line.strip()
        if not piece or piece.lower().startswith("phone"):
            continue
        if "," in piece:
            piece = piece.split(",", 1)[0]
        digits = _digits(piece)
        if len(digits) == 10:
            phones.add(digits)
    with _LOCK:
        conn = _connect()
        try:
            for phone in phones:
                conn.execute(
                    "INSERT OR REPLACE INTO national_dnc(phone, source, imported_at) VALUES (?, ?, ?)",
                    (phone, source, now),
                )
            conn.execute(
                "INSERT OR REPLACE INTO compliance_meta(key, value) VALUES ('national_dnc_imported_at', ?)",
                (now,),
            )
            conn.commit()
        finally:
            conn.close()
    return len(phones)


def log_block(contact: dict, reason: str, campaign: str = "") -> None:
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO compliance_log(phone, name, reason, campaign, created_at) VALUES (?, ?, ?, ?, ?)",
                (
                    str(contact.get("phone") or ""),
                    str(contact.get("name") or ""),
                    reason,
                    campaign,
                    datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                ),
            )
            conn.commit()
        finally:
            conn.close()


def recent_compliance_blocks(limit: int = 100) -> list[dict]:
    with _LOCK:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT phone, name, reason, campaign, created_at FROM compliance_log "
                "ORDER BY id DESC LIMIT ?",
                (max(1, min(limit, 500)),),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()


def _internal_dnc(phone: str) -> bool:
    digits = _digits(phone)
    if not digits:
        return False
    try:
        from src.lead_crm import is_dnc

        if is_dnc(phone):
            return True
    except Exception:
        pass
    try:
        from src.call_intelligence import get_memory

        mem = get_memory(phone) or {}
        if mem.get("dnc") or mem.get("blocked"):
            return True
    except Exception:
        pass
    return False


def _recently_called(contact: dict) -> tuple[bool, str]:
    phone = str(contact.get("phone") or "")
    try:
        from src.call_intelligence import get_memory

        mem = get_memory(phone) or {}
    except Exception:
        mem = {}
    attempts = int(mem.get("call_count") or contact.get("attempt_count") or 0)
    if attempts >= max_attempts():
        return True, f"max attempts ({attempts}>={max_attempts()})"
    last = str(mem.get("last_called_at") or contact.get("last_called_at") or "").strip()
    if not last:
        return False, "ok"
    try:
        if last.endswith("Z"):
            last_dt = datetime.fromisoformat(last.replace("Z", "+00:00"))
        else:
            last_dt = datetime.fromisoformat(last)
        if last_dt.tzinfo is None:
            last_dt = last_dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return False, "ok"
    days = (datetime.now(timezone.utc) - last_dt).days
    if days < min_days_between_attempts():
        return True, f"called {days}d ago (min {min_days_between_attempts()}d)"
    return False, "ok"


def mark_opt_out(phone: str, *, source: str = "live_call") -> None:
    digits = _digits(phone)
    try:
        from src.lead_crm import import_csv, is_dnc, list_leads, update_lead

        if not is_dnc(phone):
            # Ensure a CRM row exists, then mark DNC.
            existing = [row for row in list_leads(include_all=True) if _digits(row.get("phone", "")) == digits]
            if not existing:
                import_csv(f"phone,name\n{phone},Opt-out\n", owner="compliance", list_name="dnc")
                existing = [row for row in list_leads(include_all=True) if _digits(row.get("phone", "")) == digits]
            if existing:
                update_lead(
                    existing[0]["id"],
                    actor="compliance",
                    is_admin=True,
                    status="dnc",
                    notes=f"opt-out via {source}",
                    follow_up="",
                )
    except Exception:
        pass
    try:
        from src.call_intelligence import record_call

        record_call(
            phone=phone,
            contact_name="",
            outcome="ENDED",
            connected=True,
            interested="DNC",
            session_notes=f"opt-out via {source}",
            lead={"interested": "DNC", "post_call_summary": f"opt-out via {source}"},
        )
    except Exception:
        pass
    with _LOCK:
        conn = _connect()
        try:
            now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            conn.execute(
                "INSERT OR REPLACE INTO national_dnc(phone, source, imported_at) VALUES (?, ?, ?)",
                (digits, f"opt-out:{source}", now),
            )
            conn.commit()
        finally:
            conn.close()


def should_record(contact: dict) -> bool:
    mode = recording_mode()
    if mode == "off":
        return False
    if mode == "announce":
        return True
    # all_party_states_off
    state = state_from_contact(contact)
    data = _load_json(_bundled_dir() / "all_party_consent_states.json", {})
    states = {str(item).upper() for item in (data.get("states") or [])}
    if state and state in states:
        return False
    return True


@dataclass
class DialDecision:
    allowed: bool
    reason: str


def check_before_dial(
    contact: dict,
    campaign: Optional[dict] = None,
    now: Optional[datetime] = None,
) -> tuple[bool, str]:
    """Single pre-dial gate used by every outbound path."""
    campaign = campaign or {}
    phone = str(contact.get("phone") or "")
    if not _digits(phone):
        reason = "missing phone"
        log_block(contact, reason, str(campaign.get("name") or ""))
        return False, reason

    required = str(campaign.get("require_consent") or require_consent_level())
    ok, reason = consent_ok(contact, required)
    if not ok:
        log_block(contact, reason, str(campaign.get("name") or ""))
        return False, reason

    if _internal_dnc(phone) or national_dnc_contains(phone):
        reason = "on DNC list"
        log_block(contact, reason, str(campaign.get("name") or ""))
        return False, reason

    ok, reason = within_calling_hours(contact, now=now)
    if not ok:
        log_block(contact, reason, str(campaign.get("name") or ""))
        return False, reason

    recent, reason = _recently_called(contact)
    if recent:
        log_block(contact, reason, str(campaign.get("name") or ""))
        return False, reason

    return True, "ok"


def filter_contacts(
    contacts: list[dict],
    campaign: Optional[dict] = None,
    now: Optional[datetime] = None,
) -> tuple[list[dict], list[dict]]:
    """Return (allowed, blocked) where blocked rows include a compliance_reason."""
    allowed: list[dict] = []
    blocked: list[dict] = []
    for contact in contacts:
        ok, reason = check_before_dial(contact, campaign=campaign, now=now)
        if ok:
            allowed.append(contact)
        else:
            row = dict(contact)
            row["compliance_reason"] = reason
            blocked.append(row)
    return allowed, blocked


def skip_counts(blocked: list[dict]) -> dict[str, int]:
    counts = {"no consent": 0, "DNC": 0, "hours": 0, "attempts": 0, "other": 0}
    for row in blocked:
        reason = str(row.get("compliance_reason") or "").lower()
        if "consent" in reason:
            counts["no consent"] += 1
        elif "dnc" in reason:
            counts["DNC"] += 1
        elif "hours" in reason or "holiday" in reason:
            counts["hours"] += 1
        elif "attempt" in reason or "called" in reason:
            counts["attempts"] += 1
        else:
            counts["other"] += 1
    return counts


def acknowledgement_path() -> Path:
    return runtime_base() / "data" / "compliance_acknowledgement.json"


def compliance_acknowledged() -> bool:
    path = acknowledgement_path()
    if not path.is_file():
        return False
    data = _load_json(path, {})
    return bool(data.get("acknowledged_at") and data.get("username"))


def record_acknowledgement(username: str) -> dict:
    path = acknowledgement_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "username": username,
        "acknowledged_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "text": (
            "I understand that I am responsible for obtaining and documenting legally "
            "sufficient consent, honoring the National Do Not Call Registry and internal "
            "DNC lists, and complying with TCPA/FCC artificial-voice rules for this system."
        ),
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


def dnc_list_stale(max_days: int = 31) -> bool:
    stamp = national_dnc_imported_at()
    if not stamp:
        return True
    try:
        imported = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return True
    return (datetime.now(timezone.utc) - imported).days > max_days
