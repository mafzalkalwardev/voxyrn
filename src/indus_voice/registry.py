"""Stable INDUS agent → voice identity registry (port of indus-bot-core registry.ts)."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


KOKORO_V1_ENGLISH = frozenset(
    {
        "af_heart",
        "af_alloy",
        "af_aoede",
        "af_bella",
        "af_jessica",
        "af_kore",
        "af_nicole",
        "af_nova",
        "af_river",
        "af_sarah",
        "af_sky",
        "am_adam",
        "am_echo",
        "am_eric",
        "am_fenrir",
        "am_liam",
        "am_michael",
        "am_onyx",
        "am_puck",
        "am_santa",
        "bf_alice",
        "bf_emma",
        "bf_isabella",
        "bf_lily",
        "bm_daniel",
        "bm_fable",
        "bm_george",
        "bm_lewis",
    }
)

AFZAL_V2 = "afzal-v2"
NANO_IDENTITIES = frozenset({"afzal-v2", "nicole-v2", "nicole-expressive"})
AFZAL_VARIANTS = ("natural", "authority", "calm", "cinematic")
COMMANDER_DEFAULT_VARIANT = "natural"  # status-voice default after listen tests
AFZAL_REFERENCE_KEYS = {
    "natural": "afzal-v2-natural",
    "authority": "afzal-v2-authority",
    "calm": "afzal-v2-calm",
    "cinematic": "afzal-v2-cinematic",
}


@dataclass(frozen=True)
class AgentVoice:
    agent: str
    name: str
    engine: str  # kokoro | chatterbox-nano
    voice_id: str
    duty: str
    personality: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


AGENT_VOICES: tuple[AgentVoice, ...] = (
    AgentVoice(
        "commander",
        "Commander",
        "chatterbox-nano",
        AFZAL_V2,
        "supervises the fleet",
        "Direct and calm. States the decision, then the evidence.",
    ),
    AgentVoice("monitor", "Monitor", "kokoro", "bm_daniel", "watches hosts and sites", "Steady and brief."),
    AgentVoice("seo", "SEO", "kokoro", "af_nova", "reviews search visibility", "Plain and specific."),
    AgentVoice("mailforge", "Mailforge", "kokoro", "bf_emma", "drafts mail", "Careful and polite."),
    AgentVoice("inquiries", "Inquiries", "kokoro", "af_heart", "sorts incoming questions", "Warm and clear."),
    AgentVoice("leads", "Leads", "kokoro", "am_adam", "qualifies leads", "Concise."),
    AgentVoice("reports", "Reports", "kokoro", "bm_george", "summarizes the day", "Orderly."),
    AgentVoice("marketing", "Marketing", "kokoro", "af_bella", "drafts campaigns", "Lively but precise."),
    AgentVoice("scheduler", "Scheduler", "kokoro", "bf_alice", "runs the queue", "Quiet and exact."),
    AgentVoice("security", "Security", "kokoro", "am_fenrir", "reviews risk", "Serious and short."),
    AgentVoice("backup", "Backup", "kokoro", "am_michael", "checks recovery", "Reassuring only when a check passed."),
    AgentVoice("devops", "DevOps", "kokoro", "am_echo", "looks at delivery", "Technical and calm."),
    AgentVoice("content", "Content", "kokoro", "af_aoede", "drafts writing", "Measured."),
    AgentVoice("translator", "Translator", "kokoro", "af_kore", "moves text between languages", "Careful with meaning."),
    AgentVoice("crm", "CRM", "kokoro", "af_sarah", "keeps customer records", "Respectful."),
    AgentVoice("invoice", "Invoice", "kokoro", "bm_lewis", "prepares quotes and invoices", "Exact about numbers."),
    AgentVoice("support", "Support", "kokoro", "af_nicole", "helps with problems", "Patient."),
    AgentVoice("competitor", "Competitor", "kokoro", "am_onyx", "compares public offers", "Neutral."),
    AgentVoice("analytics", "Analytics", "kokoro", "bf_isabella", "reads measurements", "Skeptical of a single number."),
)

# Opt-in reference identities (not Kokoro af_nicole).
EXTRA_REFERENCE_VOICES: tuple[AgentVoice, ...] = (
    AgentVoice(
        "nicole-expressive",
        "Nicole · approved expressive reference",
        "chatterbox-nano",
        "nicole-expressive",
        "approved private Nicole reference",
        "Expressive reference-conditioned Nicole. Distinct from Kokoro af_nicole.",
    ),
    AgentVoice(
        "nicole",
        "Nicole · private experimental reference",
        "chatterbox-nano",
        "nicole-v2",
        "experimental private Nicole reference",
        "Opt-in experimental reference. Distinct from Kokoro af_nicole.",
    ),
)


def voice_for(agent: str) -> AgentVoice | None:
    key = (agent or "").strip().lower()
    for item in AGENT_VOICES:
        if item.agent == key:
            return item
    for item in EXTRA_REFERENCE_VOICES:
        if item.agent == key:
            return item
    return None


def all_audition_voices() -> tuple[AgentVoice, ...]:
    return AGENT_VOICES + EXTRA_REFERENCE_VOICES


def kokoro_lang_for(voice_id: str) -> str:
    """a-prefix → en-us, b-prefix → en-gb."""
    vid = (voice_id or "").strip().lower()
    if vid.startswith("b"):
        return "en-gb"
    return "en-us"


def assignment_report() -> list[dict[str, Any]]:
    rows = []
    for item in AGENT_VOICES:
        rows.append(
            {
                "agent": item.agent,
                "name": item.name,
                "engine": item.engine,
                "voiceId": item.voice_id,
                "knownKokoroVoice": item.engine == "kokoro" and item.voice_id in KOKORO_V1_ENGLISH,
                "commanderReference": item.voice_id == AFZAL_V2,
            }
        )
    return rows
