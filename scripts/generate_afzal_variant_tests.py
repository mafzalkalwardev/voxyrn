"""Probe AFZAL variants and write short listening-test WAVs."""
from __future__ import annotations

import base64
import json
import os
from importlib import reload
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "audio" / "voice_preview" / "afzal_tests"
LINE = "This is Commander with Indus. Quick status — systems are steady and we are ready."


def main() -> None:
    os.chdir(ROOT)
    os.environ.setdefault("INDUS_LIVE_MODELS", "data/indus_live")
    os.environ.setdefault("INDUS_LIVE_ROOT_KOKORO", "models/kokoro")
    os.environ.setdefault("INDUS_CHATTERBOX_NANO", "data/indus_live/nano")
    os.environ.setdefault("INDUS_AFZAL_V2", "data/indus_live/private/afzal-v2")

    import src.indus_voice.paths as paths
    import src.indus_voice.runtime as runtime
    import src.indus_voice.service as service

    reload(paths)
    reload(runtime)
    reload(service)

    OUT.mkdir(parents=True, exist_ok=True)
    svc = service.VoiceService()
    status = svc.status()
    commander = next(a for a in status["agents"] if a["agent"] == "commander")
    print("kokoroReady", status["kokoroReady"], "nanoReady", status["nanoReady"])
    print("commander variants:")
    for row in commander["variants"]:
        print(" ", row)

    jobs = [
        ("commander", "natural", "01_afzal_natural.wav"),
        ("commander", "authority", "02_afzal_authority.wav"),
        ("commander", "calm", "03_afzal_calm.wav"),
        ("commander", "cinematic", "04_afzal_cinematic.wav"),
        # Fifth clip: Kokoro Support (distinct from AFZAL/Nano) for A/B listen.
        ("support", "natural", "05_kokoro_support_af_nicole.wav"),
    ]
    results = []
    for agent, variant, filename in jobs:
        print(f"\nSynthesizing {agent} / {variant} -> {filename}")
        result = svc.audition(
            agent=agent,
            text=LINE,
            speed=1.10,
            pause_ms=120,
            variant=variant,
        )
        entry = {
            "agent": agent,
            "variant": variant if agent == "commander" else None,
            "identity": result.identity,
            "ok": result.ok,
            "status": result.status,
            "missing": result.missing,
            "file": None,
            "note": result.note,
        }
        if result.ok and result.audio_b64:
            path = OUT / filename
            path.write_bytes(base64.b64decode(result.audio_b64))
            entry["file"] = str(path)
            entry["bytes"] = path.stat().st_size
            print("  wrote", path, path.stat().st_size, "bytes")
        else:
            print("  FAILED", result.status, result.missing, result.note)
        results.append(entry)

    summary = OUT / "summary.json"
    summary.write_text(json.dumps(results, indent=2), encoding="utf-8")
    print("\nSummary:", summary)


if __name__ == "__main__":
    main()
