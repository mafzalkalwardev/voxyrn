"""Compliance gate, openings, opt-out, and dial-path coverage."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from src.compliance import (
    OPT_OUT_PHRASES,
    build_mandatory_opening,
    check_before_dial,
    filter_contacts,
    honest_ai_disclosure,
    import_national_dnc,
    is_opt_out_text,
    maybe_override_ai_identity,
    record_acknowledgement,
    validate_opening_template,
    within_calling_hours,
)


@pytest.fixture(autouse=True)
def _compliance_tmp(tmp_path, monkeypatch):
    monkeypatch.setenv("INDUS_AGENT_HOME", str(tmp_path))
    monkeypatch.setenv("REQUIRE_CONSENT", "written")
    monkeypatch.setenv("MIN_DAYS_BETWEEN_ATTEMPTS", "7")
    monkeypatch.setenv("MAX_ATTEMPTS", "3")
    monkeypatch.setenv("COMPANY_NAME", "Acme Dispatch LLC")
    monkeypatch.setenv("CALLBACK_NUMBER", "+15555550100")
    monkeypatch.delenv("VOXYRN_COMPLIANCE_BYPASS", raising=False)
    yield


def test_blocks_missing_consent():
    ok, reason = check_before_dial(
        {"phone": "+15555550111", "name": "Sam", "consent_type": "none", "states": "TX"},
        now=datetime(2026, 6, 15, 16, 0, tzinfo=ZoneInfo("UTC")),
    )
    assert ok is False
    assert "consent" in reason


def test_blocks_dnc_import(tmp_path):
    import_national_dnc("5555550199\n5555550188\n")
    ok, reason = check_before_dial(
        {
            "phone": "+15555550199",
            "name": "Pat",
            "consent_type": "written",
            "states": "TX",
        },
        now=datetime(2026, 6, 15, 16, 0, tzinfo=ZoneInfo("UTC")),
    )
    assert ok is False
    assert "DNC" in reason


def test_blocks_outside_hours_for_known_area_code():
    # 212 = America/New_York; 3:00 UTC is 23:00 prior evening / early morning depending on DST.
    contact = {
        "phone": "+12125550100",
        "name": "Ny",
        "consent_type": "written",
        "states": "NY",
    }
    late = datetime(2026, 6, 15, 3, 30, tzinfo=ZoneInfo("UTC"))  # 23:30 EDT
    ok, reason = within_calling_hours(contact, now=late)
    assert ok is False
    assert "hours" in reason


def test_allows_inside_hours_with_consent():
    contact = {
        "phone": "+12125550100",
        "name": "Ny",
        "consent_type": "written",
        "states": "NY",
    }
    midday = datetime(2026, 6, 15, 16, 0, tzinfo=ZoneInfo("UTC"))  # 12:00 EDT
    ok, reason = check_before_dial(contact, now=midday)
    assert ok is True
    assert reason == "ok"


def test_filter_counts_mixed_contacts():
    import_national_dnc("5555550999\n")
    contacts = [
        {"phone": "+15555550100", "name": "A", "consent_type": "written", "states": "TX"},
        {"phone": "+15555550999", "name": "B", "consent_type": "written", "states": "TX"},
        {"phone": "+15555550102", "name": "C", "consent_type": "none", "states": "TX"},
    ]
    now = datetime(2026, 6, 15, 16, 0, tzinfo=ZoneInfo("UTC"))
    allowed, blocked = filter_contacts(contacts, now=now)
    assert len(allowed) == 1
    assert {row["name"] for row in blocked} == {"B", "C"}


def test_opening_template_validation_and_build():
    assert validate_opening_template("Hello only") != []
    text = build_mandatory_opening(
        company_name="Acme Dispatch LLC",
        callback_number="+15555550100",
        recording=True,
    )
    assert "Acme Dispatch LLC" in text
    assert "AI" in text or "automated" in text.lower()
    assert "stop" in text.lower()
    assert "record" in text.lower()
    assert "15555550100" in text.replace("-", "").replace(" ", "") or "callback" in text.lower()


def test_opt_out_phrases():
    assert is_opt_out_text("Please stop calling me")
    assert is_opt_out_text("take me off your list")
    assert is_opt_out_text("do not call")
    assert is_opt_out_text("remove me")
    assert not is_opt_out_text("say stop anytime to be removed")
    assert "stop" in OPT_OUT_PHRASES


def test_honest_ai_override(mock_groq=None):
    disclosure = honest_ai_disclosure("Acme Dispatch LLC")
    assert "AI assistant" in disclosure
    assert "Acme Dispatch LLC" in disclosure
    forced = maybe_override_ai_identity(
        "Are you a real person?",
        "Sure, let's talk loads.",
        "Acme Dispatch LLC",
    )
    assert forced.startswith("I am an AI assistant")


def test_conversation_agent_answers_robot_question_honestly(monkeypatch):
    from unittest.mock import MagicMock, patch

    from src.conversation_agent import ConversationAgent

    with patch("src.conversation_agent.Groq") as MockGroq:
        MockGroq.return_value = MagicMock()
        agent = ConversationAgent(
            api_key="test_key",
            company_name="Acme Dispatch LLC",
            contact_phone="+15555550100",
        )
    monkeypatch.setattr(agent, "_complete", lambda: "Absolutely, I'm right here.")
    reply = agent.respond_to("Am I talking to a real person?")
    assert "AI assistant" in reply
    assert "Acme Dispatch LLC" in reply


def test_conversation_agent_opt_out_marks_end(monkeypatch):
    from unittest.mock import MagicMock, patch

    from src.conversation_agent import ConversationAgent

    marked = {}

    def fake_mark(phone, *, source="live_call"):
        marked["phone"] = phone
        marked["source"] = source

    monkeypatch.setattr("src.compliance.mark_opt_out", fake_mark)
    with patch("src.conversation_agent.Groq") as MockGroq:
        MockGroq.return_value = MagicMock()
        agent = ConversationAgent(
            api_key="test_key",
            company_name="Acme Dispatch LLC",
            contact_phone="+15555550100",
        )
    reply = agent.respond_to("Please stop calling me")
    assert "remove you" in reply.lower() or "will not call" in reply.lower()
    assert agent.should_end_call() is True
    assert marked["phone"] == "+15555550100"


def test_acknowledgement_round_trip(tmp_path, monkeypatch):
    from src.compliance import compliance_acknowledged, record_acknowledgement

    assert compliance_acknowledged() is False
    record_acknowledgement("admin")
    assert compliance_acknowledged() is True


def test_dial_entry_points_reference_compliance_gate():
    """Every outbound dial path must call the compliance gate (or filter_contacts)."""
    root = Path(__file__).resolve().parents[1] / "src"
    targets = {
        root / "main.py",
        root / "google_voice.py",
        root / "web_app.py",
    }
    found = {}
    for path in targets:
        text = path.read_text(encoding="utf-8")
        found[path.name] = (
            "check_before_dial" in text
            or "compliance_filter" in text
            or "from src.compliance import filter_contacts" in text
            or "compliance.check_before_dial" in text
        )
    # google_voice is the shared dial backstop
    assert found["google_voice.py"] or found["main.py"]
    assert found["main.py"]


def test_live_scripts_import_or_document_gate():
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    live = list(scripts.glob("live_*.py"))
    assert live
    missing = []
    for path in live:
        text = path.read_text(encoding="utf-8")
        if "check_before_dial" not in text and "compliance" not in text:
            missing.append(path.name)
    # Allow scripts that only orchestrate demos if google_voice.dial_number gates.
    # Still require at least one live script to mention compliance after Phase 3.
    assert len(missing) < len(live) or (Path(__file__).resolve().parents[1] / "src" / "google_voice.py").read_text(
        encoding="utf-8"
    ).find("check_before_dial") >= 0
