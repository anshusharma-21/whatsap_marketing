import hashlib
import hmac
from typing import Any

import httpx

from app.config import get_settings


TEMPLATE_DAY1 = "health_unlimited_v1"
TEMPLATE_DAY2_NUDGE = "health_unlimited_nudge_v1"

TEMPLATE_DEFINITIONS: dict[str, dict[str, Any]] = {
    TEMPLATE_DAY1: {
        "name": TEMPLATE_DAY1,
        "category": "MARKETING",
        "language": "en",
        "body": (
            "Hi {{1}}! 👋 A quick question… If a major medical emergency were to occur tomorrow, "
            "would your current health insurance be sufficient to protect your savings and lifestyle? "
            "Healthcare costs are rising, and many people are discovering that their existing health cover "
            "may not be enough. I'm helping individuals and families explore a new generation of health "
            "protection options, including plans with unlimited sum insured benefits. Would you be "
            "interested in knowing how this works? Just reply *YES*, and I'll share a few interesting "
            "details. No obligation at all. Regards, Sachin Pereira HB Stress Free Retire"
        ),
        "sample_var": "Rahul",
        "footer": "Reply STOP to unsubscribe",
        "buttons": ["YES", "Stop"],
    },
    TEMPLATE_DAY2_NUDGE: {
        "name": TEMPLATE_DAY2_NUDGE,
        "category": "MARKETING",
        "language": "en",
        "body": (
            "Hi {{1}}! Just sharing something interesting that you may want to know. 😊 What if your "
            "health insurance could offer *Unlimited Sum Insured*, so you don't have to worry about "
            "exhausting your coverage during a major medical treatment? Some plans also offer coverage "
            "for Ayurveda and other AYUSH treatments, along with several other valuable benefits. And the "
            "premium may be more affordable than you think! Would you like me to show you how this works "
            "and what it could cost for you? Just reply *INTERESTED* and I'll share the details. "
            "– Sachin Pereira HB Stress Free Retire"
        ),
        "sample_var": "Rahul",
        "footer": "Reply STOP to unsubscribe",
        "buttons": ["INTERESTED", "Stop"],
    },
}


def is_whatsapp_configured() -> bool:
    settings = get_settings()
    return bool(settings.WHATSAPP_ACCESS_TOKEN.strip() and settings.WHATSAPP_PHONE_NUMBER_ID.strip())


def verify_webhook_signature(raw_body: bytes, signature_header: str | None) -> bool:
    """Verify Meta X-Hub-Signature-256 when WHATSAPP_APP_SECRET is configured."""
    secret = get_settings().WHATSAPP_APP_SECRET.strip()
    if not secret:
        return True
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    received = signature_header.split("=", 1)[1].strip()
    return hmac.compare_digest(expected, received)


def parse_webhook_messages(payload: dict[str, Any]) -> list[dict[str, str]]:
    """Extract inbound messages and quick-reply button taps from Meta Cloud API payload."""
    results: list[dict[str, str]] = []
    for entry in payload.get("entry", []) or []:
        for change in entry.get("changes", []) or []:
            value = change.get("value", {}) or {}
            contacts = value.get("contacts", []) or []
            contact_names: dict[str, str] = {}
            for contact in contacts:
                wa_id = str(contact.get("wa_id", "")).strip()
                profile_name = str((contact.get("profile") or {}).get("name", "")).strip()
                if wa_id and profile_name:
                    contact_names[wa_id] = profile_name

            for msg in value.get("messages", []) or []:
                sender = str(msg.get("from", "")).strip()
                msg_id = str(msg.get("id", "")).strip()
                msg_type = str(msg.get("type", "")).strip()
                text = ""

                if msg_type == "text":
                    text = str((msg.get("text") or {}).get("body", "")).strip()
                elif msg_type == "button":
                    btn = msg.get("button") or {}
                    text = str(btn.get("text") or btn.get("payload") or "").strip()
                elif msg_type == "interactive":
                    inter = msg.get("interactive") or {}
                    inter_type = inter.get("type")
                    if inter_type == "button_reply":
                        br = inter.get("button_reply") or {}
                        text = str(br.get("title") or br.get("id") or "").strip()
                    elif inter_type == "list_reply":
                        lr = inter.get("list_reply") or {}
                        text = str(lr.get("title") or lr.get("id") or "").strip()
                elif msg_type in {"document", "image"}:
                    text = f"[MEDIA_DOCUMENT_SENT:{msg_type}]"

                if sender and text:
                    results.append(
                        {
                            "from": sender,
                            "wa_message_id": msg_id,
                            "text": text,
                            "profile_name": contact_names.get(sender, ""),
                            "type": msg_type,
                        }
                    )
    return results


async def send_text_message(phone: str, body: str, dry_run: bool = False) -> dict[str, Any]:
    settings = get_settings()
    if dry_run or not is_whatsapp_configured():
        return {
            "status": "dry_run",
            "wa_message_id": f"dryrun_text_{phone}",
            "detail": "Simulated send (Meta credentials not configured or dry_run enabled).",
        }

    url = f"https://graph.facebook.com/{settings.WHATSAPP_API_VERSION}/{settings.WHATSAPP_PHONE_NUMBER_ID}/messages"
    headers = {
        "Authorization": f"Bearer {settings.WHATSAPP_ACCESS_TOKEN}",
        "Content-Type": "application/json",
    }
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": phone,
        "type": "text",
        "text": {"preview_url": False, "body": body},
    }
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(url, headers=headers, json=payload)
        data = resp.json()
        if resp.status_code >= 400:
            raise RuntimeError(f"Meta API error ({resp.status_code}): {data}")
        msg_id = ""
        if data.get("messages"):
            msg_id = data["messages"][0].get("id", "")
        return {"status": "sent", "wa_message_id": msg_id, "raw": data}


async def send_template_message(
    phone: str,
    template_name: str,
    first_name: str,
    dry_run: bool = False,
) -> dict[str, Any]:
    if template_name not in TEMPLATE_DEFINITIONS:
        raise ValueError(f"Unknown template: {template_name}")

    settings = get_settings()
    safe_first_name = (first_name or "there").strip().split()[0]

    if dry_run:
        return {
            "status": "dry_run",
            "wa_message_id": f"dryrun_tpl_{template_name}_{phone}",
        }

    if not is_whatsapp_configured():
        raise RuntimeError(
            "Meta WhatsApp Cloud API credentials (WHATSAPP_ACCESS_TOKEN & WHATSAPP_PHONE_NUMBER_ID) "
            "are not configured yet. Use Dry Run mode to test before connecting Meta."
        )

    url = f"https://graph.facebook.com/{settings.WHATSAPP_API_VERSION}/{settings.WHATSAPP_PHONE_NUMBER_ID}/messages"
    headers = {
        "Authorization": f"Bearer {settings.WHATSAPP_ACCESS_TOKEN}",
        "Content-Type": "application/json",
    }
    tpl_def = TEMPLATE_DEFINITIONS[template_name]
    payload = {
        "messaging_product": "whatsapp",
        "to": phone,
        "type": "template",
        "template": {
            "name": template_name,
            "language": {"code": tpl_def["language"]},
            "components": [
                {
                    "type": "body",
                    "parameters": [{"type": "text", "text": safe_first_name}],
                }
            ],
        },
    }
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(url, headers=headers, json=payload)
        data = resp.json()
        if resp.status_code >= 400:
            raise RuntimeError(f"Meta API error ({resp.status_code}): {data}")
        msg_id = ""
        if data.get("messages"):
            msg_id = data["messages"][0].get("id", "")
        return {"status": "sent", "wa_message_id": msg_id, "raw": data}


async def submit_templates_to_meta() -> list[dict[str, Any]]:
    settings = get_settings()
    if not settings.WHATSAPP_ACCESS_TOKEN.strip() or not settings.WHATSAPP_WABA_ID.strip():
        raise RuntimeError("WHATSAPP_ACCESS_TOKEN and WHATSAPP_WABA_ID are required to submit templates to Meta.")

    url = f"https://graph.facebook.com/{settings.WHATSAPP_API_VERSION}/{settings.WHATSAPP_WABA_ID}/message_templates"
    headers = {
        "Authorization": f"Bearer {settings.WHATSAPP_ACCESS_TOKEN}",
        "Content-Type": "application/json",
    }

    results: list[dict[str, Any]] = []
    async with httpx.AsyncClient(timeout=25.0) as client:
        for tpl in TEMPLATE_DEFINITIONS.values():
            payload = {
                "name": tpl["name"],
                "category": tpl["category"],
                "allow_category_change": True,
                "language": tpl["language"],
                "components": [
                    {
                        "type": "BODY",
                        "text": tpl["body"],
                        "example": {"body_text": [[tpl["sample_var"]]]},
                    },
                    {
                        "type": "FOOTER",
                        "text": tpl["footer"],
                    },
                    {
                        "type": "BUTTONS",
                        "buttons": [{"type": "QUICK_REPLY", "text": btn} for btn in tpl["buttons"]],
                    },
                ],
            }
            resp = await client.post(url, headers=headers, json=payload)
            results.append(
                {
                    "template": tpl["name"],
                    "status_code": resp.status_code,
                    "response": resp.json(),
                }
            )
    return results
