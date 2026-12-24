"""Call every gv_* Chrome profile one at a time and keep per-profile logs."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

from src.gv_accounts import load_accounts

LOG = ROOT / "logs" / "live_converse_bench9.log"
OUT = ROOT / "logs" / "live_converse" / datetime.now().strftime("%Y%m%d_%H%M%S")
PY = str(ROOT / ".venv" / "Scripts" / "python.exe")
PROFILES = [
    row["profile_name"]
    for row in load_accounts()
    if row.get("enabled") and str(row.get("profile_name", "")).startswith("gv_")
]


def log(msg: str) -> None:
    with LOG.open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")
    print(msg, flush=True)


def session_line() -> str:
    query = subprocess.run(["query", "user"], capture_output=True, text=True)
    for line in (query.stdout or "").splitlines():
        if line.lstrip().startswith(">"):
            return " ".join(line.replace(">", " ").split())
    return (query.stdout or query.stderr or "").strip()


def on_console() -> bool:
    line = session_line().lower()
    return "console" in line and "rdp-tcp" not in line


def tscon() -> None:
    query = subprocess.run(["query", "user"], capture_output=True, text=True)
    sid = "2"
    for line in (query.stdout or "").splitlines():
        if line.lstrip().startswith(">"):
            for token in line.replace(">", " ").split():
                if token.isdigit() and 1 <= int(token) <= 64:
                    sid = token
                    break
    proc = subprocess.run(["tscon", sid, "/dest:console"], capture_output=True, text=True)
    log(f"tscon {sid} exit={proc.returncode} session={session_line()!r} {(proc.stderr or '').strip()}")


def portaudio_count() -> int:
    proc = subprocess.run(
        [PY, "-c", "import sounddevice as sd; print(len(sd.query_devices()))"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
    )
    try:
        return int((proc.stdout or "").strip() or "0")
    except ValueError:
        return 0


def wait_ready() -> bool:
    for _ in range(12):
        tscon()
        time.sleep(3)
        count = portaudio_count()
        console = on_console()
        log(f"ready_check console={console} devices={count} session={session_line()!r}")
        if console and count >= 40:
            return True
    return False


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    LOG.write_text(
        f"==== all_profiles {time.strftime('%Y-%m-%d %H:%M:%S')} out={OUT} ====\n",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env.update({
        "PYTHONPATH": str(ROOT),
        "PYTHONUNBUFFERED": "1",
        "VOXYRN_COMPLIANCE_BYPASS": "1",
        "VOXYRN_ALLOW_RDP_AUDIO": "1",
        "VOXYRN_SEQUENTIAL_AUDIO": "1",
        "VOXYRN_CONVERSE_SUBPROCESS": "0",
        "LIVE_CONVERSE_PHONE": os.environ["LIVE_CONVERSE_PHONE"],
        "LIVE_CONVERSE_MAX_S": "40",
        "LIVE_CONVERSE_CAPTURE": "default",
        "LIVE_CONVERSE_OUT_ROOT": str(OUT),
        "CALLBACK_NUMBER": "+15555550199",
        "COMPANY_NAME": "Voxyrn Demo",
        "AGENT_NAME": "Alex",
        "STT_BACKEND": "local",
        "STT_LOCAL_MODEL": "tiny",
        "STT_MODEL_DIR": "models/whisper",
        "TTS_ENGINE": "kokoro",
        "KOKORO_SPEED": "1.05",
        "ANSWERED_SPEAK_DELAY_SECONDS": "0.15",
        "LISTEN_AFTER_TTS_DELAY_MS": "40",
        "VAD_SILENCE_FRAMES": "3",
        "WAIT_FOR_HUMAN_AUDIO": "0",
    })
    results = []
    for profile in PROFILES:
        log(f"=== {profile} ===")
        if not wait_ready():
            log(f"{profile} SKIP console_or_portaudio_unavailable session={session_line()!r}")
            results.append({
                "profile": profile,
                "ok": False,
                "connected": False,
                "notes": ["console_or_portaudio_unavailable"],
                "bench": {"verdict": "FAIL", "gaps": ["session_audio"]},
            })
            continue
        profile_log = OUT / f"{profile}.log"
        started = time.time()
        with profile_log.open("w", encoding="utf-8") as fh:
            proc = subprocess.run(
                [PY, str(ROOT / "scripts" / "live_converse_all.py"), "--one", profile],
                cwd=str(ROOT),
                env=env,
                stdout=fh,
                stderr=subprocess.STDOUT,
            )
        elapsed = round(time.time() - started, 1)
        part = OUT / f"{profile}_result.json"
        if part.is_file():
            try:
                row = json.loads(part.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                row = {"profile": profile, "ok": False, "notes": ["bad_result_json"]}
        else:
            row = {
                "profile": profile,
                "ok": False,
                "connected": False,
                "notes": [f"subprocess_exit={proc.returncode}"],
                "transcript": "",
            }
        row.setdefault("bench", {})
        row["bench"]["wall_s"] = elapsed
        row["bench"]["session_after"] = session_line()
        results.append(row)
        verdict = (row.get("bench") or {}).get("verdict")
        log(f"{profile} exit={proc.returncode} wall_s={elapsed} verdict={verdict} notes={row.get('notes')}")
        time.sleep(3)
    summary = {
        "phone": env["LIVE_CONVERSE_PHONE"],
        "out": str(OUT),
        "results": results,
        "ok": sum(1 for r in results if r.get("ok")),
    }
    (OUT / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    log(f"DONE ok={summary['ok']}/{len(results)} out={OUT}")
    return 0 if summary["ok"] == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
