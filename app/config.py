from functools import lru_cache
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    APP_ENV: str = "development"
    PORT: int = 8000
    ADMIN_PASSWORD: str = "changeme_admin_123"
    SESSION_SECRET: str = "hb_stress_free_retire_dev_secret_change_in_prod"

    DATABASE_URL: str = ""

    GEMINI_API_KEY: str = ""
    GEMINI_MODEL: str = "gemini-3.5-flash-lite"
    GEMINI_FALLBACK_MODEL: str = "gemini-3-flash-preview"
    LLM_TIMEOUT_SECONDS: int = 35

    ADVISOR_HANDOFF_NUMBER: str = "[Advisor Hand-Off Number]"
    ADVISOR_NAME: str = "Sachin Pereira"
    BUSINESS_NAME: str = "HB Stress Free Retire"
    IRDAI_REG: str = "MBHMAN01187319"

    WHATSAPP_API_BASE_URL: str = "https://graph.facebook.com"
    WHATSAPP_API_VERSION: str = "v21.0"
    WHATSAPP_PHONE_NUMBER_ID: str = ""
    WHATSAPP_WABA_ID: str = ""
    WHATSAPP_ACCESS_TOKEN: str = ""
    WHATSAPP_APP_SECRET: str = ""
    WHATSAPP_VERIFY_TOKEN: str = "hb_stress_free_retire_verify_2026"
    WHATSAPP_BUSINESS_PHONE: str = ""
    # Active campaign templates. Switch to health_unlimited_v2 / health_unlimited_nudge_v2 after Meta approves them.
    TEMPLATE_DAY1_NAME: str = "health_unlimited_v1"
    TEMPLATE_DAY2_NAME: str = "health_unlimited_nudge_v1"

    DAILY_SEND_LIMIT: int = 100
    MAX_META_DAILY_LIMIT: int = 250
    BATCH_SIZE: int = 100

    KB_DIR: str = str(BASE_DIR / "knowledge_base")

    @property
    def normalized_database_url(self) -> str:
        raw = (self.DATABASE_URL or "").strip()
        if not raw:
            db_path = (BASE_DIR / "hb_retire.db").as_posix()
            return f"sqlite:///{db_path}"
        if raw.startswith("postgres://"):
            return "postgresql+psycopg://" + raw[len("postgres://") :]
        if raw.startswith("postgresql://") and "+psycopg" not in raw:
            return "postgresql+psycopg://" + raw[len("postgresql://") :]
        return raw


@lru_cache
def get_settings() -> Settings:
    return Settings()
