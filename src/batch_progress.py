"""Persist batch dial progress so reruns skip already-completed contacts."""

from __future__ import annotations

import json
import logging
import threading
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.paths import runtime_base

logger = logging.getLogger("GoogleVoiceAgent")

BASE_DIR = runtime_base()
PROGRESS_FILE = BASE_DIR / "logs" / "batch_progress.json"
_PROGRESS_LOCK = threading.RLock()
LINE_STATUS = BASE_DIR / "logs" / "line_progress.json"


@contextmanager
def live_batch_lock():
    """One live contact batch per installation, released by the OS after a crash."""
    PROGRESS_FILE.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(PROGRESS_FILE.with_suffix(".lock.sqlite3"), timeout=0)
    try:
        try:
            db.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:
            raise RuntimeError("Cannot lock batch progress. Check for another live batch.") from exc
        yield
    finally:
        db.close()


def _atomic_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(path)


def publish_lines(rows):
    _atomic_json(LINE_STATUS, {"updated": datetime.now(timezone.utc).isoformat(), "lines": rows})


def read_lines():
    try:
        return json.loads(LINE_STATUS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"lines": []}


def unique_contacts(contacts):
    from src.contacts import normalize_phone

    unique = {}
    for contact in contacts:
        phone = normalize_phone(contact["phone"])
        if phone:
            unique.setdefault(phone, contact)
    return list(unique.values())


def contacts_fingerprint(contacts_path: Path) -> str:
    path = contacts_path.resolve()
    if not path.exists():
        return str(path)
    stat = path.stat()
    return f"{path}|{stat.st_size}|{int(stat.st_mtime)}"


def _load_raw() -> dict[str, Any]:
    if not PROGRESS_FILE.exists():
        return {}
    try:
        return json.loads(PROGRESS_FILE.read_text(encoding="utf-8"))
    except Exception as exc:
        raise RuntimeError("Cannot read batch progress safely") from exc


def _save_raw(data: dict[str, Any]) -> None:
    PROGRESS_FILE.parent.mkdir(parents=True, exist_ok=True)
    _atomic_json(PROGRESS_FILE, data)


def get_completed_phones(fingerprint: str) -> set[str]:
    with _PROGRESS_LOCK:
        data = _load_raw()
        entry = data.get("batches", {}).get(fingerprint, {})
        phones = entry.get("completed_phones", [])
        return {str(p) for p in phones}


def mark_dialing(fingerprint: str, phone: str) -> None:
    with _PROGRESS_LOCK:
        data = _load_raw()
        entry = data.setdefault("batches", {}).setdefault(fingerprint, {})
        review = entry.setdefault("in_flight", [])
        if phone in review:
            raise RuntimeError("An earlier call to this contact needs review")
        review.append(phone)
        _save_raw(data)


def mark_completed(fingerprint: str, phone: str, index: int) -> None:
    with _PROGRESS_LOCK:
        data = _load_raw()
        batches = data.setdefault("batches", {})
        entry = batches.setdefault(fingerprint, {"completed_phones": [], "last_index": 0})
        phones: list[str] = entry.setdefault("completed_phones", [])
        if phone in entry.get("in_flight", []):
            entry["in_flight"].remove(phone)
        if phone not in phones:
            phones.append(phone)
        entry["last_index"] = max(int(entry.get("last_index", 0)), int(index))
        entry["contacts_file"] = fingerprint
        _save_raw(data)


def filter_contacts(contacts: list[dict], fingerprint: str, *, resume: bool) -> list[dict]:
    with _PROGRESS_LOCK:
        entry = _load_raw().get("batches", {}).get(fingerprint, {})
        done = set(entry.get("completed_phones", [])) if resume else set()
        review = entry.get("in_flight", [])
        if review:
            logger.warning("Holding %d interrupted call(s) for review in batch_progress.json", len(review))
        done.update(review)
    if not done:
        return contacts
    remaining = [c for c in contacts if c.get("phone") not in done]
    skipped = len(contacts) - len(remaining)
    if skipped:
        logger.info(
            "Resuming batch: skipping %d contact(s) already completed or awaiting review for this list",
            skipped,
        )
    return remaining


def reset_progress(fingerprint: str | None = None) -> None:
    with _PROGRESS_LOCK:
        data = _load_raw()
        if fingerprint is None:
            data.pop("batches", None)
        else:
            batches = data.get("batches", {})
            batches.pop(fingerprint, None)
        _save_raw(data)
