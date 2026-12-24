"""Preflight two isolated Windows Chrome lines and optionally dial both together."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime
import json
from pathlib import Path
import re
import sys
import threading
import time

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.live_converse_all import _score_bench, _transcript_evidence, run_one
from scripts.live_mic_sweep import check_crosstalk
from src.audio_capture import AudioCapture
from src.browser_audio import check_browser_audio
from src.config import Config
from src.google_voice import GoogleVoiceBrowser
from src.gv_accounts import load_accounts
from src.line_audio import (
    acquire_line_session, check_tone, configure_mixer, set_profile_microphone,
    verify_distinct_mic_routes,
)
from src.paths import runtime_base
from src.session_audio import current_session_name


def check_independent_caller_audio(browsers: list[GoogleVoiceBrowser]) -> None:
    hints = [browser.caller_process_capture() for browser in browsers]
    if len(set(hints)) != len(browsers):
        raise RuntimeError("The Chrome profiles share a browser process")
    # The browser outputs these through its normal speakers. Process loopback must
    # recover only its own tone even if both browsers use one Windows render endpoint.
    frequencies = (600, 900)
    with ExitStack() as stack:
        captures = [AudioCapture(hint) for hint in hints]
        for capture in captures:
            capture.start()
            stack.callback(capture.stop)
        for capture in captures:
            if not capture.wait_ready(timeout=8):
                raise RuntimeError(f"Could not start isolated caller capture: {capture.last_error}")
        for browser, frequency in zip(browsers, frequencies):
            result = browser.driver.execute_async_script("""
                const done = arguments[arguments.length - 1];
                (async () => {
                    const ctx = new AudioContext();
                    await ctx.resume();
                    const osc = ctx.createOscillator();
                    const gain = ctx.createGain();
                    osc.frequency.value = arguments[0];
                    gain.gain.value = 0.25;
                    osc.connect(gain).connect(ctx.destination);
                    osc.onended = () => ctx.close();
                    osc.start();
                    osc.stop(ctx.currentTime + 1.5);
                    done({ok: true});
                })().catch(error => done({error: String(error)}));
            """, frequency)
            if not result.get("ok"):
                raise RuntimeError(f"Chrome could not play the caller-route probe: {result.get('error')}")

        peaks = np.zeros((2, 2))
        timebase = np.arange(captures[0].frame_size) / 16000
        basis = np.exp(-2j * np.pi * np.outer(frequencies, timebase))
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            for i, capture in enumerate(captures):
                frame = capture.read(timeout=0.025)
                if frame is not None:
                    peaks[i] = np.maximum(peaks[i], 2 * np.abs(basis @ frame) / len(frame))
        print("Caller audio peaks by Chrome and tone:", np.round(peaks, 4).tolist(), flush=True)
        if min(peaks[0, 0], peaks[1, 1]) < 0.05 or max(peaks[0, 1], peaks[1, 0]) >= 0.005:
            raise RuntimeError("Caller audio did not reach its own Chrome capture in isolation")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--line", action="append", nargs=3, metavar=("PROFILE", "PHONE", "TEST_PHRASE"), required=True)
    parser.add_argument("--route-file", type=Path, help="Temporary endpoint assignments for the selected pilot profiles")
    parser.add_argument("--browser-audio", action="store_true", help="Use independent Chrome virtual microphones and caller streams in RDP")
    parser.add_argument("--dial", action="store_true", help="Dial the two authorized numbers after both audio paths pass")
    args = parser.parse_args()
    if args.browser_audio and args.route_file is not None:
        parser.error("Browser audio uses a virtual route inside each Chrome profile")
    if len(args.line) != 2 or any(not re.fullmatch(r"\+[1-9]\d{6,14}", line[1]) for line in args.line):
        parser.error("Use exactly two --line entries with E.164 destinations")
    if any(len({line[column].casefold() for line in args.line}) != 2 for column in (0, 1, 2)):
        parser.error("Choose distinct Chrome profiles, destinations and test phrases")
    if any(len(re.findall(r"\w+", line[2])) < 3 for line in args.line):
        parser.error("Each test phrase must contain at least three words")

    accounts = {row["profile_name"]: row for row in load_accounts() if row["enabled"]}
    if any(profile not in accounts for profile, _, _ in args.line):
        parser.error("Both profiles must be enabled in Google Voice account settings")
    routes = [accounts[profile] for profile, _, _ in args.line]
    try:
        if args.route_file is not None:
            overrides = json.loads(args.route_file.read_text(encoding="utf-8"))
            fields = ("loopback_device", "loopback_wasapi_name", "loopback_endpoint_id", "capture_device")
            if not isinstance(overrides, dict) or set(overrides) != {route["profile_name"] for route in routes}:
                raise RuntimeError("The pilot route file must cover exactly the two selected profiles")
            for i, route in enumerate(routes):
                override = overrides[route["profile_name"]]
                if not isinstance(override, dict) or set(override) != set(fields) or any(
                    not isinstance(override[field], str) or not override[field].strip() for field in fields
                ):
                    raise RuntimeError(f"{route['profile_name']}: route file needs the exact playback name, ID and microphone")
                routes[i] = dict(route, **override, voicemeeter_strip=None, voicemeeter_bus="")
        if not args.browser_audio:
            verify_distinct_mic_routes(routes)
            if current_session_name().lower() != "console":
                raise RuntimeError("The Windows endpoint pilot needs the console to open both virtual microphones")
        with acquire_line_session(), ExitStack() as sessions:
            if not args.browser_audio:
                for route in routes:
                    configure_mixer(route)
                    check_tone(route)
            browsers = []
            for route in routes:
                if not args.browser_audio:
                    check_crosstalk(route, routes)
                browser = GoogleVoiceBrowser(
                    route["profile_name"], headless=True, prefer_default_microphone=False,
                    use_browser_audio=args.browser_audio,
                )
                sessions.callback(browser.close)
                if not args.browser_audio:
                    set_profile_microphone(route, browser.profile_dir, use_windows_default=False)
                browser.line_route = route
                browser._launch_browser()
                if not browser.is_logged_in():
                    raise RuntimeError(f"Sign in to Google Voice on {route['profile_name']} before testing")
                browser.verify_line_microphone()
                browsers.append(browser)
            if args.browser_audio:
                peaks = check_browser_audio([browser.browser_audio for browser in browsers])
                for i, browser in enumerate(browsers):
                    browser.browser_audio.probe_peak = peaks[i][i]
                print(f"Independent browser WebRTC tone peaks: {peaks}", flush=True)
            else:
                check_independent_caller_audio(browsers)
            if not args.dial:
                print("Both Chrome microphone and caller-audio routes passed. No calls placed.")
                return 0

            output = runtime_base() / "logs" / "live_converse" / datetime.now().strftime("pilot_%Y%m%d_%H%M%S")
            output.mkdir(parents=True, exist_ok=False)
            barrier = threading.Barrier(2)
            config = Config()

            def dial(line, browser):
                profile, phone, phrase = line
                try:
                    return run_one(profile, phone, config, output, prepared_browser=browser,
                                   dial_barrier=barrier, expected_phrase=phrase)
                finally:
                    barrier.abort()

            with ThreadPoolExecutor(max_workers=2) as workers:
                results = list(workers.map(dial, args.line, browsers))
            for i, row in enumerate(results):
                bench = row["bench"]
                other_phrase = args.line[1 - i][2]
                bench["crossed_audio"] = _transcript_evidence(row["transcript"], other_phrase)["expected_phrase_heard"]
                if sys.stdin.isatty() and bench["expected_phrase_heard"] and bench["agent_replied"]:
                    try:
                        bench["destination_confirmed"] = input(
                            f"{row['profile']}: did the phone hear its own greeting and reply? [y/N] "
                        ).strip().casefold() in {"y", "yes"}
                    except EOFError:
                        pass
                _score_bench(row)
            report = output / "summary.json"
            report.write_text(json.dumps(results, indent=2), encoding="utf-8")
            print(f"Two-profile pilot results saved to {report}")
            return int(not all(row["ok"] for row in results))
    except (RuntimeError, OSError, ValueError) as exc:
        print(f"Pilot stopped: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
