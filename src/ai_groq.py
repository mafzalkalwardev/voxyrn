import logging
import time

from groq import Groq

logger = logging.getLogger("GoogleVoiceAgent")

_CALL_SCRIPT_SYSTEM = (
    "You write one natural spoken outbound call script for live audio playback. "
    "Represent only the configured company_name and company_context. Never claim to "
    "call from or on behalf of any other brand. Sound calm, confident, specific, and "
    "human — not scripted or robotic. Introduce the agent and company briefly, state "
    "one concrete reason for the call from company_context, ask one qualifying "
    "question, and close with a clear next step that matches the objective. Do not use "
    "labels, stage directions, bullets, or quotation marks. Do not invent facts, "
    "guarantee outcomes, or sound pushy. Keep the full spoken script under 95 words."
)

_VOICEMAIL_SYSTEM = (
    "You leave a professional voicemail under about 28 seconds (~70 words). Include: "
    "brief greeting with agent name and company_name only, one concrete reason from "
    "company_context, and the callback number stated twice. Never claim to represent "
    "any brand other than company_name. Sound warm, direct, and credible. Do not "
    "guarantee outcomes."
)

_EQUIPMENT_CONTEXT: dict[str, str] = {
    "Dry Van": (
        "Dry Van carriers typically haul palletized retail, packaged goods, or electronics. "
        "Common pain points: finding consistent reload opportunities, rate compression on "
        "high-volume lanes, and broker paperwork delays. RPM typically $2.00–$3.50."
    ),
    "Reefer": (
        "Reefer carriers haul temperature-sensitive freight like produce, dairy, and pharma. "
        "Pain points: detention on produce loads, reefer fuel costs, finding consistent "
        "backhauls. RPM typically $2.20–$3.80; produce season spikes April–July."
    ),
    "Flatbed": (
        "Flatbed carriers haul steel, lumber, construction materials, and machinery. "
        "Pain points: tarping labor, oversize permitting, seasonal demand swings. "
        "RPM typically $2.50–$4.50."
    ),
    "Step Deck": (
        "Step Deck carriers haul tall machinery, construction equipment, and wind components. "
        "Pain points: permitting for over-height freight, finding specialized loads. "
        "RPM typically $2.50–$4.50."
    ),
    "Hotshot": (
        "Hotshot carriers run time-critical regional freight, often oilfield or construction. "
        "Pain points: inconsistent load volume, empty return trips, fuel cost per mile. "
        "RPM typically $1.80–$3.50."
    ),
    "Box Truck": (
        "Box truck carriers often run local or regional delivery. Pain points: limited "
        "national load boards, inconsistent volume, low rates on retail delivery. "
        "RPM typically $1.50–$2.80."
    ),
    "Sprinter Van": (
        "Sprinter van carriers run expedited freight, medical supplies, and e-commerce. "
        "Pain points: finding premium expedited loads, positioning deadhead. "
        "RPM typically $1.80–$3.50 with expedited premiums."
    ),
    "Power Only": (
        "Power Only carriers run drop-and-hook operations for Amazon, UPS, or retail DCs. "
        "Pain points: finding drop-hook opportunities, trailer interchange logistics. "
        "RPM typically $1.80–$2.80 with consistent volume."
    ),
    "Car Hauler": (
        "Car hauler carriers transport vehicles from dealers, auctions, and private sellers. "
        "Pain points: backhaul positioning, insurance requirements, auction seasonality. "
        "Typically priced per vehicle ($300–$700+ depending on distance)."
    ),
}


class GroqAgent:
    def __init__(self, api_key: str, model: str = "llama-3.3-70b-versatile", backend: str = "groq"):
        self._backend = (backend or "groq").strip().lower()
        if self._backend == "local":
            from src.local_llm import LocalChatClient
            self._client = LocalChatClient()
        else:
            if not api_key:
                raise ValueError("api_key is required for GroqAgent")
            self._client = Groq(api_key=api_key)
        self.model = model

    def _complete(self, system: str, user: str, max_tokens: int = 512) -> str:
        """Call Groq with simple retry/backoff on rate-limit errors.

        If the API fails even after retries, return a safe fallback so the
        dialing loop doesn't crash or go silent.
        """

        fallback = (
            "Hi, this is the agent calling about our company offer. "
            "I can share a short overview and answer a quick question if now is okay. "
            "What is the best way to help you today?"
        )


        delays = [2, 5, 10]
        last_exc: Exception | None = None

        for attempt in range(3):
            try:
                response = self._client.chat.completions.create(
                    model=self.model,
                    messages=[
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                    ],
                    max_tokens=max_tokens,
                    temperature=0.72,
                )
                text = response.choices[0].message.content.strip()
                if len(text) >= 2 and text[0] == text[-1] and text[0] in {"'", '"'}:
                    text = text[1:-1].strip()
                return text
            except Exception as exc:  # groq raises library-specific exceptions
                last_exc = exc
                msg = str(exc).lower()
                is_rate_limited = (
                    "429" in msg
                    or "rate limit" in msg
                    or "rate-limited" in msg
                    or "too many requests" in msg
                    or "rate_limit" in msg
                )

                if is_rate_limited and attempt < len(delays):
                    delay_s = delays[attempt]
                    logger.warning(
                        "Groq rate limited (attempt %d/%d). Backing off %ss. Error: %s",
                        attempt + 1,
                        3,
                        delay_s,
                        exc,
                    )
                    time.sleep(delay_s)
                    continue

                # Non-rate-limit errors (or last attempt) — break to fallback.
                break

        logger.error("Groq completion failed; using fallback. Error: %s", last_exc)
        return fallback


    def generate_call_script(
        self,
        contact_name: str,
        objective: str,
        context: str = "",
        tone: str = "professional and conversational",
        agent_name: str = "Agent",
        company_name: str = "",
        company_context: str = "",
        company_website: str = "",
        truck_type: str = "",
    ) -> str:
        context_block = (
            f"Contact context: {context}." if context else "No extra contact context."
        )
        company_block = (
            f"Company context: {company_context}." if company_context
            else "Use only the facts provided; do not invent a company brand."
        )
        website_block = f"Website: {company_website}." if company_website else ""
        equipment_block = (
            f"Carrier equipment: {truck_type}. Equipment context: {_EQUIPMENT_CONTEXT.get(truck_type, '')}"
            if truck_type else ""
        )
        user_prompt = (
            f"Write the spoken call script for {agent_name} from {company_name or 'the configured company'} "
            f"calling {contact_name}. Objective: {objective}. Tone: {tone}. "
            f"{company_block} {website_block} {context_block} {equipment_block} "
            "Keep the full spoken script under 95 words. "
            "Represent only the configured company."
        )
        return self._complete(_CALL_SCRIPT_SYSTEM, user_prompt, max_tokens=600)

    def generate_voicemail(
        self,
        contact_name: str,
        offer_summary: str,
        callback_number: str,
        agent_name: str = "Agent",
        company_name: str = "",
        company_context: str = "",
        truck_type: str = "",
    ) -> str:
        equipment_block = (
            f"Carrier equipment: {truck_type}. {_EQUIPMENT_CONTEXT.get(truck_type, '')}"
            if truck_type else ""
        )
        user_prompt = (
            f"Leave a voicemail from {agent_name} at {company_name or 'the configured company'} for {contact_name}. "
            f"The offer: {offer_summary}. "
            f"Company context: {company_context}. "
            f"{equipment_block} "
            f"Callback number: {callback_number}."
        )
        return self._complete(_VOICEMAIL_SYSTEM, user_prompt, max_tokens=180)
