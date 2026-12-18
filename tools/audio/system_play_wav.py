"""SYSTEM/session-0 WAV player for VB-CABLE (invoked by schtasks)."""
from __future__ import annotations

import sys
from pathlib import Path

LOG = Path(r"C:\Users\Administrator\Desktop\voxyrn\logs\system_play_wav.log")


def main() -> int:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    try:
        import sounddevice as sd
        import soundfile as sf
        import numpy as np

        wav = Path(sys.argv[1])
        hint = (sys.argv[2] if len(sys.argv) > 2 else "CABLE In").lower()
        data, rate = sf.read(str(wav), dtype="float32")
        if getattr(data, "ndim", 1) > 1:
            data = data.mean(axis=1)
        idx = None
        for i, d in enumerate(sd.query_devices()):
            name = d["name"].lower()
            if d["max_output_channels"] <= 0:
                continue
            if hint in name or ("cable in" in name) or ("cable input" in name):
                idx = i
                break
            if idx is None and "virtual cable" in name and "speakers" in name:
                idx = i
        if idx is None:
            raise RuntimeError("No CABLE Input device in PortAudio device list")
        sd.play(np.asarray(data, dtype="float32"), int(rate), device=idx, blocking=True)
        LOG.write_text(f"PLAY_OK device={idx} file={wav}\n", encoding="utf-8")
        return 0
    except Exception as exc:
        LOG.write_text(f"PLAY_FAIL {type(exc).__name__}: {exc}\n", encoding="utf-8")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
