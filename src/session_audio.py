"""Keep the interactive Windows session able to see local audio endpoints."""
from __future__ import annotations

import logging
import os
import re
import subprocess
import time

logger = logging.getLogger("GoogleVoiceAgent")


def current_session_name() -> str:
    try:
        out = subprocess.run(
            ["query", "user"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        ).stdout or ""
    except Exception:
        return ""
    for line in out.splitlines():
        if line.lstrip().startswith(">"):
            parts = line.lstrip(">").split()
            # USERNAME SESSIONNAME ID ...
            if len(parts) >= 2:
                return parts[1]
    return ""


def _configured_route_targets() -> tuple[str, str, str]:
    """Return (playback_wasapi_name, capture_name, endpoint_id) for readiness waits."""
    playback = (
        os.getenv("VOXYRN_EXPECT_PLAYBACK", "").strip()
        or os.getenv("VOXYRN_EXPECT_LOOPBACK", "").strip()
    )
    capture = os.getenv("VOXYRN_EXPECT_CAPTURE", "").strip()
    endpoint_id = os.getenv("VOXYRN_EXPECT_ENDPOINT_ID", "").strip()
    if playback or capture:
        return playback, capture, endpoint_id
    try:
        from src.gv_accounts import load_accounts

        for row in load_accounts():
            if not row.get("enabled", True):
                continue
            if not str(row.get("profile_name", "")).lower().startswith("gv_"):
                continue
            return (
                str(row.get("loopback_wasapi_name") or row.get("loopback_device") or "").strip(),
                str(row.get("capture_device") or "").strip(),
                str(row.get("loopback_endpoint_id") or "").strip(),
            )
    except Exception:
        pass
    return "", "", ""


def _audio_ready() -> bool:
    from src.audio_system_helper import session_portaudio_works, wasapi_route_visible

    if not session_portaudio_works():
        return False
    playback, capture, endpoint_id = _configured_route_targets()
    if not playback and not capture:
        return True
    if wasapi_route_visible(playback, capture, endpoint_id=endpoint_id):
        return True
    logger.warning(
        "PortAudio is up but the configured route is unavailable (playback=%r capture=%r)",
        playback,
        capture,
    )
    return False


def restore_console_audio_session(timeout_s: float = 20.0) -> bool:
    """
    If this process is on rdp-tcp (hidden waveOut), move it to console via tscon.

    Returns True only when PortAudio lists real devices and (when configured)
    the expected WASAPI render/capture endpoints are visible in this session.
    """
    from src.audio_setup import ensure_windows_microphone_privacy

    ensure_windows_microphone_privacy()
    if _audio_ready():
        return True

    session = current_session_name().lower()
    if session and "rdp" not in session and "console" not in session:
        logger.warning("Could not parse session name for audio restore (%r)", session)

    # Find our session id from query user (marked with '>').
    sid = None
    try:
        out = subprocess.run(
            ["query", "user"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        ).stdout or ""
        for line in out.splitlines():
            if not line.lstrip().startswith(">"):
                continue
            # Columns: USERNAME SESSIONNAME ID STATE ...
            parts = line.lstrip(">").split()
            for token in parts[1:]:
                if token.isdigit():
                    sid = token
                    break
            if sid is None:
                nums = re.findall(r"\b(\d+)\b", line)
                if nums:
                    # Prefer the small interactive id (not 65536 listen).
                    sid = next((n for n in nums if 1 <= int(n) <= 64), nums[0])
            break
    except Exception as exc:
        logger.warning("query user failed: %s", exc)

    if not sid:
        # Last resort: common interactive session on this host.
        sid = "2"
        logger.warning("Falling back to tscon session id %s", sid)

    logger.info("Moving session %s to console for local audio endpoints", sid)
    tscon = subprocess.run(
        ["tscon", str(sid), "/dest:console"],
        capture_output=True,
        text=True,
        check=False,
    )
    if tscon.returncode != 0:
        detail = (tscon.stderr or tscon.stdout or "").strip()
        logger.warning(
            "tscon %s failed (exit %s)%s",
            sid,
            tscon.returncode,
            f": {detail}" if detail else "",
        )
        return False

    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if _audio_ready():
            ensure_windows_microphone_privacy()
            logger.info(
                "Interactive audio endpoints restored (session=%s)",
                current_session_name(),
            )
            return True
        time.sleep(1.0)
    playback, capture, _endpoint = _configured_route_targets()
    logger.warning(
        "Audio still unavailable after console restore "
        "(portaudio/route playback=%r capture=%r)",
        playback,
        capture,
    )
    return False
