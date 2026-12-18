"""Google Voice Acceptable Use Policy gates for multi-line operation."""
from __future__ import annotations

import logging
import os

logger = logging.getLogger("GoogleVoiceAgent")

MULTI_LINE_WARNING = (
    "Google Voice's Acceptable Use Policy prohibits automated calling, concurrent "
    "calls through automated processes, and using multiple accounts to scale calling. "
    "Accounts may be terminated. The carrier telephony backend is the supported way to scale."
)


def gv_allow_multi_line() -> bool:
    return os.getenv("GV_ALLOW_MULTI_LINE", "").strip().lower() in {"1", "true", "yes", "on"}


def effective_gv_concurrency(requested: int) -> int:
    """Cap concurrency at 1 unless GV_ALLOW_MULTI_LINE is explicitly enabled."""
    requested = max(1, int(requested or 1))
    if not gv_allow_multi_line():
        return 1
    return requested


def warn_multi_line_if_enabled() -> str:
    if not gv_allow_multi_line():
        return ""
    logger.warning("GV_ALLOW_MULTI_LINE is enabled. %s", MULTI_LINE_WARNING)
    return MULTI_LINE_WARNING
