from datetime import datetime, timezone
from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


PRD_EXPORT_COLUMNS = [
    "name",
    "phone",
    "segment",
    "leadsstatus",
    "stop",
    "coveredmembers",
    "memberages",
    "city",
    "existingdisease",
    "alcohol",
    "tobacco",
    "babyplan",
    "existingcover",
    "outsideindia",
    "chatlog",
]

VALID_LEAD_STATUSES = [
    "",
    "Engaged",
    "Handed off",
    "Contacted",
    "Quoted",
    "Won",
    "Lost",
]


class Lead(Base):
    __tablename__ = "leads"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    # Exact 15 PRD CRM columns
    name: Mapped[str] = mapped_column(String(255), default="")
    phone: Mapped[str] = mapped_column(String(32), unique=True, index=True, nullable=False)
    segment: Mapped[str] = mapped_column(String(64), default="", index=True)
    leadsstatus: Mapped[str] = mapped_column(String(64), default="", index=True)
    stop: Mapped[str] = mapped_column(String(16), default="", index=True)
    coveredmembers: Mapped[str] = mapped_column(String(500), default="")
    memberages: Mapped[str] = mapped_column(String(500), default="")
    city: Mapped[str] = mapped_column(String(255), default="")
    existingdisease: Mapped[str] = mapped_column(String(500), default="")
    alcohol: Mapped[str] = mapped_column(String(255), default="")
    tobacco: Mapped[str] = mapped_column(String(255), default="")
    babyplan: Mapped[str] = mapped_column(String(255), default="")
    existingcover: Mapped[str] = mapped_column(String(500), default="")
    outsideindia: Mapped[str] = mapped_column(String(255), default="")
    chatlog: Mapped[str] = mapped_column(Text, default="")

    # Internal conversation & campaign tracking
    chat_history_json: Mapped[str] = mapped_column(Text, default="[]")
    opening_sent: Mapped[bool] = mapped_column(Boolean, default=False)
    disclosure_reminded: Mapped[bool] = mapped_column(Boolean, default=False)
    handoff_sent: Mapped[bool] = mapped_column(Boolean, default=False)
    day1_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    day2_nudge_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    def to_prd_dict(self) -> dict[str, str]:
        return {col: getattr(self, col) or "" for col in PRD_EXPORT_COLUMNS}


class CampaignLog(Base):
    __tablename__ = "campaign_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    lead_id: Mapped[int | None] = mapped_column(ForeignKey("leads.id", ondelete="SET NULL"), nullable=True)
    phone: Mapped[str] = mapped_column(String(32), index=True)
    segment: Mapped[str] = mapped_column(String(64), default="", index=True)
    template_name: Mapped[str] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(32), default="sent")
    wa_message_id: Mapped[str] = mapped_column(String(255), default="")
    error_message: Mapped[str] = mapped_column(Text, default="")
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class ProcessedMessage(Base):
    __tablename__ = "processed_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    wa_message_id: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    phone: Mapped[str] = mapped_column(String(32), default="")
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AppSetting(Base):
    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
