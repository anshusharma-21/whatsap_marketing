import asyncio
import csv
import hashlib
import hmac
import io
import json
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import get_settings
from app.database import Base, get_db
from app.main import app
from app.models import Lead, PRD_EXPORT_COLUMNS
from app.services.ai_assistant import (
    AssistantTurnOutput,
    ExtractedLeadFields,
    OPT_OUT_TEXT,
    process_inbound_message,
)
from app.services.campaign_service import send_day1_batch, send_day2_nudge_batch
from app.services.contacts import export_leads_csv, export_leads_xlsx, import_contacts_file, normalize_indian_phone
from app.services.kb_loader import load_kb_bundle
from app.services.whatsapp import TEMPLATE_DEFINITIONS, parse_webhook_messages


@pytest.fixture(autouse=True)
def isolate_env_settings(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "ADVISOR_HANDOFF_NUMBER", "[Advisor Hand-Off Number]")
    monkeypatch.setattr(settings, "WHATSAPP_BUSINESS_PHONE", "")


@pytest.fixture()
def db_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=engine)


@pytest.fixture()
def client(db_session, monkeypatch):
    def override_get_db():
        try:
            yield db_session
        finally:
            pass

    app.dependency_overrides[get_db] = override_get_db
    monkeypatch.setattr("app.main.SessionLocal", lambda: db_session)
    # Prevent closing shared in-memory fixture session inside background tasks
    monkeypatch.setattr(db_session, "close", lambda: None)
    with TestClient(app) as tc:
        yield tc
    app.dependency_overrides.clear()


def _make_xlsx_bytes(rows: list[list[object]]) -> bytes:
    wb = Workbook()
    ws = wb.active
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


class ScriptedMockModels:
    def __init__(self, handler):
        self._handler = handler
        self.calls: list[dict] = []

    def generate_content(self, model: str, contents: str, config):
        self.calls.append(
            {
                "model": model,
                "contents": contents,
                "system_instruction": config.system_instruction,
            }
        )
        output: AssistantTurnOutput = self._handler(contents, config.system_instruction, len(self.calls))
        return SimpleNamespace(text=output.model_dump_json())


class ScriptedMockLLM:
    def __init__(self, handler):
        self.models = ScriptedMockModels(handler)


def test_kb_has_no_leaked_phone_numbers_and_no_plan_suggestion_conflict():
    bundle = load_kb_bundle(handoff_number="[Advisor Hand-Off Number]")
    assert bundle["niva_bupa_exists"] == "True"
    assert bundle["training_exists"] == "True"
    combined = bundle["niva_bupa_kb"] + "\n" + bundle["training_kb"]
    assert not re.search(r"\+?91[\s\-]?[6-9]\d{4}[\s\-]?\d{5}", combined)
    assert "WHICH PLAN TO SUGGEST" not in combined
    assert "ReAssure 3.0" in combined
    assert "Section 80D" in combined
    assert "[Advisor Hand-Off Number]" in combined


def test_pronoun_detection_single_vs_multiple_people():
    from app.services.ai_assistant import _detect_pronoun_mode

    assert "SINGLE_PERSON" in _detect_pronoun_mode("Self")
    assert "SINGLE_PERSON" in _detect_pronoun_mode("My mother")
    assert "SINGLE_PERSON" in _detect_pronoun_mode("Just my son")
    assert "MULTIPLE_PEOPLE" in _detect_pronoun_mode("Self and spouse")
    assert "MULTIPLE_PEOPLE" in _detect_pronoun_mode("Parents")
    assert "MULTIPLE_PEOPLE" in _detect_pronoun_mode("Me, wife, 2 kids")


def test_phone_normalization_and_100_contact_batching(db_session):
    assert normalize_indian_phone("9876543210") == "919876543210"
    assert normalize_indian_phone("+91 98201-11223") == "919820111223"
    assert normalize_indian_phone("09911223344") == "919911223344"
    assert normalize_indian_phone("9876543210.0") == "919876543210"
    assert normalize_indian_phone("12345") is None

    rows = [["Name", "Phone"]]
    for i in range(205):
        rows.append([f"User {i}", f"98{i:08d}"])
    # Add duplicate and invalid rows
    rows.append(["Duplicate User", "9800000001"])
    rows.append(["Bad Number", "12345"])

    res = import_contacts_file(
        db=db_session,
        file_bytes=_make_xlsx_bytes(rows),
        filename="contacts.xlsx",
        batch_size=100,
    )
    assert res["added"] == 205
    assert res["duplicates_skipped"] == 1
    assert res["invalid_skipped"] == 1
    assert res["batches_created_or_updated"] == ["batch_1", "batch_2", "batch_3"]

    assert db_session.query(Lead).filter_by(segment="batch_1").count() == 100
    assert db_session.query(Lead).filter_by(segment="batch_2").count() == 100
    assert db_session.query(Lead).filter_by(segment="batch_3").count() == 5


def test_campaign_day1_and_day2_nudge_filters_and_all_contacts_blocked(db_session):
    leads = [
        Lead(name="Rahul", phone="919811111111", segment="batch_1", leadsstatus="", stop=""),
        Lead(name="Priya", phone="919822222222", segment="batch_1", leadsstatus="Engaged", stop=""),
        Lead(name="Amit", phone="919833333333", segment="batch_1", leadsstatus="", stop="yes"),
        Lead(name="Sneha", phone="919844444444", segment="batch_2", leadsstatus="", stop=""),
    ]
    db_session.add_all(leads)
    db_session.commit()

    # Never send to "All Contacts"
    with pytest.raises(ValueError, match="All Contacts"):
        asyncio.run(send_day1_batch(db=db_session, segment="all", dry_run=True))

    # Day 1 dry run on batch_1 excludes stop="yes"
    day1_res = asyncio.run(send_day1_batch(db=db_session, segment="batch_1", dry_run=True))
    assert day1_res["eligible_found"] == 2
    assert day1_res["processed"] == 2

    # Simulate Day 1 was sent yesterday for Rahul & Priya
    yesterday = datetime.now(timezone.utc) - timedelta(hours=25)
    for l in leads[:2]:
        l.day1_sent_at = yesterday
    db_session.commit()

    # Day 2 Nudge targets strictly non-responders (leadsstatus == "" and stop == "")
    nudge_res = asyncio.run(send_day2_nudge_batch(db=db_session, segment="batch_1", dry_run=True))
    assert nudge_res["eligible_found"] == 1  # Only Rahul (Priya engaged, Amit stopped, Sneha batch_2)
    assert nudge_res["processed"] == 1

    # Verify template definitions are text-only with expected footers & buttons
    assert TEMPLATE_DEFINITIONS["health_unlimited_v1"]["buttons"] == ["YES", "Stop"]
    assert TEMPLATE_DEFINITIONS["health_unlimited_nudge_v1"]["buttons"] == ["INTERESTED", "Stop"]
    assert TEMPLATE_DEFINITIONS["health_unlimited_v1"]["footer"] == "Reply STOP to unsubscribe"


def test_stop_opt_out_and_silent_ignore(db_session):
    lead = Lead(name="Amit", phone="919833333333", segment="batch_1", leadsstatus="", stop="")
    db_session.add(lead)
    db_session.commit()

    called = {"llm_invoked": False}

    def fail_if_called(*args):
        called["llm_invoked"] = True
        raise AssertionError("LLM must NOT be called on STOP")

    mock_llm = ScriptedMockLLM(fail_if_called)

    # User taps "Stop" or sends "STOP"
    res1 = process_inbound_message(db_session, "919833333333", "Stop", llm_client=mock_llm)
    assert res1["status"] == "opted_out"
    assert res1["reply_text"] == OPT_OUT_TEXT
    assert called["llm_invoked"] is False

    db_session.refresh(lead)
    assert lead.stop == "yes"

    # Subsequent message from opted-out user -> exit silently
    res2 = process_inbound_message(db_session, "919833333333", "Hi again", llm_client=mock_llm)
    assert res2["status"] == "ignored_opted_out"
    assert res2["reply_text"] == ""
    assert called["llm_invoked"] is False


def test_15_turn_qualification_flow_pronouns_disclosure_and_handoff(db_session):
    lead = Lead(name="Rahul Sharma", phone="919811111111", segment="batch_1", leadsstatus="", stop="")
    db_session.add(lead)
    db_session.commit()

    observed_states: list[dict] = []

    def scripted_handler(contents: str, system_instruction: str, call_idx: int) -> AssistantTurnOutput:
        assert "NEVER recommend, rank, or choose a plan" in system_instruction
        assert not re.search(r"\+?91[\s\-]?[6-9]\d{4}[\s\-]?\d{5}", system_instruction)
        state_json = contents.split("CURRENT LEAD STATE (JSON):\n", 1)[1].split("\n\nRECENT CONVERSATION", 1)[0]
        state = json.loads(state_json)
        observed_states.append(state)

        latest = contents.split("LATEST PROSPECT MESSAGE:\n", 1)[1].split("\n\nRespond with JSON", 1)[0].strip()

        if call_idx == 1:  # YES -> Opening
            return AssistantTurnOutput(
                opening_delivered_now=True,
                reply_text="Hi Rahul! Unlimited Sum Insured & AYUSH covered. May I ask a few quick questions?",
            )
        if call_idx == 2:  # Ok -> Q1
            return AssistantTurnOutput(reply_text="Who should be covered (you, spouse, children, parents)?")
        if call_idx == 3:  # Self and wife -> Q2 (must see MULTIPLE_PEOPLE)
            return AssistantTurnOutput(
                extracted_fields=ExtractedLeadFields(coveredmembers="Self and spouse"),
                reply_text="Could you share the date of birth or age of both of you?",
            )
        if call_idx == 4:  # Mid-flow FAQ interruption!
            return AssistantTurnOutput(
                reply_text="Initial waiting period is 30 days (accidents Day 1). Could you share the age or DOB of each person?"
            )
        if call_idx == 5:  # 34 and 31 -> Q3
            return AssistantTurnOutput(
                extracted_fields=ExtractedLeadFields(memberages="34, 31"),
                reply_text="Which city do you live in?",
            )
        if call_idx == 6:  # Pune -> Q4
            return AssistantTurnOutput(
                extracted_fields=ExtractedLeadFields(city="Pune"),
                reply_text="Does anyone have any existing health condition (e.g., diabetes, BP, thyroid)?",
            )
        if call_idx == 7:  # Diabetes -> Disclosure reminder + Q5
            return AssistantTurnOutput(
                extracted_fields=ExtractedLeadFields(existingdisease="Diabetes"),
                disclosure_reminder_included_now=True,
                reply_text="Please disclose every existing condition honestly – non-disclosure can lead to claim rejection. Does anyone consume alcohol?",
            )
        if call_idx == 8:  # No -> Q6
            return AssistantTurnOutput(
                extracted_fields=ExtractedLeadFields(alcohol="No"),
                reply_text="Does anyone use tobacco (smoking or chewing)?",
            )
        if call_idx == 9:  # No -> Q7
            return AssistantTurnOutput(
                extracted_fields=ExtractedLeadFields(tobacco="No"),
                reply_text="Are you planning a baby in the next 2–3 years?",
            )
        if call_idx == 10:  # Mid-flow ReAssure 2.0 escalation check!
            return AssistantTurnOutput(
                escalation_triggered=True,
                reply_text="Sachin will advise on ReAssure 2.0 personally. Are you planning a baby in the next 2–3 years?",
            )
        if call_idx == 11:  # No -> Q8
            return AssistantTurnOutput(
                extracted_fields=ExtractedLeadFields(babyplan="No"),
                reply_text="Do you have any existing health cover (including employer cover), and how much?",
            )
        if call_idx == 12:  # 5L employer -> Q9
            return AssistantTurnOutput(
                extracted_fields=ExtractedLeadFields(existingcover="Employer 5 Lakh"),
                reply_text="Does anyone need treatment cover outside India?",
            )
        if call_idx == 13:  # No -> Step 3 Summary & Hand-off
            return AssistantTurnOutput(
                extracted_fields=ExtractedLeadFields(outsideindia="No"),
                handoff_completed_now=True,
                reply_text=(
                    "Here is your summary:\n• Members: Self & spouse\n• Ages: 34, 31\n• City: Pune\n"
                    "Sachin will personally review your details and reach out with the most suitable options and your exact quote. "
                    "Sachin is offering a 5% discount – he will confirm how it applies to your plan. You can also call him at [Advisor Hand-Off Number]."
                ),
            )
        # Turns 14, 15, 16: Post-handoff Q&A + vendor-name sanitization test
        return AssistantTurnOutput(
            reply_text="Yes, 0% GST applies on individual and family-floater health policies from 22 Sep 2025 per Niva Bupa's site. Gemini"
        )

    mock_llm = ScriptedMockLLM(scripted_handler)
    turns = [
        "YES",
        "Sure, go ahead",
        "Self and wife",
        "Wait, what is the initial waiting period?",
        "34 and 31",
        "Pune",
        "I have mild diabetes",
        "No",
        "No",
        "What about ReAssure 2.0?",
        "No",
        "Yes, 5 lakh from my employer",
        "No",
        "Is GST applicable?",
        "Thanks!",
        "Bye",
    ]
    assert len(turns) >= 15

    last_res = None
    for msg in turns:
        last_res = process_inbound_message(db_session, "919811111111", msg, llm_client=mock_llm)

    db_session.refresh(lead)
    assert lead.leadsstatus == "Handed off"
    assert lead.opening_sent is True
    assert lead.disclosure_reminded is True
    assert lead.handoff_sent is True
    assert lead.coveredmembers == "Self and spouse"
    assert lead.memberages == "34, 31"
    assert lead.city == "Pune"
    assert lead.existingdisease == "Diabetes"
    assert lead.alcohol == "No"
    assert lead.tobacco == "No"
    assert lead.babyplan == "No"
    assert lead.existingcover == "Employer 5 Lakh"
    assert lead.outsideindia == "No"
    assert "[Advisor Hand-Off Number]" in lead.chatlog
    assert not re.search(r"\+?91[\s\-]?[6-9]\d{4}[\s\-]?\d{5}", lead.chatlog)
    # Verify pronoun mode became MULTIPLE_PEOPLE after Q1
    assert "MULTIPLE_PEOPLE" in observed_states[3]["pronoun_mode"]
    # Verify vendor name "Gemini" was sanitized out
    assert "Gemini" not in last_res["reply_text"]


def test_llm_error_fallback_exact_message(db_session):
    lead = Lead(name="Priya", phone="919822222222", segment="batch_1", leadsstatus="", stop="")
    db_session.add(lead)
    db_session.commit()

    def broken_handler(*args):
        raise TimeoutError("LLM timeout")

    res = process_inbound_message(db_session, "919822222222", "YES", llm_client=ScriptedMockLLM(broken_handler))
    assert res["status"] == "llm_fallback_error"
    assert (
        res["reply_text"]
        == "That's a good question – I don't want to give you a wrong detail. I'll check with Sachin and get back to you. You can also reach him at [Advisor Hand-Off Number]."
    )


def test_meta_webhook_verification_signature_and_button_parsing(client, db_session, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "WHATSAPP_APP_SECRET", "test_secret_key")

    # GET verification
    resp_ok = client.get(
        "/webhook",
        params={"hub.mode": "subscribe", "hub.verify_token": settings.WHATSAPP_VERIFY_TOKEN, "hub.challenge": "12345"},
    )
    assert resp_ok.status_code == 200
    assert resp_ok.text == "12345"

    resp_bad = client.get(
        "/webhook",
        params={"hub.mode": "subscribe", "hub.verify_token": "wrong", "hub.challenge": "12345"},
    )
    assert resp_bad.status_code == 403

    # POST button quick reply payload ("Stop")
    webhook_payload = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "contacts": [{"wa_id": "919855555555", "profile": {"name": "Kiran"}}],
                            "messages": [
                                {
                                    "from": "919855555555",
                                    "id": "wamid.unique_1",
                                    "type": "button",
                                    "button": {"payload": "Stop", "text": "Stop"},
                                }
                            ],
                        }
                    }
                ]
            }
        ]
    }
    parsed = parse_webhook_messages(webhook_payload)
    assert len(parsed) == 1 and parsed[0]["text"] == "Stop"

    raw_bytes = json.dumps(webhook_payload).encode("utf-8")
    sig = "sha256=" + hmac.new(b"test_secret_key", raw_bytes, hashlib.sha256).hexdigest()

    bad_sig_resp = client.post("/webhook", content=raw_bytes, headers={"X-Hub-Signature-256": "sha256=bad"})
    assert bad_sig_resp.status_code == 403

    ok_resp = client.post("/webhook", content=raw_bytes, headers={"X-Hub-Signature-256": sig})
    assert ok_resp.status_code == 200
    assert ok_resp.json()["messages_queued"] == 1

    # Duplicate delivery with same wamid should not duplicate chatlog entries
    dup_resp = client.post("/webhook", content=raw_bytes, headers={"X-Hub-Signature-256": sig})
    assert dup_resp.status_code == 200

    lead = db_session.query(Lead).filter_by(phone="919855555555").first()
    assert lead is not None
    assert lead.stop == "yes"
    assert lead.chatlog.count(OPT_OUT_TEXT) == 1


def test_crm_excel_and_csv_export_exact_15_columns_and_auth(client, db_session):
    lead = Lead(
        name="Sneha",
        phone="919866666666",
        segment="batch_1",
        leadsstatus="Handed off",
        stop="",
        coveredmembers="Self",
        memberages="29",
        city="Bengaluru",
        existingdisease="None",
        alcohol="No",
        tobacco="No",
        babyplan="No",
        existingcover="None",
        outsideindia="No",
        chatlog="[2026-12-03] Prospect: YES",
    )
    db_session.add(lead)
    db_session.commit()

    # Protected route rejects unauthenticated access
    assert client.get("/api/leads").status_code == 401

    # Login
    login = client.post("/api/auth/login", json={"password": get_settings().ADMIN_PASSWORD})
    assert login.status_code == 200

    xlsx_resp = client.get("/api/leads/export/xlsx")
    assert xlsx_resp.status_code == 200
    wb = load_workbook(io.BytesIO(xlsx_resp.content))
    ws = wb.active
    headers = [cell.value for cell in ws[1]]
    assert headers == PRD_EXPORT_COLUMNS
    assert ws.cell(row=2, column=1).value == "Sneha"
    assert ws.cell(row=2, column=8).value == "Bengaluru"

    csv_resp = client.get("/api/leads/export/csv")
    assert csv_resp.status_code == 200
    reader = list(csv.reader(io.StringIO(csv_resp.content.decode("utf-8-sig"))))
    assert reader[0] == PRD_EXPORT_COLUMNS
    assert reader[1][0] == "Sneha"


def test_dashboard_html_upload_overview_and_simulator_routes(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "GEMINI_API_KEY", "")
    # Health and HTML UI render cleanly
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"

    home = client.get("/")
    assert home.status_code == 200
    assert "HB Stress Free Retire" in home.text

    # Login and verify overview + CSV upload + simulator fallback + settings
    assert client.post("/api/auth/login", json={"password": get_settings().ADMIN_PASSWORD}).status_code == 200

    overview = client.get("/api/overview")
    assert overview.status_code == 200
    assert overview.json()["readiness"]["handoff_number"] == "[Advisor Hand-Off Number]"

    csv_bytes = b"Name,Phone\nTest Lead,9876543210\n"
    upload = client.post(
        "/api/contacts/upload",
        files={"file": ("contacts.csv", csv_bytes, "text/csv")},
    )
    assert upload.status_code == 200
    assert upload.json()["added"] == 1
    assert upload.json()["batches_created_or_updated"] == ["batch_1"]

    sim = client.post(
        "/api/simulator/chat",
        json={"phone": "919876543210", "name": "Test", "message": "YES"},
    )
    assert sim.status_code == 200
    assert "[Advisor Hand-Off Number]" in sim.json()["reply_text"]


def test_automationlabs_challange_webhook_and_flat_incoming_parsing(client, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "WHATSAPP_BUSINESS_PHONE", "919187866084")

    # AutomationLabs webhook verification uses ?challange=...
    ch = client.get("/webhook", params={"challange": "verify_998877"})
    assert ch.status_code == 200
    assert ch.text == "verify_998877"

    # Flat incoming event payload parses cleanly
    incoming = {
        "event": "incoming",
        "from": "919876500001",
        "name": "Anshu",
        "id": "wamid.flat_1",
        "type": "text",
        "text": {"body": "YES"},
    }
    parsed = parse_webhook_messages(incoming)
    assert len(parsed) == 1
    assert parsed[0]["from"] == "919876500001"
    assert parsed[0]["text"] == "YES"

    # Outgoing / status events and self-echo must be ignored
    assert parse_webhook_messages({"event": "outgoing", "from": "919876500001", "text": {"body": "Hi"}}) == []
    assert parse_webhook_messages({"event": "delivered", "from": "919876500001", "text": {"body": "Hi"}}) == []
    assert parse_webhook_messages({"event": "incoming", "from": "919187866084", "text": {"body": "Hi"}}) == []


def test_whatsapp_live_status_and_redesigned_overview_metrics(client, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "WHATSAPP_ACCESS_TOKEN", "")

    assert client.get("/api/whatsapp/live-status").status_code == 401
    assert client.post("/api/auth/login", json={"password": settings.ADMIN_PASSWORD}).status_code == 200

    live = client.get("/api/whatsapp/live-status")
    assert live.status_code == 200
    body = live.json()
    assert body["configured"] is False
    assert body["phone"]["status"] == "UNCONFIGURED"
    assert "health_unlimited_v1" in body["templates"]
    assert "health_unlimited_nudge_v1" in body["templates"]

    overview = client.get("/api/overview")
    assert overview.status_code == 200
    ov = overview.json()
    assert "day1_sent_count" in ov["metrics"]
    assert "recent_activity" in ov


def test_single_number_live_test_send(client, db_session, monkeypatch):
    sent_calls = []

    async def fake_send(phone, template_name, first_name, dry_run=False):
        sent_calls.append((phone, template_name, first_name, dry_run))
        return {"status": "sent", "wa_message_id": "wamid.TEST123"}

    monkeypatch.setattr("app.services.campaign_service.send_template_message", fake_send)
    settings = get_settings()

    # Auth required
    assert client.post("/api/campaigns/send-test", json={"phone": "9876500099"}).status_code == 401
    assert client.post("/api/auth/login", json={"password": settings.ADMIN_PASSWORD}).status_code == 200

    # Invalid number rejected
    bad = client.post("/api/campaigns/send-test", json={"phone": "12345"})
    assert bad.status_code == 400

    # New number: created in 'test' batch, live (non-dry-run) Day 1 template sent and logged
    res = client.post("/api/campaigns/send-test", json={"phone": "98765 00099", "name": "Anshu Test", "template": "day1"})
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True and body["phone"] == "919876500099" and body["segment"] == "test"
    assert body["new_contact"] is True
    assert sent_calls[-1] == ("919876500099", "health_unlimited_v1", "Anshu", False)
    lead = db_session.query(Lead).filter_by(phone="919876500099").one()
    assert lead.day1_sent_at is not None
    logs = client.get("/api/campaign-logs").json()["logs"]
    assert logs[0]["status"] == "sent" and logs[0]["wa_message_id"] == "wamid.TEST123"

    # STOP number refused unless 'fresh start' clears it
    lead.stop = "Yes"
    lead.chatlog = "old chat"
    db_session.commit()
    refused = client.post("/api/campaigns/send-test", json={"phone": "919876500099", "template": "day2", "fresh_start": False})
    assert refused.status_code == 400 and "STOP" in refused.json()["detail"]
    ok2 = client.post("/api/campaigns/send-test", json={"phone": "919876500099", "template": "day2", "fresh_start": True})
    assert ok2.status_code == 200 and ok2.json()["template"] == "health_unlimited_nudge_v1"
    db_session.refresh(lead)
    assert lead.stop == "" and lead.chatlog == "" and lead.day2_nudge_sent_at is not None

    # API failure is reported (not crashed) and logged as failed
    async def failing_send(phone, template_name, first_name, dry_run=False):
        raise RuntimeError("WhatsApp API error (402): insufficient balance")

    monkeypatch.setattr("app.services.campaign_service.send_template_message", failing_send)
    failed = client.post("/api/campaigns/send-test", json={"phone": "919876500098"})
    assert failed.status_code == 200 and failed.json()["ok"] is False
    assert "insufficient balance" in failed.json()["error"]
    assert client.get("/api/campaign-logs").json()["logs"][0]["status"] == "failed"
