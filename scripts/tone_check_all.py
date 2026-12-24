"""Tone-gate every enabled gv_* line; print peaks."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.gv_accounts import load_accounts
from src.line_audio import account_route, check_tone, configure_mixer


def main() -> int:
    profiles = [a["profile_name"] for a in load_accounts() if a.get("enabled") and str(a["profile_name"]).startswith("gv_")]
    if len(sys.argv) > 1:
        profiles = sys.argv[1:]
    out = ROOT / "logs" / "tone_check_all.log"
    lines = []
    for profile in profiles:
        try:
            route = account_route(profile)
            assert route is not None
            configure_mixer(route)
            peak = check_tone(route)
            msg = f"{profile} OK peak={peak:.4f} play={route.get('loopback_wasapi_name') or route['loopback_device']} mic={route['capture_device']}"
        except Exception as exc:
            msg = f"{profile} FAIL {type(exc).__name__}: {exc}"
        print(msg, flush=True)
        lines.append(msg)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
