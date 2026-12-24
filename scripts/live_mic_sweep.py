"""Probe numbered Google Voice profiles without calling, or run an explicit safe test."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import ExitStack
from pathlib import Path
import re
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.line_audio import (
    account_route,
    acquire_line_session,
    check_tone,
    configure_mixer,
    measure_tone,
    playback_index,
    read_status,
    set_profile_microphone,
    verify_distinct_mic_routes,
)


def test_phone(profile: str, phone: str) -> int:
    from src.audio_capture import CallAnswerAudio
    from src.audio_setup import verify_caller_capture
    from src.call_session import CallSession, CallState
    from src.config import Config
    from src.google_voice import GoogleVoiceBrowser
    from src.realtime_tts import save_tts_wav
    from src.voice_playback import play_wav_to_device

    route = account_route(profile)
    if route is None:
        raise RuntimeError("Numbered Google Voice profiles require Windows")
    answer = input(f"Call {phone} from {profile} and play a short audio test? Type YES: ")
    if answer.strip() != "YES":
        return 1

    cfg = Config()
    with tempfile.TemporaryDirectory(prefix="voxyrn-line-test-") as tmp:
        phrase = Path(tmp) / "line-test.wav"
        save_tts_wav(
            "This is the Voxyrn audio test. If you can hear this clearly, the microphone route is working.",
            phrase, engine=cfg.tts_engine, voice=cfg.tts_voice, piper_model_path=cfg.piper_model_path,
        )
        browser = GoogleVoiceBrowser(profile_name=profile)
        dialed = False
        try:
            browser.launch()
            if not browser.is_logged_in():
                raise RuntimeError(f"{profile}: sign in to Google Voice before placing the test call")
            session = CallSession(phone=phone, contact_name="Audio test")
            session.transition(CallState.DIALING)
            verify_caller_capture("default", route)
            with CallAnswerAudio("default") as answer_audio:
                dialed = browser.dial_number(phone)
                if not dialed:
                    raise RuntimeError(f"{profile}: Google Voice did not start the test call")
                state = browser.detect_call_state(session, timeout=30, poll_interval=0.5, answer_audio=answer_audio)
                if state != CallState.CONNECTED:
                    raise RuntimeError(f"{profile}: the test phone did not connect")
            browser.start_line_monitor()
            browser.unmute_call_microphone()
            play_wav_to_device(phrase, playback_index(route["loopback_device"]))
        finally:
            try:
                if dialed:
                    browser.hangup_call()
            finally:
                browser.close()

    peak = read_status(profile).get("live_mic_peak", 0)
    print(f"{profile}: connected-call microphone peak {peak:.4f}. Confirm audibility on the test phone.")
    return int(peak < 0.05)


def check_crosstalk(route: dict, routes: list[dict]) -> None:
    for other in routes:
        if other is route:
            continue
        peak = measure_tone(
            route.get("loopback_wasapi_name") or route["loopback_device"],
            other["capture_device"], endpoint_id=route.get("loopback_endpoint_id", ""),
        )
        print(f"{route['profile_name']} to {other['profile_name']}: crosstalk {peak:.4f}", flush=True)
        if peak >= 0.005:
            raise RuntimeError("Crosstalk exceeded the limit")


def check_concurrent_microphones(profiles: list[str], *, headless: bool) -> None:
    from src.google_voice import GoogleVoiceBrowser
    from src.gv_accounts import load_accounts
    from src.session_audio import current_session_name

    accounts = {row["profile_name"]: row for row in load_accounts() if row["enabled"]}
    if len(profiles) < 2 or any(profile not in accounts for profile in profiles):
        raise RuntimeError("Select at least two distinct enabled Chrome profiles")
    routes = [accounts[profile] for profile in profiles]
    verify_distinct_mic_routes(routes)
    if current_session_name().lower() != "console":
        raise RuntimeError("Concurrent microphone checks need the interactive Windows console")

    browsers = []
    with acquire_line_session(), ExitStack() as sessions:
        for route in routes:
            configure_mixer(route)
            check_tone(route)
        for route in routes:
            browser = GoogleVoiceBrowser(
                profile_name=route["profile_name"], headless=headless, prefer_default_microphone=False,
            )
            sessions.callback(browser.close)
            set_profile_microphone(route, browser.profile_dir, use_windows_default=False)
            browser.line_route = route
            # The coordinator holds the Windows audio lease for the whole no-call test.
            browser._launch_browser()
            mic = browser.verify_line_microphone(keep_open=True)
            print(f"{route['profile_name']}: explicitly opened {mic}", flush=True)
            browsers.append(browser)
        for route in routes:
            check_tone(route)
            check_crosstalk(route, routes)
        for browser, route in zip(browsers, routes):
            active = browser.driver.execute_script(
                "const track = window.__voxyrnMicProbe?.getAudioTracks()[0];"
                "return Boolean(track && track.readyState === 'live' && track.enabled && !track.muted);"
            )
            if not active:
                raise RuntimeError(f"{route['profile_name']}: the held microphone went inactive")
    print(f"{len(routes)} distinct Chrome microphone tracks stayed open together. No calls placed.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profiles", nargs="+", help="Numbered profiles, for example gv_1 gv_2 gv_3")
    parser.add_argument("--chrome", action="store_true", help="Also open Chrome and verify its actual microphone")
    parser.add_argument("--concurrent-mics", action="store_true", help="Hold distinct Chrome microphones open together without dialing")
    parser.add_argument("--headless", action="store_true", help="Run the Chrome check without a visible window")
    parser.add_argument("--attempts", type=int, default=1, help="Number of full passes over the selected profiles")
    parser.add_argument("--isolation", action="store_true", help="Check each selected playback against every other selected microphone")
    parser.add_argument("--phone", help="Run the interactive safe-call test against this authorized number")
    args = parser.parse_args()
    if args.attempts < 1:
        parser.error("--attempts must be at least 1")
    if args.headless and not (args.chrome or args.concurrent_mics):
        parser.error("--headless requires --chrome or --concurrent-mics")
    if args.concurrent_mics:
        if args.chrome or args.isolation or args.phone or args.attempts != 1:
            parser.error("--concurrent-mics does its own Chrome and isolation checks")
        try:
            check_concurrent_microphones(list(dict.fromkeys(args.profiles)), headless=args.headless)
        except Exception as exc:
            print(str(exc), file=sys.stderr, flush=True)
            return 1
        return 0
    if args.chrome and args.isolation:
        parser.error("Run the isolation test before opening Chrome")
    if args.phone:
        if len(args.profiles) != 1 or args.chrome or args.isolation or args.attempts != 1:
            parser.error("--phone takes exactly one profile and uses its own Chrome session")
        if not re.fullmatch(r"\+[1-9]\d{6,14}", args.phone):
            parser.error("--phone requires an E.164 destination such as +15555550100")
        try:
            return test_phone(args.profiles[0], args.phone)
        except (EOFError, RuntimeError) as exc:
            print(str(exc), file=sys.stderr)
            return 1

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

    passes = Counter()
    if args.isolation:
        if failed or len(routes) < 2:
            print("Isolation requires at least two valid profile routes.", file=sys.stderr)
            return 1
        try:
            verify_distinct_mic_routes(routes)
        except RuntimeError as exc:
            print(str(exc), file=sys.stderr, flush=True)
            return 1
    for attempt in range(1, args.attempts + 1):
        for route in routes:
            profile = route["profile_name"]
            report = f"{profile} [{attempt}/{args.attempts}]"
            try:
                if args.chrome:
                    from src.google_voice import GoogleVoiceBrowser

                    browser = GoogleVoiceBrowser(profile_name=profile, headless=args.headless)
                    try:
                        browser.launch()
                        mic = browser.verify_line_microphone()
                        peak = read_status(profile)["tone_peak"]
                        print(f"{report}: Chrome microphone {mic}; tone peak {peak:.4f}", flush=True)
                    finally:
                        browser.close()
                else:
                    with acquire_line_session():
                        configure_mixer(route)
                        peak = check_tone(route)
                        print(f"{report}: tone peak {peak:.4f}", flush=True)
                        if args.isolation:
                            check_crosstalk(route, routes)
            except Exception as exc:
                message = str(exc).split("Stacktrace:", 1)[0].strip()
                print(f"{report}: {message}", file=sys.stderr, flush=True)
                failed = True
            else:
                passes[profile] += 1
    if args.attempts > 1:
        for profile in dict.fromkeys(args.profiles):
            print(f"{profile}: {passes[profile]}/{args.attempts} passed", flush=True)
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
