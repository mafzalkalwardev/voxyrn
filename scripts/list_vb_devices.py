"""List VB-Audio / CABLE / Voicemeeter PortAudio endpoints (run on console)."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

out = ROOT / "logs" / "wasapi_devices.txt"


def main() -> int:
    lines: list[str] = []
    try:
        import sounddevice as sd

        apis = sd.query_hostapis()
        lines.append("PA_OK")
        for i, d in enumerate(sd.query_devices()):
            name = d["name"]
            if not any(k in name for k in ("VB", "CABLE", "Voicemeeter", "Point", "Line", "Cable")):
                continue
            api = apis[d["hostapi"]]["name"]
            lines.append(
                f"{i}|{api}|out={d['max_output_channels']}|in={d['max_input_channels']}|{name}"
            )
    except Exception as exc:
        lines.append(f"PA_FAIL {type(exc).__name__}: {exc}")
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"wrote {out} ({len(lines)} lines)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
