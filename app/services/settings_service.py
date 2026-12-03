from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import AppSetting


SETTING_ADVISOR_HANDOFF_NUMBER = "advisor_handoff_number"
SETTING_DAILY_SEND_LIMIT = "daily_send_limit"


def get_setting_value(db: Session, key: str, default: str) -> str:
    row = db.get(AppSetting, key)
    if row and row.value.strip():
        return row.value.strip()
    return default


def set_setting_value(db: Session, key: str, value: str) -> None:
    row = db.get(AppSetting, key)
    if row is None:
        row = AppSetting(key=key, value=value.strip())
        db.add(row)
    else:
        row.value = value.strip()
    db.commit()


def get_advisor_handoff_number(db: Session) -> str:
    settings = get_settings()
    return get_setting_value(db, SETTING_ADVISOR_HANDOFF_NUMBER, settings.ADVISOR_HANDOFF_NUMBER)


def get_daily_send_limit(db: Session) -> int:
    settings = get_settings()
    raw = get_setting_value(db, SETTING_DAILY_SEND_LIMIT, str(settings.DAILY_SEND_LIMIT))
    try:
        val = int(raw)
    except ValueError:
        val = settings.DAILY_SEND_LIMIT
    return max(1, min(val, settings.MAX_META_DAILY_LIMIT))
