"""One Chrome at a time: dial, listen, and respond with the realtime loop.

Uses dedicated per-line virtual audio (Codex line_audio gate). Prefers Groq when
GROQ_API_KEY is set; otherwise a low-latency local reply agent so the call still
converses without a cloud LLM.

Usage:
  set LIVE_CONVERSE_PHONE=+15555550100
  python scripts/live_converse_all.py              # all enabled gv_* lines
  python scripts/live_converse_all.py gv_1 gv_2    # subset
"""
from __future__ import annotations

import os
import re
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

os.environ.setdefault("VOXYRN_COMPLIANCE_BYPASS", "1")
os.environ.setdefault("VOXYRN_SEQUENTIAL_AUDIO", "1")
os.environ.setdefault("STT_BACKEND", "local")
os.environ.setdefault("STT_LOCAL_MODEL", "tiny")
os.environ.setdefault("STT_MODEL_DIR", "models/whisper")
os.environ.setdefault("TTS_ENGINE", "kokoro")
# Human-feeling turn latency: speak ASAP after connect, end utterance quickly,
# resume listening almost immediately after TTS.
os.environ.setdefault("ANSWERED_SPEAK_DELAY_SECONDS", "0.15")
os.environ.setdefault("LISTEN_AFTER_TTS_DELAY_MS", "40")
os.environ.setdefault("VAD_SILENCE_FRAMES", "14")
os.environ.setdefault("VAD_SPEECH_FRAMES", "2")
os.environ.setdefault("VAD_THRESHOLD", "0.014")
os.environ.setdefault("STREAM_LLM_REPLIES", "1")
os.environ.setdefault("WAIT_FOR_HUMAN_AUDIO", "0")
os.environ.setdefault("HUMAN_AUDIO_TIMEOUT_SECONDS", "3")
os.environ.setdefault("MAX_SILENCE_SECONDS", "10")
os.environ.setdefault("KOKORO_SPEED", "1.05")

from src.call_session import CallSession, CallState
from src.audio_capture import AudioCapture, CallAnswerAudio
from src.audio_setup import verify_caller_capture
from src.compliance import check_before_dial, is_opt_out_text, maybe_override_ai_identity
from src.config import Config
from src.google_voice import GoogleVoiceBrowser
from src.gv_accounts import load_accounts
from src.line_audio import account_route, playback_index
from src.paths import runtime_base
from src.session_audio import restore_console_audio_session


class FastLocalAgent:
    """Low-latency listen/respond without a cloud LLM."""

    def __init__(self, *, agent_name: str, company_name: str, callback_number: str, contact_phone: str):
        self.agent_name = agent_name
        self.company_name = company_name or "our team"
        self.callback_number = callback_number
        self.contact_phone = contact_phone
        self._turns = 0
        self._end = False

    def opening_line(self) -> str:
        return (
            f"Hi, this is {self.agent_name} with {self.company_name}. "
            "Thanks for picking up — is now a quick ok time to talk?"
        )

    def respond_to(self, prospect_text: str) -> str:
        text = (prospect_text or "").strip()
        self._turns += 1
        if is_opt_out_text(text):
            self._end = True
            return "Understood — I will remove you and will not call again. Sorry for the interruption."
        reply = self._draft(text)
        return maybe_override_ai_identity(text, reply, self.company_name)

    def respond_to_streaming(self, prospect_text: str, on_clause):
        reply = self.respond_to(prospect_text)
        if reply:
            on_clause(reply)
        return reply

    def _draft(self, text: str) -> str:
        low = text.lower()
        if any(w in low for w in ("who is this", "who are you", "what company")):
            return f"Sure — {self.agent_name} with {self.company_name}. Happy to keep this short."
        if any(w in low for w in ("busy", "bad time", "later", "call back", "callback")):
            self._end = True
            cb = self.callback_number or "our main number"
            return f"No problem — I will try another time. You can also reach us at {cb}. Thanks."
        if any(w in low for w in ("yes", "yeah", "sure", "ok", "okay", "go ahead", "speaking")):
            return (
                f"Great. I am calling from {self.company_name} about a quick logistics check-in. "
                "Do you handle dispatch or routing on your side?"
            )
        if any(w in low for w in ("no", "not interested", "remove")):
            self._end = True
            return "Understood — thanks for your time. I will close this out. Take care."
        if self._turns >= 4:
            self._end = True
            return "Appreciate the chat — I will leave it there. Have a good one."
        return (
            "Got it. Just to confirm I am hearing you clearly — "
            "are you the right person for outbound loads or should I ask someone else?"
        )

    def should_end_call(self) -> bool:
        return self._end or self._turns >= 5

    def goodbye_line(self) -> str:
        return "Thanks again — goodbye."


def _phone() -> str:
    raw = os.getenv("LIVE_CONVERSE_PHONE", "").strip()
    digits = "".join(ch for ch in raw if ch.isdigit())
    if raw.startswith("+") and len(digits) >= 10:
        return f"+{digits}"
    if len(digits) == 10:
        return f"+1{digits}"
    if len(digits) == 11 and digits.startswith("1"):
        return f"+{digits}"
    raise SystemExit(f"Bad LIVE_CONVERSE_PHONE: {raw!r}")


def _profiles(argv: list[str]) -> list[str]:
    if argv:
        return list(dict.fromkeys(argv))
    return [
        row["profile_name"]
        for row in load_accounts()
        if row.get("enabled", True) and str(row.get("profile_name", "")).lower().startswith("gv_")
    ]


def run_one(
    profile: str, phone: str, cfg: Config, out_root: Path, *,
    prepared_browser: GoogleVoiceBrowser | None = None,
    dial_barrier: threading.Barrier | None = None,
    expected_phrase: str | None = None,
) -> dict:
    from src.conversation_agent import ConversationAgent
    from src.conversation_loop import ConversationLoop
    from src.realtime_tts import RealtimeTTS
    from src.stt import LocalWhisperSTT
    from src.vad import VADConfig

    t0 = time.perf_counter()
    result = {
        "profile": profile,
        "ok": False,
        "completed": False,
        "connected": False,
        "notes": [],
        "transcript": "",
        "bench": {
            "tone_gate": False,
            "login_ok": False,
            "dial_ok": False,
            "connected": False,
            "opening_spoken": False,
            "prospect_heard": False,
            "agent_replied": False,
            "stt_clarity": "n/a",
            "capture_mode": "",
            "capture_device_name": "",
            "listening_frames": 0,
            "listening_peak_rms": 0.0,
            "expected_phrase_heard": False,
            "destination_confirmed": False,
            "tone_peak": None,
            "live_mic_peak": None,
            "gum_label": "",
            "launch_s": None,
            "dial_s": None,
            "connect_s": None,
            "conversation_s": None,
            "verdict": "FAIL",
            "gaps": [],
        },
    }
    route = prepared_browser.line_route if prepared_browser else account_route(profile)
    if route is None:
        raise RuntimeError(f"{profile}: not a numbered Windows GV line")

    allowed, reason = check_before_dial(
        {"phone": phone, "consent_type": os.getenv("LIVE_DIAL_CONSENT_TYPE", "written"), "states": "TX"}
    )
    if not allowed and (prepared_browser or os.getenv("VOXYRN_COMPLIANCE_BYPASS", "").lower() not in {"1", "true", "yes", "on"}):
        result["notes"].append(f"compliance:{reason}")
        return result

    company = cfg.company_name or os.getenv("COMPANY_NAME", "Voxyrn Demo")
    agent_name = cfg.agent_name or os.getenv("AGENT_NAME", "Alex")
    callback = cfg.callback_number or os.getenv("CALLBACK_NUMBER", "+15555550199")

    # GoogleVoiceBrowser.launch() owns the line session lock + tone gate.
    browser = prepared_browser
    try:
        bridge = getattr(browser, "browser_audio", None)
        capture_factory = bridge.capture if bridge is not None else AudioCapture
        capture_hint = (
            f"browser:{profile}" if bridge is not None
            else browser.caller_process_capture() if prepared_browser
            else os.getenv("LIVE_CONVERSE_CAPTURE", "default loopback")
        )

        if cfg.groq_api_key:
            agent = ConversationAgent(
                api_key=cfg.groq_api_key,
                model=cfg.llm_model_realtime,
                agent_name=agent_name,
                company_name=company,
                company_context=cfg.company_context,
                callback_number=callback,
                contact_phone=phone,
                backend=cfg.llm_backend or "groq",
            )
            result["notes"].append("agent=groq")
        else:
            agent = FastLocalAgent(
                agent_name=agent_name,
                company_name=company,
                callback_number=callback,
                contact_phone=phone,
            )
            result["notes"].append("agent=fast_local")

        stt = LocalWhisperSTT(
            model_size=os.getenv("STT_LOCAL_MODEL", "tiny"),
            model_dir=os.getenv("STT_MODEL_DIR", "models/whisper"),
            retry_count=1,
        )

        if browser is None:
            browser = GoogleVoiceBrowser(profile_name=profile, headless=False)
            browser.launch()
        result["notes"].append("tone_gate=passed")
        result["bench"]["tone_gate"] = True
        result["bench"]["launch_s"] = round(time.perf_counter() - t0, 2)
        try:
            from src.line_audio import read_status

            st = read_status(profile)
            result["bench"]["tone_peak"] = bridge.probe_peak if bridge is not None else st.get("tone_peak")
            if bridge is None:
                result["bench"]["gum_label"] = st.get("gum_label") or ""
        except Exception:
            pass
        if not browser.is_logged_in():
            from src.gv_accounts import load_accounts as _load

            account = next(
                (
                    row
                    for row in _load(include_password=True)
                    if row["profile_name"].casefold() == profile.casefold()
                ),
                {},
            )
            email = str(account.get("email") or "")
            password = str(account.get("password") or "")
            if not password:
                raise RuntimeError(f"{profile}: no decryptable Google password — rekey DPAPI first")
            print(f"[{profile}] signing in as {email or '(unknown)'} …", flush=True)
            status = browser.ensure_logged_in(email, password, timeout=180)
            if status != "ready" and not browser.is_logged_in():
                url = ""
                try:
                    url = browser.driver.current_url if browser.driver else ""
                except Exception:
                    pass
                raise RuntimeError(f"{profile}: Google Voice login failed ({status}) url={url}")
        try:
            browser.driver.get("https://voice.google.com/u/0/calls")
            time.sleep(3)
            if not browser.is_logged_in():
                raise RuntimeError(f"{profile}: still not in Voice after login")
        except RuntimeError:
            raise
        except Exception as exc:
            result["notes"].append(f"nav_calls:{exc}")
        result["bench"]["login_ok"] = True

        if bridge is not None:
            loopback_index = 0  # The output callback owns the route.
            result["bench"]["gum_label"] = browser.verify_line_microphone()
        elif prepared_browser:
            import sounddevice as sd
            from src.line_audio import exact_wasapi_device

            loopback_index = exact_wasapi_device(
                sd, route.get("loopback_wasapi_name") or route["loopback_device"], capture=False,
                endpoint_id=route.get("loopback_endpoint_id", ""),
            )
        else:
            loopback_index = playback_index(route["loopback_device"])
        tts = RealtimeTTS(
            device_index=loopback_index,
            pulse_sink=route["loopback_device"],
            engine=os.getenv("TTS_ENGINE", cfg.tts_engine or "kokoro"),
            voice=cfg.tts_voice,
            piper_model_path=cfg.piper_model_path,
            use_cache=True,
            allow_sapi_fallback=True,
            audio_output=bridge.play if bridge is not None else None,
        )
        opening = agent.opening_line()
        if hasattr(tts, "prewarm_line"):
            try:
                tts.prewarm_line(opening)
            except Exception:
                pass

        result["bench"]["capture_device_name"] = (
            profile if bridge is not None else verify_caller_capture(capture_hint, route)
        )
        stt.warm()

        session = CallSession(phone=phone, contact_name=f"converse_{profile}")
        session.transition(CallState.DIALING)
        print(f"[{profile}] dialing {phone} …", flush=True)
        t_dial = time.perf_counter()
        with CallAnswerAudio(capture_hint, capture_factory=capture_factory) as answer_audio:
            if dial_barrier is not None:
                dial_barrier.wait(timeout=45)
            if not browser.dial_number(phone, connect_timeout=60):
                raise RuntimeError(f"dial failed: {_dial_fail_detail(browser, profile)}")
            result["bench"]["dial_ok"] = True
            result["bench"]["dial_s"] = round(time.perf_counter() - t_dial, 2)
            t_conn = time.perf_counter()
            state = browser.detect_call_state(session, timeout=55.0, poll_interval=0.5, answer_audio=answer_audio)
        result["connected"] = state == CallState.CONNECTED
        result["bench"]["connected"] = result["connected"]
        result["bench"]["connect_s"] = round(time.perf_counter() - t_conn, 2)
        result["notes"].append(f"state={state}")
        if state != CallState.CONNECTED:
            raise RuntimeError(f"not connected: {state}")

        try:
            browser.unmute_call_microphone()
        except Exception as exc:
            result["notes"].append(f"unmute:{exc}")

        out_dir = out_root / profile
        if (out_dir / "transcript.txt").exists():
            out_dir = out_dir / datetime.now().strftime("retry_%H%M%S_%f")
        out_dir.mkdir(parents=True, exist_ok=True)
        transcript_path = out_dir / "transcript.txt"
        session.transcript_path = transcript_path

        # Start mic peak monitor after capture is about to run so we do not
        # exclusive-lock the endpoint before STT opens.
        if bridge is None:
            try:
                browser.start_line_monitor()
            except Exception as exc:
                result["notes"].append(f"monitor:{exc}")

        loop = ConversationLoop(
            capture_device_hint=capture_hint,
            capture_factory=capture_factory,
            initial_caller_frames=answer_audio.initial_frames(),
            tts=tts,
            agent=agent,
            stt=stt,
            vad_config=VADConfig(
                speech_threshold=float(os.getenv("VAD_THRESHOLD", "0.012")),
                silence_trigger_frames=int(os.getenv("VAD_SILENCE_FRAMES", "14")),
                speech_trigger_frames=int(os.getenv("VAD_SPEECH_FRAMES", "3")),
                short_utterance_silence_frames=14,
            ),
            transcript_path=transcript_path,
            recording_path=out_dir / "call.wav",
            diagnostics_path=out_dir / "diagnostics.json",
            answered_speak_delay=float(os.getenv("ANSWERED_SPEAK_DELAY_SECONDS", "0.25")),
            wait_for_human_audio=os.getenv("WAIT_FOR_HUMAN_AUDIO", "1").lower() in {"1", "true", "yes"},
            human_audio_timeout=float(os.getenv("HUMAN_AUDIO_TIMEOUT_SECONDS", "6")),
            listen_after_tts_delay_ms=int(os.getenv("LISTEN_AFTER_TTS_DELAY_MS", "80")),
            stream_llm_replies=True,
            use_thinking_fillers=False,
            max_silence_seconds=float(os.getenv("MAX_SILENCE_SECONDS", "12")),
            silence_does_not_end_call=True,
            voicemail_detect_seconds=8.0,
        )

        max_s = float(os.getenv("LIVE_CONVERSE_MAX_S", "90"))
        stop_monitor = threading.Event()

        def _watch() -> None:
            deadline = time.time() + max_s
            while time.time() < deadline and not stop_monitor.is_set():
                try:
                    if not browser.is_call_active():
                        loop.stop()
                        break
                except Exception:
                    pass
                time.sleep(0.4)
            loop.stop()

        watcher = threading.Thread(target=_watch, daemon=True)
        watcher.start()
        print(f"[{profile}] conversation live (max {max_s:.0f}s) — speak on the phone", flush=True)
        t_loop = time.perf_counter()
        try:
            loop.run(session, opening_line=opening)
        finally:
            stop_monitor.set()
            watcher.join(timeout=5)
            diagnostics = loop.diagnostics_snapshot()
            for key in (
                "capture_mode", "capture_device_name", "listening_frames", "listening_peak_rms",
                "opening_pcm_s", "opening_to_first_stt_s", "first_stt_to_reply_pcm_s",
            ):
                result["bench"][key] = diagnostics[key]
            result["bench"]["live_mic_peak"] = bridge.output_peak if bridge is not None else browser.stop_line_monitor()
        result["bench"]["conversation_s"] = round(time.perf_counter() - t_loop, 2)

        transcript = ""
        if transcript_path.is_file():
            transcript = transcript_path.read_text(encoding="utf-8", errors="ignore")
            result["transcript"] = transcript[-2000:]
        expected = expected_phrase if expected_phrase is not None else os.getenv("LIVE_CONVERSE_EXPECTED_PHRASE", "")
        result["bench"].update(_transcript_evidence(transcript, expected))
        result["bench"]["opening_spoken"] = result["bench"]["opening_pcm_s"] is not None
        result["bench"]["agent_replied"] &= result["bench"]["first_stt_to_reply_pcm_s"] is not None
        try:
            from src.line_audio import read_status

            st = read_status(profile)
            if bridge is None:
                result["bench"]["gum_label"] = st.get("gum_label") or result["bench"]["gum_label"]
        except Exception:
            pass
        result["completed"] = session.state != CallState.FAILED
        result["bench"]["ending_state"] = session.state.value
        result["bench"]["voicemail_beep_heard"] = session.voicemail_beep_heard
        result["notes"].append("conversation_finished")
    except Exception as exc:
        result["notes"].append(f"{type(exc).__name__}: {exc}")
        print(f"[{profile}] FAIL {type(exc).__name__}: {exc}", flush=True)
        try:
            if browser and browser.driver:
                browser.driver.save_screenshot(str(out_root / f"{profile}_fail.png"))
        except Exception:
            pass
    finally:
        if dial_barrier is not None and not result["bench"]["dial_ok"]:
            dial_barrier.abort()
        try:
            if browser:
                browser.hangup_call()
        except Exception:
            pass
        try:
            if browser:
                browser.close()
        except Exception:
            pass
        bench = result["bench"]
        if (
            bench["expected_phrase_heard"] and bench["agent_replied"] and sys.stdin.isatty()
            and dial_barrier is None and os.getenv("LIVE_CONVERSE_CONFIRM_DESTINATION") == "1"
        ):
            try:
                bench["destination_confirmed"] = input(
                    f"{profile}: Did the phone hear the opening and a clear reply to the test phrase? [y/N] "
                ).strip().casefold() in {"y", "yes"}
            except EOFError:
                pass
        _score_bench(result)
    return result


def _transcript_evidence(transcript: str, expected_phrase: str) -> dict:
    def normalize(text: str) -> str:
        return " ".join(re.findall(r"[^\W_]+", text.casefold()))

    opening_written = False
    candidate_heard = reply_written = echo_heard = phrase_heard = False
    expected = normalize(expected_phrase)
    agent_lines: list[str] = []
    for line in transcript.splitlines():
        match = re.fullmatch(r"\[\d{2}:\d{2}:\d{2}\] (Tony|Alex|Prospect):\s*(.+)", line.strip())
        if not match:
            continue
        speaker, text = match.groups()
        text = normalize(text)
        if speaker != "Prospect":
            if candidate_heard:
                reply_written = True
            agent_lines.append(text)
            opening_written = True
        elif opening_written and text:
            if len(text) >= 12 and any(text in agent_line for agent_line in agent_lines):
                echo_heard = True
                continue
            candidate_heard = True
            if not phrase_heard and len(expected.split()) >= 3 and f" {expected} " in f" {text} ":
                phrase_heard = True
                # The reply must come after the confirmed phone utterance.
                reply_written = False
    return {
        "opening_spoken": opening_written,
        "prospect_heard": candidate_heard,
        "agent_replied": reply_written,
        "expected_phrase_heard": phrase_heard,
        "stt_clarity": "confirmed_phrase" if phrase_heard else "unverified" if candidate_heard
                      else "echo" if echo_heard else "n/a",
    }


def _dial_fail_detail(browser, profile: str) -> str:
    bits: list[str] = []
    try:
        from src.line_audio import read_status

        st = read_status(profile)
        err = str(st.get("error") or "").strip()
        if err:
            bits.append(err)
        gum = str(st.get("gum_label") or "").strip()
        if gum:
            bits.append(f"gum={gum}")
    except Exception:
        pass
    try:
        driver = browser.driver
        if driver is not None:
            mic_err = str(driver.execute_script("return window.__voxyrnLastMicError || '';") or "").strip()
            if mic_err:
                bits.append(f"gUM={mic_err}")
            body = (driver.find_element("tag name", "body").text or "")
            low = body.lower()
            if "working microphone" in low:
                bits.append("gv_working_microphone_popup")
            elif "no microphone" in low or "microphone is not" in low:
                bits.append("gv_microphone_blocked")
    except Exception as exc:
        bits.append(f"page:{type(exc).__name__}")
    joined = "; ".join(bits) or "no_outbound_surface"
    low = joined.lower()
    if "0 audioinput" in low or "notfounderror" in low:
        joined += "; chrome_0_mic"
    return joined


def _score_bench(result: dict) -> None:
    bench = result.setdefault("bench", {})
    gaps = list(bench.get("gaps") or [])
    notes = " ".join(str(n) for n in (result.get("notes") or [])).lower()
    if (
        "0 audioinput" in notes
        or "working microphone" in notes
        or "chrome_0_mic" in notes
        or "gv_working_microphone" in notes
        or "notfounderror" in notes
    ):
        gaps.append("chrome_0_mic_or_gv_blocked")
    if "login" in notes and not bench.get("login_ok"):
        gaps.append("login")
    if "caller audio capture is unavailable before dialing" in notes or "caller capture" in notes:
        gaps.append("caller_capture_preflight")
    elif bench.get("tone_gate") and not bench.get("dial_ok"):
        gaps.append("dial")
    if result.get("connected") and not bench.get("opening_spoken"):
        gaps.append("no_opening_pcm")
    peak = bench.get("live_mic_peak")
    if result.get("connected") and (peak is None or float(peak or 0) < 0.05):
        gaps.append("mic_peak_low")
    if result.get("connected") and bench.get("opening_spoken") and not bench.get("prospect_heard"):
        gaps.append("no_far_end_stt")
    if result.get("connected") and not bench.get("capture_mode"):
        gaps.append("caller_capture_unavailable")
    if bench.get("stt_clarity") == "echo":
        gaps.append("stt_echo_of_agent")
    if bench.get("prospect_heard") and not bench.get("agent_replied"):
        gaps.append("heard_but_no_reply")
    if bench.get("prospect_heard") and not bench.get("expected_phrase_heard"):
        gaps.append("far_end_phrase_unverified")
    if result.get("connected") and not bench.get("destination_confirmed"):
        gaps.append("destination_audio_unconfirmed")
    if bench.get("crossed_audio"):
        gaps.append("other_test_phrase_heard")
    bench["gaps"] = list(dict.fromkeys(gaps))
    if bench.get("crossed_audio"):
        bench["verdict"] = "CROSSTALK"
    elif not result.get("completed") or not result.get("connected"):
        bench["verdict"] = "FAIL"
    elif bench.get("ending_state") == CallState.VOICEMAIL.value:
        bench["verdict"] = "VOICEMAIL"
    elif not bench.get("opening_spoken"):
        bench["verdict"] = "CONNECTED_NO_OPENING"
    elif not bench.get("prospect_heard"):
        bench["verdict"] = "CONNECTED_NO_RESPONSE"
    elif bench.get("prospect_heard") and not bench.get("agent_replied"):
        bench["verdict"] = "HEARD_NO_REPLY"
    elif not bench.get("expected_phrase_heard"):
        bench["verdict"] = "RESPONDED_UNCLEAR"
    elif not bench.get("destination_confirmed"):
        bench["verdict"] = "REPLIED_UNVERIFIED"
    else:
        bench["verdict"] = "PASSED_CLEAR"
    result["ok"] = bench["verdict"] == "PASSED_CLEAR"


def main(argv: list[str]) -> int:
    import json
    import subprocess

    phone = _phone()
    one_shot = False
    if argv and argv[0] == "--one":
        one_shot = True
        argv = argv[1:]
    profiles = _profiles(argv)
    if not profiles:
        print("No gv_* profiles enabled")
        return 1

    from src.line_audio import acquire_line_session

    try:
        with acquire_line_session():
            restored = restore_console_audio_session()
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"restore={restored}", flush=True)
    if not restored:
        return 1
    cfg = Config()

    # Optional: isolate each Chrome in a fresh Python process. Prefer in-process
    # on this host so one tscon→console session covers every profile (RDP
    # reconnect mid-subprocess batch drops Chrome back to 0 audio devices).
    use_subprocess = os.getenv("VOXYRN_CONVERSE_SUBPROCESS", "").strip().lower() in {
        "1", "true", "yes", "on",
    }
    if (
        use_subprocess
        and not one_shot
        and len(profiles) > 1
        and os.getenv("VOXYRN_SEQUENTIAL_AUDIO", "").strip().lower()
        in {"1", "true", "yes", "on"}
    ):
        out_root = runtime_base() / "logs" / "live_converse" / datetime.now().strftime("%Y%m%d_%H%M%S")
        out_root.mkdir(parents=True, exist_ok=True)
        os.environ["LIVE_CONVERSE_OUT_ROOT"] = str(out_root)
        print(f"phone={phone} profiles={profiles} out={out_root} mode=subprocess", flush=True)
        results = []
        py = sys.executable
        script = str(Path(__file__).resolve())
        for i, profile in enumerate(profiles, 1):
            print(f"\n=== [{i}/{len(profiles)}] {profile} (subprocess) ===", flush=True)
            env = os.environ.copy()
            env["LIVE_CONVERSE_OUT_ROOT"] = str(out_root)
            proc = subprocess.run(
                [py, script, "--one", profile],
                cwd=str(ROOT),
                env=env,
            )
            part = out_root / f"{profile}_result.json"
            if part.is_file():
                try:
                    results.append(json.loads(part.read_text(encoding="utf-8")))
                except json.JSONDecodeError:
                    results.append({"profile": profile, "ok": False, "notes": ["bad_result_json"]})
            else:
                results.append({
                    "profile": profile,
                    "ok": False,
                    "connected": False,
                    "notes": [f"subprocess_exit={proc.returncode}"],
                    "transcript": "",
                })
            time.sleep(3.0)
        summary = {"phone": phone, "results": results, "ok": sum(1 for r in results if r.get("ok"))}
        path = out_root / "summary.json"
        path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
        print(json.dumps(summary, indent=2))
        print("summary", path)
        return 0 if summary["ok"] == len(results) else 1

    out_env = os.getenv("LIVE_CONVERSE_OUT_ROOT", "").strip()
    out_root = Path(out_env) if out_env else (
        runtime_base() / "logs" / "live_converse" / datetime.now().strftime("%Y%m%d_%H%M%S")
    )
    out_root.mkdir(parents=True, exist_ok=True)
    print(f"phone={phone} profiles={profiles} out={out_root}", flush=True)
    if not cfg.groq_api_key:
        print("NOTE: GROQ_API_KEY unset — using FastLocalAgent (still listens + responds).", flush=True)

    results = []
    for i, profile in enumerate(profiles, 1):
        print(f"\n=== [{i}/{len(profiles)}] {profile} ===", flush=True)
        result = run_one(profile, phone, cfg, out_root)
        results.append(result)
        (out_root / f"{profile}_result.json").write_text(
            json.dumps(result, indent=2), encoding="utf-8"
        )
        # run_one closes its own driver. The profile may belong to another run.
        time.sleep(2.0)

    summary = {"phone": phone, "results": results, "ok": sum(1 for r in results if r["ok"])}
    path = out_root / "summary.json"
    path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))
    print("summary", path)
    return 0 if summary["ok"] == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
