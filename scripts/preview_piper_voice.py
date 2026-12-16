"""Synthesize the Indus opening with Piper en_US-lessac-medium and save a WAV."""
from __future__ import annotations

import time
import wave
from pathlib import Path

from piper import PiperVoice
from piper.config import SynthesisConfig

MODEL = Path("models/piper/en_US-lessac-medium.onnx")
OUT = Path("audio/voice_preview/piper_en_US-lessac-medium.wav")

TEXT = (
    "Hi, this is Ashley with Indus Transports LLC — "
    "am I speaking with the owner or the dispatcher? "
    "We provide dedicated dispatch for owner-operators and small fleets — "
    "we find and negotiate loads, handle the broker paperwork, and you approve "
    "every load before we book it."
)


def main() -> None:
    if not MODEL.is_file():
        raise SystemExit(f"Missing Piper model: {MODEL}")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    print(f"Loading {MODEL} ...", flush=True)
    voice = PiperVoice.load(str(MODEL))
    # Match default dialer prosody roughly (length_scale 1.07 => a bit slower).
    cfg = SynthesisConfig(length_scale=1.07, noise_scale=0.5, noise_w_scale=0.92)
    print("Synthesizing...", flush=True)
    t0 = time.perf_counter()
    chunks = list(voice.synthesize(TEXT, cfg))
    elapsed = time.perf_counter() - t0
    if not chunks:
        raise SystemExit("Piper returned no audio")
    pcm = b"".join(c.audio_int16_bytes for c in chunks)
    rate = chunks[0].sample_rate
    with wave.open(str(OUT), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(pcm)
    duration = (len(pcm) // 2) / rate
    print(f"Saved {OUT} ({duration:.1f}s speech in {elapsed:.2f}s, {rate} Hz)", flush=True)
    print(f"RTF ~ {duration / max(elapsed, 1e-6):.1f}x", flush=True)
    try:
        import winsound

        print("Playing via winsound...", flush=True)
        winsound.PlaySound(str(OUT.resolve()), winsound.SND_FILENAME)
        print("Playback finished.", flush=True)
    except Exception as exc:
        print(f"Playback failed ({exc}). Open the WAV manually.", flush=True)


if __name__ == "__main__":
    main()
