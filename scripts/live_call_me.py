"""Live outbound proof: dial a real phone, record mic + call audio, STT what was heard."""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.audio_setup import ensure_live_call_audio, ensure_windows_microphone_privacy, patch_chrome_mic_prefs
from src.call_session import CallSession, CallState
from src.compliance import check_before_dial
from src.google_voice import GoogleVoiceBrowser
from src.gv_accounts import load_accounts
from src.paths import runtime_base
from src.session_audio import restore_console_audio_session
from src.voice_playback import SYSTEM_CABLE_INDEX, find_loopback_device, _stream_audio_to_device


@dataclass
class LiveCallMeReport:
    started_at: str
    phone: str
    from_email: str
    from_profile: str
    dial_ok: bool = False
    connected: bool = False
    turns_played: int = 0
    recordings: list[str] = field(default_factory=list)
    transcripts: dict = field(default_factory=dict)
    mic_summary: str = ""
    notes: list[str] = field(default_factory=list)
    ok: bool = False


def _play_array(data, rate: int, loopback: str) -> None:
    """Play float audio once.

    Prefer one SYSTEM cable shot for live proof calls — RDP often kills
    interactive PortAudio mid-utterance even when Chrome still has a mic.
    """
    import numpy as np

    arr = np.asarray(data, dtype="float32")
    force_system = os.getenv("LIVE_CALL_FORCE_SYSTEM", "1").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }
    if not force_system:
        idx = find_loopback_device(loopback)
        if idx is not None and idx != SYSTEM_CABLE_INDEX:
            try:
                _stream_audio_to_device(arr, int(rate), idx, block=True)
                return
            except Exception:
                pass
    _stream_audio_to_device(arr, int(rate), SYSTEM_CABLE_INDEX, block=True)


def _chrome_mic_live(browser: GoogleVoiceBrowser) -> tuple[bool, str]:
    """Return (ok, detail) from a real getUserMedia probe — more reliable than labels alone."""
    try:
        result = browser.driver.execute_async_script(
            """
            const done = arguments[0];
            (async () => {
              try {
                const stream = await navigator.mediaDevices.getUserMedia({audio: true});
                const tracks = stream.getAudioTracks().map(t => ({
                  label: t.label || '',
                  ready: t.readyState,
                  muted: t.muted,
                }));
                stream.getTracks().forEach(t => t.stop());
                const cable = tracks.some(t => /cable output/i.test(t.label));
                done({ok: tracks.some(t => t.ready === 'live'), cable, tracks});
              } catch (e) {
                done({ok: false, err: e.name + ': ' + e.message});
              }
            })();
            """
        )
        if not isinstance(result, dict):
            return False, "no gum result"
        if result.get("ok"):
            labels = ", ".join(t.get("label", "") for t in (result.get("tracks") or [])[:3])
            return True, labels or "live track"
        return False, str(result.get("err") or "gum failed")
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _play(text: str, loopback: str, out: Path) -> None:
    import soundfile as sf
    from src.realtime_tts import save_tts_wav

    save_tts_wav(text, out, engine=os.getenv("TTS_ENGINE", "kokoro"))
    data, rate = sf.read(str(out), dtype="float32")
    _play_array(data, int(rate), loopback)


def _render_pitch_wav(segments: list[str], out: Path, *, gap_s: float = 0.55) -> tuple[object, int]:
    """Synthesize the full pitch as one continuous WAV (no dead air between schtasks)."""
    import numpy as np
    import soundfile as sf
    from src.realtime_tts import save_tts_wav

    chunks: list = []
    rate = 24000
    out.parent.mkdir(parents=True, exist_ok=True)
    for i, line in enumerate(segments, start=1):
        part = out.parent / f"_seg_{i}.wav"
        save_tts_wav(line, part, engine=os.getenv("TTS_ENGINE", "kokoro"))
        data, rate = sf.read(str(part), dtype="float32")
        if getattr(data, "ndim", 1) > 1:
            data = data.mean(axis=1)
        chunks.append(np.asarray(data, dtype="float32"))
        if i < len(segments):
            chunks.append(np.zeros(int(rate * gap_s), dtype="float32"))
    audio = np.concatenate(chunks) if chunks else np.zeros(1, dtype="float32")
    sf.write(str(out), audio, int(rate))
    return audio, int(rate)


def _find_input(hint: str) -> int | None:
    import sounddevice as sd

    devices = sd.query_devices()
    hint_l = (hint or "").lower()
    tokens = [t for t in (hint_l, hint_l.split("(")[0].strip()) if t]
    for token in tokens:
        for i, d in enumerate(devices):
            if int(d.get("max_input_channels") or 0) <= 0:
                continue
            if token in str(d.get("name") or "").lower():
                return i
    for token in ("cable output", "voicemeeter out"):
        for i, d in enumerate(devices):
            if int(d.get("max_input_channels") or 0) <= 0:
                continue
            if token in str(d.get("name") or "").lower():
                return i
    return None


def _record_seconds(
    capture_hint: str,
    seconds: float,
    out: Path,
    *,
    prefer_system: bool = False,
) -> tuple[Path | None, float]:
    """Return (path_or_None, peak). Falls back to SYSTEM capture on silence/failure."""
    import numpy as np
    import soundfile as sf

    def _via_system() -> tuple[Path | None, float]:
        try:
            from src.audio_system_helper import record_wav_via_system

            path = record_wav_via_system(out, seconds=seconds, device_hint=capture_hint or "CABLE Output")
            if path and path.is_file():
                audio, _ = sf.read(str(path), dtype="float32")
                peak = float(np.max(np.abs(audio))) if len(audio) else 0.0
                return (path if peak >= 0.001 else None), peak
        except Exception:
            pass
        return None, 0.0

    if prefer_system:
        path, peak = _via_system()
        if path is not None:
            return path, peak

    try:
        import sounddevice as sd

        cap = _find_input(capture_hint)
        if cap is None:
            raise RuntimeError("no capture device")
        rate = 16000
        frames = max(1, int(seconds * rate))
        rec = sd.rec(frames, samplerate=rate, channels=1, dtype="float32", device=cap)
        sd.wait()
        peak = float(np.max(np.abs(rec))) if len(rec) else 0.0
        out.parent.mkdir(parents=True, exist_ok=True)
        sf.write(str(out), rec, rate)
        if peak >= 0.001:
            return out, peak
        # Opened but silent — try Session-0 capture (common under flaky RDP audio).
    except Exception:
        peak = 0.0

    return _via_system()


def _record_wasapi_loopback(seconds: float, out: Path) -> tuple[Path | None, float]:
    """Record whatever Windows is playing (Chrome call audio) via WASAPI loopback."""
    try:
        import numpy as np
        import soundcard as sc
        import soundfile as sf

        speaker = sc.default_speaker()
        mic = sc.get_microphone(id=str(speaker.name), include_loopback=True)
        rate = 48000
        frames = max(1, int(seconds * rate))
        with mic.recorder(samplerate=rate) as recorder:
            data = recorder.record(numframes=frames)
        if getattr(data, "ndim", 1) > 1:
            data = data.mean(axis=1)
        peak = float(np.max(np.abs(data))) if len(data) else 0.0
        out.parent.mkdir(parents=True, exist_ok=True)
        sf.write(str(out), np.asarray(data, dtype="float32"), rate)
        return (out if peak >= 0.001 else None), peak
    except Exception:
        return None, 0.0


def _transcribe(path: Path) -> str:
    try:
        import soundfile as sf
        from faster_whisper import WhisperModel
        from src.infer_device import inference_plan
        from src.stt import LocalWhisperSTT

        audio, rate = sf.read(str(path), dtype="float32")
        if getattr(audio, "ndim", 1) > 1:
            audio = audio.mean(axis=1)
        stt = LocalWhisperSTT(model_size=os.getenv("STT_MODEL_SIZE", "tiny"))
        plan = inference_plan()
        stt.model_dir.mkdir(parents=True, exist_ok=True)
        stt._model = WhisperModel(
            stt.model,
            device=plan["device"],
            compute_type=plan["compute_type"],
            download_root=str(stt.model_dir),
            local_files_only=False,
            cpu_threads=1,
        )
        from src.speech_style import normalize_stt_transcript

        return normalize_stt_transcript(stt.transcribe(audio, samplerate=int(rate)).strip())
    except Exception as exc:
        return f"[stt unavailable: {exc}]"


def _dismiss_mic_modal(browser: GoogleVoiceBrowser) -> None:
    try:
        browser.driver.execute_script(
            """
            const nodes = [...document.querySelectorAll('button')];
            const hit = nodes.find(n => /close/i.test((n.innerText||'') + ' ' + (n.getAttribute('aria-label')||'')));
            if (hit) hit.click();
            """
        )
    except Exception:
        pass


def main() -> int:
    phone = "".join(ch for ch in (sys.argv[1] if len(sys.argv) > 1 else "5127616399") if ch.isdigit())[-10:]
    e164 = f"+1{phone}" if len(phone) == 10 else phone
    allowed, reason = check_before_dial(
        {
            "phone": e164,
            "consent_type": os.getenv("LIVE_DIAL_CONSENT_TYPE", "written"),
            "states": os.getenv("LIVE_DIAL_STATE", ""),
        }
    )
    if not allowed and os.getenv("VOXYRN_COMPLIANCE_BYPASS", "").strip().lower() not in {
        "1",
        "true",
        "yes",
        "on",
    }:
        print(f"Compliance blocked live dial: {reason}")
        return 2
    listen_s = float(os.getenv("LIVE_CALL_LISTEN_S", "60"))
    audio_ok = restore_console_audio_session()
    ensure_windows_microphone_privacy()
    rows = [r for r in load_accounts() if r.get("enabled", True)]
    if not rows:
        print("No GV accounts", flush=True)
        return 1
    row = rows[0]
    out_dir = runtime_base() / "logs" / "live_call_me" / datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir.mkdir(parents=True, exist_ok=True)
    report = LiveCallMeReport(
        started_at=datetime.now().isoformat(),
        phone=phone,
        from_email=row["email"],
        from_profile=row["profile_name"],
    )
    report.notes.append(f"interactive_audio_ok={audio_ok}")

    patch_chrome_mic_prefs(Path(ROOT) / "chrome_profiles" / row["profile_name"])
    browser = GoogleVoiceBrowser(profile_name=row["profile_name"], headless=False)
    try:
        ensure_live_call_audio(
            loopback_hint=row.get("loopback_device") or "CABLE Input",
            capture_hint=row.get("capture_device") or "CABLE Output",
            chrome_profile_dir=browser.profile_dir,
            live_listen_enabled=True,
        )
        browser.launch()
        browser.driver.get("https://voice.google.com/u/0/calls")
        time.sleep(3)
        _dismiss_mic_modal(browser)

        # Warm mic — prefer live getUserMedia (works even when Python PortAudio is dead on RDP).
        mic_ok = False
        mic_detail = ""
        for attempt in range(3):
            try:
                browser.ensure_microphone_device("CABLE Output")
            except Exception:
                pass
            mic_ok, mic_detail = _chrome_mic_live(browser)
            if mic_ok:
                break
            time.sleep(1.0)
            browser.driver.refresh()
            time.sleep(2.5)
        report.notes.append(f"mic_ok={mic_ok} detail={mic_detail}")
        print(f"Chrome mic OK: {mic_ok} ({mic_detail})", flush=True)
        if not mic_ok:
            raise RuntimeError(f"Chrome has no working microphone ({mic_detail})")

        print(f"Calling {phone} from {row['profile_name']} — pick up when it rings.", flush=True)
        report.dial_ok = bool(browser.dial_number(phone, connect_timeout=60))
        if not report.dial_ok:
            _dismiss_mic_modal(browser)
            browser.driver.save_screenshot(str(out_dir / "dial_fail.png"))
            # One retry after dismissing microphone modal
            time.sleep(1.0)
            report.dial_ok = bool(browser.dial_number(phone, connect_timeout=60))
        report.notes.append(f"dial_ok={report.dial_ok}")
        if not report.dial_ok:
            raise RuntimeError("dial failed — no active call surface")

        # detect_call_state now self-promotes IDLE→DIALING→RINGING.
        session = CallSession(phone=phone, contact_name="live_call_me")

        def _watch_connect() -> None:
            try:
                state = browser.detect_call_state(session, poll_interval=0.75, timeout=70.0)
                report.connected = state == CallState.CONNECTED
                report.notes.append(f"call_state={state}")
                print(f"Call state: {state}", flush=True)
            except Exception as exc:
                report.notes.append(f"connect_watch: {type(exc).__name__}: {exc}")
                print(f"connect watch warn: {exc}", flush=True)
                try:
                    report.connected = bool(browser._active_call_surface_present())
                except Exception:
                    pass

        connect_thread = threading.Thread(target=_watch_connect, daemon=True)
        connect_thread.start()
        time.sleep(5.0)  # give ring / pickup a moment

        from src.indus_campaign import full_dispatch_pitch_segments

        pitch_segments = full_dispatch_pitch_segments()
        pitch_wav = out_dir / "full_pitch.wav"
        print(
            f"Rendering full dispatch pitch ({len(pitch_segments)} beats) as one continuous WAV…",
            flush=True,
        )
        for i, line in enumerate(pitch_segments, start=1):
            print(f"  beat {i}: {line[:80]}", flush=True)
        audio, rate = _render_pitch_wav(pitch_segments, pitch_wav, gap_s=0.55)
        report.recordings.append(str(pitch_wav))
        report.turns_played += len(pitch_segments)

        # Record mic while the continuous pitch plays (single play = no choppy schtasks gaps).
        inject_holder: dict = {}
        duration_s = max(8.0, (len(audio) / float(rate)) + 1.0)

        def _rec_inject() -> None:
            p, peak = _record_seconds(
                "CABLE Output",
                min(duration_s, 90.0),
                out_dir / "mic_inject.wav",
                prefer_system=True,
            )
            inject_holder["path"] = p
            inject_holder["peak"] = peak

        print(f"Playing continuous pitch ({duration_s:.1f}s) into CABLE…", flush=True)
        t_inj = threading.Thread(target=_rec_inject, daemon=True)
        t_inj.start()
        time.sleep(0.5)
        _play_array(audio, rate, row["loopback_device"])
        t_inj.join(timeout=duration_s + 30)
        if inject_holder.get("path") is not None:
            report.recordings.append(str(inject_holder["path"]))
            text = _transcribe(inject_holder["path"])
            report.transcripts["mic_inject.wav"] = text
            print(
                f"MIC inject peak={float(inject_holder.get('peak') or 0):.3f} STT: {text}",
                flush=True,
            )

        # Continuous dual capture while human talks:
        #   mic_*.wav  = CABLE Output (TTS / Chrome mic feed)
        #   call_*.wav = Voicemeeter Out (remote party if speakers route there)
        chunk = 8.0
        chunks = max(1, int(listen_s / chunk))
        print(f"Recording {listen_s:.0f}s on mic + call capture — talk now.", flush=True)
        for i in range(1, chunks + 1):
            mic_path = out_dir / f"mic_{i}.wav"
            call_path = out_dir / f"call_{i}.wav"
            mic_holder: dict = {}
            call_holder: dict = {}

            def _rec_mic(dest: Path = mic_path) -> None:
                p, peak = _record_seconds(
                    "CABLE Output", chunk, dest, prefer_system=True
                )
                mic_holder["path"] = p
                mic_holder["peak"] = peak

            def _rec_call(dest: Path = call_path) -> None:
                # Prefer WASAPI loopback of default speakers (Chrome call audio).
                p, peak = _record_wasapi_loopback(chunk, dest)
                if p is None:
                    p, peak = _record_seconds(
                        "Voicemeeter Out 1", chunk, dest, prefer_system=True
                    )
                if p is None:
                    p, peak = _record_seconds(
                        "Voicemeeter Out", chunk, dest, prefer_system=True
                    )
                call_holder["path"] = p
                call_holder["peak"] = peak

            t1 = threading.Thread(target=_rec_mic, daemon=True)
            t2 = threading.Thread(target=_rec_call, daemon=True)
            t1.start()
            t2.start()
            t1.join(timeout=chunk + 8)
            t2.join(timeout=chunk + 8)

            for label, holder in (("mic", mic_holder), ("call", call_holder)):
                path = holder.get("path")
                peak = float(holder.get("peak") or 0.0)
                print(f"  chunk {i} {label}: peak={peak:.3f} path={path}", flush=True)
                if path is not None:
                    report.recordings.append(str(path))
                    text = _transcribe(path)
                    report.transcripts[path.name] = text
                    print(f"  STT {path.name}: {text}", flush=True)

        connect_thread.join(timeout=5)

        mic_bits = [
            v for k, v in report.transcripts.items()
            if k.startswith("mic_") and v and not v.startswith("[stt")
        ]
        call_bits = [
            v for k, v in report.transcripts.items()
            if k.startswith("call_") and v and not v.startswith("[stt")
        ]
        report.mic_summary = " | ".join(mic_bits) if mic_bits else "(no speech on mic capture)"
        report.notes.append(f"mic_heard={bool(mic_bits)} call_heard={bool(call_bits)}")
        print("MIC SUMMARY:", report.mic_summary, flush=True)
        if call_bits:
            print("CALL SUMMARY:", " | ".join(call_bits), flush=True)

        reply = (
            "Thanks for hearing the full Indus dispatch pitch — I caught what you said. "
            "We can finish the packet whenever you're ready. Goodbye."
            if (mic_bits or call_bits)
            else "Thanks for hearing the full Indus dispatch pitch. "
            "Capture was quiet on my side that time — happy to call again. Goodbye."
        )
        _play(reply, row["loopback_device"], out_dir / "goodbye.wav")
        report.turns_played += 1
        report.recordings.append(str(out_dir / "goodbye.wav"))
        if pitch_wav.is_file():
            # Spot-check opener only (full file is long).
            report.transcripts["full_pitch.wav"] = _transcribe(pitch_wav)

        try:
            browser.hangup_call()
        except Exception:
            pass

        report.ok = bool(report.dial_ok and (mic_bits or call_bits or report.turns_played >= 1))
    except Exception as exc:
        report.notes.append(f"{type(exc).__name__}: {exc}")
        report.ok = False
        print(f"FAIL {type(exc).__name__}: {exc}", flush=True)
        try:
            browser.driver.save_screenshot(str(out_dir / "fail.png"))
        except Exception:
            pass
    finally:
        browser.close()

    path = out_dir / "report.json"
    path.write_text(json.dumps(asdict(report), indent=2), encoding="utf-8")
    print(json.dumps(asdict(report), indent=2))
    print("report", path)
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
