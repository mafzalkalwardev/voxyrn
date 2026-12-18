"""
Indus Transports LLC — live dispatch sales campaign for Ashley.

Close-now sales: qualify, prove need, start the carrier on THIS call.
No deferred 15-minute booking. No "someone will call you back."
"""

from __future__ import annotations

COMPANY_NAME = "Indus Transports LLC"
AGENT_NAME = "Ashley"
CALLBACK_NUMBER = "+13172100495"
COMPANY_WEBSITE = "https://industransports.com"

COMPANY_CONTEXT = (
    "Indus Transports LLC is a United States freight dispatch company that partners "
    "with owner-operators and small fleets. We find and negotiate loads, handle broker "
    "paperwork and rate confirmations, support tracking, and help keep trucks moving "
    "across all 48 states. We work Dry Van, Reefer, Flatbed, Step Deck, Hotshot, "
    "Box Truck, Sprinter Van, Power Only, and Car Hauler. On this live call Ashley "
    "qualifies equipment and lanes, sells dedicated dispatch, and closes the carrier "
    "to start today — verbal yes plus email for the packet. Never guarantee earnings, "
    "miles, or freight volume. Never push the deal to a later callback."
)

SCREENING_PURPOSE = (
    "dedicated freight dispatch and load support for owner-operators with Indus Transports"
)

OBJECTIVE = (
    "qualify equipment and lanes, prove they need dedicated dispatch, and close them "
    "to start on this call — get a verbal yes and the best email for the carrier packet"
)

OFFER = (
    "dedicated dispatch as their personal assistant: load search, rate negotiation, "
    "broker paperwork, tracking and road support across 48 states — carrier approves every load; "
    "payment is equipment percent or one-thousand-dollar monthly salary on contract"
)

# Warm, sales-ready openings for live pickup (spoken aloud).
OPENINGS = [
    "Hi, this is Ashley with In-dus Transports — am I talking to the owner?",
    "Hey, Ashley with In-dus Transports. Quick one — you the owner-operator on this truck?",
    "Hi, Ashley from In-dus Transports. We help carriers stay loaded — got thirty seconds?",
    "Hey, it's Ashley at In-dus Transports. Catch you at an okay time?",
    "Hi there, Ashley with In-dus Transports. You running your own authority right now?",
    "Hey, Ashley from In-dus Transports — I'll keep this short. You the decision maker on dispatch?",
    "Hi, Ashley calling from In-dus Transports about dedicated dispatch. Owner around?",
    "Hello, Ashley with In-dus Transports. Quick call for the owner-operator — that you?",
]

# After permission / "what's this about?"
PITCH_LINE = (
    "We run dedicated dispatch for owner-operators — find and negotiate loads, "
    "handle broker paperwork, and you approve every load before it books."
)

# First qualifying question after the pitch — only if equipment unknown.
QUALIFY_LINE = (
    "What are you mainly running — dry van, reefer, flatbed, hotshot, or box truck?"
)

# Assumptive close — start on THIS call.
CLOSE_LINE = (
    "Perfect — let's get you started today. Best email for the carrier packet?"
)

VOICEMAIL_TEMPLATE = (
    "Hi, this is Ashley with Indus Transports LLC. "
    "I'm calling because we help owner-operators and small fleets with dedicated dispatch — "
    "load search, rate negotiation, broker paperwork, and road support across the forty-eight states. "
    "Please call me back at {callback}. Again, that number is {callback}. "
    "Looking forward to speaking with you. Thank you."
)

# Talk-track outline for client video demos (not spoken as one monologue).
LIVE_CALL_FLOW = (
    "1) Opening: name + Indus + owner check — confident, human, no survey vibe.",
    "2) Pitch only if needed: dedicated dispatch, loads, paperwork, they approve every load.",
    "3) Qualify ONLY unknowns: equipment → lanes/home → who books. Skip anything already answered.",
    "4) Match their pace/humor; skip board-time quizzes and repeat authority checks.",
    "5) Services: MAIN first. Deep only if asked.",
    "6) Pricing (if asked): equipment % OR $1000/mo salary on contract paid 1st–5th. Never guarantee income.",
    "7) Packet: email agreement/salary contract; they return W-9, MC Authority Letter, COI (NOA if factoring).",
    "8) Close NOW when interest shows: verbal yes + email. No later appointment.",
    "9) Objections: already have dispatch → backup; busy → 60s qualify; send-info → email now; DNC → remove.",
    "10) Voicemail only: short Indus drop with callback repeated twice.",
)


def full_dispatch_pitch_segments() -> list[str]:
    """
    Full spoken dispatch pitch for live demos / proof calls.

    Delivered as short segments so TTS stays natural and the prospect can
    barge in between beats.
    """
    return [
        OPENINGS[0],
        (
            f"{PITCH_LINE} "
            "Think of us as your personal assistant for freight — load search, "
            "rate negotiation, broker paperwork, tracking, and road support "
            "across all forty-eight states."
        ),
        (
            "We cover dry van, reefer, flatbed, step deck, hotshot, box truck, "
            "sprinter van, power only, and car hauler. "
            "Payment is either an equipment percent or a one-thousand-dollar "
            "monthly salary on contract — paid between the first and the fifth. "
            "We never guarantee earnings or miles."
        ),
        QUALIFY_LINE,
        (
            "When you're ready, we start on this call — verbal yes, then I send "
            "the carrier packet to your best email: agreement, and you return "
            "W nine, M C Authority Letter, and certificate of insurance."
        ),
        CLOSE_LINE,
    ]


def full_dispatch_pitch() -> str:
    """Single-block full pitch (for voicemail-length drops or one-shot demos)."""
    return " ".join(full_dispatch_pitch_segments())


def voicemail_text(callback_number: str = CALLBACK_NUMBER) -> str:
    return VOICEMAIL_TEMPLATE.format(callback=callback_number or CALLBACK_NUMBER)


def curated_openings(agent_name: str = AGENT_NAME, company_name: str = COMPANY_NAME) -> list[str]:
    """Openings with agent/company substituted when campaign names differ slightly."""
    if (
        agent_name.strip().lower() == AGENT_NAME.lower()
        and company_name.strip().lower() in {COMPANY_NAME.lower(), "indus transports"}
    ):
        return list(OPENINGS)
    return [
        line.replace(AGENT_NAME, agent_name).replace(COMPANY_NAME, company_name)
        for line in OPENINGS
    ]
