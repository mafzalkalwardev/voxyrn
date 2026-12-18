"""Smoke-test N concurrent Chrome GV sessions with distinct profiles/routes."""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.google_voice import GoogleVoiceBrowser
from src.gv_accounts import load_accounts, session_marker_path
from src.parallel_dialer import build_parallel_slots
from src.paths import runtime_base


def main() -> int:
    n = int(os.getenv("VOXYRN_SMOKE_SLOTS", "3"))
    rows = [r for r in load_accounts() if r.get("enabled", True)][:n]
    profiles = [
        {
            "profile_name": r["profile_name"],
            "loopback_device": r["loopback_device"],
            "capture_device": r["capture_device"],
            "account_id": r["id"],
            "account_email": r["email"],
        }
        for r in rows
    ]
    slots = build_parallel_slots(
        requested=n,
        max_concurrent_dials=n,
        force_requested_slots=True,
        primary_profile=profiles[0]["profile_name"],
        primary_loopback=profiles[0]["loopback_device"],
        primary_capture=profiles[0]["capture_device"],
        parallel_profiles=profiles,
        allow_shared_audio_routes=False,
    )
    results: dict[str, str] = {}
    lock = threading.Lock()

    def worker(slot):
        status = "fail"
        browser = GoogleVoiceBrowser(profile_name=slot.profile_name, headless=True)
        try:
            browser.launch()
            logged = browser.is_logged_in()
            marker = session_marker_path(slot.profile_name).exists()
            status = "ok" if logged or marker else "not_logged_in"
            with lock:
                results[slot.profile_name] = status
                print(slot.profile_name, status, slot.loopback_device, "→", slot.capture_device, flush=True)
        except Exception as exc:
            with lock:
                results[slot.profile_name] = f"error:{type(exc).__name__}"
                print(slot.profile_name, results[slot.profile_name], flush=True)
        finally:
            browser.close()

    threads = [threading.Thread(target=worker, args=(slot,), daemon=True) for slot in slots]
    for t in threads:
        t.start()
        time.sleep(1.5)
    for t in threads:
        t.join(timeout=120)

    report = {
        "slots": [s.__dict__ for s in slots],
        "results": results,
        "ok": all(v == "ok" for v in results.values()) and len(results) == len(slots),
    }
    out = runtime_base() / "logs" / "concurrent_smoke.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
