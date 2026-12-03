import csv
import io
import re
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Lead, PRD_EXPORT_COLUMNS


def normalize_indian_phone(raw: Any) -> str | None:
    """Normalize contact phone numbers to WhatsApp 91XXXXXXXXXX format."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    # Excel often stores large integer phone numbers as floats like "9876543210.0"
    if re.fullmatch(r"\d+\.0+", text):
        text = text.split(".", 1)[0]

    has_plus = text.startswith("+")
    digits = re.sub(r"\D", "", text)
    if not digits:
        return None

    # Handle 0091... international prefix
    if digits.startswith("0091") and len(digits) == 14:
        digits = digits[2:]
    elif digits.startswith("0") and len(digits) == 11 and digits[1] in "6789":
        digits = "91" + digits[1:]
    elif len(digits) == 10 and digits[0] in "6789":
        digits = "91" + digits

    # Standard Indian WhatsApp mobile number: 91 + 10 digits starting 6-9
    if len(digits) == 12 and digits.startswith("91") and digits[2] in "6789":
        return digits

    # Explicit non-Indian international E.164 (10-15 digits) only when '+' was provided
    if has_plus and 10 <= len(digits) <= 15 and not digits.startswith("0"):
        return digits

    return None


def _parse_segment_num(segment: str) -> int:
    match = re.fullmatch(r"batch_(\d+)", (segment or "").strip().lower())
    return int(match.group(1)) if match else 0


def _pick_columns(headers: list[str]) -> tuple[int, int]:
    lowered = [re.sub(r"[^a-z0-9]", "", (h or "").strip().lower()) for h in headers]

    name_idx = -1
    phone_idx = -1
    name_candidates = {"name", "firstname", "fullname", "contactname", "leadname", "customername"}
    phone_candidates = {"phone", "phonenumber", "mobile", "mobilenumber", "whatsapp", "whatsappnumber", "number", "contact"}

    for idx, col in enumerate(lowered):
        if name_idx == -1 and col in name_candidates:
            name_idx = idx
        if phone_idx == -1 and col in phone_candidates:
            phone_idx = idx

    if name_idx == -1:
        for idx, col in enumerate(lowered):
            if "name" in col:
                name_idx = idx
                break
    if phone_idx == -1:
        for idx, col in enumerate(lowered):
            if any(k in col for k in ("phone", "mobile", "whatsapp", "number")):
                phone_idx = idx
                break

    if name_idx == -1 or phone_idx == -1:
        raise ValueError(
            "Could not find required Name and Phone columns. "
            "Please include column headers like 'Name' and 'Phone'."
        )
    return name_idx, phone_idx


def _read_rows_from_bytes(file_bytes: bytes, filename: str) -> list[list[Any]]:
    lower_name = (filename or "").lower()
    if lower_name.endswith(".xlsx") or lower_name.endswith(".xlsm"):
        wb = load_workbook(filename=io.BytesIO(file_bytes), read_only=True, data_only=True)
        ws = wb.active
        rows = [list(r) for r in ws.iter_rows(values_only=True)]
        wb.close()
        return rows

    if lower_name.endswith(".csv"):
        decoded = file_bytes.decode("utf-8-sig", errors="replace")
        reader = csv.reader(io.StringIO(decoded))
        return [row for row in reader]

    raise ValueError("Unsupported file format. Please upload an .xlsx or .csv file.")


def _get_open_batch_state(db: Session, batch_size: int) -> tuple[int, int]:
    """Return (current_batch_num, remaining_slots_in_current_batch)."""
    rows = db.execute(
        select(
            Lead.segment,
            func.count(Lead.id).label("total"),
            func.count(Lead.day1_sent_at).label("sent_count"),
        )
        .where(Lead.segment.like("batch_%"))
        .group_by(Lead.segment)
    ).all()

    if not rows:
        return 1, batch_size

    parsed = [(_parse_segment_num(r.segment), r.total, r.sent_count) for r in rows]
    parsed.sort(key=lambda x: x[0])
    latest_num, latest_total, latest_sent = parsed[-1]
    if latest_num > 0 and latest_total < batch_size and latest_sent == 0:
        return latest_num, batch_size - latest_total
    return latest_num + 1, batch_size


def import_contacts_file(
    db: Session,
    file_bytes: bytes,
    filename: str,
    batch_size: int = 100,
) -> dict[str, Any]:
    raw_rows = _read_rows_from_bytes(file_bytes, filename)
    non_empty = [r for r in raw_rows if any(str(cell or "").strip() for cell in r)]
    if len(non_empty) < 2:
        raise ValueError("The uploaded file must include a header row and at least one contact row.")

    headers = [str(c or "") for c in non_empty[0]]
    name_idx, phone_idx = _pick_columns(headers)

    existing_phones = set(db.scalars(select(Lead.phone)).all())
    seen_in_file: set[str] = set()

    current_batch_num, remaining_in_batch = _get_open_batch_state(db, batch_size)
    batches_touched: set[str] = set()

    total_rows = 0
    added_count = 0
    invalid_count = 0
    duplicate_count = 0
    invalid_samples: list[str] = []

    for row in non_empty[1:]:
        total_rows += 1
        raw_name = row[name_idx] if name_idx < len(row) else ""
        raw_phone = row[phone_idx] if phone_idx < len(row) else ""

        clean_name = re.sub(r"\s+", " ", str(raw_name or "")).strip() or "Friend"
        clean_phone = normalize_indian_phone(raw_phone)
        if not clean_phone:
            invalid_count += 1
            if len(invalid_samples) < 10:
                invalid_samples.append(str(raw_phone or "(empty)"))
            continue

        if clean_phone in existing_phones or clean_phone in seen_in_file:
            duplicate_count += 1
            continue

        seen_in_file.add(clean_phone)
        if remaining_in_batch <= 0:
            current_batch_num += 1
            remaining_in_batch = batch_size

        segment = f"batch_{current_batch_num}"
        batches_touched.add(segment)
        remaining_in_batch -= 1

        lead = Lead(
            name=clean_name,
            phone=clean_phone,
            segment=segment,
            leadsstatus="",
            stop="",
        )
        db.add(lead)
        added_count += 1

    db.commit()
    return {
        "total_rows": total_rows,
        "added": added_count,
        "duplicates_skipped": duplicate_count,
        "invalid_skipped": invalid_count,
        "invalid_samples": invalid_samples,
        "batches_created_or_updated": sorted(batches_touched, key=_parse_segment_num),
    }


def export_leads_xlsx(leads: list[Lead]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "HB_Stress_Free_Retire_Leads"

    header_fill = PatternFill(start_color="0F4C81", end_color="0F4C81", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)

    ws.append(PRD_EXPORT_COLUMNS)
    for col_idx in range(1, len(PRD_EXPORT_COLUMNS) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")

    for lead in leads:
        row_data = lead.to_prd_dict()
        ws.append([row_data[col] for col in PRD_EXPORT_COLUMNS])

    for col_idx, col_name in enumerate(PRD_EXPORT_COLUMNS, start=1):
        col_letter = ws.cell(row=1, column=col_idx).column_letter
        if col_name == "chatlog":
            ws.column_dimensions[col_letter].width = 60
        elif col_name in {"coveredmembers", "memberages", "existingdisease", "existingcover"}:
            ws.column_dimensions[col_letter].width = 28
        else:
            ws.column_dimensions[col_letter].width = 18

    for row in ws.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = Alignment(vertical="top", wrap_text=(cell.column == len(PRD_EXPORT_COLUMNS)))

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def export_leads_csv(leads: list[Lead]) -> bytes:
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(PRD_EXPORT_COLUMNS)
    for lead in leads:
        row_data = lead.to_prd_dict()
        writer.writerow([row_data[col] for col in PRD_EXPORT_COLUMNS])
    return out.getvalue().encode("utf-8-sig")
