"""Synthesize the live agent Edge TTS voice(s) and play via Windows SoundPlayer."""
from __future__ import annotations

import asyncio
import io
import subprocess
import sys
import time
from pathlib import Path

import edge_tts
import soundfile as sf

OUT = Path("audio/voice_preview")

OPENING = (
    "Hi, this is Ashley with Indus Transports LLC — "
    "am I speaking with the owner or the dispatcher?"
)
PITCH = (
    "We provide dedicated dispatch for owner-operators and small fleets — "
    "we find and negotiate loads, handle the broker paperwork, and you approve "
    "every load before we book it."
)
TEXT = f"{OPENING} {PITCH}"

VOICES = [
    ("en-US-GuyNeural", "CURRENT default agent voice (male)"),
    ("en-US-JennyNeural", "Female alternative — better match for Ashley"),
    ("en-US-AriaNeural", "Warm female alternative"),
]


async def synth(voice: str, text: str) -> bytes:
    communicate = edge_tts.Communicate(text, voice)
    chunks: list[bytes] = []
    async for chunk in communicate.stream():
        if chunk["type"] == "audio":
            chunks.append(chunk["data"])
    return b"".join(chunks)


def decode_mp3(mp3: bytes):
    try:
        return sf.read(io.BytesIO(mp3), dtype="float32")
    except Exception as exc:
        raise RuntimeError(f"Could not decode Edge TTS MP3: {exc}") from exc


def play_wav_windows(path: Path, duration_s: float) -> None:
    """Play with PowerShell SoundPlayer (no PortAudio required)."""
    abs_path = str(path.resolve()).replace("'", "''")
    ps = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        f"$p = New-Object System.Media.SoundPlayer '{abs_path}'; "
        "$p.PlaySync()"
    )
    subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps],
        check=False,
        timeout=max(30, int(duration_s) + 15),
    )


async def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    print("Default config voice: en-US-GuyNeural (edge)")
    print("Campaign agent name: Ashley (Indus Transports LLC)")
    print("Script sample:")
    print(TEXT)
    print("-" * 60)
    for voice, label in VOICES:
        print(f"\nSynthesizing {voice} — {label}", flush=True)
        mp3 = await synth(voice, TEXT)
        data, rate = decode_mp3(mp3)
        wav = OUT / f"{voice}.wav"
        sf.write(str(wav), data, rate, subtype="PCM_16")
        duration = float(data.shape[0] / rate)
        print(f"  Saved {wav} ({duration:.1f}s, {rate} Hz)", flush=True)
        print("  Playing on default speakers...", flush=True)
        play_wav_windows(wav, duration)
        time.sleep(0.4)
        print(f"  Done: {voice}", flush=True)
    print("\nAll previews finished.", flush=True)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise
