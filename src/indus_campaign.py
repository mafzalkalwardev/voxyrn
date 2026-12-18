"""Campaign copy helpers. Values come from env — no hardcoded client identity."""

from __future__ import annotations

import os

COMPANY_NAME = os.getenv("COMPANY_NAME", "").strip()
AGENT_NAME = os.getenv("AGENT_NAME", "Agent").strip() or "Agent"
CALLBACK_NUMBER = os.getenv("CALLBACK_NUMBER", os.getenv("GOOGLE_VOICE_NUMBER", "")).strip()
COMPANY_WEBSITE = os.getenv("COMPANY_WEBSITE", "").strip()

COMPANY_CONTEXT = os.getenv(
    "COMPANY_CONTEXT",
    "Describe your company, offer, and what the agent should accomplish on the call. "
    "Never claim to represent a brand other than COMPANY_NAME.",
).strip()

SCREENING_PURPOSE = os.getenv(
    "SCREENING_PURPOSE_TEXT",
    "a scheduled business call about the configured company offer",
).strip()

OBJECTIVE = os.getenv(
    "CALL_OBJECTIVE",
    "qualify the contact, explain the configured offer honestly, and take the next "
    "agreed step on this call when appropriate",
).strip()

OFFER = os.getenv(
    "CALL_OFFER",
    "the product or service described in COMPANY_CONTEXT",
).strip()

_OPENING_TEMPLATES = [
    "Hi, this is {agent} with {company} — am I talking to the right person?",
    "Hey, {agent} with {company}. Got a quick minute?",
    "Hi, {agent} from {company}. We had a short note for you — is now okay?",
    "Hey, it's {agent} at {company}. Catch you at an okay time?",
    "Hi there, {agent} with {company}. Are you the decision maker on this?",
    "Hey, {agent} from {company} — I'll keep this short. Got thirty seconds?",
    "Hi, {agent} calling from {company}. Is this a good moment?",
    "Hello, {agent} with {company}. Quick call — is now alright?",
]


def _agent() -> str:
    return AGENT_NAME or "the agent"


def _company() -> str:
    return COMPANY_NAME or "our company"


def _render_openings(agent_name: str, company_name: str) -> list[str]:
    agent = (agent_name or _agent()).strip() or "the agent"
    company = (company_name or _company()).strip() or "our company"
    return [line.format(agent=agent, company=company) for line in _OPENING_TEMPLATES]


OPENINGS = _render_openings(AGENT_NAME, COMPANY_NAME)

PITCH_LINE = (
    "We are calling about the offer described for our company — "
    "I can share a short overview and answer a quick question."
)

QUALIFY_LINE = "What should I know about your needs before we go further?"

CLOSE_LINE = "If this is useful, what is the best next step for you today?"

VOICEMAIL_TEMPLATE = (
    "Hi, this is {agent} with {company}. "
    "I'm calling about our offer and would like to connect briefly. "
    "Please call me back at {callback}. Again, that number is {callback}. "
    "Thank you."
)

LIVE_CALL_FLOW = (
    "1) Opening: agent name + company + right-person check.",
    "2) Pitch only from COMPANY_CONTEXT — never another brand.",
    "3) Qualify with one clear question.",
    "4) Close with an agreed next step or opt-out if declined.",
    "5) Voicemail only: short drop with company and callback repeated twice.",
)


def full_dispatch_pitch_segments() -> list[str]:
    """Spoken pitch segments for live demos / proof calls."""
    openings = curated_openings()
    return [
        openings[0],
        f"{PITCH_LINE} {_company()} only represents itself — never another brand.",
        QUALIFY_LINE,
        CLOSE_LINE,
    ]


def full_dispatch_pitch() -> str:
    """Single-block full pitch (for one-shot demos)."""
    return " ".join(full_dispatch_pitch_segments())


def voicemail_text(callback_number: str = "") -> str:
    number = (callback_number or CALLBACK_NUMBER or "the callback number on file").strip()
    return VOICEMAIL_TEMPLATE.format(
        agent=_agent(),
        company=_company(),
        callback=number,
    )


def curated_openings(agent_name: str = "", company_name: str = "") -> list[str]:
    """Openings with agent/company substituted from campaign config."""
    return _render_openings(agent_name or AGENT_NAME, company_name or COMPANY_NAME)
