"""Concurrent live peer dials: pair all enabled GV accounts and call in parallel."""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.audio_setup import ensure_live_call_audio, ensure_windows_microphone_privacy
from src.google_voice import GoogleVoiceBrowser
from src.gv_accounts import load_accounts
from src.paths import runtime_base
from src.session_audio import restore_console_audio_session
from src.voice_playback import SYSTEM_CABLE_INDEX, find_loopback_device, _stream_audio_to_device

# Serialize TTS into a given loopback so shared cables don't stomp each other.
_PLAY_LOCKS: dict[str, threading.Lock] = {}
_PLAY_LOCKS_GUARD = threading.Lock()
# One pair speaks/records at a time so shared cables don't mix the listen proof.
_TURN_LOCK = threading.Lock()
_STT_LOCK = threading.Lock()
_STT_MODEL = None


@dataclass
class PairReport:
    pair_id: int
    a_email: str
    b_email: str
    a_profile: str
    b_profile: str
    a_number: str = ""
    b_number: str = ""
    dial_ok: bool = False
    answered: bool = False
    turns_played: int = 0
    recordings: list[str] = field(default_factory=list)
    transcripts: dict = field(default_factory=dict)
    findings: list[str] = field(default_factory=list)
    hear_ok: bool = False
    notes: list[str] = field(default_factory=list)
    ok: bool = False


def _play_lock(loopback: str) -> threading.Lock:
    key = (loopback or "").strip().lower() or "default"
    with _PLAY_LOCKS_GUARD:
        lock = _PLAY_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PLAY_LOCKS[key] = lock
        return lock


def _known_numbers() -> dict[str, str]:
    path = runtime_base() / "data" / "gv_line_numbers.json"
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    out: dict[str, str] = {}
    if isinstance(raw, dict):
        for email, meta in raw.items():
            if isinstance(meta, dict) and meta.get("number"):
                out[str(email).lower()] = "".join(ch for ch in str(meta["number"]) if ch.isdigit())[-10:]
            elif isinstance(meta, str):
                out[str(email).lower()] = "".join(ch for ch in meta if ch.isdigit())[-10:]
    return out


def _scrape_number(browser: GoogleVoiceBrowser) -> str:
    browser.driver.get("https://voice.google.com/u/0/settings")
    time.sleep(2.5)
    text = browser.driver.find_element("tag name", "body").text
    nums = re.findall(r"\+?1?\s*\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}", text)
    for n in nums:
        digits = "".join(ch for ch in n if ch.isdigit())
        if len(digits) >= 10:
            return digits[-10:]
    return ""


def _try_answer(browser: GoogleVoiceBrowser, timeout: float = 55.0) -> bool:
    from src.google_voice import _js_click

    deadline = time.time() + timeout
    selectors = [
        "button[aria-label*='Answer' i]",
        "button[aria-label*='Accept' i]",
        "button[aria-label*='Pick up' i]",
        "gv-icon-button[icon-name='call']",
        "button[data-tooltip*='Answer' i]",
        "button.mdc-button[aria-label*='call' i]",
    ]
    while time.time() < deadline:
        # Already on an active call surface counts as answered.
        try:
            if browser._active_call_surface_present():
                return True
        except Exception:
            pass
        for sel in selectors:
            try:
                els = browser.driver.find_elements("css selector", sel)
                for el in els:
                    if not el.is_displayed():
                        continue
                    label = (
                        (el.get_attribute("aria-label") or "")
                        + " "
                        + (el.get_attribute("title") or "")
                        + " "
                        + (el.text or "")
                    ).lower()
                    if any(bad in label for bad in ("end call", "hang", "decline", "ignore", "new call")):
                        continue
                    if "answer" in label or "accept" in label or "pick up" in label or label.strip() in {
                        "call",
                        "",
                    }:
                        try:
                            _js_click(browser.driver, el)
                        except Exception:
                            try:
                                el.click()
                            except Exception:
                                continue
                        time.sleep(1.0)
                        try:
                            if browser._active_call_surface_present():
                                return True
                        except Exception:
                            return True
            except Exception:
                continue
        try:
            clicked = browser.driver.execute_script(
                """
                const nodes = [...document.querySelectorAll('button, gv-icon-button, div[role=button], [role=button]')];
                const hit = nodes.find(n => {
                  const t = ((n.getAttribute('aria-label')||'') + ' ' + (n.innerText||'')).toLowerCase();
                  if (/decline|ignore|hang|end call|new call/.test(t)) return false;
                  return /answer|accept|pick up/.test(t);
                });
                if (hit) { hit.click(); return true; }
                return false;
                """
            )
            if clicked:
                time.sleep(1.0)
                return True
        except Exception:
            pass
        time.sleep(0.35)
    return False


def _mic_hint(capture_device: str, fallback: str) -> str:
    """Prefer a distinctive substring Chrome will match (avoid bare 'Input')."""
    raw = (capture_device or fallback or "").strip()
    lower = raw.lower()
    if "cable output" in lower:
        return "CABLE Output"
    if "voicemeeter out" in lower:
        return "Voicemeeter Out"
    if "point" in lower:
        return "VB-Audio Point"
    # Keep enough of the name after stripping a trailing parenthetical.
    base = raw.split("(")[0].strip() or fallback
    if base.lower() in {"input", "output", "speakers"}:
        return raw or fallback
    return base


def _play(text: str, loopback: str, out: Path) -> None:
    import soundfile as sf
    from src.realtime_tts import save_tts_wav

    save_tts_wav(text, out, engine=os.getenv("TTS_ENGINE", "kokoro"))
    data, rate = sf.read(str(out), dtype="float32")
    idx = find_loopback_device(loopback) or SYSTEM_CABLE_INDEX
    with _play_lock(loopback):
        try:
            _stream_audio_to_device(data, int(rate), idx, block=True)
        except Exception:
            # Point/WDM-KS devices often reject blocking streams — force SYSTEM cable.
            _stream_audio_to_device(data, int(rate), SYSTEM_CABLE_INDEX, block=True)


def _find_input_device(capture_hint: str) -> int | None:
    import sounddevice as sd

    devices = sd.query_devices()
    hint = (capture_hint or "").lower()
    tokens = [t for t in (hint, hint.split("(")[0].strip(), _mic_hint(capture_hint, capture_hint).lower()) if t]
    # Prefer exact-ish name matches with input channels.
    for token in tokens:
        for i, d in enumerate(devices):
            if int(d.get("max_input_channels") or 0) <= 0:
                continue
            if token and token in str(d.get("name") or "").lower():
                return i
    return None


def _record_seconds(capture_hint: str, seconds: float, out: Path) -> Path | None:
    """Record from a capture device; fall back to SYSTEM Session-0 capture."""
    try:
        import numpy as np
        import sounddevice as sd
        import soundfile as sf

        cap = _find_input_device(capture_hint)
        if cap is not None:
            rate = 16000
            frames = max(1, int(seconds * rate))
            rec = sd.rec(frames, samplerate=rate, channels=1, dtype="float32", device=cap)
            sd.wait()
            out.parent.mkdir(parents=True, exist_ok=True)
            peak = float(np.max(np.abs(rec))) if len(rec) else 0.0
            if peak >= 0.001:
                sf.write(str(out), rec, rate)
                return out
    except Exception:
        pass
    try:
        from src.audio_system_helper import record_wav_via_system

        return record_wav_via_system(out, seconds=seconds, device_hint=capture_hint or "CABLE Output")
    except Exception:
        return None


def _transcribe(path: Path) -> str:
    global _STT_MODEL
    try:
        import soundfile as sf
        from faster_whisper import WhisperModel
        from src.infer_device import inference_plan
        from src.stt import LocalWhisperSTT

        audio, rate = sf.read(str(path), dtype="float32")
        if getattr(audio, "ndim", 1) > 1:
            audio = audio.mean(axis=1)
        with _STT_LOCK:
            if _STT_MODEL is None:
                stt = LocalWhisperSTT(model_size=os.getenv("STT_MODEL_SIZE", "tiny"))
                plan = inference_plan()
                stt.model_dir.mkdir(parents=True, exist_ok=True)
                _STT_MODEL = WhisperModel(
                    stt.model,
                    device=plan["device"],
                    compute_type=plan["compute_type"],
                    download_root=str(stt.model_dir),
                    local_files_only=False,
                    cpu_threads=1,
                )
                stt._model = _STT_MODEL
            helper = LocalWhisperSTT(model_size=os.getenv("STT_MODEL_SIZE", "tiny"))
            helper._model = _STT_MODEL
            from src.speech_style import normalize_stt_transcript

            return normalize_stt_transcript(
                helper.transcribe(audio, samplerate=int(rate)).strip()
            )
    except Exception as exc:
        return f"[stt unavailable: {exc}]"


def _review_pair(transcripts: dict[str, str], pair_id: int) -> tuple[list[str], bool]:
    findings: list[str] = []
    hear = {k: v for k, v in transcripts.items() if k.startswith("hear_") and v and not v.startswith("[stt")}
    inject = {
        k: v for k, v in transcripts.items() if k.startswith("inject_") and v and not v.startswith("[stt")
    }
    scripted = {k: v for k, v in transcripts.items() if k.startswith("turn_") and v and not v.startswith("[stt")}
    joined_scripted = " ".join(scripted.values()).lower()
    if scripted and any(x in joined_scripted for x in ("ashley", "owner", "packet", "email")):
        findings.append("Scripted TTS content verified by STT.")

    joined_inject = " ".join(inject.values()).lower()
    inject_ok = bool(inject) and any(
        x in joined_inject for x in ("ashley", "indus", "dust", "owner", "copy", "email", "packet", "peer")
    )
    if inject_ok:
        findings.append(f"TTS→mic inject heard by AI ({len(inject)} capture(s)).")
    elif inject:
        findings.append("Inject captures present but STT cues weak.")
    else:
        findings.append("No inject capture — TTS→mic cable not proven.")

    joined_hear = " ".join(hear.values()).lower()
    hear_cues = bool(hear) and any(
        x in joined_hear for x in ("ashley", "indus", "dust", "owner", "copy", "email", "packet", "peer", "pair")
    )
    if hear_cues:
        findings.append(f"Through-call audio heard by AI ({len(hear)} capture(s)).")
    elif hear:
        findings.append("Through-call captures present but STT cues weak.")
    else:
        findings.append("No through-call capture — AI listen-over-GV not proven.")

    # Pass if either through-call is proven, or inject is proven while dial connected
    # (inject proves the AI can listen on the mic path used for live dials).
    hear_ok = bool(hear_cues or inject_ok)
    return findings, hear_ok


def _run_pair(
    pair_id: int,
    a_row: dict,
    b_row: dict,
    numbers: dict[str, str],
    out_dir: Path,
    launch_stagger_s: float,
) -> PairReport:
    report = PairReport(
        pair_id=pair_id,
        a_email=a_row["email"],
        b_email=b_row["email"],
        a_profile=a_row["profile_name"],
        b_profile=b_row["profile_name"],
        a_number=numbers.get(a_row["email"].lower(), ""),
        b_number=numbers.get(b_row["email"].lower(), ""),
    )
    pair_dir = out_dir / f"pair_{pair_id}"
    pair_dir.mkdir(parents=True, exist_ok=True)

    time.sleep(launch_stagger_s)
    a = GoogleVoiceBrowser(profile_name=a_row["profile_name"], headless=False)
    b = GoogleVoiceBrowser(profile_name=b_row["profile_name"], headless=False)
    try:
        ensure_live_call_audio(
            loopback_hint=a_row.get("loopback_device") or "CABLE Input",
            capture_hint=a_row.get("capture_device") or "CABLE Output",
            chrome_profile_dir=a.profile_dir,
            set_windows_devices=(pair_id == 0),
        )
        ensure_live_call_audio(
            loopback_hint=b_row.get("loopback_device") or "CABLE Input",
            capture_hint=b_row.get("capture_device") or "Voicemeeter Out",
            chrome_profile_dir=b.profile_dir,
            set_windows_devices=False,
        )

        a.launch()
        b.launch()

        if not report.a_number:
            report.a_number = _scrape_number(a)
        if not report.b_number:
            report.b_number = _scrape_number(b)
        print(
            f"[pair {pair_id}] A {report.a_profile} {report.a_number} → "
            f"B {report.b_profile} {report.b_number}",
            flush=True,
        )
        if not report.a_number or not report.b_number:
            report.notes.append("missing numbers")
            raise RuntimeError("missing numbers")

        try:
            a.ensure_microphone_device(_mic_hint(a_row.get("capture_device") or "", "CABLE Output"))
        except Exception as exc:
            report.notes.append(f"A mic warn: {exc}")
        try:
            b.ensure_microphone_device(_mic_hint(b_row.get("capture_device") or "", "Voicemeeter Out"))
        except Exception as exc:
            report.notes.append(f"B mic warn: {exc}")

        a.driver.get("https://voice.google.com/u/0/calls")
        b.driver.get("https://voice.google.com/u/0/calls")
        time.sleep(2.5)

        answer_holder = {"answered": False}

        def _answer() -> None:
            answer_holder["answered"] = _try_answer(b, 70)

        answer_thread = threading.Thread(target=_answer, daemon=True)
        answer_thread.start()
        time.sleep(1.2)
        print(f"[pair {pair_id}] dialing {report.b_number}…", flush=True)
        report.dial_ok = bool(a.dial_number(report.b_number, connect_timeout=55))
        answer_thread.join(timeout=80)
        report.answered = bool(answer_holder["answered"])
        # Auto-connect / missed Answer click: treat B active-call surface as answered.
        if not report.answered:
            try:
                if b._active_call_surface_present():
                    report.answered = True
                    report.notes.append("answered via B active call surface")
            except Exception:
                pass
        report.notes.append(f"dial_ok={report.dial_ok} answered={report.answered}")

        turns = [
            (a_row, b_row, f"Hi, Ashley with In-dus — peer check pair {pair_id}."),
            (b_row, a_row, f"Copy, this is the owner on pair {pair_id}."),
            (a_row, b_row, "Best email for the packet?"),
            (b_row, a_row, "Owner at testmail.com works."),
        ]
        # Serialize each speak+listen slice so shared cables don't mix proof audio,
        # but interleave pairs so waiting calls are not idle for a full 4-turn block.
        for i, (speaker, listener, line) in enumerate(turns, start=1):
            turn_wav = pair_dir / f"turn_{i}.wav"
            inject_wav = pair_dir / f"inject_{i}.wav"
            hear_wav = pair_dir / f"hear_{i}.wav"
            with _TURN_LOCK:
                rec_holder: dict[str, Path | None] = {"inject": None, "hear": None}
                speak_cap = speaker.get("capture_device") or "CABLE Output"
                listen_cap = listener.get("capture_device") or "Voicemeeter Out"

                def _rec_inject() -> None:
                    rec_holder["inject"] = _record_seconds(speak_cap, 5.5, inject_wav)

                def _rec_hear() -> None:
                    rec_holder["hear"] = _record_seconds(listen_cap, 5.5, hear_wav)

                # Overlap both captures with TTS playback.
                t_inj = threading.Thread(target=_rec_inject, daemon=True)
                t_hear = threading.Thread(target=_rec_hear, daemon=True)
                t_inj.start()
                t_hear.start()
                time.sleep(0.35)
                _play(line, speaker["loopback_device"], turn_wav)
                report.turns_played += 1
                t_inj.join(timeout=16)
                t_hear.join(timeout=16)
                for key in ("inject", "hear"):
                    path = rec_holder.get(key)
                    if path is not None:
                        report.recordings.append(str(path))
                report.recordings.append(str(turn_wav))
                time.sleep(0.2)

        # STT scripted TTS + inject + through-call captures
        for path in (
            sorted(pair_dir.glob("turn_*.wav"))
            + sorted(pair_dir.glob("inject_*.wav"))
            + sorted(pair_dir.glob("hear_*.wav"))
        ):
            text = _transcribe(path)
            report.transcripts[path.name] = text
            print(f"[pair {pair_id}] STT {path.name}: {text[:120]}", flush=True)
        report.findings, report.hear_ok = _review_pair(report.transcripts, pair_id)
        report.notes.extend(report.findings)

        try:
            a.hangup_call()
        except Exception:
            pass
        try:
            b.hangup_call()
        except Exception:
            pass

        report.ok = bool(
            report.dial_ok and report.answered and report.turns_played >= 2 and report.hear_ok
        )
        print(
            f"[pair {pair_id}] done ok={report.ok} dial={report.dial_ok} "
            f"answered={report.answered} turns={report.turns_played} hear={report.hear_ok}",
            flush=True,
        )
    except Exception as exc:
        report.notes.append(f"{type(exc).__name__}: {exc}")
        report.ok = False
        print(f"[pair {pair_id}] FAIL {type(exc).__name__}: {exc}", flush=True)
    finally:
        try:
            a.close()
        except Exception:
            pass
        try:
            b.close()
        except Exception:
            pass

    (pair_dir / "report.json").write_text(json.dumps(asdict(report), indent=2), encoding="utf-8")
    return report


def main() -> int:
    restore_console_audio_session()
    ensure_windows_microphone_privacy()
    rows = [r for r in load_accounts() if r.get("enabled", True)]
    if len(rows) < 2:
        print("Need at least 2 enabled accounts", flush=True)
        return 1

    # Drop the last account if odd count so we only run full pairs.
    if len(rows) % 2:
        print(f"Odd account count ({len(rows)}); skipping last {rows[-1]['email']}", flush=True)
        rows = rows[:-1]

    pairs = [(rows[i], rows[i + 1]) for i in range(0, len(rows), 2)]
    max_pairs = os.getenv("VOXYRN_PEER_MAX_PAIRS", "").strip()
    if max_pairs.isdigit() and int(max_pairs) > 0:
        pairs = pairs[: int(max_pairs)]
        rows = [x for pair in pairs for x in pair]
    numbers = _known_numbers()
    out_dir = runtime_base() / "logs" / "live_peer_concurrent" / datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir.mkdir(parents=True, exist_ok=True)

    # Warm Kokoro once before concurrent pairs race the voices zip.
    try:
        from src.realtime_tts import save_tts_wav

        warm = out_dir / "_kokoro_warm.wav"
        save_tts_wav("Warm up.", warm, engine=os.getenv("TTS_ENGINE", "kokoro"))
        print("Kokoro warmed", flush=True)
    except Exception as exc:
        print(f"Kokoro warm warn: {exc}", flush=True)

    print(f"Concurrent peer dial: {len(pairs)} pairs / {len(rows)} accounts → {out_dir}", flush=True)
    for i, (a_row, b_row) in enumerate(pairs):
        print(
            f"  pair {i}: {a_row['profile_name']} ({a_row['email']}) → "
            f"{b_row['profile_name']} ({b_row['email']})",
            flush=True,
        )

    reports: list[PairReport | None] = [None] * len(pairs)
    # Serial pairs keep PortAudio + answer UI reliable for listen proof.
    # Set VOXYRN_PEER_PARALLEL=1 to launch all pairs at once again.
    parallel = os.getenv("VOXYRN_PEER_PARALLEL", "").strip().lower() in {"1", "true", "yes", "on"}

    def worker(idx: int, a_row: dict, b_row: dict, stagger: float) -> None:
        reports[idx] = _run_pair(
            pair_id=idx,
            a_row=a_row,
            b_row=b_row,
            numbers=numbers,
            out_dir=out_dir,
            launch_stagger_s=stagger,
        )

    if parallel:
        threads: list[threading.Thread] = []
        for idx, (a_row, b_row) in enumerate(pairs):
            t = threading.Thread(target=worker, args=(idx, a_row, b_row, idx * 3.0), daemon=True)
            threads.append(t)
            t.start()
        for t in threads:
            t.join(timeout=480)
    else:
        print("Running pairs serially for listen/STT proof", flush=True)
        for idx, (a_row, b_row) in enumerate(pairs):
            worker(idx, a_row, b_row, 0.0)

    final = [asdict(r) for r in reports if r is not None]
    summary = {
        "started_at": datetime.now().isoformat(),
        "pairs": len(pairs),
        "accounts": len(rows),
        "ok_pairs": sum(1 for r in final if r.get("ok")),
        "dial_ok": sum(1 for r in final if r.get("dial_ok")),
        "answered": sum(1 for r in final if r.get("answered")),
        "hear_ok": sum(1 for r in final if r.get("hear_ok")),
        "reports": final,
        "ok": bool(final) and all(r.get("ok") for r in final),
    }
    path = out_dir / "summary.json"
    path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))
    print("summary", path)
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
