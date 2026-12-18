"""Scripted backend for end-to-end tests without a network."""
from __future__ import annotations

import asyncio
from collections import defaultdict
from typing import AsyncIterator

from src.telephony.base import CallEvent, CallHandle


class FakeBackend:
    name = "fake"
    max_concurrency = 8

    def __init__(self) -> None:
        self._events: dict[str, asyncio.Queue[CallEvent | None]] = {}
        self._audio_in: dict[str, asyncio.Queue[bytes | None]] = {}
        self._audio_out: dict[str, list[bytes]] = defaultdict(list)
        self._handles: dict[str, CallHandle] = {}

    async def dial(self, to: str, from_: str, call_id: str) -> CallHandle:
        handle = CallHandle(call_id=call_id, to=to, from_=from_)
        self._handles[call_id] = handle
        self._events[call_id] = asyncio.Queue()
        self._audio_in[call_id] = asyncio.Queue()
        await self._events[call_id].put(CallEvent(call_id, "ringing"))
        return handle

    async def hangup(self, call_id: str) -> None:
        queue = self._events.get(call_id)
        if queue is not None:
            await queue.put(CallEvent(call_id, "ended"))
            await queue.put(None)
        audio = self._audio_in.get(call_id)
        if audio is not None:
            await audio.put(None)

    def audio_in(self, call_id: str) -> AsyncIterator[bytes]:
        async def _gen():
            queue = self._audio_in[call_id]
            while True:
                frame = await queue.get()
                if frame is None:
                    break
                yield frame

        return _gen()

    async def audio_out(self, call_id: str, pcm16k: bytes) -> None:
        self._audio_out[call_id].append(bytes(pcm16k))

    def events(self, call_id: str) -> AsyncIterator[CallEvent]:
        async def _gen():
            queue = self._events[call_id]
            while True:
                event = await queue.get()
                if event is None:
                    break
                yield event

        return _gen()

    async def script_answer_with_human_audio(self, call_id: str, pcm16k: bytes) -> None:
        await self._events[call_id].put(CallEvent(call_id, "answered"))
        await self._audio_in[call_id].put(pcm16k)

    async def script_opt_out_phrase(self, call_id: str, pcm16k: bytes) -> None:
        await self._audio_in[call_id].put(pcm16k)
