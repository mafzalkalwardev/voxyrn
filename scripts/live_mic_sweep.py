"""Probe numbered Google Voice profiles without calling, or run an explicit safe test."""
from __future__ import annotations

import argparse
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.line_audio import (
    account_route,
    acquire_line_session,
    check_tone,
    configure_mixer,
    measure_tone,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profiles", nargs="+", help="Numbered profiles, for example gv_1 gv_2 gv_3")
    parser.add_argument("--chrome", action="store_true", help="Also open Chrome and verify its actual microphone")
    parser.add_argument("--isolation", action="store_true", help="Check each selected playback against every other selected microphone")
    parser.add_argument("--phone", help="Run the interactive safe-call test against this authorized number")
    args = parser.parse_args()
    if args.chrome and args.isolation:
        parser.error("Run the isolation test before opening Chrome")
    if args.phone:
        if len(args.profiles) != 1 or args.chrome or args.isolation:
            parser.error("--phone takes exactly one profile and uses its own Chrome session")
        return subprocess.call([
            sys.executable, "-m", "src.main", "--profile", args.profiles[0],
            "--safe-test", args.phone, "--no-headless",
        ], cwd=ROOT)

    routes = []
    failed = False
    for profile in dict.fromkeys(args.profiles):
        try:
            route = account_route(profile)
            if route is None:
                raise RuntimeError("Numbered Google Voice profiles require Windows")
            routes.append(route)
        except RuntimeError as exc:
            print(f"{profile}: {exc}", file=sys.stderr)
            failed = True

    for route in routes:
        profile = route["profile_name"]
        try:
            if args.chrome:
                from src.google_voice import GoogleVoiceBrowser
                from src.line_audio import read_status

                browser = GoogleVoiceBrowser(profile_name=profile)
                try:
                    browser.launch()
                    print(f"{profile}: Chrome microphone {browser.verify_line_microphone()}")
                    print(f"{profile}: tone peak {read_status(profile)['tone_peak']:.4f}")
                finally:
                    browser.close()
            else:
                with acquire_line_session():
                    configure_mixer(route)
                    peak = check_tone(route)
                    print(f"{profile}: tone peak {peak:.4f}")
                    if args.isolation:
                        for other in routes:
                            if other is route:
                                continue
                            leak = measure_tone(
                                route.get("loopback_wasapi_name") or route["loopback_device"], other["capture_device"],
                                endpoint_id=route.get("loopback_endpoint_id", ""),
                            )
                            print(f"{profile} to {other['profile_name']}: crosstalk {leak:.4f}")
                            if leak >= 0.005:
                                failed = True
        except Exception as exc:
            print(f"{profile}: {exc}", file=sys.stderr)
            failed = True
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
