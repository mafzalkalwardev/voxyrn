"""Telephony backends: Google Voice today, carrier APIs for scale."""
from __future__ import annotations

import os

from src.telephony.base import CallEvent, CallHandle, TelephonyBackend
from src.telephony.fake import FakeBackend
from src.telephony.google_voice import GoogleVoiceBackend


def get_backend(name: str | None = None) -> TelephonyBackend:
    chosen = (name or os.getenv("TELEPHONY_BACKEND", "google_voice")).strip().lower()
    if chosen in {"fake", "test"}:
        return FakeBackend()
    if chosen in {"twilio"}:
        from src.telephony.twilio import TwilioBackend

        return TwilioBackend()
    return GoogleVoiceBackend()


__all__ = [
    "CallEvent",
    "CallHandle",
    "FakeBackend",
    "GoogleVoiceBackend",
    "TelephonyBackend",
    "get_backend",
]
