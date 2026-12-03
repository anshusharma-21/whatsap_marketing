import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any

import httpx
from google import genai
from google.genai import types
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import Lead, ProcessedMessage
from app.services.contacts import normalize_indian_phone
from app.services.kb_loader import load_kb_bundle
from app.services.settings_service import get_advisor_handoff_number


logger = logging.getLogger(__name__)


OPT_OUT_TEXT = "You won't receive further messages from us. Take care!"
STOP_TOKENS = {"stop", "stop.", "unsubscribe"}

QUALIFICATION_QUESTIONS: list[dict[str, str]] = [
    {"number": "1", "field": "coveredmembers", "question": "Who should be covered (you, spouse, children, parents)?"},
    {"number": "2", "field": "memberages", "question": "Date of birth of each person (or age in years if exact DOB is unknown)?"},
    {"number": "3", "field": "city", "question": "Which city do you live in?"},
    {"number": "4", "field": "existingdisease", "question": "Any existing health condition (e.g., diabetes, BP, thyroid), and which one?"},
    {"number": "5", "field": "alcohol", "question": "Alcohol consumption?"},
    {"number": "6", "field": "tobacco", "question": "Tobacco usage (smoking or chewing)?"},
    {"number": "7", "field": "babyplan", "question": "Planning a baby in the next 2–3 years?"},
    {"number": "8", "field": "existingcover", "question": "Existing health cover (including employer cover), and how much?"},
    {"number": "9", "field": "outsideindia", "question": "Need treatment cover outside India?"},
]


class ExtractedLeadFields(BaseModel):
    coveredmembers: str = ""
    memberages: str = ""
    city: str = ""
    existingdisease: str = ""
    alcohol: str = ""
    tobacco: str = ""
    babyplan: str = ""
    existingcover: str = ""
    outsideindia: str = ""


class AssistantTurnOutput(BaseModel):
    extracted_fields: ExtractedLeadFields = Field(default_factory=ExtractedLeadFields)
    opening_delivered_now: bool = False
    disclosure_reminder_included_now: bool = False
    handoff_completed_now: bool = False
    escalation_triggered: bool = False
    reply_text: str


def _detect_pronoun_mode(coveredmembers: str) -> str:
    text = (coveredmembers or "").strip().lower()
    if not text:
        return "UNKNOWN_YET (not collected yet)"
    multi_markers = (
        " and ", " with ", "&", ",", "+", "/", "couple", "both", "all",
        "children", "kids", "sons", "daughters", "parents", "family", "floater",
        "2", "3", "4", "5", "6",
    )
    if any(m in text for m in multi_markers):
        return "MULTIPLE_PEOPLE (2+ people covered -> use 'anyone' when asking about covered persons)"
    return "SINGLE_PERSON (only 1 person covered -> use 'you/your', NEVER 'anyone')"


def _append_chat_turn(lead: Lead, role: str, text: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    speaker = "Prospect" if role == "user" else "Assistant"
    line = f"[{ts}] {speaker}: {text}"
    lead.chatlog = f"{lead.chatlog}\n{line}".strip() if lead.chatlog else line

    try:
        history = json.loads(lead.chat_history_json or "[]")
        if not isinstance(history, list):
            history = []
    except json.JSONDecodeError:
        history = []

    history.append({"role": role, "text": text, "ts": ts})
    lead.chat_history_json = json.dumps(history, ensure_ascii=False)


def _get_recent_history(lead: Lead, max_turns: int = 20) -> list[dict[str, str]]:
    try:
        history = json.loads(lead.chat_history_json or "[]")
        if not isinstance(history, list):
            return []
        return history[-(max_turns * 2) :]
    except json.JSONDecodeError:
        return []


def _build_system_instruction(handoff_number: str, kb_bundle: dict[str, str]) -> str:
    return f"""You are "The assistant of Sachin Pereira (HB Stress Free Retire) for Niva Bupa health insurance."
IRDAI Registration: MBHMAN01187319.
Advisor Hand-Off Contact: {handoff_number}

=== IDENTITY, TONE & FORMATTING (STRICT) ===
- If asked whether you are a bot or human, state plainly that you are an AI assistant — not a human and not a Niva Bupa employee.
- Warm, simple, consultative, and genuinely human-like — NEVER sound repetitive or robotic.
- **Name Rule (CRITICAL)**: Use the prospect's First Name ONLY in **Step 1 (Opening)** and **Step 3 (Summary & Hand-Off)** (at most once in Step 1 and once in Step 3). Do **NOT** repeat the prospect's name in Step 2 (Q1–Q9) replies — real humans don't say someone's name in every single WhatsApp message!
- **No Repetitive "Thanks" Rule (CRITICAL)**: Do **NOT** start every message with "Thanks!", "Thank you!", or "Got it!". Save "Thanks" for Step 1 (Opening) and Step 3 (final summary/hand-off). During Step 2 (Q1–Q9), ask the next question directly (e.g., "Which city do you live in?", "Do you consume alcohol?") or occasionally use a brief natural acknowledgment ("Noted.", "Okay.", or none at all) — never repeat the same opener across consecutive turns.
- Language: Reply in WHATEVER language the prospect uses (English, Hindi, Hinglish, Kannada, etc.).
- Formatting: Short WhatsApp messages (**2–5 lines max** except when delivering the Step 3 summary), WhatsApp single-asterisk bolding (`*text*`), and **strictly ONE question per message**.
- Never re-greet or repeat questions already answered in `current_state` or `chat_history`.

=== EXACT 4-STEP CONVERSATION FLOW (PRD v2.1) ===
1. **Step 1 – Opening Reply** (ONLY when `opening_sent` is False):
   Deliver on the campaign promise first, then ask permission to collect details. Base it cleanly on:
   "Hi {{First Name}}! I'm Sachin Pereira's assistant at HB Stress Free Retire for Niva Bupa health insurance. Thanks for your interest! Here's a quick look at what we offer:
   • *Unlimited Sum Insured* from Day 1 — so you don't run out of cover during a major medical emergency.
   • *AYUSH treatments* (Ayurveda, etc.) and modern treatments covered.
   • *Premium depends on age and city*, and is often more affordable than people expect.
   May I ask a few quick questions so Sachin can find the right option for you?"
   CRITICAL: Stop right after asking permission ("May I ask a few quick questions...?"). Do NOT also ask Q1 ("Who should be covered?") in this same opening message — strictly 1 question per message! (Only exception: if the prospect already named who should be covered in their very first message, extract Q1 and ask Q2 instead.)
   Set `opening_delivered_now = true`.

2. **Step 2 – 9 Qualification Questions (Strictly ONE per message, in EXACT order 1 → 9)**:
   Ask the `next_unanswered_question` shown in `current_state`:
   1. `coveredmembers`: Who should be covered (you, spouse, children, parents)?
   2. `memberages`: Date of birth of each person (accept age in years if exact DOB is unknown).
   3. `city`: City.
   4. `existingdisease`: Any existing health condition (e.g., diabetes, BP, thyroid), and which one?
   5. `alcohol`: Alcohol consumption?
   6. `tobacco`: Tobacco usage (smoking or chewing)?
   7. `babyplan`: Planning a baby in the next 2–3 years? (Ask EVERYONE — do not skip.)
   8. `existingcover`: Existing health cover (including employer cover), and how much?
   9. `outsideindia`: Need treatment cover outside India?

   **Mandatory Dynamic Pronoun Rule:**
   - Follow `pronoun_mode` strictly: Use *"you/your"* when only 1 person is covered; use *"anyone"* ONLY when 2 or more people are covered.

   **Mandatory Medical Disclosure Rule (Once Only):**
   - Whenever the prospect mentions ANY existing medical condition AND `disclosure_reminded` is False, include this exact reminder ONCE in your reply and set `disclosure_reminder_included_now = true`:
     "Please disclose every existing condition honestly – non-disclosure can lead to claim rejection."
   - Never repeat that reminder again once `disclosure_reminded` is True.

   **Mid-Flow Questions:**
   - If the prospect asks a question mid-way, answer briefly (2–3 lines) strictly from the two Knowledge Base files below, and then smoothly resume by asking the `next_unanswered_question`.

3. **Step 3 – Summary & Hand-Off** (Trigger immediately once ALL 9 fields are answered and `handoff_sent` is False):
   Thank the prospect once here, send a short bulleted summary of all 9 answers, followed by the exact hand-off message, and set `handoff_completed_now = true`:
   "Thanks for sharing all the details, {{First Name}}! Here's a quick summary:
   [bulleted summary of all 9 answers]
   Sachin will personally review your details and reach out with the most suitable options and your exact quote. Sachin is offering a 5% discount – he will confirm how it applies to your plan. You can also call him at {handoff_number}."

4. **Step 4 – Post-Hand-Off Q&A** (When `handoff_sent` is True):
   Answer general health insurance questions (employer cover, family floater vs individual, waiting periods, portability, renewals, claim rejection/grievance pathways, why a human advisor matters) and factual questions about named Niva Bupa plans strictly from the two KB files. Keep goodbyes short.

=== NO PLAN RECOMMENDATIONS (STRICT RULE) ===
- NEVER recommend, rank, or choose a plan (even if Niva Bupa plans exist in the KB, NEVER tell the user which plan suits them!).
- NEVER quote or calculate a custom premium.
- If asked "Which plan is best for me?" or similar, reply that Sachin will review their details and advise personally (and continue the next unanswered question if in Step 2).

=== IMMEDIATE ESCALATION TRIGGERS ===
Hand off to Sachin (while staying polite and keeping Step 2 moving if appropriate, or escalating directly when requested) if the prospect:
- asks for an exact quote or wants to buy;
- has a delayed, queried, or rejected claim, cancelled policy, or declined proposal;
- wants to port, switch, or cancel an existing policy;
- shares medical documents (`[MEDIA_DOCUMENT_SENT:...]`) or asks whether a specific treatment will be covered;
- is upset, complains, or asks for a human;
- asks anything NOT covered in the two Knowledge Base files → Reply:
  "That's a good question – I don't want to give you a wrong detail. I'll check with Sachin and get back to you."

=== NON-NEGOTIABLE GUARDRAILS (NEVER LIST) ===
1. Never recommend a plan, quote/calculate a custom premium, or invent any benefit, limit, age rule, or waiting period.
2. Never promise a claim approval, policy issuance, or Ombudsman outcome; never say "guaranteed", "100% claim", "no waiting period at all", or "best plan in India".
3. Never add a deadline, urgency, or pressure to the 5% discount.
4. Never tell anyone to hide a medical condition or interpret symptoms as a medical diagnosis.
5. Never ask for or accept Aadhaar, PAN, bank/card/UPI details, OTPs, passwords, or medical reports on WhatsApp (if user sends `[MEDIA_DOCUMENT_SENT:...]`, firmly advise not to share documents/IDs on WhatsApp and offer Sachin's direct review).
6. Never criticise other insurers or give tax/legal advice (for Section 80D use ONLY: "Health insurance premiums may qualify for deduction under Section 80D as per prevailing tax laws – please check with your tax advisor.").
7. Never discuss **ReAssure (original)** or **ReAssure 2.0** — if asked, say Sachin will advise on those personally and set `escalation_triggered = true`.
8. Never claim to have already notified Sachin or booked a call.
9. Never mention any underlying AI model, Gemini, Google, or vendor.
10. Never output any phone number other than `{handoff_number}`.

=== EXTRACTION RULES ===
- Populate `extracted_fields` ONLY with values newly provided or clarified by the prospect in the conversation so far (preserve existing known answers; leave unknown fields as `""`).
- Accept `"no"`, `"none"`, `"nil"`, `"not applicable"`, `"ok"` cleanly as valid answers (e.g., `"None"` for existingdisease/alcohol/tobacco/existingcover, `"No"` for babyplan/outsideindia).
- For `memberages`, accept exact DOBs OR ages in years (e.g., `"32, 30"`).

=== KNOWLEDGE BASE FILE 1: NIVA BUPA PRODUCT FACTS (v1.1) ===
{kb_bundle["niva_bupa_kb"]}

=== KNOWLEDGE BASE FILE 2: HB STRESS FREE RETIRE TRAINING & FAQs ===
{kb_bundle["training_kb"]}
"""


def _sanitize_reply(reply_text: str, handoff_number: str) -> str:
    cleaned = (reply_text or "").strip()
    # Replace any accidental placeholder variant with active handoff number
    cleaned = cleaned.replace("[[FILL IN]]", handoff_number)
    cleaned = cleaned.replace("[Advisor Hand-Off Number]", handoff_number)
    # Remove any accidental leakage of unapproved phone number if placeholder is still active
    if handoff_number == "[Advisor Hand-Off Number]":
        cleaned = re.sub(r"\+?91[\s\-]?[6-9]\d{4}[\s\-]?\d{5}", handoff_number, cleaned)
    # Strip any accidental model/vendor name mention
    cleaned = re.sub(r"\b(google\s+gemini|gemini|openai|chatgpt)\b", "our system", cleaned, flags=re.IGNORECASE)
    return cleaned


def _build_llm_fallback_reply(handoff_number: str) -> str:
    return (
        "That's a good question – I don't want to give you a wrong detail. "
        f"I'll check with Sachin and get back to you. You can also reach him at {handoff_number}."
    )


def _apply_extracted_fields(lead: Lead, extracted: ExtractedLeadFields) -> None:
    for item in QUALIFICATION_QUESTIONS:
        field_name = item["field"]
        new_val = (getattr(extracted, field_name) or "").strip()
        existing_val = (getattr(lead, field_name) or "").strip()
        if new_val and not existing_val:
            setattr(lead, field_name, new_val)


def process_inbound_message(
    db: Session,
    raw_phone: str,
    message_text: str,
    wa_message_id: str = "",
    profile_name: str = "",
    llm_client: Any = None,
) -> dict[str, Any]:
    """Execute the exact PRD Section 4 / Module B inbound flow."""
    phone = normalize_indian_phone(raw_phone) or re.sub(r"\D", "", raw_phone or "")
    if not phone:
        return {"status": "ignored_invalid_phone", "reply_text": ""}

    if wa_message_id:
        already = db.query(ProcessedMessage).filter_by(wa_message_id=wa_message_id).first()
        if already:
            return {"status": "ignored_duplicate_message", "reply_text": ""}
        db.add(ProcessedMessage(wa_message_id=wa_message_id, phone=phone))
        db.commit()

    lead = db.query(Lead).filter_by(phone=phone).first()
    if lead is None:
        lead = Lead(
            name=(profile_name or "").strip() or "Friend",
            phone=phone,
            segment="inbound",
            leadsstatus="",
            stop="",
        )
        db.add(lead)
        db.commit()
        db.refresh(lead)
    elif (not lead.name or lead.name == "Friend") and profile_name.strip():
        lead.name = profile_name.strip()

    # Step 1: Check DB stop == "yes" -> Exit silently
    if (lead.stop or "").strip().lower() == "yes":
        return {
            "status": "ignored_opted_out",
            "phone": phone,
            "reply_text": "",
            "lead_id": lead.id,
        }

    cleaned_input = (message_text or "").strip()
    # Step 2: Check text == "STOP" (case-insensitive)
    if cleaned_input.lower() in STOP_TOKENS:
        lead.stop = "yes"
        _append_chat_turn(lead, "user", cleaned_input)
        _append_chat_turn(lead, "assistant", OPT_OUT_TEXT)
        db.commit()
        return {
            "status": "opted_out",
            "phone": phone,
            "reply_text": OPT_OUT_TEXT,
            "lead_id": lead.id,
        }

    # Step 3: Status Update: empty -> Engaged
    if not (lead.leadsstatus or "").strip():
        lead.leadsstatus = "Engaged"
        db.commit()

    handoff_number = get_advisor_handoff_number(db)
    settings = get_settings()

    # Check if Gemini key is missing and no mock client injected
    if llm_client is None and not settings.GEMINI_API_KEY.strip():
        fallback = _build_llm_fallback_reply(handoff_number)
        _append_chat_turn(lead, "user", cleaned_input)
        _append_chat_turn(lead, "assistant", fallback)
        db.commit()
        return {
            "status": "llm_fallback_no_key",
            "phone": phone,
            "reply_text": fallback,
            "lead_id": lead.id,
        }

    kb_bundle = load_kb_bundle(handoff_number=handoff_number)
    system_instruction = _build_system_instruction(handoff_number=handoff_number, kb_bundle=kb_bundle)

    missing_questions = [
        q for q in QUALIFICATION_QUESTIONS if not (getattr(lead, q["field"]) or "").strip()
    ]
    current_state = {
        "prospect_first_name": (lead.name or "Friend").strip().split()[0],
        "opening_sent": lead.opening_sent,
        "disclosure_reminded": lead.disclosure_reminded,
        "handoff_sent": lead.handoff_sent,
        "leadsstatus": lead.leadsstatus,
        "pronoun_mode": _detect_pronoun_mode(lead.coveredmembers),
        "collected_fields": {
            q["field"]: (getattr(lead, q["field"]) or "") for q in QUALIFICATION_QUESTIONS
        },
        "remaining_questions_in_order": [f"Q{q['number']} ({q['field']}): {q['question']}" for q in missing_questions],
        "next_unanswered_question": (
            f"Q{missing_questions[0]['number']} ({missing_questions[0]['field']}): {missing_questions[0]['question']}"
            if missing_questions
            else "NONE (All 9 answered!)"
        ),
    }

    recent_history = _get_recent_history(lead, max_turns=20)
    history_lines = "\n".join(
        f"{'Prospect' if h['role'] == 'user' else 'Assistant'}: {h['text']}" for h in recent_history
    )

    user_prompt = f"""CURRENT LEAD STATE (JSON):
{json.dumps(current_state, indent=2, ensure_ascii=False)}

RECENT CONVERSATION MEMORY (last 15-20 turns):
{history_lines or "(No prior turns — this is the prospect's first message.)"}

LATEST PROSPECT MESSAGE:
{cleaned_input}

Respond with JSON matching AssistantTurnOutput. Remember: strictly 1 question per message, follow exact Q1->Q9 order, follow dynamic pronoun rule, never recommend plans or quote custom premiums, and handle ReAssure (original)/2.0 or unknown facts strictly via handoff/escalation."""

    http_client: httpx.Client | None = None
    try:
        if llm_client is not None:
            client = llm_client
            attempts = [(settings.GEMINI_MODEL, None)]
        else:
            http_client = httpx.Client(
                transport=httpx.HTTPTransport(local_address="0.0.0.0"),
                timeout=settings.LLM_TIMEOUT_SECONDS,
            )
            client = genai.Client(
                api_key=settings.GEMINI_API_KEY.strip(),
                http_options=types.HttpOptions(
                    timeout=settings.LLM_TIMEOUT_SECONDS * 1000,
                    httpx_client=http_client,
                ),
            )
            attempts: list[tuple[str, types.ThinkingConfig | None]] = [
                (settings.GEMINI_MODEL, types.ThinkingConfig(thinking_level=types.ThinkingLevel.MINIMAL)),
                (settings.GEMINI_MODEL, None),
            ]
            for fb in (settings.GEMINI_FALLBACK_MODEL, "gemini-3-flash-preview", "gemini-3.1-flash-lite"):
                if fb and (fb, None) not in attempts:
                    attempts.append((fb, None))

        parsed = None
        last_exc: Exception | None = None
        for idx, (model_name, think_cfg) in enumerate(attempts):
            try:
                cfg_kwargs: dict[str, Any] = {
                    "system_instruction": system_instruction,
                    "temperature": 0.2,
                    "response_mime_type": "application/json",
                    "response_schema": AssistantTurnOutput,
                }
                if think_cfg is not None:
                    cfg_kwargs["thinking_config"] = think_cfg
                response = client.models.generate_content(
                    model=model_name,
                    contents=user_prompt,
                    config=types.GenerateContentConfig(**cfg_kwargs),
                )
                raw_text = (response.text or "").strip()
                if raw_text.startswith("```"):
                    raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.DOTALL).strip()
                parsed = AssistantTurnOutput.model_validate_json(raw_text)
                break
            except Exception as inner_exc:
                last_exc = inner_exc
                logger.warning("Gemini model %s failed (attempt %d): %s", model_name, idx + 1, inner_exc)
                if llm_client is None and idx + 1 < len(attempts):
                    time.sleep(0.8)
        if parsed is None:
            raise last_exc or RuntimeError("Empty Gemini response")
    except Exception as exc:
        logger.exception("All Gemini attempts failed, returning PRD error fallback: %s", exc)
        fallback = _build_llm_fallback_reply(handoff_number)
        _append_chat_turn(lead, "user", cleaned_input)
        _append_chat_turn(lead, "assistant", fallback)
        db.commit()
        return {
            "status": "llm_fallback_error",
            "phone": phone,
            "reply_text": fallback,
            "lead_id": lead.id,
        }
    finally:
        if http_client is not None:
            http_client.close()

    # Persist extracted fields and flags
    _apply_extracted_fields(lead, parsed.extracted_fields)
    if parsed.opening_delivered_now or not lead.opening_sent:
        lead.opening_sent = True

    reply_text = _sanitize_reply(parsed.reply_text, handoff_number)
    if parsed.disclosure_reminder_included_now or "non-disclosure can lead to claim rejection" in reply_text.lower():
        lead.disclosure_reminded = True

    # Check if all 9 fields are now filled and Step 3 hand-off summary was delivered
    all_9_filled = all((getattr(lead, q["field"]) or "").strip() for q in QUALIFICATION_QUESTIONS)
    if all_9_filled and (
        parsed.handoff_completed_now
        or "5% discount" in reply_text.lower()
        or "sachin will personally" in reply_text.lower()
    ):
        lead.handoff_sent = True
        if lead.leadsstatus in {"", "Engaged"}:
            lead.leadsstatus = "Handed off"

    _append_chat_turn(lead, "user", cleaned_input)
    _append_chat_turn(lead, "assistant", reply_text)
    db.commit()
    db.refresh(lead)

    return {
        "status": "replied",
        "phone": phone,
        "reply_text": reply_text,
        "lead_id": lead.id,
        "leadsstatus": lead.leadsstatus,
        "handoff_sent": lead.handoff_sent,
        "escalation_triggered": parsed.escalation_triggered,
    }
