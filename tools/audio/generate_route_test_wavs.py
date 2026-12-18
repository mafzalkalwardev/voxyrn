"""Generate short TTS WAVs for routing/listen tests (no PortAudio required)."""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

OUT = ROOT / "audio" / "voice_preview" / "route_tests"
OUT.mkdir(parents=True, exist_ok=True)

LINES = {
    "opener": "Hi, this is Ashley with Indus Transports — am I talking to the owner?",
    "pitch": (
        "We run dedicated dispatch for owner-operators — find and negotiate loads, "
        "handle broker paperwork, and you approve every load before it books."
    ),
    "qualify": "What are you mainly running — dry van, reefer, flatbed, hotshot, or box truck?",
    "close": "Perfect — let's get you started today. Best email for the carrier packet?",
    "human_ack": "Got it — fair enough. Weak weeks still leave you short sometimes?",
}


def main() -> int:
    os.environ.setdefault("INDUS_LIVE_ROOT_KOKORO", "models/kokoro")
    os.environ.setdefault("TTS_ENGINE", "kokoro")
    from src.realtime_tts import save_tts_wav

    for name, text in LINES.items():
        path = OUT / f"{name}.wav"
        print(f"synth {name}…", flush=True)
        save_tts_wav(text, path)
        print(f"  wrote {path} ({path.stat().st_size} bytes)", flush=True)
    print("OK", OUT)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
