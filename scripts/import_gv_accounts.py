"""Import pending Google Voice accounts with per-line Chrome profiles + audio routes."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.audio_setup import patch_chrome_mic_prefs
from src.gv_accounts import load_accounts, make_profile_name, save_account
from src.paths import runtime_base

# Distinct Windows virtual pairs available on this host (TTS playback / STT capture).
# Only three fully isolated pairs exist today; extras rotate and must not dial
# concurrently without ALLOW_SHARED_AUDIO_ROUTES=1.
AUDIO_PAIRS = [
    ("CABLE In 16 Ch", "CABLE Output"),
    ("Speakers (VB-Audio Voicemeeter VAIO)", "Voicemeeter Out 1"),
    ("Output (VB-Audio Point)", "Input (VB-Audio Point)"),
]


def main() -> int:
    pending_path = runtime_base() / "data" / ".gv_accounts_pending.json"
    pending = json.loads(pending_path.read_text(encoding="utf-8"))
    emails = [str(row.get("email") or "").strip() for row in pending.get("accounts") or []]
    emails = [e for e in emails if e]
    password = (
        os.getenv("VOXYRN_GV_SHARED_PASSWORD", "").strip()
        or os.getenv("GV_SHARED_PASSWORD", "").strip()
    )
    if not password:
        print("Set VOXYRN_GV_SHARED_PASSWORD in the environment (do not commit it).", file=sys.stderr)
        return 2

    existing = {row["email"].casefold(): row for row in load_accounts(include_password=True)}
    saved_rows = []
    for index, email in enumerate(emails):
        loopback, capture = AUDIO_PAIRS[index % len(AUDIO_PAIRS)]
        profile = make_profile_name(f"gv_{index + 1}", email)
        payload = {
            "email": email,
            "name": f"Line {index + 1}",
            "profile_name": profile,
            "loopback_device": loopback,
            "capture_device": capture,
            "enabled": True,
            "password": password,
        }
        prior = existing.get(email.casefold())
        if prior:
            payload["id"] = prior["id"]
        row = save_account(payload)
        profile_dir = runtime_base() / "chrome_profiles" / row["profile_name"]
        profile_dir.mkdir(parents=True, exist_ok=True)
        patch_chrome_mic_prefs(profile_dir)
        saved_rows.append(row)
        print(
            f"OK {row['name']} {row['email']} profile={row['profile_name']} "
            f"tts={row['loopback_device']} mic={row['capture_device']}"
        )

    # Write parallel_profiles snapshot for the dialer / peer lab
    out = runtime_base() / "data" / "parallel_profiles.json"
    profiles = [
        {
            "profile_name": row["profile_name"],
            "loopback_device": row["loopback_device"],
            "capture_device": row["capture_device"],
            "account_id": row["id"],
            "account_email": row["email"],
        }
        for row in load_accounts()
        if row.get("enabled", True)
    ]
    out.write_text(json.dumps(profiles, indent=2), encoding="utf-8")
    print(f"Wrote {out} ({len(profiles)} slots)")
    print(
        f"Isolated concurrent max without sharing routes: {len(AUDIO_PAIRS)}. "
        "Full 8-way concurrent needs more virtual cables or ALLOW_SHARED_AUDIO_ROUTES=1."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
