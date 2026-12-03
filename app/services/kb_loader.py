import re
from pathlib import Path
from app.config import get_settings

NIVA_BUPA_KB_FILENAME = "niva_bupa_knowledge_base_v1_1.md"
TRAINING_KB_FILENAME = "HB_Stress_Free_Retire_Health_Insurance_AI_WhatsApp_Training.md"

_HARDCODED_NUMBER_PATTERN = re.compile(r"\+?91[\s\-]?[6-9]\d{4}[\s\-]?\d{5}")


def sanitize_kb_text(text: str) -> str:
    """Ensure unapproved phone numbers never leak from uploaded KB markdown."""
    return _HARDCODED_NUMBER_PATTERN.sub("[Advisor Hand-Off Number]", text or "")


def get_kb_paths() -> tuple[Path, Path]:
    kb_dir = Path(get_settings().KB_DIR)
    return kb_dir / NIVA_BUPA_KB_FILENAME, kb_dir / TRAINING_KB_FILENAME


def load_kb_bundle(handoff_number: str = "[Advisor Hand-Off Number]") -> dict[str, str]:
    niva_path, training_path = get_kb_paths()
    niva_text = niva_path.read_text(encoding="utf-8") if niva_path.exists() else ""
    training_text = training_path.read_text(encoding="utf-8") if training_path.exists() else ""

    niva_text = sanitize_kb_text(niva_text).replace("[Advisor Hand-Off Number]", handoff_number)
    training_text = sanitize_kb_text(training_text).replace("[Advisor Hand-Off Number]", handoff_number)

    return {
        "niva_bupa_kb": niva_text,
        "training_kb": training_text,
        "niva_bupa_exists": str(niva_path.exists()),
        "training_exists": str(training_path.exists()),
    }


def save_kb_file(kind: str, content: str) -> Path:
    niva_path, training_path = get_kb_paths()
    niva_path.parent.mkdir(parents=True, exist_ok=True)
    target = niva_path if kind == "niva_bupa" else training_path
    cleaned = sanitize_kb_text(content)
    target.write_text(cleaned, encoding="utf-8")
    return target
