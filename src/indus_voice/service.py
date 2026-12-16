"""Persistent model workers, sentence playback queue, one active stream, cancel on stop."""
from __future__ import annotations

import base64
import io
import logging
import threading
import uuid
import wave
from dataclasses import dataclass, field
from typing import Any, Callable

import numpy as np

from src.indus_voice.conversation import clean, pause, sentences
from src.indus_voice.registry import (
    AFZAL_VARIANTS,
    COMMANDER_DEFAULT_VARIANT,
    AGENT_VOICES,
    NANO_IDENTITIES,
    all_audition_voices,
    voice_for,
)
from src.indus_voice.runtime import probe_identity, synth_english, verify_asset

logger = logging.getLogger("GoogleVoiceAgent.IndusVoice")

DEFAULT_SPEED = 1.10
DEFAULT_PAUSE_MS = 120


@dataclass
class AuditionResult:
    ok: bool
    request_id: str
    agent: str
    voice_id: str
    identity: str
    text: str
    status: str = "ok"
    missing: list[str] = field(default_factory=list)
    note: str = ""
    audio_b64: str = ""
    synth_ms: float = 0.0
    duration_ms: float = 0.0
    rtf: float = 0.0
    segments: list[dict[str, Any]] = field(default_factory=list)
    cancelled: bool = False

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "ok": self.ok,
            "requestId": self.request_id,
            "agent": self.agent,
            "voiceId": self.voice_id,
            "identity": self.identity,
            "text": self.text,
            "status": self.status,
            "missing": self.missing,
            "note": self.note,
            "synthMs": round(self.synth_ms, 2),
            "durationMs": round(self.duration_ms, 2),
            "rtf": round(self.rtf, 3) if self.duration_ms else 0.0,
            "segments": self.segments,
            "cancelled": self.cancelled,
        }
        if self.audio_b64:
            payload["audio"] = f"data:audio/wav;base64,{self.audio_b64}"
        return payload


class VoiceService:
    """Single-flight audition/synthesis service with cancel support."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._active_id: str | None = None
        self._queue_depth = 0

    def status(self) -> dict[str, Any]:
        kokoro_ready = verify_asset("kokoro") is not None
        nano_ready = verify_asset("nano") is not None
        agents = []
        for item in all_audition_voices():
            variant = "natural" if item.voice_id in NANO_IDENTITIES else "natural"
            probe = probe_identity(item.voice_id, variant)
            # Commander variants availability
            variants = []
            if item.agent == "commander":
                for name in AFZAL_VARIANTS:
                    vprobe = probe_identity("afzal-v2", name)
                    variants.append(
                        {
                            "variant": name,
                            "ready": vprobe["ready"],
                            "missing": vprobe["missing"],
                        }
                    )
            agents.append(
                {
                    **item.to_dict(),
                    "ready": probe["ready"],
                    "missing": probe["missing"],
                    "variants": variants,
                }
            )
        from src.indus_voice.paths import paths_report

        return {
            "ok": True,
            "kokoroReady": kokoro_ready,
            "nanoReady": nano_ready,
            "defaults": {
                "speed": DEFAULT_SPEED,
                "pauseMs": DEFAULT_PAUSE_MS,
                "commanderVariant": COMMANDER_DEFAULT_VARIANT,
            },
            "activeRequestId": self._active_id,
            "agents": agents,
            "assignments": [
                {
                    "agent": a.agent,
                    "name": a.name,
                    "voiceId": a.voice_id,
                    "engine": a.engine,
                }
                for a in AGENT_VOICES
            ],
            "inventory": paths_report(),
        }

    def stop(self, request_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            if request_id and self._active_id and request_id != self._active_id:
                return {"ok": True, "stopped": False, "reason": "not-active"}
            self._cancel.set()
            active = self._active_id
        return {"ok": True, "stopped": True, "requestId": active}

    def audition(
        self,
        *,
        agent: str,
        text: str,
        speed: float = DEFAULT_SPEED,
        pause_ms: int = DEFAULT_PAUSE_MS,
        variant: str = COMMANDER_DEFAULT_VARIANT,
        style: str = "professional",
        on_segment: Callable[[dict[str, Any]], None] | None = None,
    ) -> AuditionResult:
        request_id = uuid.uuid4().hex
        entry = voice_for(agent)
        spoken = clean(text)
        if entry is None:
            return AuditionResult(
                ok=False,
                request_id=request_id,
                agent=agent,
                voice_id="",
                identity="",
                text=spoken or text,
                status="unavailable",
                missing=[f"Unknown agent '{agent}'"],
                note=f"No INDUS voice registry entry for agent '{agent}'.",
            )
        speed = float(min(1.30, max(0.80, speed or DEFAULT_SPEED)))
        pause_ms = int(min(800, max(80, pause_ms or DEFAULT_PAUSE_MS)))
        variant = (variant or COMMANDER_DEFAULT_VARIANT).strip().lower()
        if variant not in AFZAL_VARIANTS:
            variant = COMMANDER_DEFAULT_VARIANT

        probe = probe_identity(entry.voice_id, variant)
        if not probe["ready"]:
            return AuditionResult(
                ok=False,
                request_id=request_id,
                agent=entry.agent,
                voice_id=entry.voice_id,
                identity=entry.voice_id,
                text=spoken or text,
                status="unavailable",
                missing=list(probe.get("missing") or []),
                note=(
                    f"Voice identity '{entry.voice_id}' is unavailable. "
                    "Showing the text so you can still read the line. "
                    + "; ".join(probe.get("missing") or [])
                ),
            )
        if not spoken:
            return AuditionResult(
                ok=False,
                request_id=request_id,
                agent=entry.agent,
                voice_id=entry.voice_id,
                identity=entry.voice_id,
                text="",
                status="unavailable",
                missing=["Empty audition text"],
                note="Nothing to speak.",
            )

        with self._lock:
            self._cancel.clear()
            self._active_id = request_id

        try:
            return self._run_audition(
                request_id=request_id,
                entry=entry,
                spoken=spoken,
                speed=speed,
                pause_ms=pause_ms,
                variant=variant,
                style=style,
                on_segment=on_segment,
            )
        finally:
            with self._lock:
                if self._active_id == request_id:
                    self._active_id = None

    def _run_audition(
        self,
        *,
        request_id: str,
        entry,
        spoken: str,
        speed: float,
        pause_ms: int,
        variant: str,
        style: str,
        on_segment: Callable[[dict[str, Any]], None] | None,
    ) -> AuditionResult:
        lines = list(sentences([spoken]))
        pcm_chunks: list[np.ndarray] = []
        rate = 24000
        segments: list[dict[str, Any]] = []
        total_synth = 0.0
        identity = entry.voice_id
        cancelled = False

        for index, line in enumerate(lines, 1):
            if self._cancel.is_set():
                cancelled = True
                break
            gap_ms = pause(line, style, index, breath_every=0, base=pause_ms)
            try:
                wav, identity, synth_ms, duration_ms = synth_english(
                    line,
                    entry.voice_id,
                    speed=speed,
                    variant=variant,
                    sentence_pause_s=0.0,
                )
            except Exception as exc:
                logger.exception("INDUS audition synth failed")
                return AuditionResult(
                    ok=False,
                    request_id=request_id,
                    agent=entry.agent,
                    voice_id=entry.voice_id,
                    identity=entry.voice_id,
                    text=spoken,
                    status="error",
                    missing=[type(exc).__name__],
                    note=f"Synthesis failed for identity '{entry.voice_id}'. Text kept for reading.",
                    segments=segments,
                )
            total_synth += synth_ms
            with wave.open(io.BytesIO(wav), "rb") as handle:
                rate = handle.getframerate()
                frames = np.frombuffer(handle.readframes(handle.getnframes()), dtype=np.int16)
            pcm_chunks.append(frames.astype(np.float32) / 32768.0)
            if gap_ms > 0 and index < len(lines):
                pcm_chunks.append(np.zeros(int(rate * gap_ms / 1000.0), dtype=np.float32))
            segment = {
                "index": index,
                "text": line,
                "gapMs": gap_ms if index < len(lines) else 0,
                "synthMs": round(synth_ms, 2),
                "durationMs": round(duration_ms, 2),
                "identity": identity,
            }
            segments.append(segment)
            if on_segment:
                on_segment(segment)

        if cancelled and not pcm_chunks:
            return AuditionResult(
                ok=False,
                request_id=request_id,
                agent=entry.agent,
                voice_id=entry.voice_id,
                identity=identity,
                text=spoken,
                status="cancelled",
                cancelled=True,
                note="Audition stopped before audio was ready.",
            )

        if not pcm_chunks:
            return AuditionResult(
                ok=False,
                request_id=request_id,
                agent=entry.agent,
                voice_id=entry.voice_id,
                identity=identity,
                text=spoken,
                status="unavailable",
                note="No audible segments were produced.",
            )

        audio = np.concatenate(pcm_chunks)
        out = io.BytesIO()
        with wave.open(out, "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(rate)
            handle.writeframes((np.clip(audio, -1, 1) * 32767).astype(np.int16).tobytes())
        duration_ms = (len(audio) / rate) * 1000.0
        rtf = (total_synth / duration_ms) if duration_ms > 0 else 0.0
        return AuditionResult(
            ok=True,
            request_id=request_id,
            agent=entry.agent,
            voice_id=entry.voice_id,
            identity=identity,
            text=spoken,
            status="cancelled" if cancelled else "ok",
            note=(
                f"Identity fixed: {identity}. Speed {speed:.2f}×, pause {pause_ms} ms."
                + (" Stopped early." if cancelled else "")
            ),
            audio_b64=base64.b64encode(out.getvalue()).decode("ascii"),
            synth_ms=total_synth,
            duration_ms=duration_ms,
            rtf=rtf,
            segments=segments,
            cancelled=cancelled,
        )


_SERVICE: VoiceService | None = None
_SERVICE_LOCK = threading.Lock()


def get_voice_service() -> VoiceService:
    global _SERVICE
    with _SERVICE_LOCK:
        if _SERVICE is None:
            _SERVICE = VoiceService()
        return _SERVICE
