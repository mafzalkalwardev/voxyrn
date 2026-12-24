"""Dump unique WASAPI playback endpoints + remap gv_2..gv_8 aliases."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.gv_accounts import ACCOUNTS_FILE, save_account
from src.line_audio import _endpoint_id


def main() -> int:
    import sounddevice as sd

    apis = sd.query_hostapis()
    outs = []
    for i, d in enumerate(sd.query_devices()):
        if d["max_output_channels"] <= 0:
            continue
        if apis[d["hostapi"]]["name"] != "Windows WASAPI":
            continue
        name = d["name"]
        if not any(k in name for k in ("VB", "CABLE", "Voicemeeter", "Cable")):
            continue
        try:
            eid = _endpoint_id(sd, i)
        except Exception as exc:
            eid = f"ERR:{exc}"
        outs.append({"index": i, "name": name, "endpoint_id": eid})

    out_path = ROOT / "logs" / "wasapi_endpoints.json"
    out_path.write_text(json.dumps(outs, indent=2), encoding="utf-8")
    print(f"wrote {out_path} count={len(outs)}", flush=True)
    for row in outs:
        print(f"{row['index']}|{row['name']}|{row['endpoint_id']}", flush=True)

    # Prefer distinct Speakers (VB-Audio Voicemeeter VAIO) endpoints + CABLE variants.
    vm_speakers = [r for r in outs if r["name"].strip().casefold() == "speakers (vb-audio voicemeeter vaio)"]
    cable_in = [r for r in outs if "cable in 16" in r["name"].casefold()]
    cable_spk = [r for r in outs if r["name"].strip().casefold() == "speakers (vb-audio virtual cable)"]

    # Unique by endpoint id
    seen = set()
    unique_vm = []
    for r in vm_speakers:
        if r["endpoint_id"] in seen or r["endpoint_id"].startswith("ERR"):
            continue
        seen.add(r["endpoint_id"])
        unique_vm.append(r)

    print(f"unique_vm_speakers={len(unique_vm)} cable_in={len(cable_in)} cable_spk={len(cable_spk)}", flush=True)

    captures = [
        "CABLE Output (VB-Audio Virtual Cable)",
        "Voicemeeter Out 6 (VB-Audio Voicemeeter VAIO)",
        "Voicemeeter Out 1 (VB-Audio Voicemeeter VAIO)",
        "Voicemeeter Out 2 (VB-Audio Voicemeeter VAIO)",
        "Voicemeeter Out 3 (VB-Audio Voicemeeter VAIO)",
        "Voicemeeter Out 4 (VB-Audio Voicemeeter VAIO)",
        "Voicemeeter Out 5 (VB-Audio Voicemeeter VAIO)",
        "Voicemeeter Out 7 (VB-Audio Voicemeeter VAIO)",
        "Voicemeeter Out 8 (VB-Audio Voicemeeter VAIO)",
    ]

    # Build playback pool: keep gv_1 on CABLE In; assign remaining unique endpoints to gv_2+
    pool = []
    if cable_in:
        pool.append(("CABLE In 16 Ch (VB-Audio Virtual Cable)", cable_in[0]["name"], cable_in[0]["endpoint_id"]))
    for n, r in enumerate(unique_vm, start=2):
        pool.append((f"Line{n} Playback", r["name"], r["endpoint_id"]))
    if cable_spk and len(pool) < 8:
        pool.append(("CABLE Speakers Playback", cable_spk[0]["name"], cable_spk[0]["endpoint_id"]))

    raw = json.loads(ACCOUNTS_FILE.read_text(encoding="utf-8"))
    by_profile = {row["profile_name"]: row for row in raw if isinstance(row, dict)}

    for idx in range(1, 9):
        profile = f"gv_{idx}"
        row = by_profile.get(profile)
        if not row:
            print(f"skip missing {profile}", flush=True)
            continue
        if idx - 1 >= len(pool):
            print(f"{profile}: no unique playback left — leave disabled routing", flush=True)
            continue
        label, wasapi, eid = pool[idx - 1]
        cap = captures[idx - 1] if idx - 1 < len(captures) else captures[-1]
        payload = {
            "id": row["id"],
            "email": row["email"],
            "profile_name": profile,
            "name": row.get("name") or profile,
            "loopback_device": label,
            "capture_device": cap,
            "loopback_wasapi_name": wasapi,
            "loopback_endpoint_id": eid,
            "voicemeeter_strip": row.get("voicemeeter_strip"),
            "voicemeeter_bus": row.get("voicemeeter_bus") or "",
            "enabled": True,
        }
        # Clear broken strip/bus for lines without a verified Voicemeeter map
        if idx >= 3:
            payload["voicemeeter_strip"] = None
            payload["voicemeeter_bus"] = ""
        save_account(payload)
        print(f"mapped {profile} -> {label} / {wasapi} / {cap}", flush=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
