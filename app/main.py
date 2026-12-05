from contextlib import asynccontextmanager
import logging
from pathlib import Path
from typing import Any

from fastapi import BackgroundTasks, Depends, FastAPI, File, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from pydantic import BaseModel
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.config import BASE_DIR, get_settings
from app.database import SessionLocal, get_db, init_db
from app.models import CampaignLog, Lead, VALID_LEAD_STATUSES
from app.services.ai_assistant import process_inbound_message
from app.services.campaign_service import (
    _today_sent_count,
    get_batch_summaries,
    send_day1_batch,
    send_day2_nudge_batch,
    send_single_test_message,
)
from app.services.contacts import (
    export_leads_csv,
    export_leads_xlsx,
    import_contacts_file,
    normalize_indian_phone,
)
from app.services.kb_loader import load_kb_bundle, save_kb_file
from app.services.settings_service import (
    SETTING_ADVISOR_HANDOFF_NUMBER,
    SETTING_DAILY_SEND_LIMIT,
    get_advisor_handoff_number,
    get_daily_send_limit,
    set_setting_value,
)
from app.services.whatsapp import (
    TEMPLATE_DEFINITIONS,
    fetch_live_whatsapp_status,
    is_whatsapp_configured,
    parse_webhook_messages,
    send_text_message,
    submit_templates_to_meta,
    verify_webhook_signature,
)


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="HB Stress Free Retire – WhatsApp Campaign & AI Assistant",
    version="2.1.0",
    lifespan=lifespan,
)

app.mount("/static", StaticFiles(directory=str(BASE_DIR / "app" / "static")), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "app" / "templates"))
COOKIE_NAME = "hb_admin_session"
logger = logging.getLogger(__name__)


def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().SESSION_SECRET)


def _is_authenticated(request: Request) -> bool:
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        return False
    try:
        data = _serializer().loads(token, max_age=60 * 60 * 24 * 7)
        return data.get("role") == "admin"
    except (BadSignature, SignatureExpired):
        return False


def require_admin(request: Request) -> None:
    if not _is_authenticated(request):
        raise HTTPException(status_code=401, detail="Admin authentication required")


class LoginPayload(BaseModel):
    password: str


class CampaignTriggerPayload(BaseModel):
    segment: str
    dry_run: bool = True
    enforce_next_day_wait: bool = True


class SingleTestPayload(BaseModel):
    phone: str
    name: str = ""
    template: str = "day1"
    fresh_start: bool = True


class StatusUpdatePayload(BaseModel):
    leadsstatus: str


class SimulatorMessagePayload(BaseModel):
    phone: str
    name: str = "Rahul"
    message: str


class SimulatorResetPayload(BaseModel):
    phone: str


class SettingsUpdatePayload(BaseModel):
    advisor_handoff_number: str
    daily_send_limit: int = 100


class KBUpdatePayload(BaseModel):
    content: str


async def _process_webhook_messages_bg(messages: list[dict[str, str]]) -> None:
    db = SessionLocal()
    try:
        for item in messages:
            result = await run_in_threadpool(
                process_inbound_message,
                db=db,
                raw_phone=item["from"],
                message_text=item["text"],
                wa_message_id=item.get("wa_message_id", ""),
                profile_name=item.get("profile_name", ""),
            )
            reply_text = (result.get("reply_text") or "").strip()
            if reply_text:
                await send_text_message(
                    phone=result["phone"],
                    body=reply_text,
                    dry_run=not is_whatsapp_configured(),
                )
    finally:
        db.close()


# ---------- Health & UI ----------


@app.get("/health")
def health_check() -> dict[str, Any]:
    settings = get_settings()
    return {
        "status": "ok",
        "service": "hb-stress-free-retire-whatsapp-ai",
        "env": settings.APP_ENV,
        "gemini_configured": bool(settings.GEMINI_API_KEY.strip()),
        "whatsapp_configured": is_whatsapp_configured(),
    }


@app.get("/", response_class=HTMLResponse)
def dashboard_page(request: Request):
    return templates.TemplateResponse(request, "dashboard.html", {})


@app.head("/")
def dashboard_head() -> Response:
    return Response(status_code=200)


# ---------- Auth ----------


@app.get("/api/auth/me")
def auth_me(request: Request) -> dict[str, bool]:
    return {"authenticated": _is_authenticated(request)}


@app.post("/api/auth/login")
def auth_login(payload: LoginPayload, response: Response) -> dict[str, bool]:
    if payload.password != get_settings().ADMIN_PASSWORD:
        raise HTTPException(status_code=401, detail="Invalid admin password")
    token = _serializer().dumps({"role": "admin"})
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        max_age=60 * 60 * 24 * 7,
    )
    return {"authenticated": True}


@app.post("/api/auth/logout")
def auth_logout(response: Response) -> dict[str, bool]:
    response.delete_cookie(COOKIE_NAME)
    return {"authenticated": False}


# ---------- Official Meta WhatsApp Cloud API Webhook ----------


@app.get("/webhook")
def verify_whatsapp_webhook(
    hub_mode: str | None = Query(default=None, alias="hub.mode"),
    hub_verify_token: str | None = Query(default=None, alias="hub.verify_token"),
    hub_challenge: str | None = Query(default=None, alias="hub.challenge"),
    challange: str | None = Query(default=None, alias="challange"),
    challenge: str | None = Query(default=None, alias="challenge"),
):
    expected_token = get_settings().WHATSAPP_VERIFY_TOKEN.strip()
    if hub_mode == "subscribe" and hub_verify_token == expected_token and hub_challenge is not None:
        return PlainTextResponse(content=hub_challenge, status_code=200)
    # AutomationLabs / 1Automations sends ?challange=... (and sometimes ?challenge=...)
    direct_challenge = challange if challange is not None else challenge
    if direct_challenge is not None:
        return PlainTextResponse(content=direct_challenge, status_code=200)
    raise HTTPException(status_code=403, detail="Webhook verification failed")


@app.post("/webhook")
async def receive_whatsapp_webhook(request: Request, background_tasks: BackgroundTasks) -> dict[str, Any]:
    raw_body = await request.body()
    sig = request.headers.get("X-Hub-Signature-256")
    if not verify_webhook_signature(raw_body, sig):
        raise HTTPException(status_code=403, detail="Invalid webhook signature")

    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc

    messages = parse_webhook_messages(payload)
    logger.info(
        "Webhook POST keys=%s event=%s parsed_messages=%d",
        list(payload.keys()) if isinstance(payload, dict) else type(payload).__name__,
        payload.get("event") if isinstance(payload, dict) else None,
        len(messages),
    )
    if messages:
        background_tasks.add_task(_process_webhook_messages_bg, messages)
    return {"status": "accepted", "messages_queued": len(messages)}


# ---------- Overview & Settings ----------


@app.get("/api/overview", dependencies=[Depends(require_admin)])
def api_overview(db: Session = Depends(get_db)) -> dict[str, Any]:
    settings = get_settings()
    handoff_number = get_advisor_handoff_number(db)
    kb = load_kb_bundle(handoff_number=handoff_number)

    total_leads = int(db.scalar(select(func.count(Lead.id))) or 0)
    engaged = int(db.scalar(select(func.count(Lead.id)).where(Lead.leadsstatus == "Engaged")) or 0)
    handed_off = int(db.scalar(select(func.count(Lead.id)).where(Lead.leadsstatus == "Handed off")) or 0)
    contacted = int(db.scalar(select(func.count(Lead.id)).where(Lead.leadsstatus == "Contacted")) or 0)
    quoted = int(db.scalar(select(func.count(Lead.id)).where(Lead.leadsstatus == "Quoted")) or 0)
    won = int(db.scalar(select(func.count(Lead.id)).where(Lead.leadsstatus == "Won")) or 0)
    lost = int(db.scalar(select(func.count(Lead.id)).where(Lead.leadsstatus == "Lost")) or 0)
    opted_out = int(db.scalar(select(func.count(Lead.id)).where(func.lower(func.coalesce(Lead.stop, "")) == "yes")) or 0)
    day1_sent_count = int(db.scalar(select(func.count(Lead.id)).where(Lead.day1_sent_at.is_not(None))) or 0)
    nudge_sent_count = int(db.scalar(select(func.count(Lead.id)).where(Lead.day2_nudge_sent_at.is_not(None))) or 0)
    not_replied_count = int(db.scalar(select(func.count(Lead.id)).where(func.coalesce(Lead.leadsstatus, "") == "")) or 0)
    daily_limit = get_daily_send_limit(db)
    sent_today = _today_sent_count(db)

    recent_rows = db.scalars(
        select(Lead)
        .where(
            or_(
                func.coalesce(Lead.leadsstatus, "") != "",
                func.lower(func.coalesce(Lead.stop, "")) == "yes",
            )
        )
        .order_by(Lead.updated_at.desc(), Lead.id.desc())
        .limit(8)
    ).all()

    return {
        "metrics": {
            "total_leads": total_leads,
            "engaged": engaged,
            "handed_off": handed_off,
            "contacted": contacted,
            "quoted": quoted,
            "won": won,
            "lost": lost,
            "opted_out": opted_out,
            "day1_sent_count": day1_sent_count,
            "nudge_sent_count": nudge_sent_count,
            "not_replied_count": not_replied_count,
            "sent_today": sent_today,
            "daily_limit": daily_limit,
            "max_meta_limit": settings.MAX_META_DAILY_LIMIT,
        },
        "readiness": {
            "gemini_configured": bool(settings.GEMINI_API_KEY.strip()),
            "whatsapp_configured": is_whatsapp_configured(),
            "waba_configured": bool(settings.WHATSAPP_WABA_ID.strip()),
            "handoff_number_set": handoff_number != "[Advisor Hand-Off Number]",
            "handoff_number": handoff_number,
            "kb_niva_bupa_loaded": kb["niva_bupa_exists"] == "True",
            "kb_training_loaded": kb["training_exists"] == "True",
            "webhook_verify_token": settings.WHATSAPP_VERIFY_TOKEN,
            "business_phone": settings.WHATSAPP_BUSINESS_PHONE,
        },
        "batches": get_batch_summaries(db),
        "recent_activity": [
            {
                "id": r.id,
                "name": r.name or "Unknown",
                "phone": r.phone,
                "segment": r.segment,
                "leadsstatus": r.leadsstatus,
                "stop": r.stop,
                "city": r.city,
                "updated_at": r.updated_at.isoformat() if r.updated_at else None,
            }
            for r in recent_rows
        ],
    }


@app.get("/api/whatsapp/live-status", dependencies=[Depends(require_admin)])
async def api_whatsapp_live_status() -> dict[str, Any]:
    return await fetch_live_whatsapp_status()


@app.get("/api/settings", dependencies=[Depends(require_admin)])
def api_get_settings(db: Session = Depends(get_db)) -> dict[str, Any]:
    settings = get_settings()
    return {
        "advisor_handoff_number": get_advisor_handoff_number(db),
        "daily_send_limit": get_daily_send_limit(db),
        "max_meta_daily_limit": settings.MAX_META_DAILY_LIMIT,
        "gemini_model": settings.GEMINI_MODEL,
        "gemini_configured": bool(settings.GEMINI_API_KEY.strip()),
        "whatsapp_configured": is_whatsapp_configured(),
        "waba_configured": bool(settings.WHATSAPP_WABA_ID.strip()),
        "webhook_verify_token": settings.WHATSAPP_VERIFY_TOKEN,
        "irdai_reg": settings.IRDAI_REG,
    }


@app.post("/api/settings", dependencies=[Depends(require_admin)])
def api_update_settings(payload: SettingsUpdatePayload, db: Session = Depends(get_db)) -> dict[str, Any]:
    settings = get_settings()
    handoff = payload.advisor_handoff_number.strip() or "[Advisor Hand-Off Number]"
    limit = max(1, min(int(payload.daily_send_limit), settings.MAX_META_DAILY_LIMIT))
    set_setting_value(db, SETTING_ADVISOR_HANDOFF_NUMBER, handoff)
    set_setting_value(db, SETTING_DAILY_SEND_LIMIT, str(limit))
    return {"advisor_handoff_number": handoff, "daily_send_limit": limit}


# ---------- Contacts, Batches & Campaigns ----------


@app.post("/api/contacts/upload", dependencies=[Depends(require_admin)])
async def api_upload_contacts(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    content = await file.read()
    try:
        return import_contacts_file(
            db=db,
            file_bytes=content,
            filename=file.filename or "contacts.xlsx",
            batch_size=get_settings().BATCH_SIZE,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/batches", dependencies=[Depends(require_admin)])
def api_list_batches(db: Session = Depends(get_db)) -> dict[str, Any]:
    return {"batches": get_batch_summaries(db)}


@app.get("/api/templates", dependencies=[Depends(require_admin)])
def api_list_templates() -> dict[str, Any]:
    return {"templates": list(TEMPLATE_DEFINITIONS.values())}


@app.post("/api/templates/submit-meta", dependencies=[Depends(require_admin)])
async def api_submit_templates() -> dict[str, Any]:
    try:
        results = await submit_templates_to_meta()
        return {"results": results}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/campaigns/send-day1", dependencies=[Depends(require_admin)])
async def api_send_day1(payload: CampaignTriggerPayload, db: Session = Depends(get_db)) -> dict[str, Any]:
    try:
        return await send_day1_batch(db=db, segment=payload.segment, dry_run=payload.dry_run)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/campaigns/send-day2-nudge", dependencies=[Depends(require_admin)])
async def api_send_day2_nudge(payload: CampaignTriggerPayload, db: Session = Depends(get_db)) -> dict[str, Any]:
    try:
        return await send_day2_nudge_batch(
            db=db,
            segment=payload.segment,
            dry_run=payload.dry_run,
            enforce_next_day_wait=payload.enforce_next_day_wait,
        )
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/campaigns/send-test", dependencies=[Depends(require_admin)])
async def api_send_single_test(payload: SingleTestPayload, db: Session = Depends(get_db)) -> dict[str, Any]:
    phone = normalize_indian_phone(payload.phone)
    if not phone:
        raise HTTPException(status_code=400, detail="Enter a valid WhatsApp number, e.g. 9876543210 or +91 98765 43210.")
    try:
        return await send_single_test_message(
            db=db,
            phone=phone,
            name=payload.name.strip(),
            template_kind=payload.template,
            fresh_start=payload.fresh_start,
        )
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/campaign-logs", dependencies=[Depends(require_admin)])
def api_campaign_logs(limit: int = 100, db: Session = Depends(get_db)) -> dict[str, Any]:
    logs = db.scalars(select(CampaignLog).order_by(CampaignLog.id.desc()).limit(min(limit, 500))).all()
    return {
        "logs": [
            {
                "id": l.id,
                "phone": l.phone,
                "segment": l.segment,
                "template_name": l.template_name,
                "status": l.status,
                "wa_message_id": l.wa_message_id,
                "error_message": l.error_message,
                "sent_at": l.sent_at.isoformat() if l.sent_at else "",
            }
            for l in logs
        ]
    }


# ---------- Leads CRM & Export ----------


@app.get("/api/leads", dependencies=[Depends(require_admin)])
def api_list_leads(
    segment: str = "",
    leadsstatus: str = "",
    stop: str = "",
    q: str = "",
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    stmt = select(Lead)
    if segment.strip():
        stmt = stmt.where(Lead.segment == segment.strip())
    if leadsstatus.strip():
        if leadsstatus.strip() == "__empty__":
            stmt = stmt.where(func.coalesce(Lead.leadsstatus, "") == "")
        else:
            stmt = stmt.where(Lead.leadsstatus == leadsstatus.strip())
    if stop.strip().lower() == "yes":
        stmt = stmt.where(func.lower(func.coalesce(Lead.stop, "")) == "yes")
    if q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(Lead.name.ilike(like), Lead.phone.ilike(like), Lead.city.ilike(like)))

    leads = db.scalars(stmt.order_by(Lead.updated_at.desc(), Lead.id.desc())).all()
    return {
        "leads": [
            {
                "id": l.id,
                **l.to_prd_dict(),
                "opening_sent": l.opening_sent,
                "disclosure_reminded": l.disclosure_reminded,
                "handoff_sent": l.handoff_sent,
                "day1_sent_at": l.day1_sent_at.isoformat() if l.day1_sent_at else None,
                "day2_nudge_sent_at": l.day2_nudge_sent_at.isoformat() if l.day2_nudge_sent_at else None,
                "updated_at": l.updated_at.isoformat() if l.updated_at else None,
            }
            for l in leads
        ]
    }


@app.patch("/api/leads/{lead_id}/status", dependencies=[Depends(require_admin)])
def api_update_lead_status(
    lead_id: int,
    payload: StatusUpdatePayload,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    if payload.leadsstatus not in VALID_LEAD_STATUSES:
        raise HTTPException(status_code=400, detail=f"Invalid leadsstatus. Must be one of {VALID_LEAD_STATUSES}")
    lead = db.get(Lead, lead_id)
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    lead.leadsstatus = payload.leadsstatus
    db.commit()
    return {"id": lead.id, "leadsstatus": lead.leadsstatus}


@app.get("/api/leads/export/xlsx", dependencies=[Depends(require_admin)])
def api_export_xlsx(segment: str = "", db: Session = Depends(get_db)):
    stmt = select(Lead)
    if segment.strip():
        stmt = stmt.where(Lead.segment == segment.strip())
    leads = db.scalars(stmt.order_by(Lead.id.asc())).all()
    data = export_leads_xlsx(leads)
    filename = f"hb_stress_free_retire_leads_{segment or 'all'}.xlsx"
    return StreamingResponse(
        iter([data]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/leads/export/csv", dependencies=[Depends(require_admin)])
def api_export_csv(segment: str = "", db: Session = Depends(get_db)):
    stmt = select(Lead)
    if segment.strip():
        stmt = stmt.where(Lead.segment == segment.strip())
    leads = db.scalars(stmt.order_by(Lead.id.asc())).all()
    data = export_leads_csv(leads)
    filename = f"hb_stress_free_retire_leads_{segment or 'all'}.csv"
    return StreamingResponse(
        iter([data]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ---------- Knowledge Base Viewer/Editor ----------


@app.get("/api/kb", dependencies=[Depends(require_admin)])
def api_get_kb(db: Session = Depends(get_db)) -> dict[str, str]:
    handoff = get_advisor_handoff_number(db)
    return load_kb_bundle(handoff_number=handoff)


@app.post("/api/kb/{kind}", dependencies=[Depends(require_admin)])
def api_save_kb(kind: str, payload: KBUpdatePayload) -> dict[str, str]:
    if kind not in {"niva_bupa", "training"}:
        raise HTTPException(status_code=400, detail="kind must be 'niva_bupa' or 'training'")
    if not payload.content.strip():
        raise HTTPException(status_code=400, detail="Content cannot be empty")
    path = save_kb_file(kind=kind, content=payload.content)
    return {"status": "saved", "file": Path(path).name}


# ---------- In-Browser WhatsApp AI Simulator (QA Testing without Meta Keys) ----------


@app.post("/api/simulator/chat", dependencies=[Depends(require_admin)])
def api_simulator_chat(payload: SimulatorMessagePayload, db: Session = Depends(get_db)) -> dict[str, Any]:
    phone = normalize_indian_phone(payload.phone) or payload.phone.strip()
    if not phone:
        raise HTTPException(status_code=400, detail="Valid phone number is required")

    result = process_inbound_message(
        db=db,
        raw_phone=phone,
        message_text=payload.message,
        profile_name=payload.name.strip() or "Rahul",
    )
    lead = db.query(Lead).filter_by(phone=result.get("phone", phone)).first()
    return {
        **result,
        "lead": lead.to_prd_dict() if lead else None,
        "flags": {
            "opening_sent": lead.opening_sent if lead else False,
            "disclosure_reminded": lead.disclosure_reminded if lead else False,
            "handoff_sent": lead.handoff_sent if lead else False,
        },
    }


@app.post("/api/simulator/reset", dependencies=[Depends(require_admin)])
def api_simulator_reset(payload: SimulatorResetPayload, db: Session = Depends(get_db)) -> dict[str, str]:
    phone = normalize_indian_phone(payload.phone) or payload.phone.strip()
    lead = db.query(Lead).filter_by(phone=phone).first()
    if lead:
        lead.leadsstatus = ""
        lead.stop = ""
        lead.coveredmembers = ""
        lead.memberages = ""
        lead.city = ""
        lead.existingdisease = ""
        lead.alcohol = ""
        lead.tobacco = ""
        lead.babyplan = ""
        lead.existingcover = ""
        lead.outsideindia = ""
        lead.chatlog = ""
        lead.chat_history_json = "[]"
        lead.opening_sent = False
        lead.disclosure_reminded = False
        lead.handoff_sent = False
        db.commit()
    return {"status": "reset", "phone": phone}
