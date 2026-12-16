"""INDUS Ops offline voice stack adapter for Voxyrn."""

from src.indus_voice.registry import AGENT_VOICES, AFZAL_V2, voice_for
from src.indus_voice.service import VoiceService, get_voice_service

__all__ = [
    "AGENT_VOICES",
    "AFZAL_V2",
    "voice_for",
    "VoiceService",
    "get_voice_service",
]
