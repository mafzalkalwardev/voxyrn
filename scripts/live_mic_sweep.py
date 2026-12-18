"""Probe numbered Google Voice profiles without calling, or run an explicit safe test."""
from __future__ import annotations

import argparse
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
)


def test_phone(profile: str, phone: str) -> int:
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
            dialed = browser.dial_number(phone)
            if not dialed:
                raise RuntimeError(f"{profile}: Google Voice did not start the test call")
            if browser.detect_call_state(session, timeout=30, poll_interval=0.5) != CallState.CONNECTED:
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

    for route in routes:
        profile = route["profile_name"]
        try:
            if args.chrome:
                from src.google_voice import GoogleVoiceBrowser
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
