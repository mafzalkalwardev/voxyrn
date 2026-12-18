"""Google Voice backend wrapping the existing Selenium + virtual-audio path."""
from __future__ import annotations

import asyncio
from typing import AsyncIterator

from src.gv_policy import effective_gv_concurrency
from src.telephony.base import CallEvent, CallHandle


class GoogleVoiceBackend:
    """Thin async façade. Live dialing still uses GoogleVoiceBrowser elsewhere."""

    name = "google_voice"

    def __init__(self) -> None:
        self._events: dict[str, asyncio.Queue[CallEvent | None]] = {}
        self.max_concurrency = effective_gv_concurrency(1)

    async def dial(self, to: str, from_: str, call_id: str) -> CallHandle:
        self._events[call_id] = asyncio.Queue()
        await self._events[call_id].put(CallEvent(call_id, "ringing", "delegated to GoogleVoiceBrowser"))
        return CallHandle(call_id=call_id, to=to, from_=from_, meta={"backend": self.name})

    async def hangup(self, call_id: str) -> None:
        queue = self._events.get(call_id)
        if queue is not None:
            await queue.put(CallEvent(call_id, "ended"))
            await queue.put(None)

    def audio_in(self, call_id: str) -> AsyncIterator[bytes]:
        async def _empty():
            if False:  # pragma: no cover
                yield b""
            return

        return _empty()

    async def audio_out(self, call_id: str, pcm16k: bytes) -> None:
        # Device playback remains in the Google Voice capture/TTS path.
        return None

    def events(self, call_id: str) -> AsyncIterator[CallEvent]:
        async def _gen():
            queue = self._events[call_id]
            while True:
                event = await queue.get()
                if event is None:
                    break
                yield event

        return _gen()
