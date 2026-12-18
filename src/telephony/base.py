"""Shared telephony backend protocol."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Protocol


@dataclass
class CallHandle:
    call_id: str
    to: str
    from_: str
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class CallEvent:
    call_id: str
    kind: str  # ringing | answered | ended | failed
    detail: str = ""


class TelephonyBackend(Protocol):
    name: str
    max_concurrency: int

    async def dial(self, to: str, from_: str, call_id: str) -> CallHandle: ...

    async def hangup(self, call_id: str) -> None: ...

    def audio_in(self, call_id: str) -> AsyncIterator[bytes]: ...

    async def audio_out(self, call_id: str, pcm16k: bytes) -> None: ...

    def events(self, call_id: str) -> AsyncIterator[CallEvent]: ...
