"""Play/record audio through Session 0 (SYSTEM) when the RDP session has no devices.

On Windows Server RDP hosts, PortAudio/MMDevice often fail in the interactive
RDP session (waveOut=0) while the same devices work under SYSTEM/session 0.
VB-CABLE is a kernel virtual cable, so SYSTEM playback into CABLE Input still
reaches Chrome's mic (CABLE Output) once Chrome can open that capture device.
"""
from __future__ import annotations

import logging
import os
import subprocess
import tempfile
import threading
import time
from pathlib import Path

logger = logging.getLogger("GoogleVoiceAgent")

_HELPER_TASK = "VoxyrnPlayToCable"
_REC_TASK = "VoxyrnRecordFromCable"
_ROOT = Path(__file__).resolve().parents[1]
_PLAY_SCRIPT = _ROOT / "tools" / "audio" / "system_play_wav.py"
_REC_SCRIPT = _ROOT / "tools" / "audio" / "system_record_wav.py"
_LOG = _ROOT / "logs" / "system_play_wav.log"
_REC_LOG = _ROOT / "logs" / "system_record_wav.log"
# Serialize schtasks create/run — concurrent play+record was racing and timing out.
_SYSTEM_IO_LOCK = threading.Lock()


def session_portaudio_works() -> bool:
    """True only when PortAudio can list at least one input and one output.

    An empty device list used to count as success and caused console-restore to
    skip ``tscon`` while Chrome still saw 0 inputs / 0 outputs.
    """
    try:
        import sounddevice as sd

        devices = list(sd.query_devices())
        if not devices:
            return False
        has_input = any(int(device.get("max_input_channels") or 0) > 0 for device in devices)
        has_output = any(int(device.get("max_output_channels") or 0) > 0 for device in devices)
        return has_input and has_output
    except Exception:
        return False


def wasapi_route_visible(
    playback: str = "",
    capture: str = "",
    *,
    endpoint_id: str = "",
) -> bool:
    """True when the configured WASAPI playback/capture names exist in this session."""
    playback = (playback or "").strip()
    capture = (capture or "").strip()
    if not playback and not capture:
        return session_portaudio_works()
    try:
        import sounddevice as sd

        from src.line_audio import exact_wasapi_device

        if playback:
            exact_wasapi_device(
                sd,
                playback,
                capture=False,
                endpoint_id=endpoint_id or "",
            )
        if capture:
            exact_wasapi_device(sd, capture, capture=True)
        return True
    except Exception:
        return False


def _python_exe() -> str:
    py = os.environ.get("VOXYRN_PYTHON") or (
        Path(os.environ.get("LOCALAPPDATA", ""))
        / "Programs"
        / "Python"
        / "Python312"
        / "python.exe"
    )
    if Path(py).is_file():
        return str(py)
    return "python"


def _write_shim(path: Path, command_line: str) -> Path:
    """schtasks /TR max length is 261 chars — always invoke via a tiny cmd shim."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("@echo off\r\n" + command_line.rstrip() + "\r\n", encoding="utf-8")
    return path


def _run_system_task(task_name: str, shim: Path) -> None:
    subprocess.run(["schtasks", "/Delete", "/TN", task_name, "/F"], capture_output=True, check=False)
    create = subprocess.run(
        [
            "schtasks",
            "/Create",
            "/TN",
            task_name,
            "/TR",
            str(shim),
            "/SC",
            "ONCE",
            "/ST",
            "23:59",
            "/RU",
            "SYSTEM",
            "/RL",
            "HIGHEST",
            "/F",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if create.returncode != 0:
        raise RuntimeError(create.stderr or create.stdout or "schtasks create failed")
    run = subprocess.run(["schtasks", "/Run", "/TN", task_name], capture_output=True, text=True, check=False)
    if run.returncode != 0:
        raise RuntimeError(run.stderr or run.stdout or "schtasks run failed")


def play_wav_via_system(wav_path: Path | str, *, device_hint: str = "CABLE In", timeout_s: float = 120.0) -> float:
    """Play a WAV into the virtual cable using a SYSTEM scheduled task. Returns duration."""
    import soundfile as sf

    wav_path = Path(wav_path).resolve()
    if not wav_path.is_file():
        raise FileNotFoundError(wav_path)
    info = sf.info(str(wav_path))
    duration = float(info.duration)

    # Lock only schtasks create/run so play can overlap an in-flight SYSTEM record.
    with _SYSTEM_IO_LOCK:
        _LOG.parent.mkdir(parents=True, exist_ok=True)
        if _LOG.exists():
            _LOG.unlink(missing_ok=True)
        shim = _write_shim(
            _ROOT / "logs" / "_sys_play.cmd",
            f'"{_python_exe()}" "{_PLAY_SCRIPT}" "{wav_path}" "{device_hint}"',
        )
        _run_system_task(_HELPER_TASK, shim)

    deadline = time.time() + max(timeout_s, duration + 30)
    while time.time() < deadline:
        if _LOG.is_file():
            text = _LOG.read_text(encoding="utf-8", errors="replace")
            if "PLAY_OK" in text:
                logger.info("SYSTEM cable playback OK: %s (%.2fs)", wav_path.name, duration)
                return duration
            if "PLAY_FAIL" in text:
                raise RuntimeError(text.strip())
        time.sleep(0.25)
    raise TimeoutError(f"SYSTEM playback timed out for {wav_path}")


def play_numpy_via_system(data, samplerate: int, *, device_hint: str = "CABLE In") -> float:
    """Write a temp WAV and play it via SYSTEM into the virtual cable."""
    import numpy as np
    import soundfile as sf

    arr = np.asarray(data, dtype="float32")
    fd, name = tempfile.mkstemp(suffix=".wav", prefix="voxyrn_sys_")
    os.close(fd)
    path = Path(name)
    try:
        sf.write(str(path), arr, int(samplerate))
        return play_wav_via_system(path, device_hint=device_hint)
    finally:
        path.unlink(missing_ok=True)


def record_wav_via_system(
    out_path: Path | str,
    *,
    seconds: float = 5.0,
    device_hint: str = "CABLE Output",
    timeout_s: float = 90.0,
) -> Path | None:
    """
    Record from an input device under SYSTEM (Session 0).

    Used when the interactive RDP/console session loses PortAudio devices
    mid-run but Session 0 can still open VB-CABLE / Voicemeeter captures.
    """
    out_path = Path(out_path).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.exists():
        out_path.unlink(missing_ok=True)

    with _SYSTEM_IO_LOCK:
        _REC_LOG.parent.mkdir(parents=True, exist_ok=True)
        if _REC_LOG.exists():
            _REC_LOG.unlink(missing_ok=True)
        shim = _write_shim(
            _ROOT / "logs" / "_sys_rec.cmd",
            f'"{_python_exe()}" "{_REC_SCRIPT}" "{out_path}" {float(seconds):.2f} "{device_hint}"',
        )
        try:
            _run_system_task(_REC_TASK, shim)
        except RuntimeError as exc:
            logger.warning("SYSTEM record task failed: %s", exc)
            return None

    deadline = time.time() + max(timeout_s, float(seconds) + 20.0)
    while time.time() < deadline:
        if _REC_LOG.is_file():
            text = _REC_LOG.read_text(encoding="utf-8", errors="replace")
            if "REC_OK" in text and out_path.is_file():
                logger.info("SYSTEM capture OK: %s", out_path.name)
                return out_path
            if "REC_FAIL" in text:
                logger.warning("SYSTEM capture failed: %s", text.strip())
                return None
        time.sleep(0.25)
    logger.warning("SYSTEM capture timed out for %s", out_path)
    return None
