"""Find WASAPI playback×capture pairs that pass the 0.05 tone gate."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.line_audio import _endpoint_id, measure_tone, MIN_TONE_PEAK


def main() -> int:
    import sounddevice as sd

    apis = sd.query_hostapis()
    plays = []
    caps = []
    for i, d in enumerate(sd.query_devices()):
        if apis[d["hostapi"]]["name"] != "Windows WASAPI":
            continue
        name = d["name"]
        if not any(k in name for k in ("VB", "CABLE", "Voicemeeter", "Cable")):
            continue
        if d["max_output_channels"] > 0:
            try:
                eid = _endpoint_id(sd, i)
            except Exception:
                continue
            plays.append((name, eid))
        if d["max_input_channels"] > 0:
            caps.append(name)

    # Dedupe play by endpoint, cap by name
    seen = set()
    uniq_plays = []
    for name, eid in plays:
        if eid in seen:
            continue
        seen.add(eid)
        uniq_plays.append((name, eid))
    caps = list(dict.fromkeys(caps))

    hits = []
    log = []
    for name, eid in uniq_plays:
        for cap in caps:
            try:
                peak = measure_tone(name, cap, endpoint_id=eid)
            except Exception as exc:
                log.append(f"ERR {name[:40]}|{eid[-12:]}|{cap[:40]}|{exc}")
                continue
            mark = "HIT" if peak >= MIN_TONE_PEAK else "low"
            line = f"{mark} peak={peak:.4f} play={name}|{eid} mic={cap}"
            log.append(line)
            print(line, flush=True)
            if peak >= MIN_TONE_PEAK:
                hits.append(
                    {
                        "loopback_wasapi_name": name,
                        "loopback_endpoint_id": eid,
                        "capture_device": cap,
                        "tone_peak": peak,
                    }
                )

    out = {
        "hits": hits,
        "play_count": len(uniq_plays),
        "cap_count": len(caps),
    }
    (ROOT / "logs" / "tone_pairs.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
    (ROOT / "logs" / "tone_pairs.log").write_text("\n".join(log) + "\n", encoding="utf-8")
    print(f"hits={len(hits)} wrote logs/tone_pairs.json", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
