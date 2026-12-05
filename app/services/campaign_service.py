from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import CampaignLog, Lead
from app.services.settings_service import get_daily_send_limit
from app.services.whatsapp import (
    TEMPLATE_DAY1,
    TEMPLATE_DAY2_NUDGE,
    send_template_message,
)


def _today_sent_count(db: Session) -> int:
    start_of_day = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    count = db.scalar(
        select(func.count(CampaignLog.id)).where(
            CampaignLog.sent_at >= start_of_day,
            CampaignLog.status == "sent",
        )
    )
    return int(count or 0)


def get_batch_summaries(db: Session) -> list[dict[str, Any]]:
    leads = db.scalars(select(Lead)).all()
    buckets: dict[str, dict[str, Any]] = {}
    for lead in leads:
        seg = lead.segment or "unassigned"
        if seg not in buckets:
            buckets[seg] = {
                "segment": seg,
                "total": 0,
                "day1_pending": 0,
                "day1_sent": 0,
                "nudge_eligible": 0,
                "day2_nudge_sent": 0,
                "engaged": 0,
                "handed_off": 0,
                "opted_out": 0,
            }
        b = buckets[seg]
        b["total"] += 1
        is_stopped = (lead.stop or "").strip().lower() == "yes"
        status = (lead.leadsstatus or "").strip()

        if is_stopped:
            b["opted_out"] += 1
        if status == "Engaged":
            b["engaged"] += 1
        elif status == "Handed off":
            b["handed_off"] += 1

        if lead.day1_sent_at is None and not is_stopped:
            b["day1_pending"] += 1
        if lead.day1_sent_at is not None:
            b["day1_sent"] += 1
        if lead.day2_nudge_sent_at is not None:
            b["day2_nudge_sent"] += 1
        if (
            lead.day1_sent_at is not None
            and lead.day2_nudge_sent_at is None
            and status == ""
            and not is_stopped
        ):
            b["nudge_eligible"] += 1

    def _sort_key(item: dict[str, Any]) -> tuple[int, str]:
        seg = item["segment"]
        if seg.startswith("batch_") and seg[6:].isdigit():
            return (0, f"{int(seg[6:]):06d}")
        return (1, seg)

    return sorted(buckets.values(), key=_sort_key)


def _validate_segment_param(segment: str) -> str:
    clean = (segment or "").strip()
    if not clean or clean.lower() in {"all", "all_contacts", "*"}:
        raise ValueError("Strict PRD Rule: Never send to 'All Contacts'. Select a specific batch segment (e.g. batch_1).")
    return clean


async def send_day1_batch(
    db: Session,
    segment: str,
    dry_run: bool = True,
) -> dict[str, Any]:
    target_segment = _validate_segment_param(segment)
    settings = get_settings()
    daily_limit = get_daily_send_limit(db)
    already_sent_today = _today_sent_count(db)
    remaining_quota = max(0, min(daily_limit, settings.MAX_META_DAILY_LIMIT) - already_sent_today)

    eligible = db.scalars(
        select(Lead)
        .where(
            Lead.segment == target_segment,
            Lead.day1_sent_at.is_(None),
            func.lower(func.coalesce(Lead.stop, "")) != "yes",
        )
        .order_by(Lead.id.asc())
    ).all()

    if not dry_run and remaining_quota <= 0:
        raise RuntimeError(
            f"Daily send cap reached ({already_sent_today}/{daily_limit} sent today). "
            "Wait until tomorrow or adjust daily limit within Meta's 250/day cap."
        )

    batch_to_send = eligible if dry_run else eligible[:remaining_quota]
    sent_count = 0
    failed_count = 0
    errors: list[str] = []

    for lead in batch_to_send:
        first_name = (lead.name or "Friend").strip().split()[0]
        try:
            res = await send_template_message(
                phone=lead.phone,
                template_name=TEMPLATE_DAY1,
                first_name=first_name,
                dry_run=dry_run,
            )
            if not dry_run:
                lead.day1_sent_at = datetime.now(timezone.utc)
            db.add(
                CampaignLog(
                    lead_id=lead.id,
                    phone=lead.phone,
                    segment=target_segment,
                    template_name=TEMPLATE_DAY1,
                    status="dry_run" if dry_run else "sent",
                    wa_message_id=res.get("wa_message_id", ""),
                )
            )
            sent_count += 1
        except Exception as exc:
            failed_count += 1
            err_msg = str(exc)
            errors.append(f"{lead.phone}: {err_msg}")
            db.add(
                CampaignLog(
                    lead_id=lead.id,
                    phone=lead.phone,
                    segment=target_segment,
                    template_name=TEMPLATE_DAY1,
                    status="failed",
                    error_message=err_msg,
                )
            )
            if "not configured" in err_msg.lower():
                db.commit()
                raise RuntimeError(err_msg) from exc

    db.commit()
    return {
        "template": TEMPLATE_DAY1,
        "segment": target_segment,
        "dry_run": dry_run,
        "eligible_found": len(eligible),
        "processed": sent_count,
        "failed": failed_count,
        "daily_limit": daily_limit,
        "already_sent_today": already_sent_today,
        "errors": errors[:10],
    }


TEST_SEGMENT = "test"


def reset_lead_conversation(lead: Lead) -> None:
    """Clear CRM answers, STOP flag and chat state so a number can be tested from scratch."""
    for field in (
        "leadsstatus", "stop", "coveredmembers", "memberages", "city", "existingdisease",
        "alcohol", "tobacco", "babyplan", "existingcover", "outsideindia", "chatlog",
    ):
        setattr(lead, field, "")
    lead.chat_history_json = "[]"
    lead.opening_sent = False
    lead.disclosure_reminded = False
    lead.handoff_sent = False
    lead.day1_sent_at = None
    lead.day2_nudge_sent_at = None


async def send_single_test_message(
    db: Session,
    phone: str,
    name: str,
    template_kind: str = "day1",
    fresh_start: bool = True,
) -> dict[str, Any]:
    """Send one LIVE campaign template to a single (opted-in) number for end-to-end testing.

    The number is saved as a lead in the 'test' batch (or keeps its existing batch), so the
    reply flows through the normal webhook → AI → Leads CRM path exactly like a real campaign.
    """
    if template_kind not in {"day1", "day2"}:
        raise ValueError("template must be 'day1' or 'day2'")
    template_name = TEMPLATE_DAY1 if template_kind == "day1" else TEMPLATE_DAY2_NUDGE

    settings = get_settings()
    daily_limit = get_daily_send_limit(db)
    already_sent_today = _today_sent_count(db)
    if already_sent_today >= min(daily_limit, settings.MAX_META_DAILY_LIMIT):
        raise RuntimeError(f"Daily send cap reached ({already_sent_today}/{daily_limit} sent today).")

    lead = db.scalar(select(Lead).where(Lead.phone == phone))
    created = lead is None
    if lead is None:
        lead = Lead(phone=phone, name=name or "Test", segment=TEST_SEGMENT)
        db.add(lead)
        db.flush()
    else:
        if name:
            lead.name = name
        if fresh_start:
            reset_lead_conversation(lead)

    if (lead.stop or "").strip().lower() == "yes":
        raise RuntimeError(
            f"{phone} has opted out (STOP). Tick 'Start fresh' to clear it for this test number."
        )

    first_name = (lead.name or "Friend").strip().split()[0]
    try:
        res = await send_template_message(
            phone=phone,
            template_name=template_name,
            first_name=first_name,
            dry_run=False,
        )
    except Exception as exc:
        err_msg = str(exc)
        db.add(CampaignLog(
            lead_id=lead.id, phone=phone, segment=lead.segment or TEST_SEGMENT,
            template_name=template_name, status="failed", error_message=err_msg,
        ))
        db.commit()
        return {"ok": False, "phone": phone, "template": template_name, "error": err_msg}

    now = datetime.now(timezone.utc)
    if template_kind == "day1":
        lead.day1_sent_at = now
    else:
        lead.day2_nudge_sent_at = now
    db.add(CampaignLog(
        lead_id=lead.id, phone=phone, segment=lead.segment or TEST_SEGMENT,
        template_name=template_name, status="sent",
        wa_message_id=res.get("wa_message_id", ""),
    ))
    db.commit()
    return {
        "ok": True,
        "phone": phone,
        "name": lead.name,
        "segment": lead.segment,
        "template": template_name,
        "wa_message_id": res.get("wa_message_id", ""),
        "new_contact": created,
    }


async def send_day2_nudge_batch(
    db: Session,
    segment: str,
    dry_run: bool = True,
    enforce_next_day_wait: bool = True,
) -> dict[str, Any]:
    target_segment = _validate_segment_param(segment)
    settings = get_settings()
    daily_limit = get_daily_send_limit(db)
    already_sent_today = _today_sent_count(db)
    remaining_quota = max(0, min(daily_limit, settings.MAX_META_DAILY_LIMIT) - already_sent_today)

    cutoff = datetime.now(timezone.utc) - timedelta(hours=12)

    query = select(Lead).where(
        Lead.segment == target_segment,
        Lead.day1_sent_at.is_not(None),
        Lead.day2_nudge_sent_at.is_(None),
        func.coalesce(Lead.leadsstatus, "") == "",
        func.coalesce(Lead.stop, "") == "",
    )
    if enforce_next_day_wait and not dry_run:
        query = query.where(Lead.day1_sent_at <= cutoff)

    eligible = db.scalars(query.order_by(Lead.id.asc())).all()
    if not dry_run and remaining_quota <= 0:
        raise RuntimeError(
            f"Daily send cap reached ({already_sent_today}/{daily_limit} sent today)."
        )

    batch_to_send = eligible if dry_run else eligible[:remaining_quota]
    sent_count = 0
    failed_count = 0
    errors: list[str] = []

    for lead in batch_to_send:
        first_name = (lead.name or "Friend").strip().split()[0]
        try:
            res = await send_template_message(
                phone=lead.phone,
                template_name=TEMPLATE_DAY2_NUDGE,
                first_name=first_name,
                dry_run=dry_run,
            )
            if not dry_run:
                lead.day2_nudge_sent_at = datetime.now(timezone.utc)
            db.add(
                CampaignLog(
                    lead_id=lead.id,
                    phone=lead.phone,
                    segment=target_segment,
                    template_name=TEMPLATE_DAY2_NUDGE,
                    status="dry_run" if dry_run else "sent",
                    wa_message_id=res.get("wa_message_id", ""),
                )
            )
            sent_count += 1
        except Exception as exc:
            failed_count += 1
            err_msg = str(exc)
            errors.append(f"{lead.phone}: {err_msg}")
            db.add(
                CampaignLog(
                    lead_id=lead.id,
                    phone=lead.phone,
                    segment=target_segment,
                    template_name=TEMPLATE_DAY2_NUDGE,
                    status="failed",
                    error_message=err_msg,
                )
            )
            if "not configured" in err_msg.lower():
                db.commit()
                raise RuntimeError(err_msg) from exc

    db.commit()
    return {
        "template": TEMPLATE_DAY2_NUDGE,
        "segment": target_segment,
        "dry_run": dry_run,
        "eligible_found": len(eligible),
        "processed": sent_count,
        "failed": failed_count,
        "daily_limit": daily_limit,
        "already_sent_today": already_sent_today,
        "errors": errors[:10],
    }
