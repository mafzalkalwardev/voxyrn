"""Retry selected GV profiles one-at-a-time after console audio is ready."""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

PROFILES = sys.argv[1:] or ["gv_2", "gv_3", "gv_4", "gv_6", "gv_7"]
LOG = ROOT / "logs" / "live_converse_bench8.log"
OUT = ROOT / "logs" / "live_converse" / "20261219_003804"
PY = str(ROOT / ".venv" / "Scripts" / "python.exe")


def log(msg: str) -> None:
    with LOG.open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")
    print(msg, flush=True)


def portaudio_ok() -> bool:
    proc = subprocess.run(
        [PY, "-c", "import sounddevice as sd; print(len(sd.query_devices()))"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
    )
    ok = proc.returncode == 0 and proc.stdout.strip().isdigit() and int(proc.stdout.strip()) > 0
    log(f"portaudio={'ok' if ok else 'fail'} out={proc.stdout.strip()!r} err={proc.stderr.strip()[:120]!r}")
    return ok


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
    log(f"tscon {sid} exit={proc.returncode} {(proc.stderr or proc.stdout or '').strip()}")


def main() -> int:
    LOG.write_text(f"==== retry_profiles {time.strftime('%Y-%m-%d %H:%M:%S')} ====\n", encoding="utf-8")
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
    for profile in PROFILES:
        log(f"=== {profile} ===")
        tscon()
        ready = False
        for _ in range(10):
            time.sleep(3)
            if portaudio_ok():
                ready = True
                break
        if not ready:
            log(f"{profile} SKIP portaudio_unavailable")
            continue
        proc = subprocess.run(
            [PY, str(ROOT / "scripts" / "live_converse_all.py"), "--one", profile],
            cwd=str(ROOT),
            env=env,
        )
        log(f"{profile} exit={proc.returncode}")
        time.sleep(3)
    log("DONE")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
