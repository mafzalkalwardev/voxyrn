"""Twilio Programmable Voice + Media Streams backend (scaffold).

Config: TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_FROM_NUMBERS, PUBLIC_BASE_URL.
Audio is 8 kHz μ-law on the wire, resampled to/from 16 kHz PCM for rust_core.
"""
from __future__ import annotations

import os
from typing import AsyncIterator

from src.telephony.base import CallEvent, CallHandle


class TwilioBackend:
    name = "twilio"
    max_concurrency = 25

    def __init__(self) -> None:
        self.account_sid = os.getenv("TWILIO_ACCOUNT_SID", "").strip()
        self.auth_token = os.getenv("TWILIO_AUTH_TOKEN", "").strip()
        self.from_numbers = [
            part.strip()
            for part in os.getenv("TWILIO_FROM_NUMBERS", "").split(",")
            if part.strip()
        ]
        self.public_base_url = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")

    def configured(self) -> bool:
        return bool(self.account_sid and self.auth_token and self.from_numbers and self.public_base_url)

    async def dial(self, to: str, from_: str, call_id: str) -> CallHandle:
        if not self.configured():
            raise RuntimeError(
                "Twilio backend is not configured. Set TWILIO_ACCOUNT_SID, "
                "TWILIO_AUTH_TOKEN, TWILIO_FROM_NUMBERS, and PUBLIC_BASE_URL."
            )
        # Full REST + Media Streams wiring lands with the next carrier cutover.
        raise NotImplementedError(
            "Twilio dial is scaffolded. Mount /telephony/twilio/stream and use "
            "Twilio's machineDetection alongside the local voicemail detector."
        )

    async def hangup(self, call_id: str) -> None:
        return None

    def audio_in(self, call_id: str) -> AsyncIterator[bytes]:
        async def _empty():
            if False:  # pragma: no cover
                yield b""
            return

        return _empty()

    async def audio_out(self, call_id: str, pcm16k: bytes) -> None:
        return None

    def events(self, call_id: str) -> AsyncIterator[CallEvent]:
        async def _empty():
            if False:  # pragma: no cover
                yield CallEvent(call_id, "ended")
            return

        return _empty()
