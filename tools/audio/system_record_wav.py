"""Record N seconds from an input device under SYSTEM / Session 0."""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LOG = ROOT / "logs" / "system_record_wav.log"


def main() -> int:
    if len(sys.argv) < 4:
        print("usage: system_record_wav.py <out.wav> <seconds> <device_hint>")
        return 2
    out = Path(sys.argv[1])
    seconds = float(sys.argv[2])
    hint = sys.argv[3]
    LOG.parent.mkdir(parents=True, exist_ok=True)
    try:
        import numpy as np
        import sounddevice as sd
        import soundfile as sf

        devices = sd.query_devices()
        hint_l = hint.lower()
        cap = None
        for i, d in enumerate(devices):
            if int(d.get("max_input_channels") or 0) <= 0:
                continue
            name = str(d.get("name") or "").lower()
            if hint_l.split("(")[0].strip() in name or hint_l in name:
                cap = i
                break
        if cap is None:
            LOG.write_text(f"REC_FAIL no input matching {hint!r}\n", encoding="utf-8")
            return 1
        rate = 16000
        frames = max(1, int(seconds * rate))
        rec = sd.rec(frames, samplerate=rate, channels=1, dtype="float32", device=cap)
        sd.wait()
        peak = float(np.max(np.abs(rec))) if len(rec) else 0.0
        out.parent.mkdir(parents=True, exist_ok=True)
        sf.write(str(out), rec, rate)
        LOG.write_text(
            f"REC_OK device={cap} peak={peak:.4f} path={out} t={time.time():.0f}\n",
            encoding="utf-8",
        )
        return 0 if peak >= 0.001 else 3
    except Exception as exc:
        LOG.write_text(f"REC_FAIL {type(exc).__name__}: {exc}\n", encoding="utf-8")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
