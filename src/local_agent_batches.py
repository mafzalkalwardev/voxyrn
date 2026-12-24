"""Plans and saved results for browser-only agent batches."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
from uuid import uuid4

from src.contacts import load_contacts
from src.paths import runtime_base


def runs_dir() -> Path:
    return runtime_base() / "logs" / "local_agent_batches"


def run_dir(run_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{32}", run_id):
        raise ValueError("Invalid local run ID")
    return runs_dir() / run_id


def write_json(path: Path, value: object) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2), encoding="utf-8")
    temporary.replace(path)


def create_batch(source: Path, profiles: list[str], limit: int, owner: str) -> dict:
    assignments = {profile: [] for profile in profiles}
    seen = set()
    for index, contact in enumerate(load_contacts(source), start=1):
        number = re.sub(r"\D", "", contact["phone"])
        if not 7 <= len(number) <= 15 or number in seen:
            continue
        profile = profiles[len(seen) % len(profiles)]
        assignments[profile].append({"id": f"contact_{index}", "index": index, "last4": number[-4:]})
        seen.add(number)
        if len(seen) >= limit:
            break
    if not seen:
        raise ValueError("The workbook has no usable phone numbers")
    manifest = {
        "id": uuid4().hex, "created_at": datetime.now(timezone.utc).isoformat(),
        "owner": owner, "file": source.name, "status": "queued", "assignments": assignments,
    }
    directory = run_dir(manifest["id"])
    directory.mkdir(parents=True)
    write_json(directory / "manifest.json", manifest)
    return manifest


def read_batch(run_id: str) -> dict:
    return json.loads((run_dir(run_id) / "manifest.json").read_text(encoding="utf-8"))


def update_status(manifest: dict, status: str) -> None:
    manifest["status"] = status
    write_json(run_dir(manifest["id"]) / "manifest.json", manifest)
