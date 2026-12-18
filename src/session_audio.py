"""Keep the interactive Windows session able to see local audio endpoints."""
from __future__ import annotations

import logging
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


def restore_console_audio_session(timeout_s: float = 20.0) -> bool:
    """
    If this process is on rdp-tcp (hidden waveOut), move it to console via tscon.

    Returns True when PortAudio can list devices afterward.
    """
    from src.audio_setup import ensure_windows_microphone_privacy
    from src.audio_system_helper import session_portaudio_works

    ensure_windows_microphone_privacy()
    if session_portaudio_works():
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
    subprocess.run(
        ["tscon", str(sid), "/dest:console"],
        capture_output=True,
        text=True,
        check=False,
    )

    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if session_portaudio_works():
            ensure_windows_microphone_privacy()
            logger.info("Interactive audio endpoints restored (session=%s)", current_session_name())
            return True
        time.sleep(1.0)
    logger.warning("PortAudio still unavailable after console restore attempt")
    return False
