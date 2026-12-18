"""Telephony abstraction and FakeBackend loop."""
import asyncio

from src.compliance import is_opt_out_text, maybe_override_ai_identity
from src.telephony import FakeBackend, get_backend


def test_fake_backend_scripts_ring_answer_and_opt_out():
    async def _run():
        backend = FakeBackend()
        handle = await backend.dial("+15555550100", "+15555550999", "call-1")
        assert handle.call_id == "call-1"

        events = []

        async def collect():
            async for event in backend.events("call-1"):
                events.append(event.kind)

        collector = asyncio.create_task(collect())
        await backend.script_answer_with_human_audio("call-1", b"\x00\x01" * 160)
        disclosure = maybe_override_ai_identity(
            "are you a robot?",
            "Sure thing.",
            "Acme Dispatch LLC",
        )
        assert "AI assistant" in disclosure
        assert is_opt_out_text("stop calling me")
        await backend.hangup("call-1")
        await collector
        assert events[0] == "ringing"
        assert "answered" in events
        assert events[-1] == "ended"

    asyncio.run(_run())


def test_get_backend_defaults_to_google_voice(monkeypatch):
    monkeypatch.delenv("TELEPHONY_BACKEND", raising=False)
    backend = get_backend()
    assert backend.name == "google_voice"
    assert backend.max_concurrency == 1
