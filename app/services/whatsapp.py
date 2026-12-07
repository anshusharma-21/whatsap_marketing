import hashlib
import hmac
import re
from typing import Any

import httpx

from app.config import get_settings


# v1 = original single-paragraph templates (approved). v2 = same text with the client's line breaks.
# Which one is SENT is chosen by env TEMPLATE_DAY1_NAME / TEMPLATE_DAY2_NAME (default v1) so we can
# switch to v2 on Render only after Meta approves it, without a code change.
TEMPLATE_DAY1_V1 = "health_unlimited_v1"
TEMPLATE_DAY2_V1 = "health_unlimited_nudge_v1"
TEMPLATE_DAY1_V2 = "health_unlimited_v2"
TEMPLATE_DAY2_V2 = "health_unlimited_nudge_v2"

_DAY1_V2_BODY = (
    "Hi {{1}}! 👋\n\n"
    "A quick question…\n\n"
    "If a major medical emergency were to occur tomorrow, would your current health insurance be "
    "sufficient to protect your savings and lifestyle?\n\n"
    "Healthcare costs are rising, and many people are discovering that their existing health cover "
    "may not be enough.\n\n"
    "I'm helping individuals and families explore a new generation of health protection options, "
    "including plans with unlimited sum insured benefits.\n\n"
    "Would you be interested in knowing how this works?\n\n"
    "Just reply *YES*, and I'll share a few interesting details. No obligation at all.\n\n"
    "Regards,\n"
    "Sachin Pereira\n"
    "HB Stress Free Retire"
)

_DAY2_V2_BODY = (
    "Hi {{1}}! Just sharing something interesting that you may want to know. 😊\n\n"
    "What if your health insurance could offer *Unlimited Sum Insured*, so you don't have to worry "
    "about exhausting your coverage during a major medical treatment?\n\n"
    "Some plans also offer coverage for Ayurveda and other AYUSH treatments, along with several "
    "other valuable benefits.\n\n"
    "And the premium may be more affordable than you think!\n\n"
    "Would you like me to show you how this works and what it could cost for you?\n\n"
    "Just reply *INTERESTED* and I'll share the details.\n\n"
    "– Sachin Pereira\n"
    "HB Stress Free Retire"
)

TEMPLATE_DEFINITIONS: dict[str, dict[str, Any]] = {
    TEMPLATE_DAY1_V1: {
        "name": TEMPLATE_DAY1_V1,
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
    TEMPLATE_DAY2_V1: {
        "name": TEMPLATE_DAY2_V1,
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
    TEMPLATE_DAY1_V2: {
        "name": TEMPLATE_DAY1_V2,
        "category": "MARKETING",
        "language": "en",
        "body": _DAY1_V2_BODY,
        "sample_var": "Rahul",
        "footer": "Reply STOP to unsubscribe",
        "buttons": ["YES", "Stop"],
    },
    TEMPLATE_DAY2_V2: {
        "name": TEMPLATE_DAY2_V2,
        "category": "MARKETING",
        "language": "en",
        "body": _DAY2_V2_BODY,
        "sample_var": "Rahul",
        "footer": "Reply STOP to unsubscribe",
        "buttons": ["INTERESTED", "Stop"],
    },
}


def _active_template(env_value: str, default: str) -> str:
    name = (env_value or "").strip()
    return name if name in TEMPLATE_DEFINITIONS else default


TEMPLATE_DAY1 = _active_template(get_settings().TEMPLATE_DAY1_NAME, TEMPLATE_DAY1_V1)
TEMPLATE_DAY2_NUDGE = _active_template(get_settings().TEMPLATE_DAY2_NAME, TEMPLATE_DAY2_V1)

_NON_INBOUND_EVENTS = {
    "sent",
    "delivered",
    "read",
    "failed",
    "deleted",
    "template",
    "account",
    "phone_number",
    "outgoing",
    "status",
    "statuses",
}


def _api_base_url() -> str:
    raw = (get_settings().WHATSAPP_API_BASE_URL or "https://graph.facebook.com").strip().rstrip("/")
    return raw or "https://graph.facebook.com"


def _safe_json(resp: httpx.Response) -> dict[str, Any]:
    try:
        data = resp.json()
        return data if isinstance(data, dict) else {"data": data}
    except Exception:
        return {"raw_text": resp.text}


def _extract_message_id(data: dict[str, Any]) -> str:
    """Meta returns messages[0].id; Combot returns queue_id (top-level or under 'message')."""
    msgs = data.get("messages")
    if isinstance(msgs, list) and msgs and isinstance(msgs[0], dict) and msgs[0].get("id"):
        return str(msgs[0]["id"])
    if data.get("queue_id"):
        return str(data["queue_id"])
    inner = data.get("message")
    if isinstance(inner, dict):
        for key in ("queue_id", "id", "message_id"):
            if inner.get(key):
                return str(inner[key])
    return ""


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


def _extract_single_message(
    msg: dict[str, Any],
    contact_names: dict[str, str],
    business_digits: str,
) -> dict[str, str] | None:
    sender = str(
        msg.get("from")
        or msg.get("sender")
        or msg.get("phone")
        or msg.get("wa_id")
        or ""
    ).strip()
    sender_digits = re.sub(r"\D", "", sender)
    if not sender_digits or (business_digits and sender_digits == business_digits):
        return None

    # Skip explicit outbound/echo markers
    direction = str(msg.get("direction") or msg.get("event") or "").strip().lower()
    if direction in _NON_INBOUND_EVENTS or direction == "outbound" or msg.get("fromMe") is True:
        return None

    msg_id = str(msg.get("id") or msg.get("wa_message_id") or msg.get("message_id") or "").strip()
    msg_type = str(msg.get("type") or "text").strip().lower()
    text = ""

    if msg_type == "text":
        t = msg.get("text")
        if isinstance(t, dict):
            text = str(t.get("body", "")).strip()
        elif isinstance(t, str):
            text = t.strip()
        else:
            text = str(msg.get("body") or msg.get("message") or "").strip()
    elif msg_type == "button":
        btn = msg.get("button")
        if isinstance(btn, dict):
            text = str(btn.get("text") or btn.get("payload") or "").strip()
        elif isinstance(btn, str):
            text = btn.strip()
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
    else:
        # Generic fallback for custom flat wrappers
        text = str(msg.get("body") or msg.get("message") or "").strip()

    if not text:
        return None

    profile_name = (
        contact_names.get(sender)
        or contact_names.get(sender_digits)
        or str(msg.get("profile_name") or msg.get("name") or "").strip()
    )
    return {
        "from": sender_digits,
        "wa_message_id": msg_id,
        "text": text,
        "profile_name": profile_name,
        "type": msg_type,
    }


def parse_webhook_messages(payload: dict[str, Any]) -> list[dict[str, str]]:
    """Extract inbound messages from Meta Cloud API or AutomationLabs/1Automations webhooks."""
    if not isinstance(payload, dict):
        return []

    top_event = str(payload.get("event") or payload.get("event_type") or "").strip().lower()
    if top_event in _NON_INBOUND_EVENTS:
        return []

    business_digits = re.sub(r"\D", "", get_settings().WHATSAPP_BUSINESS_PHONE or "")
    results: list[dict[str, str]] = []

    def _collect_from_value(value: dict[str, Any]) -> None:
        contact_names: dict[str, str] = {}
        for contact in value.get("contacts", []) or []:
            if not isinstance(contact, dict):
                continue
            wa_id = str(contact.get("wa_id") or contact.get("phone") or "").strip()
            profile_name = str((contact.get("profile") or {}).get("name") or contact.get("name") or "").strip()
            if wa_id and profile_name:
                contact_names[wa_id] = profile_name
                contact_names[re.sub(r"\D", "", wa_id)] = profile_name

        for msg in value.get("messages", []) or []:
            if isinstance(msg, dict):
                item = _extract_single_message(msg, contact_names, business_digits)
                if item:
                    results.append(item)

    # Unwrap common wrapper keys (e.g., AutomationLabs {"event": "incoming", "data": {...}})
    containers: list[dict[str, Any]] = [payload]
    for wrapper_key in ("data", "payload", "body"):
        sub = payload.get(wrapper_key)
        if isinstance(sub, dict):
            containers.append(sub)

    for container in containers:
        entries = container.get("entry")
        if isinstance(entries, list):
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                for change in entry.get("changes", []) or []:
                    if isinstance(change, dict) and isinstance(change.get("value"), dict):
                        _collect_from_value(change["value"])

        if isinstance(container.get("messages"), list):
            _collect_from_value(container)
        elif isinstance(container.get("message"), dict) and (
            container.get("from") or container.get("sender") or container.get("phone")
        ):
            merged = {**container["message"]}
            merged.setdefault("from", container.get("from") or container.get("sender") or container.get("phone"))
            merged.setdefault("name", container.get("name") or container.get("profile_name"))
            item = _extract_single_message(merged, {}, business_digits)
            if item:
                results.append(item)
        elif any(k in container for k in ("from", "sender", "wa_id")) and any(
            k in container for k in ("text", "body", "message", "button", "interactive")
        ):
            item = _extract_single_message(container, {}, business_digits)
            if item:
                results.append(item)

    return results


async def send_text_message(phone: str, body: str, dry_run: bool = False) -> dict[str, Any]:
    settings = get_settings()
    if dry_run or not is_whatsapp_configured():
        return {
            "status": "dry_run",
            "wa_message_id": f"dryrun_text_{phone}",
            "detail": "Simulated send (WhatsApp credentials not configured or dry_run enabled).",
        }

    url = f"{_api_base_url()}/{settings.WHATSAPP_API_VERSION}/{settings.WHATSAPP_PHONE_NUMBER_ID}/messages"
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
        data = _safe_json(resp)
        if resp.status_code >= 400:
            raise RuntimeError(f"WhatsApp API error ({resp.status_code}): {data}")
        msg_id = _extract_message_id(data)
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
            "WhatsApp API credentials (WHATSAPP_ACCESS_TOKEN & WHATSAPP_PHONE_NUMBER_ID) "
            "are not configured yet. Use Dry Run mode to test before connecting."
        )

    url = f"{_api_base_url()}/{settings.WHATSAPP_API_VERSION}/{settings.WHATSAPP_PHONE_NUMBER_ID}/messages"
    headers = {
        "Authorization": f"Bearer {settings.WHATSAPP_ACCESS_TOKEN}",
        "Content-Type": "application/json",
    }
    tpl_def = TEMPLATE_DEFINITIONS[template_name]
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": phone,
        "type": "template",
        "template": {
            "name": template_name,
            "language": {"policy": "deterministic", "code": tpl_def["language"]},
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
        data = _safe_json(resp)
        if resp.status_code >= 400:
            raise RuntimeError(f"WhatsApp API error ({resp.status_code}): {data}")
        msg_id = _extract_message_id(data)
        if not msg_id:
            # Combot can answer HTTP 200 with an error body (e.g. low balance) and no message/queue id.
            raise RuntimeError(f"WhatsApp API did not accept the message (no message id). Response: {data}")
        return {"status": "sent", "wa_message_id": msg_id, "raw": data}


async def submit_templates_to_meta() -> list[dict[str, Any]]:
    settings = get_settings()
    if not settings.WHATSAPP_ACCESS_TOKEN.strip() or not settings.WHATSAPP_WABA_ID.strip():
        raise RuntimeError("WHATSAPP_ACCESS_TOKEN and WHATSAPP_WABA_ID are required to submit templates.")

    url = f"{_api_base_url()}/{settings.WHATSAPP_API_VERSION}/{settings.WHATSAPP_WABA_ID}/message_templates"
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
                    "response": _safe_json(resp),
                }
            )
    return results


async def fetch_live_whatsapp_status() -> dict[str, Any]:
    """Read-only live status check against Meta / AutomationLabs Graph API."""
    settings = get_settings()
    token = settings.WHATSAPP_ACCESS_TOKEN.strip()
    phone_id = settings.WHATSAPP_PHONE_NUMBER_ID.strip()
    waba_id = settings.WHATSAPP_WABA_ID.strip()
    base = f"{_api_base_url()}/{settings.WHATSAPP_API_VERSION}"

    phone_info: dict[str, Any] = {
        "ok": False,
        "status": "UNCONFIGURED" if not (token and phone_id) else "UNKNOWN",
        "display_phone_number": settings.WHATSAPP_BUSINESS_PHONE or "",
        "verified_name": "",
        "quality_rating": "",
        "code_verification_status": "",
        "error": "",
    }
    waba_info: dict[str, Any] = {
        "ok": False,
        "id": waba_id,
        "name": "",
        "account_review_status": "",
        "business_verification_status": "",
        "can_send_message": "",
        "other_numbers": [],
        "error": "",
    }
    templates_map: dict[str, dict[str, Any]] = {
        name: {"name": name, "status": "NOT_SUBMITTED", "id": "", "category": tpl["category"]}
        for name, tpl in TEMPLATE_DEFINITIONS.items()
    }

    if not token:
        return {
            "configured": False,
            "phone_number_id": phone_id,
            "waba_id": waba_id,
            "business_phone": settings.WHATSAPP_BUSINESS_PHONE,
            "phone": phone_info,
            "waba": waba_info,
            "templates": templates_map,
        }

    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(timeout=10.0) as client:
        if phone_id:
            try:
                resp = await client.get(
                    f"{base}/{phone_id}",
                    params={
                        "fields": "display_phone_number,verified_name,quality_rating,status,name_status,code_verification_status"
                    },
                    headers=headers,
                )
                data = _safe_json(resp)
                err = data.get("error") if isinstance(data.get("error"), dict) else None
                if resp.status_code == 200 and not err and data.get("display_phone_number"):
                    phone_info.update(
                        {
                            "ok": True,
                            "status": str(data.get("status") or data.get("code_verification_status") or "CONNECTED"),
                            "display_phone_number": data.get("display_phone_number", ""),
                            "verified_name": data.get("verified_name", ""),
                            "quality_rating": data.get("quality_rating", ""),
                            "code_verification_status": data.get("code_verification_status", ""),
                            "error": "",
                        }
                    )
                else:
                    msg = (err or {}).get("message") if err else data.get("raw_text") or f"HTTP {resp.status_code}"
                    sub = (err or {}).get("error_subcode") or (err or {}).get("code")
                    is_deleted = sub == 33 or "deleted" in str(msg).lower() or "does not exist" in str(msg).lower()
                    phone_info.update(
                        {
                            "ok": False,
                            "status": "DELETED_OR_MISSING" if is_deleted else "ERROR",
                            "error": str(msg),
                        }
                    )
            except Exception as exc:
                phone_info.update({"ok": False, "status": "ERROR", "error": str(exc)})

        if waba_id:
            try:
                resp = await client.get(
                    f"{base}/{waba_id}",
                    params={
                        "fields": "id,name,account_review_status,business_verification_status,health_status,phone_numbers"
                    },
                    headers=headers,
                )
                data = _safe_json(resp)
                err = data.get("error") if isinstance(data.get("error"), dict) else None
                if resp.status_code == 200 and not err and data.get("id"):
                    health = data.get("health_status") or {}
                    nums = ((data.get("phone_numbers") or {}).get("data")) or []
                    waba_info.update(
                        {
                            "ok": True,
                            "name": data.get("name", ""),
                            "account_review_status": data.get("account_review_status", ""),
                            "business_verification_status": data.get("business_verification_status", ""),
                            "can_send_message": health.get("can_send_message", ""),
                            "other_numbers": [
                                {
                                    "id": str(n.get("id", "")),
                                    "display_phone_number": n.get("display_phone_number", ""),
                                    "verified_name": n.get("verified_name", ""),
                                    "status": n.get("code_verification_status", ""),
                                }
                                for n in nums
                            ],
                            "error": "",
                        }
                    )
                else:
                    msg = (err or {}).get("message") if err else str(data)
                    waba_info.update({"ok": False, "error": str(msg)})
            except Exception as exc:
                waba_info.update({"ok": False, "error": str(exc)})

            try:
                t_resp = await client.get(
                    f"{base}/{waba_id}/message_templates",
                    params={"limit": 20},
                    headers=headers,
                )
                t_data = _safe_json(t_resp)
                for item in t_data.get("data") or []:
                    t_name = item.get("name")
                    if t_name in templates_map:
                        templates_map[t_name] = {
                            "name": t_name,
                            "status": item.get("status", "UNKNOWN"),
                            "id": str(item.get("id", "")),
                            "category": item.get("category", templates_map[t_name]["category"]),
                        }
            except Exception:
                pass

    return {
        "configured": is_whatsapp_configured(),
        "phone_number_id": phone_id,
        "waba_id": waba_id,
        "business_phone": settings.WHATSAPP_BUSINESS_PHONE,
        "phone": phone_info,
        "waba": waba_info,
        "templates": templates_map,
    }
