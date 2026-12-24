"""List soundcard loopback mics and try opening each."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
out = ROOT / "logs" / "loopback_diag.log"
lines: list[str] = []
try:
    import soundcard as sc

    lines.append(f"default_speaker={sc.default_speaker()}")
    for mic in sc.all_microphones(include_loopback=True):
        name = str(getattr(mic, "name", ""))
        is_loop = bool(getattr(mic, "isloopback", False))
        lines.append(f"mic name={name!r} loopback={is_loop}")
        try:
            with mic.recorder(samplerate=16000) as rec:
                data = rec.record(numframes=1600)
            lines.append(f"  OPEN_OK shape={getattr(data, 'shape', None)}")
        except Exception as exc:
            lines.append(f"  OPEN_FAIL {type(exc).__name__}: {exc}")
except Exception as exc:
    lines.append(f"FATAL {type(exc).__name__}: {exc}")
out.write_text("\n".join(lines) + "\n", encoding="utf-8")
print(f"wrote {out}", flush=True)
raise SystemExit(0)
