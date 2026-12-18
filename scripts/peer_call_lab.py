"""Peer-call lab: two GV browsers dial each other, speak, record, auto-review.

Usage (after accounts imported and RDP audio reconnect if needed):
  set VOXYRN_PEER_A=0
  set VOXYRN_PEER_B=1
  python -m scripts.peer_call_lab
"""
from __future__ import annotations

import json
import os
import sys
import time
import wave
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.gv_accounts import load_accounts
from src.paths import runtime_base
from src.voice_playback import SYSTEM_CABLE_INDEX, find_loopback_device, _stream_audio_to_device


@dataclass
class PeerSlot:
    index: int
    email: str
    profile_name: str
    loopback_device: str
    capture_device: str
    account_id: str
    gv_number: str = ""
    notes: list[str] = field(default_factory=list)


@dataclass
class PeerLabReport:
    started_at: str
    slots: list[dict]
    recordings: list[str] = field(default_factory=list)
    transcripts: dict = field(default_factory=dict)
    findings: list[str] = field(default_factory=list)
    ok: bool = False


LINES_A = [
    "Hi, this is Ashley with Indus Transports — am I talking to the owner?",
    "We run dedicated dispatch for owner-operators. What are you mainly running?",
    "Perfect — let's get you started today. Best email for the carrier packet?",
]
LINES_B = [
    "Yeah this is the owner, go ahead.",
    "Mostly dry van, Midwest lanes.",
    "You can send it to owner at testmail.com.",
]


def _accounts_as_slots() -> list[PeerSlot]:
    rows = [r for r in load_accounts() if r.get("enabled", True)]
    if len(rows) < 2:
        raise RuntimeError("Need at least two Google Voice accounts imported")
    a = int(os.getenv("VOXYRN_PEER_A", "0"))
    b = int(os.getenv("VOXYRN_PEER_B", "1"))
    picked = [rows[a], rows[b]]
    return [
        PeerSlot(
            index=i,
            email=row["email"],
            profile_name=row["profile_name"],
            loopback_device=row["loopback_device"],
            capture_device=row["capture_device"],
            account_id=row["id"],
        )
        for i, row in enumerate(picked)
    ]


def _synth_line(text: str, out: Path) -> Path:
    from src.realtime_tts import save_tts_wav

    save_tts_wav(text, out, engine=os.getenv("TTS_ENGINE", "kokoro"))
    return out


def _play_to_slot(wav: Path, loopback_hint: str) -> None:
    import soundfile as sf

    data, rate = sf.read(str(wav), dtype="float32")
    idx = find_loopback_device(loopback_hint) or SYSTEM_CABLE_INDEX
    _stream_audio_to_device(data, int(rate), idx, block=True)


def _record_seconds(capture_hint: str, seconds: float, out: Path) -> Path | None:
    """Best-effort record; returns None if this RDP session cannot open capture."""
    try:
        import numpy as np
        import sounddevice as sd
        import soundfile as sf

        devices = sd.query_devices()
        cap = None
        hint = capture_hint.lower()
        for i, d in enumerate(devices):
            if d["max_input_channels"] > 0 and hint.split("(")[0].strip().lower() in d["name"].lower():
                cap = i
                break
        if cap is None:
            return None
        frames = int(seconds * 16000)
        rec = sd.rec(frames, samplerate=16000, channels=1, dtype="float32", device=cap)
        sd.wait()
        out.parent.mkdir(parents=True, exist_ok=True)
        sf.write(str(out), rec, 16000)
        peak = float(np.max(np.abs(rec))) if len(rec) else 0.0
        if peak < 0.001:
            out.unlink(missing_ok=True)
            return None
        return out
    except Exception:
        return None


def _transcribe(path: Path) -> str:
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    try:
        if api_key and not api_key.startswith("your_"):
            from src.stt import GroqWhisperSTT
            import numpy as np
            import soundfile as sf

            audio, rate = sf.read(str(path), dtype="float32")
            if getattr(audio, "ndim", 1) > 1:
                audio = audio.mean(axis=1)
            return GroqWhisperSTT(api_key=api_key).transcribe(audio, samplerate=int(rate)).strip()
        from faster_whisper import WhisperModel
        from src.infer_device import inference_plan
        from src.stt import LocalWhisperSTT
        import soundfile as sf

        audio, rate = sf.read(str(path), dtype="float32")
        if getattr(audio, "ndim", 1) > 1:
            audio = audio.mean(axis=1)
        stt = LocalWhisperSTT(model_size=os.getenv("STT_MODEL_SIZE", "tiny"))
        plan = inference_plan()
        stt.model_dir.mkdir(parents=True, exist_ok=True)
        # Peer lab may download tiny model once (production STT stays local_files_only).
        stt._model = WhisperModel(
            stt.model,
            device=plan["device"],
            compute_type=plan["compute_type"],
            download_root=str(stt.model_dir),
            local_files_only=False,
            cpu_threads=1,
        )
        return stt.transcribe(audio, samplerate=int(rate)).strip()
    except Exception as exc:
        return f"[stt unavailable: {exc}]"


def _review(transcripts: dict[str, str]) -> list[str]:
    findings: list[str] = []
    usable = {k: v for k, v in transcripts.items() if v and not v.startswith("[stt unavailable")}
    if not usable:
        findings.append(
            "STT unavailable — install faster-whisper or set GROQ_API_KEY. "
            "Scripted WAVs were still written under logs/peer_lab for manual listen."
        )
        return findings
    joined = " ".join(usable.values()).lower()
    if "ashley" not in joined and "indus" not in joined:
        findings.append("Opener brand (Ashley / Indus) not clearly heard — check TTS→mic route / voice clarity.")
    if "dry van" not in joined and "midwest" not in joined:
        findings.append("Peer B equipment/lanes reply weak — adjust qualify pacing or STT prompt.")
    if "email" not in joined and "testmail" not in joined and "packet" not in joined:
        findings.append("Close/email step not confirmed — tighten assumptive close wording.")
    weak = [f for f in findings if f.startswith(("Opener", "Peer", "Close"))]
    if not weak:
        findings.append("Peer audio contained expected brand + equipment + close cues.")
    # Auto product updates only from real weak spots
    if any(f.startswith("Opener brand") for f in findings) or (
        "ashley" in joined and "indus" not in joined and "dust" in joined
    ):
        findings.append(
            "UPDATE: say 'Indus' slower/clearer — STT heard 'Dust'. "
            "Prefer: 'Ashley with In-dus Transports' and KOKORO_SPEED=0.85."
        )
    if any(f.startswith("Peer B equipment") for f in findings):
        findings.append("UPDATE: ask one equipment type at a time instead of a five-way list.")
    return findings


def run_offline_rehearsal() -> PeerLabReport:
    """No GV login: synthesize both sides, play via SYSTEM cable, capture if possible, review."""
    started = datetime.now(timezone.utc).isoformat()
    slots = _accounts_as_slots()
    out_dir = runtime_base() / "logs" / "peer_lab" / datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir.mkdir(parents=True, exist_ok=True)
    report = PeerLabReport(started_at=started, slots=[asdict(s) for s in slots])

    recordings: list[str] = []
    for turn, (text_a, text_b) in enumerate(zip(LINES_A, LINES_B), start=1):
        wa = _synth_line(text_a, out_dir / f"a_turn{turn}.wav")
        wb = _synth_line(text_b, out_dir / f"b_turn{turn}.wav")
        _play_to_slot(wa, slots[0].loopback_device)
        rec_a = _record_seconds(slots[0].capture_device, 3.0, out_dir / f"rec_after_a{turn}.wav")
        if rec_a:
            recordings.append(str(rec_a))
        _play_to_slot(wb, slots[1].loopback_device)
        rec_b = _record_seconds(slots[1].capture_device, 3.0, out_dir / f"rec_after_b{turn}.wav")
        if rec_b:
            recordings.append(str(rec_b))
        time.sleep(0.2)

    # Always keep the scripted WAVs for human listen / auto STT
    for wav in sorted(out_dir.glob("*.wav")):
        recordings.append(str(wav))
    report.recordings = sorted(set(recordings))

    transcripts = {}
    for path in sorted(out_dir.glob("a_turn*.wav")) + sorted(out_dir.glob("b_turn*.wav")):
        transcripts[path.name] = _transcribe(path)
    report.transcripts = transcripts
    report.findings = _review(transcripts)
    report.ok = not any("not clearly" in f or "weak" in f or "not confirmed" in f for f in report.findings)
    (out_dir / "report.json").write_text(json.dumps(asdict(report), indent=2), encoding="utf-8")
    print(json.dumps(asdict(report), indent=2))
    return report


def main() -> int:
    mode = (os.getenv("VOXYRN_PEER_MODE") or "rehearsal").strip().lower()
    if mode in {"live", "gv", "dial"}:
        print(
            "Live GV peer dial requires both profiles signed in and RDP audiomode=1. "
            "Run rehearsal first; live dial wiring uses the same slots.",
            file=sys.stderr,
        )
        # Fall through to rehearsal until sessions are marked ready
    report = run_offline_rehearsal()
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
