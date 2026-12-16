"""INDUS Ops offline voice registry and unavailable-identity behavior."""
from __future__ import annotations

from src.indus_voice.conversation import clean, pause, sentences
from src.indus_voice.registry import (
    AFZAL_V2,
    AGENT_VOICES,
    KOKORO_V1_ENGLISH,
    assignment_report,
    kokoro_lang_for,
    voice_for,
)
from src.indus_voice.service import VoiceService


def test_registry_preserves_agent_voice_assignments():
    expected = {
        "commander": AFZAL_V2,
        "monitor": "bm_daniel",
        "seo": "af_nova",
        "mailforge": "bf_emma",
        "inquiries": "af_heart",
        "leads": "am_adam",
        "reports": "bm_george",
        "marketing": "af_bella",
        "scheduler": "bf_alice",
        "security": "am_fenrir",
        "backup": "am_michael",
        "devops": "am_echo",
        "content": "af_aoede",
        "translator": "af_kore",
        "crm": "af_sarah",
        "invoice": "bm_lewis",
        "support": "af_nicole",
        "competitor": "am_onyx",
        "analytics": "bf_isabella",
    }
    assert {item.agent: item.voice_id for item in AGENT_VOICES} == expected
    assert voice_for("support").voice_id == "af_nicole"
    assert voice_for("nicole-expressive").voice_id == "nicole-expressive"
    assert voice_for("nicole").voice_id == "nicole-v2"
    for row in assignment_report():
        if row["agent"] == "commander":
            assert row["commanderReference"] is True
        else:
            assert row["knownKokoroVoice"] is True
            assert row["voiceId"] in KOKORO_V1_ENGLISH


def test_kokoro_lang_routing():
    assert kokoro_lang_for("af_nicole") == "en-us"
    assert kokoro_lang_for("bm_daniel") == "en-gb"
    assert kokoro_lang_for("bf_emma") == "en-gb"


def test_sentence_pause_defaults():
    assert pause("Hello.", "professional", 1, 0, base=120) >= 60
    lines = list(sentences(["Hi there. How are you today?"]))
    assert len(lines) >= 2
    assert clean("**Hello** [tag]") == "Hello"


def test_audition_unavailable_returns_text(monkeypatch):
    service = VoiceService()

    def _probe(voice_id, variant="natural"):
        return {
            "voiceId": voice_id,
            "engine": "kokoro",
            "ready": False,
            "missing": ["kokoro-v1.0.onnx and voices-v1.0.bin"],
        }

    monkeypatch.setattr("src.indus_voice.service.probe_identity", _probe)
    result = service.audition(
        agent="support",
        text="Hello from Support.",
        speed=1.10,
        pause_ms=120,
    )
    assert result.ok is False
    assert result.status == "unavailable"
    assert "Hello from Support" in result.text
    assert result.missing
    assert "unavailable" in result.note.lower() or "Voice identity" in result.note
