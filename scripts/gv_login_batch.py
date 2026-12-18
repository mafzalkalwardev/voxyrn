"""Sign in Google Voice profiles one at a time (visible Chrome for challenges)."""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.google_voice import GoogleVoiceBrowser
from src.gv_accounts import load_accounts, mark_session_ready


def main() -> int:
    limit = int(os.getenv("VOXYRN_LOGIN_LIMIT", "2"))
    headless = os.getenv("VOXYRN_LOGIN_HEADLESS", "0").strip() in {"1", "true", "yes"}
    rows = [r for r in load_accounts(include_password=True) if r.get("enabled", True)]
    rows = rows[: max(1, limit)]
    ok = 0
    for row in rows:
        email = row["email"]
        password = row.get("password") or ""
        profile = row["profile_name"]
        print(f"=== login {email} profile={profile} ===", flush=True)
        browser = GoogleVoiceBrowser(profile_name=profile, headless=headless)
        try:
            browser.launch()
            result = browser.ensure_logged_in(email, password, timeout=120)
            print("result", result, flush=True)
            ready = str(result).strip().lower() in {"ready", "ok", "true", "1"}
            if ready:
                mark_session_ready(profile)
                ok += 1
                print("SESSION READY", profile, flush=True)
            else:
                print("NEEDS_MANUAL", email, result, flush=True)
        except Exception as exc:
            print("FAIL", email, type(exc).__name__, exc, flush=True)
        finally:
            try:
                browser.close()
            except Exception:
                pass
    print(f"done ready={ok}/{len(rows)}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
