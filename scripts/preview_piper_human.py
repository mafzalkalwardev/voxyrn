"""A/B Piper previews: stock vs less-breath / more human Ashley settings."""
from __future__ import annotations

import json
import time
import wave
from pathlib import Path

import numpy as np
from piper import PiperVoice
from piper.config import SynthesisConfig

MODEL = Path("models/piper/en_US-lessac-medium.onnx")
OUT_DIR = Path("audio/voice_preview")

TEXT = (
    "Hi, this is Ashley with Indus Transports LLC — "
    "am I speaking with the owner or the dispatcher? "
    "We provide dedicated dispatch for owner-operators and small fleets — "
    "we find and negotiate loads, handle the broker paperwork, and you approve "
    "every load before we book it."
)

# Stock = current Voxyrn defaults.
# Human = lower generator noise (less breath/hiss), steadier rhythm, mild HF de-breath.
PRESETS = {
    "piper_stock": {
        "length_scale": 1.07,
        "noise_scale": 0.5,
        "noise_w_scale": 0.92,
        "sentence_gap_s": 0.16,
        "debreath": False,
    },
    "piper_less_breath": {
        "length_scale": 1.05,
        "noise_scale": 0.28,
        "noise_w_scale": 0.55,
        "sentence_gap_s": 0.09,
        "debreath": True,
    },
    "piper_deeper_calm": {
        # Deeper/calmer read: a touch slower + even less noise (personal-voice style).
        "length_scale": 1.12,
        "noise_scale": 0.22,
        "noise_w_scale": 0.48,
        "sentence_gap_s": 0.08,
        "debreath": True,
    },
}


def _debreath(audio: np.ndarray, rate: int) -> np.ndarray:
    """Reduce airy hiss without killing consonants (gentle HF atten on soft frames)."""
    audio = np.asarray(audio, dtype=np.float32).copy()
    if audio.size < rate // 10:
        return audio
    # One-pole low-pass reference; mix more of it when frame energy is low (breath).
    alpha = 0.18  # ~ mild smoothness at 22k
    smooth = np.empty_like(audio)
    prev = 0.0
    for i, sample in enumerate(audio):
        prev = prev + alpha * (float(sample) - prev)
        smooth[i] = prev
    frame = max(1, int(rate * 0.02))
    energy = np.convolve(audio * audio, np.ones(frame) / frame, mode="same")
    # Soft frames (breath / trailing air) lean toward smoothed signal.
    thr = float(np.percentile(energy, 55))
    blend = np.clip((thr - energy) / (thr + 1e-8), 0.0, 0.55)
    out = audio * (1.0 - blend) + smooth * blend
    peak = float(np.max(np.abs(out))) or 1.0
    if peak > 0.82:
        out *= 0.82 / peak
    return out.astype(np.float32)


def _synth(voice: PiperVoice, text: str, preset: dict) -> tuple[np.ndarray, int]:
    import re

    parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+", text.strip()) if p.strip()]
    cfg = SynthesisConfig(
        length_scale=float(preset["length_scale"]),
        noise_scale=float(preset["noise_scale"]),
        noise_w_scale=float(preset["noise_w_scale"]),
        normalize_audio=False,
        volume=0.9,
    )
    chunks: list[np.ndarray] = []
    rate = 22050
    gap = int(rate * float(preset["sentence_gap_s"]))
    for index, part in enumerate(parts):
        piece = list(voice.synthesize(part, cfg))
        if not piece:
            continue
        rate = piece[0].sample_rate
        pcm = np.frombuffer(
            b"".join(c.audio_int16_bytes for c in piece),
            dtype=np.int16,
        ).astype(np.float32) / 32768.0
        if index and gap > 0:
            chunks.append(np.zeros(gap, dtype=np.float32))
        chunks.append(pcm)
    audio = np.concatenate(chunks) if chunks else np.zeros(1, dtype=np.float32)
    if preset.get("debreath"):
        audio = _debreath(audio, rate)
    return audio, rate


def _write_wav(path: Path, audio: np.ndarray, rate: int) -> None:
    pcm = np.clip(audio * 32767.0, -32768, 32767).astype(np.int16)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(pcm.tobytes())


def _web_44k(src: Path) -> Path:
    data, rate = _read(src)
    target = 44100
    if rate != target:
        x_old = np.linspace(0.0, 1.0, num=len(data), endpoint=False)
        n_new = int(len(data) * target / rate)
        data = np.interp(np.linspace(0.0, 1.0, num=n_new, endpoint=False), x_old, data).astype(
            np.float32
        )
        rate = target
    out = src.with_name(src.stem + "_web.wav")
    _write_wav(out, data, rate)
    return out


def _read(path: Path) -> tuple[np.ndarray, int]:
    with wave.open(str(path), "rb") as handle:
        rate = handle.getframerate()
        frames = handle.readframes(handle.getnframes())
    data = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    return data, rate


def main() -> None:
    if not MODEL.is_file():
        raise SystemExit(f"Missing model: {MODEL}")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    print(f"Loading {MODEL} ...", flush=True)
    voice = PiperVoice.load(str(MODEL))
    meta = {}
    for name, preset in PRESETS.items():
        print(f"Synthesizing {name}: {preset}", flush=True)
        t0 = time.perf_counter()
        audio, rate = _synth(voice, TEXT, preset)
        elapsed = time.perf_counter() - t0
        path = OUT_DIR / f"{name}.wav"
        _write_wav(path, audio, rate)
        web = _web_44k(path)
        dur = len(audio) / rate
        meta[name] = {
            **preset,
            "duration_s": round(dur, 2),
            "synth_s": round(elapsed, 2),
            "wav": path.name,
            "web": web.name,
        }
        print(f"  -> {path.name} ({dur:.1f}s in {elapsed:.2f}s)", flush=True)
    (OUT_DIR / "piper_human_presets.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    print("Done. Open http://157.20.104.86:8765/ on your laptop.", flush=True)


if __name__ == "__main__":
    main()
