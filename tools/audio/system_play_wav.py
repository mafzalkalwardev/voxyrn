"""SYSTEM/session-0 WAV player for VB-CABLE (invoked by schtasks)."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LOG = ROOT / "logs" / "system_play_wav.log"


def main() -> int:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    try:
        import sounddevice as sd
        import soundfile as sf
        import numpy as np

        wav = Path(sys.argv[1])
        hint = sys.argv[2] if len(sys.argv) > 2 else "CABLE In"
        data, rate = sf.read(str(wav), dtype="float32")
        if getattr(data, "ndim", 1) > 1:
            data = data.mean(axis=1)
        sys.path.insert(0, str(ROOT))
        from src.line_audio import exact_wasapi_device

        if hint.casefold() == "cable in":
            names = ("CABLE In 16 Ch (VB-Audio Virtual Cable)", "CABLE Input (VB-Audio Virtual Cable)")
            candidates = {device["name"] for device in sd.query_devices() if device["name"] in names}
            if len(candidates) != 1:
                raise RuntimeError("Set the full VB-CABLE playback endpoint name")
            hint = candidates.pop()
        endpoint_id = sys.argv[3] if len(sys.argv) > 3 else ""
        idx = exact_wasapi_device(sd, hint, capture=False, endpoint_id=endpoint_id)
        target_rate = int(sd.query_devices(idx)["default_samplerate"])
        if target_rate != rate:
            from src.voice_playback import _resample_audio

            data = _resample_audio(data, int(rate), target_rate)
            rate = target_rate
        sd.play(np.asarray(data, dtype="float32"), int(rate), device=idx, blocking=True)
        LOG.write_text(f"PLAY_OK device={idx} file={wav}\n", encoding="utf-8")
        return 0
    except Exception as exc:
        LOG.write_text(f"PLAY_FAIL {type(exc).__name__}: {exc}\n", encoding="utf-8")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
