from __future__ import annotations

import csv
from datetime import datetime
from pathlib import Path
import threading
from typing import TYPE_CHECKING

from src.paths import runtime_base

if TYPE_CHECKING:
    from src.call_session import CallSession

CALL_LOG_FILE = runtime_base() / "logs" / "call_logs.csv"
CALL_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)

_HEADERS = [
    "timestamp",
    "phone",
    "name",
    "status",
    "outcome",
    "started_at",
    "connected_at",
    "voicemail_detected_at",
    "ended_at",
    "connected_duration_s",
    "total_duration_s",
    "notes",
    "profile",
    "from_number",
]

_LEGACY_HEADERS = {"timestamp", "phone", "name", "status", "notes"}
_PREVIOUS_HEADERS = [
    "timestamp",
    "phone",
    "name",
    "status",
    "outcome",
    "started_at",
    "connected_at",
    "voicemail_detected_at",
    "ended_at",
    "connected_duration_s",
    "total_duration_s",
    "notes",
]
_CALL_LOG_LOCK = threading.RLock()


def _blank_row() -> dict:
    return {key: "" for key in _HEADERS}


def _row_from_values(values: list[str], header: list[str] | None = None) -> dict:
    row = _blank_row()
    names = header or _HEADERS
    for index, key in enumerate(names):
        if key in row and index < len(values):
            row[key] = values[index]
    return row


def ensure_call_log_header(path: Path | None = None) -> None:
    """Upgrade older call_logs.csv files to the current header row."""
    log_path = Path(path) if path else CALL_LOG_FILE
    if not log_path.exists():
        return
    text = log_path.read_text(encoding="utf-8")
    if not text.strip():
        return
    first_line = text.splitlines()[0]
    reader = csv.reader([first_line])
    header = [h.strip() for h in next(reader, [])]
    if header == _HEADERS:
        return

    rows: list[dict] = []
    with log_path.open(newline="", encoding="utf-8") as f:
        raw = list(csv.reader(f))
    if not raw:
        return
    named = bool(header) and header[0] == "timestamp" and "phone" in header
    for values in raw[1:]:
        if not values or not any(v.strip() for v in values):
            continue
        if named and set(header) == _LEGACY_HEADERS and len(values) >= len(_PREVIOUS_HEADERS):
            rows.append(_row_from_values(values, _PREVIOUS_HEADERS))
        elif named:
            rows.append(_row_from_values(values, header))
        elif len(values) >= 5:
            row = _blank_row()
            row.update({
                "timestamp": values[0],
                "phone": values[1],
                "name": values[2],
                "status": values[3],
                "outcome": values[4] if len(values) > 4 else values[3],
                "notes": values[4] if len(values) == 5 else " | ".join(values[4:]),
            })
            if len(values) >= len(_PREVIOUS_HEADERS):
                for index, key in enumerate(_PREVIOUS_HEADERS):
                    row[key] = values[index]
            rows.append(row)
    with log_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=_HEADERS)
        writer.writeheader()
        writer.writerows(rows)


def read_call_logs(limit: int | None = 200, path: Path | None = None) -> list[dict]:
    """Read call logs newest-first with correct columns even for legacy files."""
    log_path = Path(path) if path else CALL_LOG_FILE
    if not log_path.exists():
        return []
    ensure_call_log_header(log_path)
    rows: list[dict] = []
    try:
        with log_path.open(newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            fieldnames = [name.strip() for name in (reader.fieldnames or []) if name]
            if set(fieldnames) >= set(_HEADERS) or fieldnames[:1] == ["timestamp"]:
                for row in reader:
                    rows.append({key: row.get(key, "") or "" for key in _HEADERS})
            else:
                f.seek(0)
                raw = list(csv.reader(f))
                for values in raw[1:]:
                    if values:
                        rows.append(_row_from_values(values))
    except Exception:
        return []
    rows.reverse()
    if limit is not None:
        rows = rows[:limit]
    return rows


def call_log_stats(path: Path | None = None) -> dict:
    rows = read_call_logs(limit=None, path=path)
    total = len(rows)
    connected = 0
    voicemail = 0
    for row in rows:
        notes = (row.get("notes") or "").lower()
        if row.get("voicemail_detected_at") or "voicemail" in notes:
            voicemail += 1
        elif row.get("connected_at"):
            connected += 1
    return {"total": total, "connected": connected, "voicemail": voicemail}


class CallLogger:
    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path else CALL_LOG_FILE
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self._write_header()
        else:
            ensure_call_log_header(self.path)

    def _write_header(self) -> None:
        with open(self.path, mode="w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(_HEADERS)

    def log(
        self,
        phone: str,
        name: str,
        status: str,
        notes: str = "",
        profile: str = "",
        from_number: str = "",
    ) -> None:
        """Simple one-liner log (backward compatible)."""
        row = {
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "phone": phone,
            "name": name,
            "status": status,
            "outcome": status,
            "started_at": "",
            "connected_at": "",
            "voicemail_detected_at": "",
            "ended_at": "",
            "connected_duration_s": "",
            "total_duration_s": "",
            "notes": notes,
            "profile": profile,
            "from_number": from_number,
        }
        self._append(row)

    def log_session(self, session: "CallSession", notes: str = "") -> None:
        """Full structured log from a completed CallSession."""
        d = session.to_log_dict()
        row = {
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "phone": d["phone"],
            "name": d["contact_name"],
            "status": d["state"],
            "outcome": d["outcome"] or d["state"],
            "started_at": d["started_at"],
            "connected_at": d["connected_at"],
            "voicemail_detected_at": d["voicemail_detected_at"],
            "ended_at": d["ended_at"],
            "connected_duration_s": d["connected_duration_s"] or "",
            "total_duration_s": d["total_duration_s"] or "",
            "notes": (d["notes"] + " | " + notes).strip(" |") if notes else d["notes"],
            "profile": d.get("profile_name", ""),
            "from_number": d.get("from_number", ""),
        }
        self._append(row)

    def _append(self, row: dict) -> None:
        with _CALL_LOG_LOCK:
            ensure_call_log_header(self.path)
            with open(self.path, mode="a", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=_HEADERS)
                writer.writerow(row)
