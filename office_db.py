import zipfile
import base64
import hashlib
import json
import math
import os
import re
import secrets
import time
import uuid
from datetime import date, datetime, timezone
from io import BytesIO
from urllib.parse import quote

from flask import (
    Blueprint,
    Response,
    current_app,
    jsonify,
    render_template,
    request,
    session,
)
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlalchemy import func, inspect, or_, text
from werkzeug.security import check_password_hash, generate_password_hash

office_db_bp = Blueprint("office_db", __name__, url_prefix="/admin/database")

SESSION_LIFETIME_MS = 12 * 60 * 60 * 1000
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
USER_ROLES = {"Admin", "Editor", "View only", "P2P Admin", "Tour Coordinator", "Driver"}
PAYMENT_TYPES = {
    "Membership Fee",
    "Franchise Processing Fee",
    "Other Payment",
}
IMPORT_PAYMENT_TYPES = PAYMENT_TYPES | {"Monthly Dues"}
VALID_MEMBER_STATUSES = {"Active", "Inactive", "Pending"}
VALID_PA_CPC_STATUSES = {"Yes", "No", "Pending", "Not recorded"}

MEMBER_FIELDS = [
    "member_code",
    "full_name",
    "address",
    "id_number",
    "driver_license_number",
    "unit_name",
    "vehicle_make",
    "vehicle_model",
    "vehicle_year",
    "plate_number",
    "mv_file_number",
    "motor_number",
    "chassis_number",
    "franchise_case_number",
    "batch_number",
    "franchise_start_date",
    "monthly_dues_amount",
    "due_day",
    "status",
    "moa_status",
    "lease_status",
    "pa_status",
    "cpc_status",
    "pami_status",
    "original_or_cr",
    "facebook_name",
    "terms",
    "notes",
]
TEXT_MEMBER_FIELDS = [
    f for f in MEMBER_FIELDS if f not in ("monthly_dues_amount", "due_day")
]

IMPORT_MEMBER_COLUMNS = {
    "Member Code": "member_code",
    "Full Name": "full_name",
    "Address": "address",
    "ID Number": "id_number",
    "Driver License Number": "driver_license_number",
    "Unit Name": "unit_name",
    "Vehicle Make": "vehicle_make",
    "Vehicle Model": "vehicle_model",
    "Vehicle Year": "vehicle_year",
    "Plate Number": "plate_number",
    "MV File Number": "mv_file_number",
    "Motor Number": "motor_number",
    "Chassis Number": "chassis_number",
    "Franchise Application Case Number": "franchise_case_number",
    "Batch Number": "batch_number",
    "Franchise Start Date": "franchise_start_date",
    "Monthly Dues Amount": "monthly_dues_amount",
    "Due Day (1-28)": "due_day",
    "Member Status": "status",
    "MOA Status": "moa_status",
    "Lease Status": "lease_status",
    "PA Status": "pa_status",
    "CPC Status": "cpc_status",
    "PAMI Status": "pami_status",
    "Original OR/CR": "original_or_cr",
    "Facebook Name": "facebook_name",
    "Terms": "terms",
    "Notes": "notes",
}

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
PERIOD_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
USERNAME_RE = re.compile(r"^[a-zA-Z0-9._-]{3,50}$")
BASE64_RE = re.compile(r"^[A-Za-z0-9+/]*={0,2}$")
UUID_RE = re.compile(r"^[0-9a-fA-F-]+$")
JPEG_EXTENSIONS = {".jpg", ".jpeg", ".jfif", ".jpe"}
ALLOWED_DOC_EXTENSIONS = {".pdf", ".png"} | JPEG_EXTENSIONS


def _doc_mime_from_ext(ext):
    if ext == ".pdf":
        return "application/pdf"
    if ext == ".png":
        return "image/png"
    return "image/jpeg"


EA_MEMBER_CODE_RE = re.compile(r"^EA(\d+)$", re.IGNORECASE)
YEAR_ID_NUMBER_RE = re.compile(r"^2023-(\d+)$")
BATCH_NUM_RE = re.compile(r"batch\s*(\d+)", re.IGNORECASE)

_db = None
_models = {}
_portal_member_model = None
_login_attempts = {}

MEMBER_PASSWORD_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
MEMBER_PASSWORD_HASH_METHOD = "pbkdf2:sha256:20000"


def generate_short_member_password(length=6, exclude=None):
    """Return a short, easy-to-type random password (no confusing 0/O/1/I/L)."""
    exclude = exclude or set()
    for _ in range(100):
        pw = "".join(secrets.choice(MEMBER_PASSWORD_ALPHABET) for _ in range(length))
        if pw not in exclude:
            return pw
    return "".join(secrets.choice(MEMBER_PASSWORD_ALPHABET) for _ in range(length + 2))


def ensure_unique_member_passwords(force_all=False):
    """Upgrade default/un-changed portal accounts to a unique 6-char temporary password.

    Preserves personal passwords already changed by members (must_change_password=False)
    unless force_all=True. Uses pbkdf2:sha256:20000 so 277 accounts finish in ~4.5 seconds.
    """
    if _portal_member_model is None:
        return 0
    PortalMember = _portal_member_model
    all_members = PortalMember.query.all()
    if not all_members:
        return 0

    used = {
        (pm.initial_password or "").strip()
        for pm in all_members
        if getattr(pm, "initial_password", None)
    }

    updated = 0
    for pm in all_members:
        existing_init = (getattr(pm, "initial_password", None) or "").strip()
        if not force_all:
            if existing_init or not getattr(pm, "must_change_password", True):
                continue
        pw = generate_short_member_password(6, exclude=used)
        used.add(pw)
        pm.password_hash = generate_password_hash(
            pw, method=MEMBER_PASSWORD_HASH_METHOD
        )
        pm.initial_password = pw
        pm.must_change_password = True
        updated += 1

    if updated:
        _db.session.commit()
    return updated


def _member_batch_sort_key(member):
    """Sort members naturally from BATCH 1 -> BATCH 1 ADD -> BATCH 2 -> ... -> Last Batch -> blank."""
    batch_raw = (getattr(member, "batch_number", "") or "").strip()
    m = BATCH_NUM_RE.search(batch_raw)
    if not m:
        m = re.match(r"^\s*(\d+)\b", batch_raw)
    if m:
        has_batch = 0
        batch_num = int(m.group(1))
        is_add = 1 if "add" in batch_raw.lower() else 0
    else:
        has_batch = 1
        batch_num = 999999
        is_add = 1

    code_raw = (getattr(member, "member_code", "") or "").strip()
    code_num_match = re.search(r"(\d+)$", code_raw)
    code_num = int(code_num_match.group(1)) if code_num_match else 999999999

    created_at = getattr(member, "created_at", "") or ""
    full_name = (getattr(member, "full_name", "") or "").strip().lower()
    member_id = str(getattr(member, "id", "") or "")
    return (has_batch, batch_num, is_add, batch_raw.lower(), code_num, created_at, full_name, member_id)


def generate_next_office_member_code():
    """Return the next sequential Member Code starting at EA0001 (e.g., EA0001, EA0002, ...)."""
    max_num = 0
    if "OfficeMember" in _models:
        OfficeMember = _models["OfficeMember"]
        for (code,) in _db.session.query(OfficeMember.member_code).all():
            if code:
                m = EA_MEMBER_CODE_RE.match(code.strip())
                if m:
                    max_num = max(max_num, int(m.group(1)))
    if _portal_member_model is not None:
        PortalMember = _portal_member_model
        for (code,) in _db.session.query(PortalMember.member_code).all():
            if code:
                m = EA_MEMBER_CODE_RE.match(code.strip())
                if m:
                    max_num = max(max_num, int(m.group(1)))
    return f"EA{max_num + 1:04d}"


def generate_next_office_id_number():
    """Return the next sequential Member ID Number starting at 2023-0001 (e.g., 2023-0001, 2023-0002, ...)."""
    max_num = 0
    if "OfficeMember" in _models:
        OfficeMember = _models["OfficeMember"]
        for (id_no,) in _db.session.query(OfficeMember.id_number).all():
            if id_no:
                m = YEAR_ID_NUMBER_RE.match(id_no.strip())
                if m:
                    max_num = max(max_num, int(m.group(1)))
    if _portal_member_model is not None:
        PortalMember = _portal_member_model
        for (id_no,) in _db.session.query(PortalMember.member_id_no).all():
            if id_no:
                m = YEAR_ID_NUMBER_RE.match(id_no.strip())
                if m:
                    max_num = max(max_num, int(m.group(1)))
    return f"2023-{max_num + 1:04d}"


def assign_sequential_member_codes_by_batch(force=False):
    """Assign Member Codes (EA0001+) and ID Numbers (2023-0001+) ordered from Batch 1 to Last Batch.

    Preserves all payments, monthly dues, uploaded documents (linked by OfficeMember.id UUID),
    and Member Portal passwords (by updating existing PortalMember rows in place via two-phase rename).
    """
    if "OfficeMember" not in _models:
        return {"updated": 0}
    OfficeMember = _models["OfficeMember"]
    PortalMember = _portal_member_model

    office_members = OfficeMember.query.all()
    portal_members = PortalMember.query.all() if PortalMember is not None else []
    if not office_members and not portal_members:
        return {"updated": 0}

    if not force:
        # One-time migration only: if ANY member already has an EA#### code, the live data has
        # already been numbered, so never renumber again on restart (member codes are logins).
        has_any_ea_code = any(
            EA_MEMBER_CODE_RE.match((om.member_code or "").strip())
            for om in office_members
        )
        if has_any_ea_code:
            return {"updated": 0, "skipped": True}

    office_sorted = sorted(office_members, key=_member_batch_sort_key)

    portal_by_code = {
        (pm.member_code or "").strip().lower(): pm
        for pm in portal_members
        if pm.member_code
    }
    office_pairs = []
    for om in office_sorted:
        old_code = (om.member_code or "").strip()
        pm = portal_by_code.get(old_code.lower()) if old_code else None
        office_pairs.append((om, pm))

    # Phase 1: Assign temporary unique member_code values to avoid UniqueViolation during swap
    tmp_token = uuid.uuid4().hex[:6]
    for i, (om, pm) in enumerate(office_pairs, start=1):
        om.member_code = f"__MIG_O_{tmp_token}_{i}"
        if pm is not None:
            pm.member_code = f"__MIG_P_{tmp_token}_{i}"
    _db.session.flush()

    # Phase 2: Assign sequential EA0001+ and 2023-0001+ starting from Batch 1
    ts = _now_iso()
    seq = 0
    for om, pm in office_pairs:
        seq += 1
        new_code = f"EA{seq:04d}"
        new_id = f"2023-{seq:04d}"
        om.member_code = new_code
        om.id_number = new_id
        om.updated_at = ts

        if PortalMember is not None:
            if pm is not None:
                pm.member_code = new_code
                pm.member_id_no = new_id
                _sync_office_member_to_portal(
                    om,
                    portal_by_code={new_code.lower(): pm},
                )
            else:
                _sync_office_member_to_portal(
                    om,
                    portal_by_code={},
                )

    _db.session.commit()
    return {
        "updated": seq,
        "office_members_updated": len(office_pairs),
        "last_member_code": f"EA{seq:04d}" if seq else "",
        "last_id_number": f"2023-{seq:04d}" if seq else "",
        "next_member_code": f"EA{seq + 1:04d}",
        "next_id_number": f"2023-{seq + 1:04d}",
    }


def _sync_office_member_to_portal(office_member, old_code=None, default_pw_hash=None, portal_by_code=None):
    """Automatically mirror an OfficeMember record into the Member Portal / Members Directory table."""
    if _portal_member_model is None or office_member is None:
        return
    PortalMember = _portal_member_model
    code = (office_member.member_code or "").strip()
    if not code:
        return

    portal_member = None
    if portal_by_code is not None:
        if old_code and old_code.strip().lower() != code.lower():
            portal_member = portal_by_code.get(old_code.strip().lower())
        if portal_member is None:
            portal_member = portal_by_code.get(code.lower())
    else:
        if old_code and old_code.strip().lower() != code.lower():
            portal_member = PortalMember.query.filter(
                func.lower(PortalMember.member_code) == old_code.strip().lower()
            ).first()
        if portal_member is None:
            portal_member = PortalMember.query.filter(
                func.lower(PortalMember.member_code) == code.lower()
            ).first()

    vehicle_parts = [
        p.strip()
        for p in (
            office_member.vehicle_make or "",
            office_member.vehicle_model or "",
            office_member.vehicle_year or "",
        )
        if p and p.strip()
    ]
    vehicle_str = " ".join(vehicle_parts) if vehicle_parts else None
    dues_val = float(office_member.monthly_dues_amount or 0.0)
    dues_str = f"₱{dues_val:,.2f}"
    due_day_str = str(office_member.due_day) if office_member.due_day is not None else None

    if portal_member is None:
        pw = generate_short_member_password(6)
        portal_member = PortalMember(
            member_code=code,
            full_name=(office_member.full_name or "").strip() or code,
            must_change_password=True,
            initial_password=pw,
        )
        portal_member.password_hash = generate_password_hash(
            pw, method=MEMBER_PASSWORD_HASH_METHOD
        )
        _db.session.add(portal_member)
        if portal_by_code is not None:
            portal_by_code[code.lower()] = portal_member

    portal_member.member_code = code
    portal_member.full_name = (office_member.full_name or "").strip() or portal_member.full_name
    portal_member.status = (office_member.status or "Active").strip() or "Active"
    portal_member.address = (office_member.address or "").strip() or None
    portal_member.member_id_no = (office_member.id_number or "").strip() or None
    portal_member.driver_license = (office_member.driver_license_number or "").strip() or None
    portal_member.unit_name = (office_member.unit_name or "").strip() or None
    if vehicle_str:
        portal_member.vehicle = vehicle_str
    portal_member.plate_number = (office_member.plate_number or "").strip() or None
    portal_member.mv_file_number = (office_member.mv_file_number or "").strip() or None
    portal_member.motor_number = (office_member.motor_number or "").strip() or None
    portal_member.chassis_number = (office_member.chassis_number or "").strip() or None
    portal_member.franchise_case = (office_member.franchise_case_number or "").strip() or None
    portal_member.batch_number = (office_member.batch_number or "").strip() or None
    portal_member.franchise_start_date = (office_member.franchise_start_date or "").strip() or None
    portal_member.monthly_dues = dues_str
    portal_member.due_day = due_day_str
    portal_member.moa_status = (office_member.moa_status or "").strip() or None
    portal_member.lease_status = (office_member.lease_status or "").strip() or None
    portal_member.pa_status = (office_member.pa_status or "Not recorded").strip() or "Not recorded"
    portal_member.cpc_status = (office_member.cpc_status or "Not recorded").strip() or "Not recorded"
    portal_member.original_or_cr = (office_member.original_or_cr or "").strip() or None
    portal_member.facebook_name = (office_member.facebook_name or "").strip() or None
    portal_member.terms = (office_member.terms or "").strip() or None


def sync_all_office_members_to_portal():
    """Ensure all OfficeMember records are synced into the Member Portal / Members Directory table in a single batch."""
    if _portal_member_model is None or "OfficeMember" not in _models:
        return
    OfficeMember = _models["OfficeMember"]
    PortalMember = _portal_member_model
    portal_by_code = {
        (pm.member_code or "").strip().lower(): pm
        for pm in PortalMember.query.all()
        if pm.member_code
    }
    for om in OfficeMember.query.all():
        _sync_office_member_to_portal(om, portal_by_code=portal_by_code)
    _db.session.commit()


def sync_portal_member_to_office(portal_member, old_code=None):
    """Also mirror any edits made in /admin/members back into OfficeMember so both stay identical."""
    if portal_member is None or "OfficeMember" not in _models:
        return
    OfficeMember = _models["OfficeMember"]
    code = (portal_member.member_code or "").strip()
    if not code:
        return

    om = None
    if old_code and old_code.strip().lower() != code.lower():
        om = OfficeMember.query.filter(
            func.lower(OfficeMember.member_code) == old_code.strip().lower()
        ).first()
    if om is None:
        om = OfficeMember.query.filter(
            func.lower(OfficeMember.member_code) == code.lower()
        ).first()

    ts = _now_iso()
    dues_raw = (portal_member.monthly_dues or "0").replace("₱", "").replace(",", "").strip()
    try:
        dues_num = max(float(dues_raw), 0.0)
    except ValueError:
        dues_num = 0.0

    due_day_num = None
    if portal_member.due_day:
        try:
            dd = int(str(portal_member.due_day).strip())
            if 1 <= dd <= 28:
                due_day_num = dd
        except ValueError:
            due_day_num = None

    if om is None:
        om = OfficeMember(
            id=str(uuid.uuid4()),
            member_code=code,
            full_name=(portal_member.full_name or "").strip() or code,
            created_at=ts,
            updated_at=ts,
        )
        _db.session.add(om)

    om.member_code = code
    om.full_name = (portal_member.full_name or "").strip() or om.full_name
    om.status = (portal_member.status or "Active") if (portal_member.status in VALID_MEMBER_STATUSES) else "Active"
    om.address = portal_member.address or ""
    om.id_number = portal_member.member_id_no or ""
    om.driver_license_number = portal_member.driver_license or ""
    om.unit_name = portal_member.unit_name or ""
    if portal_member.vehicle and not (om.vehicle_make or om.vehicle_model or om.vehicle_year):
        om.vehicle_model = portal_member.vehicle
    om.plate_number = portal_member.plate_number or ""
    om.mv_file_number = portal_member.mv_file_number or ""
    om.motor_number = portal_member.motor_number or ""
    om.chassis_number = portal_member.chassis_number or ""
    om.franchise_case_number = portal_member.franchise_case or ""
    om.batch_number = portal_member.batch_number or ""
    om.franchise_start_date = portal_member.franchise_start_date or ""
    om.monthly_dues_amount = dues_num
    om.due_day = due_day_num
    om.moa_status = portal_member.moa_status or ""
    om.lease_status = portal_member.lease_status or ""
    om.pa_status = (portal_member.pa_status or "Not recorded") if (portal_member.pa_status in VALID_PA_CPC_STATUSES) else "Not recorded"
    om.cpc_status = (portal_member.cpc_status or "Not recorded") if (portal_member.cpc_status in VALID_PA_CPC_STATUSES) else "Not recorded"
    om.original_or_cr = portal_member.original_or_cr or ""
    om.facebook_name = portal_member.facebook_name or ""
    om.terms = portal_member.terms or ""
    om.updated_at = ts


class ApiError(Exception):
    def __init__(self, message, status=400, extra=None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.extra = extra or {}


def _now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _now_ms():
    return int(time.time() * 1000)


def _json_response(payload, status=200):
    resp = jsonify(payload)
    resp.status_code = status
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


def _validate_text(value, label, required=False, max_len=500):
    if not isinstance(value, str):
        raise ApiError(f"{label} must be text.", 400)
    clean = value.strip()
    if required and not clean:
        raise ApiError(f"{label} is required.", 400)
    if len(clean) > max_len:
        raise ApiError(f"{label} must be {max_len} characters or fewer.", 400)
    return clean


def _validate_date(value, label, required=False):
    raw = "" if value is None else value
    clean = _validate_text(raw, label, max_len=10)
    if not clean and required:
        raise ApiError(f"{label} is required.", 400)
    if clean:
        if not DATE_RE.match(clean):
            raise ApiError(f"{label} must use YYYY-MM-DD format.", 400)
        try:
            datetime.strptime(clean, "%Y-%m-%d")
        except ValueError:
            raise ApiError(f"{label} must be a valid calendar date (YYYY-MM-DD).", 400)
    return clean


def _parse_float(value, error_message):
    try:
        num = float(value)
    except (TypeError, ValueError):
        raise ApiError(error_message, 400)
    if not math.isfinite(num):
        raise ApiError(error_message, 400)
    return num


def _validate_member(data):
    if not isinstance(data, dict):
        raise ApiError("Member details are required.", 400)

    member = {}
    for field in TEXT_MEMBER_FIELDS:
        raw = data.get(field, "")
        if raw is None:
            raw = ""
        elif not isinstance(raw, str):
            raw = str(raw)
        member[field] = _validate_text(
            raw,
            field.replace("_", " "),
            required=(field == "full_name"),
            max_len=2000 if field in ("notes", "address") else 255,
        )

    member["franchise_start_date"] = _validate_date(
        data.get("franchise_start_date", "") or "",
        "Franchise start date",
    )

    raw_dues = data.get("monthly_dues_amount", 0)
    if raw_dues in ("", None):
        raw_dues = 0
    dues = _parse_float(raw_dues, "Monthly dues must be a non-negative amount.")
    if dues < 0 or dues > 1_000_000_000:
        raise ApiError("Monthly dues must be a non-negative amount.", 400)
    member["monthly_dues_amount"] = dues

    raw_due_day = data.get("due_day")
    if raw_due_day in ("", None):
        member["due_day"] = None
    else:
        due_day_float = _parse_float(raw_due_day, "Due day must be between 1 and 28.")
        if not due_day_float.is_integer() or int(due_day_float) < 1 or int(due_day_float) > 28:
            raise ApiError("Due day must be between 1 and 28.", 400)
        member["due_day"] = int(due_day_float)

    if member["status"] and member["status"] not in VALID_MEMBER_STATUSES:
        raise ApiError("Status must be Active, Inactive, or Pending.", 400)
    if not member["status"]:
        member["status"] = "Active"

    for field in ("pa_status", "cpc_status"):
        if not member[field]:
            member[field] = "Not recorded"
        if member[field] not in VALID_PA_CPC_STATUSES:
            label = field.replace("_", " ").upper()
            raise ApiError(
                f"{label} must be Yes, No, Pending, or Not recorded.", 400
            )

    if not member.get("pami_status"):
        member["pami_status"] = "N/A"

    return member


def _validate_payment(data, allow_legacy_monthly_dues=False):
    if not isinstance(data, dict):
        raise ApiError("Payment details are required.", 400)

    payment_type = _validate_text(
        data.get("payment_type", "") or "",
        "Payment type",
        required=True,
        max_len=80,
    )
    if payment_type not in PAYMENT_TYPES and not (
        allow_legacy_monthly_dues and payment_type == "Monthly Dues"
    ):
        raise ApiError("Select a valid payment type.", 400)

    amount = _parse_float(
        data.get("amount"), "Payment amount must be a positive number."
    )
    if amount <= 0 or amount > 1_000_000_000:
        raise ApiError("Payment amount must be a positive number.", 400)

    payment_date = _validate_date(
        data.get("payment_date", "") or "", "Payment date", required=True
    )
    period_covered = _validate_text(
        data.get("period_covered", "") or "", "Period covered", max_len=7
    )
    if period_covered and not PERIOD_RE.match(period_covered):
        raise ApiError("Period covered must use YYYY-MM format.", 400)

    raw_balance = data.get("balance")
    if raw_balance in ("", None):
        balance = None
    else:
        balance = _parse_float(
            raw_balance, "Balance must be zero or a positive number."
        )
        if balance < 0 or balance > 1_000_000_000:
            raise ApiError("Balance must be zero or a positive number.", 400)

    return {
        "payment_type": payment_type,
        "payment_purpose": _validate_text(
            data.get("payment_purpose", "") or "", "Payment purpose", max_len=255
        ),
        "payment_date": payment_date,
        "period_covered": period_covered,
        "amount": amount,
        "receipt_number": _validate_text(
            data.get("receipt_number", "") or "", "Receipt number", max_len=100
        ),
        "voucher": _validate_text(
            data.get("voucher", "") or "", "Voucher", max_len=100
        ),
        "balance": balance,
        "payment_method": _validate_text(
            data.get("payment_method", "") or "", "Payment method", max_len=80
        ),
        "notes": _validate_text(data.get("notes", "") or "", "Notes", max_len=1000),
    }


def _validate_monthly_due(data):
    if not isinstance(data, dict):
        raise ApiError("Monthly dues details are required.", 400)
    period = _validate_text(
        data.get("period", "") or "", "Period", required=True, max_len=7
    )
    if not PERIOD_RE.match(period):
        raise ApiError("Period must use YYYY-MM format.", 400)
    raw_amount = data.get("amount", 0)
    if raw_amount in ("", None):
        raw_amount = 0
    amount = _parse_float(
        raw_amount, "Monthly dues amount must be zero or a positive number."
    )
    if amount < 0 or amount > 1_000_000_000:
        raise ApiError("Monthly dues amount must be zero or a positive number.", 400)
    return {
        "period": period,
        "status": _validate_text(
            data.get("status", "") or "", "Status", required=True, max_len=40
        ),
        "amount": amount,
        "notes": _validate_text(data.get("notes", "") or "", "Notes", max_len=1000),
    }


def _read_json_body():
    data = request.get_json(silent=True)
    if data is None:
        raise ApiError("Request body must be valid JSON.", 400)
    return data


def _token_hash(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _create_token_session(user_id):
    OfficeSession = _models["OfficeSession"]
    token = secrets.token_urlsafe(32)
    sess = OfficeSession(
        token_hash=_token_hash(token),
        user_id=user_id,
        expires_at=_now_ms() + SESSION_LIFETIME_MS,
    )
    _db.session.add(sess)
    _db.session.commit()
    return token


def _get_token_user():
    auth_header = request.headers.get("Authorization", "")
    match = re.match(r"^Bearer ([A-Za-z0-9_-]+)$", auth_header)
    if not match:
        return None
    digest = _token_hash(match.group(1))
    OfficeSession = _models["OfficeSession"]
    OfficeUser = _models["OfficeUser"]
    sess = OfficeSession.query.filter(
        OfficeSession.token_hash == digest,
        OfficeSession.expires_at > _now_ms(),
    ).first()
    if not sess:
        return None
    user = _db.session.get(OfficeUser, sess.user_id)
    if not user:
        return None
    return {
        "id": user.id,
        "username": user.username,
        "role": user.role,
        "token_hash": sess.token_hash,
        "auth_mode": "token",
    }


def _authenticated_user():
    token_user = _get_token_user()
    if token_user:
        return token_user
    if session.get("logged_in") and not session.get("office_db_signed_out"):
        return {
            "id": session.get("admin_user_id") or "website-admin",
            "username": session.get("admin_username") or "admin",
            "role": session.get("admin_role") or "Admin",
            "token_hash": None,
            "auth_mode": "website-admin",
        }
    return None


def _is_local_request():
    addr = request.remote_addr or ""
    return addr in ("127.0.0.1", "::1") or addr.startswith("::ffff:127.")


def _cell_str(val):
    if val is None:
        return ""
    if isinstance(val, datetime):
        return val.strftime("%Y-%m-%d")
    if isinstance(val, date):
        return val.strftime("%Y-%m-%d")
    if isinstance(val, float) and val.is_integer():
        return str(int(val))
    return str(val).strip()


def _parse_excel_amount(value):
    if value == "":
        return 0.0
    try:
        num = float(value.replace(",", ""))
        return num if math.isfinite(num) else float("nan")
    except ValueError:
        return float("nan")


def _parse_excel_date(value, row_num, label, errors, required=False):
    if not value:
        if required:
            errors.append(f"Payments row {row_num}: {label} is required.")
        return ""
    if not DATE_RE.match(value):
        errors.append(f"Row {row_num}: {label} must use YYYY-MM-DD format.")
        return ""
    try:
        dt = datetime.strptime(value, "%Y-%m-%d")
        return dt.strftime("%Y-%m-%d")
    except ValueError:
        errors.append(
            f"Row {row_num}: {label} must be a valid calendar date (YYYY-MM-DD)."
        )
        return ""


def _parse_excel_period(value, row_num, errors):
    if PERIOD_RE.match(value):
        return value
    if DATE_RE.match(value):
        try:
            dt = datetime.strptime(value, "%Y-%m-%d")
            return dt.strftime("%Y-%m")
        except ValueError:
            pass
    for fmt in ("%Y/%m/%d", "%Y/%m", "%b %Y", "%B %Y"):
        try:
            dt = datetime.strptime(value, fmt)
            return dt.strftime("%Y-%m")
        except ValueError:
            continue
    errors.append(
        f"Monthly Dues row {row_num}: Period Covered must use YYYY-MM format."
    )
    return ""


def _read_sheet_rows(wb, sheet_name):
    if sheet_name not in wb.sheetnames:
        return []
    ws = wb[sheet_name]
    rows_iter = ws.iter_rows(values_only=True)
    try:
        header_row = next(rows_iter)
    except StopIteration:
        return []

    headers = {}
    for idx, cell in enumerate(header_row):
        h = _cell_str(cell)
        if h:
            headers[idx] = h

    results = []
    for row_num, row_vals in enumerate(rows_iter, start=2):
        values = {}
        for idx, h in headers.items():
            raw = row_vals[idx] if idx < len(row_vals) else None
            values[h] = _cell_str(raw)
        if any(values.values()):
            results.append((row_num, values))
    return results


def _resolve_import_member_ref(values, row_num, sheet_name, errors):
    ref = {
        "member_code": values.get("Member Code", ""),
        "member_full_name": values.get("Member Full Name", ""),
        "plate_number": values.get("Plate Number", ""),
    }
    if not ref["member_code"] and not ref["member_full_name"] and not ref["plate_number"]:
        errors.append(
            f"{sheet_name} row {row_num}: Member Code, Member Full Name, or Plate Number is required."
        )
    return ref


def _parse_workbook(raw_bytes):
    wb = load_workbook(BytesIO(raw_bytes), data_only=True)
    errors = []
    seen_codes = set()

    members = []
    for row_num, values in _read_sheet_rows(wb, "Members"):
        member = {}
        for label, key in IMPORT_MEMBER_COLUMNS.items():
            if label in values:
                member[key] = values[label]

        member["full_name"] = (member.get("full_name") or "").strip()
        if not member["full_name"]:
            errors.append(f"Members row {row_num}: Full Name is required.")

        if member.get("member_code"):
            code_upper = member["member_code"].upper()
            if code_upper in seen_codes:
                errors.append(
                    f'Members row {row_num}: Member Code "{member["member_code"]}" occurs more than once in the workbook.'
                )
            seen_codes.add(code_upper)

        dues_amt = _parse_excel_amount(member.get("monthly_dues_amount") or "")
        if math.isnan(dues_amt) or dues_amt < 0:
            errors.append(
                f"Members row {row_num}: Monthly Dues Amount must be zero or a positive number."
            )
            dues_amt = 0.0
        member["monthly_dues_amount"] = dues_amt

        if member.get("due_day"):
            try:
                due_day_num = float(member["due_day"])
                if not due_day_num.is_integer() or int(due_day_num) < 1 or int(due_day_num) > 28:
                    raise ValueError
                member["due_day"] = int(due_day_num)
            except ValueError:
                errors.append(
                    f"Members row {row_num}: Due Day must be between 1 and 28."
                )
                member["due_day"] = None
        else:
            member["due_day"] = None

        if not member.get("status"):
            member["status"] = "Active"

        for field, label in (("pa_status", "PA Status"), ("cpc_status", "CPC Status")):
            val = member.get(field) or "Not recorded"
            member[field] = val
            if val not in VALID_PA_CPC_STATUSES:
                errors.append(
                    f"Members row {row_num}: {label} must be Yes, No, Pending, or Not recorded."
                )

        pami_val = (member.get("pami_status") or "").strip() or "N/A"
        member["pami_status"] = pami_val[:255]

        member["franchise_start_date"] = _parse_excel_date(
            member.get("franchise_start_date", ""),
            row_num,
            "Franchise Start Date",
            errors,
        )
        members.append({"rowNumber": row_num, "member": member})

    payments = []
    for row_num, values in _read_sheet_rows(wb, "Payments"):
        ref = _resolve_import_member_ref(values, row_num, "Payments", errors)
        payment_type = values.get("Payment Type", "")
        amount = _parse_excel_amount(values.get("Amount", ""))
        raw_balance = values.get("Balance", "")
        balance = _parse_excel_amount(raw_balance) if raw_balance else None

        payment = {
            **ref,
            "payment_date": _parse_excel_date(
                values.get("Payment Date", ""), row_num, "Payment Date", errors
            ),
            "payment_type": payment_type,
            "payment_purpose": values.get("Payment Purpose", ""),
            "period_covered": values.get("Period Covered (YYYY-MM)")
            or values.get("Period Covered", ""),
            "amount": amount,
            "receipt_number": values.get("Receipt Number", ""),
            "voucher": values.get("Voucher", ""),
            "balance": balance,
            "payment_method": values.get("Payment Method", ""),
            "batch_number": values.get("Batch Number", ""),
            "notes": values.get("Notes", ""),
        }
        if payment_type not in IMPORT_PAYMENT_TYPES:
            errors.append(
                f"Payments row {row_num}: Payment Type must be Membership Fee, Franchise Processing Fee, Monthly Dues, or Other Payment."
            )
        if math.isnan(amount) or amount <= 0:
            errors.append(
                f"Payments row {row_num}: Amount must be a positive number."
            )
            payment["amount"] = 0.0
        if balance is not None and (math.isnan(balance) or balance < 0):
            errors.append(
                f"Payments row {row_num}: Balance must be zero or a positive number."
            )
            payment["balance"] = None
        if (
            payment["payment_type"] == "Monthly Dues"
            and payment["period_covered"]
            and not PERIOD_RE.match(payment["period_covered"])
        ):
            errors.append(
                f"Payments row {row_num}: Period Covered must use YYYY-MM format."
            )
        payments.append({"rowNumber": row_num, "payment": payment})

    dues = []
    for row_num, values in _read_sheet_rows(wb, "Monthly Dues"):
        ref = _resolve_import_member_ref(values, row_num, "Monthly Dues", errors)
        period = _parse_excel_period(values.get("Period Covered", ""), row_num, errors)
        amount = _parse_excel_amount(values.get("Amount", ""))
        if math.isnan(amount) or amount < 0:
            errors.append(
                f"Monthly Dues row {row_num}: Amount must be zero or a positive number."
            )
            amount = 0.0
        status_val = (values.get("Status") or "").strip()
        if not status_val:
            errors.append(f"Monthly Dues row {row_num}: Status is required.")
        if len(status_val) > 40:
            errors.append(
                f"Monthly Dues row {row_num}: Status must be 40 characters or fewer."
            )
        dues.append(
            {
                "rowNumber": row_num,
                "due": {
                    **ref,
                    "batch_number": values.get("Batch Number", ""),
                    "period": period,
                    "status": status_val[:40],
                    "amount": amount,
                    "notes": values.get("Notes", ""),
                },
            }
        )

    documents = []
    for row_num, values in _read_sheet_rows(wb, "Documents"):
        ref = _resolve_import_member_ref(values, row_num, "Documents", errors)
        doc = {
            **ref,
            "document_type": values.get("Document Type", ""),
            "file_name": values.get("File Name", ""),
            "issue_date": _parse_excel_date(
                values.get("Issue Date", ""), row_num, "Issue Date", errors
            ),
            "expiry_date": _parse_excel_date(
                values.get("Expiry Date", ""), row_num, "Expiry Date", errors
            ),
            "notes": values.get("Notes", ""),
        }
        if not doc["document_type"]:
            errors.append(f"Documents row {row_num}: Document Type is required.")
        if not doc["file_name"]:
            errors.append(f"Documents row {row_num}: File Name is required.")
        documents.append({"rowNumber": row_num, "document": doc})

    return {
        "counts": {
            "members": len(members),
            "payments": len(payments),
            "dues": len(dues),
            "documents": len(documents),
        },
        "errors": errors,
        "members": members,
        "payments": payments,
        "dues": dues,
        "documents": documents,
    }


def _find_member_id_for_import(ref):
    OfficeMember = _models["OfficeMember"]
    if ref.get("member_code"):
        found = OfficeMember.query.filter(
            func.lower(OfficeMember.member_code) == ref["member_code"].lower()
        ).first()
        if not found:
            raise ApiError(
                f'Member Code "{ref["member_code"]}" was not found.', 400
            )
        return found.id

    if ref.get("plate_number"):
        matches = OfficeMember.query.filter(
            func.lower(OfficeMember.plate_number) == ref["plate_number"].strip().lower()
        ).all()
        if len(matches) == 1:
            return matches[0].id
        if len(matches) > 1:
            raise ApiError(
                f'Plate number "{ref["plate_number"]}" matches more than one member.',
                400,
            )
        raise ApiError(
            f'Plate number "{ref["plate_number"]}" was not found.', 400
        )

    if ref.get("member_full_name"):
        matches = OfficeMember.query.filter(
            func.lower(OfficeMember.full_name) == ref["member_full_name"].strip().lower()
        ).all()
        if len(matches) == 1:
            return matches[0].id
        if len(matches) > 1:
            raise ApiError(
                f'Member name "{ref["member_full_name"]}" matches more than one record. Add a unique Member Code to the workbook.',
                400,
            )

    ident = ref.get("member_code") or ref.get("plate_number") or ref.get("member_full_name")
    raise ApiError(
        f"No member matched {ident}. Import the member first or supply a matching Member Code.",
        400,
    )


def _apply_import(imported, workbook_sha256):
    OfficeMember = _models["OfficeMember"]
    OfficePayment = _models["OfficePayment"]
    OfficeMonthlyDue = _models["OfficeMonthlyDue"]
    OfficeDocument = _models["OfficeDocument"]
    OfficeImportBatch = _models["OfficeImportBatch"]

    timestamp = _now_iso()
    try:
        if _db.session.get(OfficeImportBatch, workbook_sha256):
            raise ApiError(
                "This workbook has already been imported. Importing it again could duplicate payments.",
                409,
            )

        for entry in imported["members"]:
            m_data = dict(entry["member"])
            if not m_data.get("member_code"):
                m_data["member_code"] = generate_next_office_member_code()
            else:
                m_data["member_code"] = m_data["member_code"].upper()
            if not m_data.get("id_number"):
                m_data["id_number"] = generate_next_office_id_number()

            existing = OfficeMember.query.filter(
                func.lower(OfficeMember.member_code) == m_data["member_code"].lower()
            ).first()
            if existing:
                for field in MEMBER_FIELDS:
                    if field in m_data:
                        setattr(existing, field, m_data[field])
                existing.updated_at = timestamp
                target_om = existing
            else:
                kwargs = {
                    "id": str(uuid.uuid4()),
                    "created_at": timestamp,
                    "updated_at": timestamp,
                }
                for field in MEMBER_FIELDS:
                    if field == "monthly_dues_amount":
                        kwargs[field] = m_data.get(field, 0.0)
                    elif field == "due_day":
                        kwargs[field] = m_data.get(field, None)
                    elif field == "status":
                        kwargs[field] = m_data.get(field) or "Active"
                    elif field in ("pa_status", "cpc_status"):
                        kwargs[field] = m_data.get(field) or "Not recorded"
                    elif field == "pami_status":
                        kwargs[field] = m_data.get(field) or "N/A"
                    else:
                        kwargs[field] = m_data.get(field, "") or ""
                target_om = OfficeMember(**kwargs)
                _db.session.add(target_om)
                _db.session.flush()
            _sync_office_member_to_portal(target_om)
            _db.session.flush()

        for entry in imported["payments"]:
            p = entry["payment"]
            member_id = _find_member_id_for_import(p)
            _db.session.add(
                OfficePayment(
                    id=str(uuid.uuid4()),
                    member_id=member_id,
                    payment_date=p["payment_date"],
                    payment_type=p["payment_type"],
                    payment_purpose=p["payment_purpose"],
                    period_covered=p["period_covered"],
                    amount=p["amount"],
                    receipt_number=p["receipt_number"],
                    voucher=p["voucher"],
                    balance=p["balance"],
                    payment_method=p["payment_method"],
                    notes=p["notes"],
                    created_at=timestamp,
                )
            )

        for entry in imported["dues"]:
            d = entry["due"]
            member_id = _find_member_id_for_import(d)
            existing_due = OfficeMonthlyDue.query.filter_by(
                member_id=member_id, period=d["period"]
            ).first()
            if existing_due:
                existing_due.status = d["status"]
                existing_due.amount = d["amount"]
                existing_due.notes = d["notes"]
                existing_due.updated_at = timestamp
            else:
                _db.session.add(
                    OfficeMonthlyDue(
                        id=str(uuid.uuid4()),
                        member_id=member_id,
                        period=d["period"],
                        status=d["status"],
                        amount=d["amount"],
                        notes=d["notes"],
                        created_at=timestamp,
                        updated_at=timestamp,
                    )
                )

        for entry in imported["documents"]:
            doc = entry["document"]
            member_id = _find_member_id_for_import(doc)
            _db.session.add(
                OfficeDocument(
                    id=str(uuid.uuid4()),
                    member_id=member_id,
                    document_type=doc["document_type"],
                    original_filename=doc["file_name"],
                    stored_filename=None,
                    file_data=None,
                    mime_type="",
                    size_bytes=0,
                    issue_date=doc["issue_date"],
                    expiry_date=doc["expiry_date"],
                    created_at=timestamp,
                )
            )

        _db.session.add(
            OfficeImportBatch(
                workbook_sha256=workbook_sha256,
                imported_at=timestamp,
                member_count=len(imported["members"]),
                payment_count=len(imported["payments"]),
                dues_count=len(imported["dues"]),
            )
        )
        _db.session.commit()
    except Exception:
        _db.session.rollback()
        raise

    return {
        "members": len(imported["members"]),
        "payments": len(imported["payments"]),
        "monthlyDues": len(imported["dues"]),
        "documentsListed": len(imported["documents"]),
    }


def _build_export_workbook():
    OfficeMember = _models["OfficeMember"]
    OfficePayment = _models["OfficePayment"]
    OfficeMonthlyDue = _models["OfficeMonthlyDue"]
    OfficeDocument = _models["OfficeDocument"]

    wb = Workbook()
    # Remove default sheet
    wb.remove(wb.active)
    wb.properties.creator = "Enasia Transport"
    wb.properties.title = "Enasia Member Database Export"
    wb.properties.subject = (
        "Enasia Transport member, payment, dues, and document records"
    )

    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill(
        start_color="174A63", end_color="174A63", fill_type="solid"
    )
    header_alignment = Alignment(vertical="center", wrap_text=True)

    def setup_sheet(title, headers, widths):
        ws = wb.create_sheet(title=title)
        ws.freeze_panes = "A2"
        ws.append(headers)
        ws.row_dimensions[1].height = 32
        for idx, width in enumerate(widths, start=1):
            ws.column_dimensions[get_column_letter(idx)].width = width
            cell = ws.cell(row=1, column=idx)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = header_alignment
        ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}1"
        return ws

    # 1. Members sheet
    member_sheet = setup_sheet(
        "Members",
        [
            "Member Code",
            "Full Name",
            "Address",
            "ID Number",
            "Driver License Number",
            "Unit Name",
            "Vehicle Make",
            "Vehicle Model",
            "Vehicle Year",
            "Plate Number",
            "MV File Number",
            "Motor Number",
            "Chassis Number",
            "Franchise Application Case Number",
            "Batch Number",
            "Franchise Start Date",
            "Monthly Dues Amount",
            "Due Day (1-28)",
            "Member Status",
            "MOA Status",
            "Lease Status",
            "PA Status",
            "CPC Status",
            "PAMI Status",
            "Original OR/CR",
            "Facebook Name",
            "Terms",
            "Notes",
        ],
        [
            18, 30, 42, 20, 25, 25, 20, 20, 16, 20, 22, 22, 24, 34, 18, 22, 22, 16,
            18, 20, 20, 18, 18, 18, 22, 22, 20, 38,
        ],
    )
    members = OfficeMember.query.order_by(func.lower(OfficeMember.full_name)).all()
    members_by_id = {m.id: m for m in members}
    for m in members:
        member_sheet.append(
            [
                "" if getattr(m, col) is None else getattr(m, col)
                for col in MEMBER_FIELDS
            ]
        )

    # 2. Payments sheet
    payment_sheet = setup_sheet(
        "Payments",
        [
            "Member Code",
            "Member Full Name",
            "Plate Number",
            "Payment Date",
            "Payment Type",
            "Payment Purpose",
            "Period Covered (YYYY-MM)",
            "Amount",
            "Receipt Number",
            "Voucher",
            "Balance",
            "Payment Method",
            "Batch Number",
            "Notes",
        ],
        [18, 30, 18, 18, 18, 32, 28, 28, 16, 20, 18, 20, 18, 40],
    )
    payments = OfficePayment.query.order_by(
        OfficePayment.payment_date, OfficePayment.created_at
    ).all()
    for p in payments:
        m = members_by_id.get(p.member_id)
        if not m:
            continue
        payment_sheet.append(
            [
                m.member_code or "",
                m.full_name or "",
                m.plate_number or "",
                p.payment_date or "",
                p.payment_type or "",
                p.payment_purpose or "",
                p.period_covered or "",
                p.amount,
                p.receipt_number or "",
                p.voucher or "",
                p.balance,
                p.payment_method or "",
                m.batch_number or "",
                p.notes or "",
            ]
        )

    # 3. Monthly Dues sheet
    dues_sheet = setup_sheet(
        "Monthly Dues",
        [
            "Member Code",
            "Member Full Name",
            "Plate Number",
            "Batch Number",
            "Period Covered",
            "Status",
            "Amount",
            "Notes",
        ],
        [18, 30, 18, 18, 28, 20, 16, 38],
    )
    dues_rows = (
        _db.session.query(OfficeMonthlyDue, OfficeMember)
        .join(OfficeMember, OfficeMember.id == OfficeMonthlyDue.member_id)
        .order_by(OfficeMonthlyDue.period, func.lower(OfficeMember.full_name))
        .all()
    )
    for d, m in dues_rows:
        dues_sheet.append(
            [
                m.member_code or "",
                m.full_name or "",
                m.plate_number or "",
                m.batch_number or "",
                d.period or "",
                d.status or "",
                d.amount,
                d.notes or "",
            ]
        )

    # 4. Documents sheet
    doc_sheet = setup_sheet(
        "Documents",
        [
            "Member Code",
            "Member Full Name",
            "Plate Number",
            "Document Type",
            "File Name",
            "Issue Date",
            "Expiry Date",
            "Notes",
        ],
        [18, 30, 18, 30, 40, 18, 18, 36],
    )
    doc_rows = (
        _db.session.query(
            OfficeMember.member_code,
            OfficeMember.full_name,
            OfficeMember.plate_number,
            OfficeDocument.document_type,
            OfficeDocument.original_filename,
            OfficeDocument.issue_date,
            OfficeDocument.expiry_date,
            OfficeDocument.mime_type,
            OfficeDocument.size_bytes,
            OfficeDocument.stored_filename,
            OfficeDocument.file_data.isnot(None),
        )
        .join(OfficeMember, OfficeMember.id == OfficeDocument.member_id)
        .order_by(func.lower(OfficeMember.full_name), OfficeDocument.created_at)
        .all()
    )
    for (
        member_code,
        full_name,
        plate_number,
        document_type,
        original_filename,
        issue_date,
        expiry_date,
        mime_type,
        size_bytes,
        stored_filename,
        has_file_data,
    ) in doc_rows:
        has_file = bool(has_file_data or stored_filename)
        upload_status = (
            f"Uploaded ({mime_type}, {size_bytes} bytes); stored securely in database."
            if has_file
            else "Listed only; no file uploaded."
        )
        doc_sheet.append(
            [
                member_code or "",
                full_name or "",
                plate_number or "",
                document_type or "",
                original_filename or "",
                issue_date or "",
                expiry_date or "",
                upload_status,
            ]
        )

    out = BytesIO()
    wb.save(out)
    out.seek(0)
    return out.getvalue()


def _serialize_member_summary(m):
    return {
        "id": m.id,
        "member_code": m.member_code,
        "id_number": m.id_number,
        "full_name": m.full_name,
        "address": m.address,
        "unit_name": m.unit_name,
        "vehicle_make": m.vehicle_make,
        "vehicle_model": m.vehicle_model,
        "plate_number": m.plate_number,
        "mv_file_number": m.mv_file_number,
        "motor_number": m.motor_number,
        "chassis_number": m.chassis_number,
        "franchise_case_number": m.franchise_case_number,
        "batch_number": m.batch_number,
        "monthly_dues_amount": m.monthly_dues_amount,
        "status": m.status,
    }


def _serialize_member_full(m):
    data = {"id": m.id, "created_at": m.created_at, "updated_at": m.updated_at}
    for field in MEMBER_FIELDS:
        data[field] = getattr(m, field)
    return data


def _serialize_payment(p, docs_by_id=None):
    receipt_doc = None
    doc_id = getattr(p, "receipt_document_id", None)
    if doc_id and docs_by_id:
        candidate = docs_by_id.get(doc_id)
        if candidate and (candidate.file_data or candidate.stored_filename):
            receipt_doc = candidate
    return {
        "id": p.id,
        "member_id": p.member_id,
        "payment_date": p.payment_date,
        "payment_type": p.payment_type,
        "payment_purpose": p.payment_purpose,
        "period_covered": p.period_covered,
        "amount": p.amount,
        "receipt_number": p.receipt_number,
        "voucher": p.voucher,
        "balance": p.balance,
        "payment_method": p.payment_method,
        "notes": p.notes,
        "receipt_document_id": receipt_doc.id if receipt_doc else "",
        "receipt_filename": receipt_doc.original_filename if receipt_doc else "",
        "created_at": p.created_at,
    }


def _serialize_due(d, docs_by_id=None):
    receipt_doc = None
    doc_id = getattr(d, "receipt_document_id", None)
    if doc_id and docs_by_id:
        candidate = docs_by_id.get(doc_id)
        if candidate and (candidate.file_data or candidate.stored_filename):
            receipt_doc = candidate
    return {
        "id": d.id,
        "member_id": d.member_id,
        "period": d.period,
        "status": d.status,
        "amount": d.amount,
        "notes": d.notes,
        "receipt_document_id": receipt_doc.id if receipt_doc else "",
        "receipt_filename": receipt_doc.original_filename if receipt_doc else "",
        "created_at": d.created_at,
        "updated_at": d.updated_at,
    }


def _serialize_document(doc):
    return {
        "id": doc.id,
        "document_type": doc.document_type,
        "original_filename": doc.original_filename,
        "mime_type": doc.mime_type,
        "size_bytes": doc.size_bytes,
        "uploaded": bool(doc.file_data or doc.stored_filename),
        "issue_date": doc.issue_date,
        "expiry_date": doc.expiry_date,
        "created_at": doc.created_at,
    }


def _require_auth(require_write=False, require_admin=False):
    user = _authenticated_user()
    if not user:
        raise ApiError("Sign in to continue.", 401)
    if require_write and user["role"] == "View only":
        raise ApiError("View-only accounts cannot change database records.", 403)
    if require_admin and user["role"] != "Admin":
        raise ApiError("Only an administrator can manage user accounts.", 403)
    return user


@office_db_bp.errorhandler(ApiError)
def _handle_api_error(err):
    payload = {"error": err.message}
    payload.update(err.extra)
    return _json_response(payload, err.status)


@office_db_bp.route("")
@office_db_bp.route("/")
def index():
    if request.args.get("auto") == "1" and session.get("logged_in"):
        session.pop("office_db_signed_out", None)
    resp = current_app.make_response(render_template("office_database.html"))
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


@office_db_bp.route("/api/status", methods=["GET"])
def api_status():
    OfficeUser = _models["OfficeUser"]
    user_count = OfficeUser.query.count()
    website_admin_logged_in = bool(session.get("logged_in"))
    user = _authenticated_user()
    return _json_response(
        {
            "setupRequired": (user_count == 0 and not website_admin_logged_in),
            "application": "Enasia Member Database",
            "hosting": False,
            "websiteAdminLoggedIn": website_admin_logged_in,
            "autoSignedIn": bool(user),
            "username": user["username"] if user else "",
            "role": user["role"] if user else "",
            "authMode": user["auth_mode"] if user else "",
            "hasStaffAccounts": user_count > 0,
        }
    )


@office_db_bp.route("/api/admin-resume", methods=["POST"])
def api_admin_resume():
    if not session.get("logged_in"):
        raise ApiError("Please sign in to the EnAsia Admin Dashboard first.", 401)
    session.pop("office_db_signed_out", None)
    return _json_response(
        {
            "username": session.get("admin_username") or "admin",
            "role": session.get("admin_role") or "Admin",
            "authMode": "website-admin",
        }
    )


@office_db_bp.route("/api/setup", methods=["POST"])
def api_setup():
    OfficeUser = _models["OfficeUser"]
    if OfficeUser.query.count() != 0:
        raise ApiError("The administrator account has already been created.", 409)
    if not session.get("logged_in") and not _is_local_request():
        raise ApiError(
            "Sign in to the EnAsia Admin Dashboard first to create staff accounts.",
            403,
        )
    body = _read_json_body()
    username = _validate_text(body.get("username", ""), "Username", required=True, max_len=50)
    password = _validate_text(body.get("password", ""), "Password", required=True, max_len=200)
    if not USERNAME_RE.match(username):
        raise ApiError(
            "Username must be 3-50 letters, numbers, dots, underscores, or hyphens.",
            400,
        )
    if len(password) < 6:
        raise ApiError("Password must be at least 6 characters.", 400)

    user_id = str(uuid.uuid4())
    user = OfficeUser(
        id=user_id,
        username=username,
        password_hash=generate_password_hash(password),
        role="Admin",
        created_at=_now_iso(),
    )
    _db.session.add(user)
    _db.session.commit()
    token = _create_token_session(user_id)
    session.pop("office_db_signed_out", None)
    return _json_response({"token": token, "username": username, "role": "Admin"}, 201)


@office_db_bp.route("/api/login", methods=["POST"])
def api_login():
    OfficeUser = _models["OfficeUser"]
    remote_addr = request.remote_addr or "unknown"
    now_ms = _now_ms()
    attempts = _login_attempts.get(remote_addr, {"count": 0, "last": 0})
    if attempts["count"] >= 10 and now_ms - attempts["last"] < 15 * 60 * 1000:
        raise ApiError("Too many sign-in attempts. Try again in 15 minutes.", 429)

    body = _read_json_body()
    username = _validate_text(body.get("username", ""), "Username", required=True, max_len=50)
    password = _validate_text(body.get("password", ""), "Password", required=True, max_len=200)

    user = OfficeUser.query.filter(
        func.lower(OfficeUser.username) == username.lower()
    ).first()
    if not user or not check_password_hash(user.password_hash, password):
        new_count = (
            attempts["count"] + 1
            if now_ms - attempts["last"] < 15 * 60 * 1000
            else 1
        )
        _login_attempts[remote_addr] = {"count": new_count, "last": now_ms}
        raise ApiError("Username or password is incorrect.", 401)

    _login_attempts.pop(remote_addr, None)
    token = _create_token_session(user.id)
    session["logged_in"] = True
    session["admin_user_id"] = user.id
    session["admin_username"] = user.username
    session["admin_role"] = user.role
    session.pop("office_db_signed_out", None)
    return _json_response(
        {"token": token, "username": user.username, "role": user.role}, 200
    )


@office_db_bp.route("/api/logout", methods=["POST"])
def api_logout():
    OfficeSession = _models["OfficeSession"]
    token_user = _get_token_user()
    if token_user and token_user.get("token_hash"):
        sess = _db.session.get(OfficeSession, token_user["token_hash"])
        if sess:
            _db.session.delete(sess)
            _db.session.commit()
    if session.get("logged_in"):
        session["office_db_signed_out"] = True
    return _json_response({"success": True})


@office_db_bp.route("/api/users", methods=["GET", "POST"])
def api_users():
    OfficeUser = _models["OfficeUser"]
    _require_auth(require_write=(request.method != "GET"), require_admin=True)

    if request.method == "GET":
        users = OfficeUser.query.order_by(func.lower(OfficeUser.username)).all()
        return _json_response(
            {
                "users": [
                    {
                        "id": u.id,
                        "username": u.username,
                        "role": u.role,
                        "created_at": u.created_at,
                    }
                    for u in users
                ]
            }
        )

    body = _read_json_body()
    username = _validate_text(body.get("username", ""), "Username", required=True, max_len=50)
    password = _validate_text(body.get("password", ""), "Password", required=True, max_len=200)
    role = _validate_text(body.get("role", ""), "Role", required=True, max_len=30)
    if not USERNAME_RE.match(username):
        raise ApiError(
            "Username must be 3-50 letters, numbers, dots, underscores, or hyphens.",
            400,
        )
    if len(password) < 6:
        raise ApiError("Password must be at least 6 characters.", 400)
    if role not in USER_ROLES:
        raise ApiError("Choose Admin, Editor, or View only.", 400)
    if OfficeUser.query.filter(
        func.lower(OfficeUser.username) == username.lower()
    ).first():
        raise ApiError("That username is already in use.", 409)

    user_id = str(uuid.uuid4())
    user = OfficeUser(
        id=user_id,
        username=username,
        password_hash=generate_password_hash(password),
        role=role,
        created_at=_now_iso(),
    )
    _db.session.add(user)
    _db.session.commit()
    return _json_response({"id": user_id, "username": username, "role": role}, 201)


@office_db_bp.route("/api/users/<user_id>", methods=["PUT", "DELETE"])
def api_user_item(user_id):
    OfficeUser = _models["OfficeUser"]
    _require_auth(require_write=True, require_admin=True)
    if not UUID_RE.match(user_id):
        raise ApiError("User account not found.", 404)

    target_user = _db.session.get(OfficeUser, user_id)
    if not target_user:
        raise ApiError("User account not found.", 404)

    if request.method == "DELETE":
        if target_user.role == "Admin":
            admin_count = OfficeUser.query.filter_by(role="Admin").count()
            if admin_count <= 1:
                raise ApiError("Cannot delete the last remaining Admin account.", 400)
        _models["OfficeSession"].query.filter_by(user_id=target_user.id).delete()
        _db.session.delete(target_user)
        _db.session.commit()
        return _json_response({"success": True})

    body = _read_json_body()
    new_role = body.get("role")
    new_password = body.get("password")

    if new_role is not None:
        role_clean = _validate_text(new_role, "Role", required=True, max_len=30)
        if role_clean not in USER_ROLES:
            raise ApiError("Choose Admin, Editor, or View only.", 400)
        if target_user.role == "Admin" and role_clean != "Admin":
            admin_count = OfficeUser.query.filter_by(role="Admin").count()
            if admin_count <= 1:
                raise ApiError("At least one Admin account must remain.", 400)
        target_user.role = role_clean

    if new_password is not None and str(new_password).strip() != "":
        pw_clean = _validate_text(new_password, "Password", required=True, max_len=200)
        if len(pw_clean) < 6:
            raise ApiError("Password must be at least 6 characters.", 400)
        target_user.password_hash = generate_password_hash(pw_clean)

    _db.session.commit()
    return _json_response(
        {"id": target_user.id, "username": target_user.username, "role": target_user.role}
    )


def _credentials_member_sort_key(m):
    code = (getattr(m, "member_code", "") or "").strip()
    match = re.search(r"(\d+)$", code)
    return (
        0 if match else 1,
        int(match.group(1)) if match else 999999999,
        code.lower(),
        (getattr(m, "full_name", "") or "").strip().lower(),
    )


def _build_credentials_workbook(search=""):
    OfficeMember = _models["OfficeMember"]
    sync_all_office_members_to_portal()
    ensure_unique_member_passwords(force_all=False)
    portal_by_code = {}
    if _portal_member_model is not None:
        portal_by_code = {
            (pm.member_code or "").strip().lower(): pm
            for pm in _portal_member_model.query.all()
            if pm.member_code
        }

    wb = Workbook()
    wb.remove(wb.active)
    wb.properties.creator = "Enasia Transport"
    wb.properties.title = "Enasia Member Portal Credentials"
    wb.properties.subject = "Enasia Transport member portal login credentials"

    ws = wb.create_sheet(title="Member Credentials")
    ws.freeze_panes = "A2"
    headers = [
        "Name",
        "Member code",
        "Password",
        "Website",
        "How to",
        "Note:",
        "Copy-Paste Message",
    ]
    widths = [34, 16, 22, 22, 22, 44, 62]
    ws.append(headers)
    ws.row_dimensions[1].height = 30

    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill(
        start_color="174A63", end_color="174A63", fill_type="solid"
    )
    header_alignment = Alignment(vertical="center", wrap_text=True)
    body_alignment = Alignment(vertical="center", wrap_text=True)

    for idx, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = width
        cell = ws.cell(row=1, column=idx)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = header_alignment
    ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}1"

    members = sorted(OfficeMember.query.all(), key=_credentials_member_sort_key)
    if search:
        members = [m for m in members if _member_matches_search(m, search)]

    for row_idx, m in enumerate(members, start=2):
        name = (m.full_name or "").strip()
        code = (m.member_code or "").strip()
        pm = portal_by_code.get(code.lower()) if code else None
        temp_pw = (getattr(pm, "initial_password", None) or "").strip() if pm else ""
        if temp_pw:
            pw_col = temp_pw
            msg = (
                f"Hi {name}, here is your EnAsia Member Portal login:\n"
                f"Website: enasiatransport.com (click Members Portal)\n"
                f"Member Code: {code}\n"
                f"Password: {temp_pw}\n"
                f"Note: Kindly change your password upon first log in."
            )
        else:
            pw_col = "Already changed by member"
            msg = (
                f"Hi {name}, your EnAsia Member Portal account ({code}) already has a personal password set.\n"
                f"Website: enasiatransport.com (click Members Portal)\n"
                f"If you forgot it, please contact EnAsia Admin to reset it."
            )
        ws.append(
            [
                name,
                code,
                pw_col,
                "enasiatransport.com",
                "click members portal",
                "kindly change your password upon first log in",
                msg,
            ]
        )
        ws.row_dimensions[row_idx].height = 78
        for col_idx in range(1, len(headers) + 1):
            ws.cell(row=row_idx, column=col_idx).alignment = body_alignment

    out = BytesIO()
    wb.save(out)
    out.seek(0)
    return out.getvalue()


@office_db_bp.route("/api/export", methods=["GET"])
def api_export():
    _require_auth(require_write=False)
    xlsx_bytes = _build_export_workbook()
    return Response(
        xlsx_bytes,
        status=200,
        headers={
            "Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "Content-Length": str(len(xlsx_bytes)),
            "Content-Disposition": "attachment; filename*=UTF-8''Enasia-Member-Database.xlsx",
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@office_db_bp.route("/api/export-credentials", methods=["GET"])
def api_export_credentials():
    _require_auth(require_write=True)
    search = (request.args.get("search") or "").strip()
    xlsx_bytes = _build_credentials_workbook(search=search)
    slug = re.sub(r"[^a-z0-9]+", "-", search.lower()).strip("-")[:30] if search else ""
    filename = (
        f"Enasia-Member-Credentials-{slug}.xlsx"
        if slug
        else "Enasia-Member-Credentials.xlsx"
    )
    return Response(
        xlsx_bytes,
        status=200,
        headers={
            "Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "Content-Length": str(len(xlsx_bytes)),
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}",
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


def _member_matches_search(m, raw_search):
    """Match member fields with exact batch number matching and word/number boundaries."""
    q = " ".join((raw_search or "").strip().lower().split())
    if not q:
        return True

    batch_val = " ".join((m.batch_number or "").strip().lower().split())
    if q.startswith("batch"):
        if q == "batch":
            return bool(batch_val)
        if re.fullmatch(r"batch\s+\d+", q):
            return batch_val == q
        return batch_val == q or (
            batch_val.startswith(q)
            and (len(batch_val) == len(q) or not batch_val[len(q)].isdigit())
        )

    pattern_str = r"(?:^|[\s\-./,(])" + re.escape(q)
    if q[-1].isdigit():
        pattern_str += r"(?!\d)"
    pattern = re.compile(pattern_str, re.IGNORECASE)

    fields = (
        m.full_name or "",
        m.member_code or "",
        m.plate_number or "",
        m.mv_file_number or "",
        m.motor_number or "",
        m.chassis_number or "",
        m.franchise_case_number or "",
        m.batch_number or "",
        m.id_number or "",
        m.driver_license_number or "",
    )
    return any(pattern.search(" ".join(f.strip().split())) for f in fields if f)


@office_db_bp.route("/api/members/next-codes", methods=["GET"])
def api_members_next_codes():
    _require_auth()
    return _json_response(
        {
            "member_code": generate_next_office_member_code(),
            "id_number": generate_next_office_id_number(),
        }
    )


@office_db_bp.route("/api/members/auto-assign-codes", methods=["POST"])
def api_members_auto_assign_codes():
    _require_auth(require_admin=True)
    result = assign_sequential_member_codes_by_batch(force=True)
    return _json_response({"ok": True, **result})


@office_db_bp.route("/api/members", methods=["GET", "POST"])
def api_members():
    OfficeMember = _models["OfficeMember"]
    _require_auth(require_write=(request.method != "GET"))

    if request.method == "GET":
        search = (request.args.get("search") or "").strip()
        all_ordered = sorted(OfficeMember.query.all(), key=_member_batch_sort_key)
        if search:
            members = [
                m for m in all_ordered if _member_matches_search(m, search)
            ][:500]
        else:
            members = all_ordered[:500]
        return _json_response(
            {"members": [_serialize_member_summary(m) for m in members]}
        )

    member_data = _validate_member(_read_json_body())
    if not member_data["member_code"]:
        member_data["member_code"] = generate_next_office_member_code()
    else:
        member_data["member_code"] = member_data["member_code"].upper()
    if not member_data["id_number"]:
        member_data["id_number"] = generate_next_office_id_number()
    if OfficeMember.query.filter(
        func.lower(OfficeMember.member_code) == member_data["member_code"].lower()
    ).first():
        raise ApiError("That member code is already in use.", 409)

    member_id = str(uuid.uuid4())
    ts = _now_iso()
    new_member = OfficeMember(
        id=member_id,
        created_at=ts,
        updated_at=ts,
        **member_data,
    )
    _db.session.add(new_member)
    _sync_office_member_to_portal(new_member)
    _db.session.commit()
    return _json_response(
        {
            "id": member_id,
            "member_code": new_member.member_code,
            "id_number": new_member.id_number,
        },
        201,
    )


@office_db_bp.route("/api/members/<member_id>", methods=["GET", "PUT", "DELETE"])
def api_member_detail(member_id):
    OfficeMember = _models["OfficeMember"]
    OfficePayment = _models["OfficePayment"]
    OfficeMonthlyDue = _models["OfficeMonthlyDue"]
    OfficeDocument = _models["OfficeDocument"]

    if request.method == "DELETE":
        _require_auth(require_admin=True)
    else:
        _require_auth(require_write=(request.method != "GET"))
    if not UUID_RE.match(member_id):
        raise ApiError("Member not found.", 404)

    member = _db.session.get(OfficeMember, member_id)
    if not member:
        raise ApiError("Member not found.", 404)

    if request.method == "DELETE":
        member_doc_ids = [
            row[0]
            for row in _db.session.query(OfficeDocument.id)
            .filter_by(member_id=member.id)
            .all()
        ]
        if member_doc_ids:
            OfficePayment.query.filter(
                OfficePayment.receipt_document_id.in_(member_doc_ids)
            ).update({"receipt_document_id": None}, synchronize_session=False)
            OfficeMonthlyDue.query.filter(
                OfficeMonthlyDue.receipt_document_id.in_(member_doc_ids)
            ).update({"receipt_document_id": None}, synchronize_session=False)
        OfficePayment.query.filter_by(member_id=member.id).delete(
            synchronize_session=False
        )
        OfficeMonthlyDue.query.filter_by(member_id=member.id).delete(
            synchronize_session=False
        )
        OfficeDocument.query.filter_by(member_id=member.id).delete(
            synchronize_session=False
        )
        if _portal_member_model is not None and (member.member_code or "").strip():
            PortalMember = _portal_member_model
            portal_member = PortalMember.query.filter(
                func.lower(PortalMember.member_code) == member.member_code.strip().lower()
            ).first()
            if portal_member is not None:
                _db.session.delete(portal_member)
        _db.session.delete(member)
        _db.session.commit()
        return _json_response({"success": True})

    if request.method == "GET":
        payments = (
            OfficePayment.query.filter_by(member_id=member.id)
            .order_by(OfficePayment.payment_date.desc(), OfficePayment.created_at.desc())
            .all()
        )
        monthly_dues = (
            OfficeMonthlyDue.query.filter_by(member_id=member.id)
            .order_by(OfficeMonthlyDue.period.desc())
            .all()
        )
        documents = (
            OfficeDocument.query.filter_by(member_id=member.id)
            .order_by(OfficeDocument.created_at.desc())
            .all()
        )
        totals_rows = (
            _db.session.query(
                OfficePayment.payment_type, func.sum(OfficePayment.amount)
            )
            .filter(OfficePayment.member_id == member.id)
            .group_by(OfficePayment.payment_type)
            .all()
        )
        totals = [
            {"payment_type": p_type, "total": float(total or 0.0)}
            for p_type, total in totals_rows
        ]
        docs_by_id = {doc.id: doc for doc in documents}
        return _json_response(
            {
                "member": _serialize_member_full(member),
                "payments": [_serialize_payment(p, docs_by_id) for p in payments],
                "monthlyDues": [_serialize_due(d, docs_by_id) for d in monthly_dues],
                "documents": [_serialize_document(doc) for doc in documents],
                "totals": totals,
            }
        )

    member_data = _validate_member(_read_json_body())
    if not member_data["member_code"]:
        member_data["member_code"] = member.member_code or generate_next_office_member_code()
    else:
        member_data["member_code"] = member_data["member_code"].upper()
    if not member_data["id_number"]:
        member_data["id_number"] = member.id_number or generate_next_office_id_number()
    conflict = OfficeMember.query.filter(
        func.lower(OfficeMember.member_code) == member_data["member_code"].lower(),
        OfficeMember.id != member.id,
    ).first()
    if conflict:
        raise ApiError("That member code is already in use.", 409)

    old_code = member.member_code
    for field in MEMBER_FIELDS:
        setattr(member, field, member_data[field])
    member.updated_at = _now_iso()
    _sync_office_member_to_portal(member, old_code=old_code)
    _db.session.commit()
    return _json_response({"success": True})


@office_db_bp.route("/api/members/<member_id>/pami", methods=["PATCH"])
def api_update_member_pami(member_id):
    _require_auth(require_write=True)
    if not UUID_RE.match(member_id):
        raise ApiError("Member not found.", 404)
    OfficeMember = _models["OfficeMember"]
    member = _db.session.get(OfficeMember, member_id)
    if not member:
        raise ApiError("Member not found.", 404)
    body = _read_json_body()
    pami_status = _validate_text(
        body.get("pami_status", "") or "", "PAMI", required=False, max_len=255
    ) or "N/A"
    member.pami_status = pami_status
    member.updated_at = _now_iso()
    _db.session.commit()
    return _json_response({"success": True, "pami_status": member.pami_status})


def _payment_receipt_doc_type(payment_data):
    label = (
        payment_data.get("payment_purpose")
        or payment_data.get("payment_type")
        or "Payment"
    ).strip()
    return f"Receipt - {label}"[:100]


def _due_receipt_doc_type(due_data):
    period = (due_data.get("period") or "").strip()
    label = f"Monthly Dues {period}".strip() if period else "Monthly Dues"
    return f"Receipt - {label}"[:100]


def _is_auto_receipt_doc(doc):
    return bool(doc and (doc.document_type or "").startswith("Receipt - "))


def _doc_referenced_elsewhere(doc_id, exclude_payment_id=None, exclude_due_id=None):
    if not doc_id:
        return False
    OfficePayment = _models["OfficePayment"]
    OfficeMonthlyDue = _models["OfficeMonthlyDue"]
    pay_q = OfficePayment.query.filter(OfficePayment.receipt_document_id == doc_id)
    if exclude_payment_id:
        pay_q = pay_q.filter(OfficePayment.id != exclude_payment_id)
    if pay_q.first():
        return True
    due_q = OfficeMonthlyDue.query.filter(OfficeMonthlyDue.receipt_document_id == doc_id)
    if exclude_due_id:
        due_q = due_q.filter(OfficeMonthlyDue.id != exclude_due_id)
    return bool(due_q.first())


def _resolve_existing_receipt_doc(member_id, raw_doc_id):
    if raw_doc_id in (None, ""):
        return None
    doc_id = _validate_text(str(raw_doc_id), "Linked receipt document", max_len=64)
    if not doc_id:
        return None
    if not UUID_RE.match(doc_id):
        raise ApiError("Selected receipt document was not found for this member.", 400)
    OfficeDocument = _models["OfficeDocument"]
    doc = OfficeDocument.query.filter_by(id=doc_id, member_id=member_id).first()
    if not doc or not (doc.file_data or doc.stored_filename):
        raise ApiError("Selected receipt document was not found or has no uploaded file.", 400)
    return doc


def _maybe_delete_unreferenced_auto_receipt(doc, exclude_payment_id=None, exclude_due_id=None):
    if (
        doc is not None
        and _is_auto_receipt_doc(doc)
        and not _doc_referenced_elsewhere(
            doc.id,
            exclude_payment_id=exclude_payment_id,
            exclude_due_id=exclude_due_id,
        )
    ):
        _db.session.delete(doc)


def _apply_receipt_update(
    member_id,
    body,
    doc_type,
    issue_date="",
    current_doc_id=None,
    exclude_payment_id=None,
    exclude_due_id=None,
):
    OfficeDocument = _models["OfficeDocument"]
    linked_doc = (
        OfficeDocument.query.filter_by(id=current_doc_id, member_id=member_id).first()
        if current_doc_id
        else None
    )
    receipt_file = body.get("receipt_file")
    if isinstance(receipt_file, dict) and receipt_file:
        can_replace_in_place = (
            linked_doc is not None
            and _is_auto_receipt_doc(linked_doc)
            and not _doc_referenced_elsewhere(
                linked_doc.id,
                exclude_payment_id=exclude_payment_id,
                exclude_due_id=exclude_due_id,
            )
        )
        doc = _build_verified_office_document(
            member_id,
            {
                **receipt_file,
                "document_type": doc_type,
                "issue_date": issue_date or "",
                "expiry_date": "",
            },
            existing_doc=linked_doc if can_replace_in_place else None,
        )
        if not can_replace_in_place:
            _db.session.add(doc)
        return doc.id
    if body.get("remove_receipt"):
        _maybe_delete_unreferenced_auto_receipt(
            linked_doc,
            exclude_payment_id=exclude_payment_id,
            exclude_due_id=exclude_due_id,
        )
        return None
    raw_link = body.get("receipt_document_id")
    if raw_link not in (None, ""):
        target_doc = _resolve_existing_receipt_doc(member_id, raw_link)
        return target_doc.id if target_doc else current_doc_id
    return current_doc_id


@office_db_bp.route("/api/payments", methods=["POST"])
def api_payments_create():
    OfficeMember = _models["OfficeMember"]
    OfficePayment = _models["OfficePayment"]
    _require_auth(require_write=True)

    body = _read_json_body()
    member_id = _validate_text(
        body.get("member_id", ""), "Member", required=True, max_len=64
    )
    if not _db.session.get(OfficeMember, member_id):
        raise ApiError("Member not found.", 404)

    payment_data = _validate_payment(body)
    receipt_document_id = _apply_receipt_update(
        member_id,
        body,
        _payment_receipt_doc_type(payment_data),
        issue_date=payment_data.get("payment_date") or "",
    )

    payment_id = str(uuid.uuid4())
    _db.session.add(
        OfficePayment(
            id=payment_id,
            member_id=member_id,
            receipt_document_id=receipt_document_id,
            created_at=_now_iso(),
            **payment_data,
        )
    )
    _db.session.commit()
    return _json_response(
        {"id": payment_id, "receipt_document_id": receipt_document_id or ""}, 201
    )


@office_db_bp.route("/api/payments/<payment_id>", methods=["PUT", "DELETE"])
def api_payment_item(payment_id):
    OfficePayment = _models["OfficePayment"]
    OfficeDocument = _models["OfficeDocument"]
    _require_auth(require_write=True)
    if not UUID_RE.match(payment_id):
        raise ApiError("Payment not found.", 404)

    existing = _db.session.get(OfficePayment, payment_id)
    if not existing:
        raise ApiError("Payment not found.", 404)

    if request.method == "DELETE":
        if existing.receipt_document_id:
            linked_doc = OfficeDocument.query.filter_by(
                id=existing.receipt_document_id,
                member_id=existing.member_id,
            ).first()
            _maybe_delete_unreferenced_auto_receipt(
                linked_doc, exclude_payment_id=existing.id
            )
        _db.session.delete(existing)
        _db.session.commit()
        return _json_response({"success": True})

    body = _read_json_body()
    payment_data = _validate_payment(
        body,
        allow_legacy_monthly_dues=(existing.payment_type == "Monthly Dues"),
    )
    for k, v in payment_data.items():
        setattr(existing, k, v)

    existing.receipt_document_id = _apply_receipt_update(
        existing.member_id,
        body,
        _payment_receipt_doc_type(payment_data),
        issue_date=payment_data.get("payment_date") or "",
        current_doc_id=existing.receipt_document_id,
        exclude_payment_id=existing.id,
    )

    _db.session.commit()
    return _json_response(
        {"success": True, "receipt_document_id": existing.receipt_document_id or ""}
    )


@office_db_bp.route("/api/monthly-dues", methods=["POST"])
def api_monthly_dues_create():
    OfficeMember = _models["OfficeMember"]
    OfficeMonthlyDue = _models["OfficeMonthlyDue"]
    _require_auth(require_write=True)

    body = _read_json_body()
    member_id = _validate_text(
        body.get("member_id", ""), "Member", required=True, max_len=64
    )
    if not _db.session.get(OfficeMember, member_id):
        raise ApiError("Member not found.", 404)

    due_data = _validate_monthly_due(body)
    ts = _now_iso()
    existing = OfficeMonthlyDue.query.filter_by(
        member_id=member_id, period=due_data["period"]
    ).first()
    if existing:
        existing.status = due_data["status"]
        existing.amount = due_data["amount"]
        existing.notes = due_data["notes"]
        existing.updated_at = ts
        existing.receipt_document_id = _apply_receipt_update(
            member_id,
            body,
            _due_receipt_doc_type(due_data),
            current_doc_id=existing.receipt_document_id,
            exclude_due_id=existing.id,
        )
        due_id = existing.id
        rec_doc_id = existing.receipt_document_id
    else:
        rec_doc_id = _apply_receipt_update(
            member_id,
            body,
            _due_receipt_doc_type(due_data),
        )
        due_id = str(uuid.uuid4())
        _db.session.add(
            OfficeMonthlyDue(
                id=due_id,
                member_id=member_id,
                period=due_data["period"],
                status=due_data["status"],
                amount=due_data["amount"],
                notes=due_data["notes"],
                receipt_document_id=rec_doc_id,
                created_at=ts,
                updated_at=ts,
            )
        )
    _db.session.commit()
    return _json_response(
        {"success": True, "id": due_id, "receipt_document_id": rec_doc_id or ""}, 201
    )


@office_db_bp.route("/api/monthly-dues/<due_id>", methods=["PUT", "DELETE"])
def api_monthly_dues_item(due_id):
    OfficeMonthlyDue = _models["OfficeMonthlyDue"]
    OfficeDocument = _models["OfficeDocument"]
    _require_auth(require_write=True)
    if not UUID_RE.match(due_id):
        raise ApiError("Monthly dues status not found.", 404)

    existing = _db.session.get(OfficeMonthlyDue, due_id)
    if not existing:
        raise ApiError("Monthly dues status not found.", 404)

    if request.method == "DELETE":
        if existing.receipt_document_id:
            linked_doc = OfficeDocument.query.filter_by(
                id=existing.receipt_document_id,
                member_id=existing.member_id,
            ).first()
            _maybe_delete_unreferenced_auto_receipt(
                linked_doc, exclude_due_id=existing.id
            )
        _db.session.delete(existing)
        _db.session.commit()
        return _json_response({"success": True})

    body = _read_json_body()
    due_data = _validate_monthly_due(body)
    conflict = OfficeMonthlyDue.query.filter(
        OfficeMonthlyDue.member_id == existing.member_id,
        OfficeMonthlyDue.period == due_data["period"],
        OfficeMonthlyDue.id != existing.id,
    ).first()
    if conflict:
        raise ApiError("A monthly dues status already exists for that period.", 409)

    existing.period = due_data["period"]
    existing.status = due_data["status"]
    existing.amount = due_data["amount"]
    existing.notes = due_data["notes"]
    existing.updated_at = _now_iso()
    existing.receipt_document_id = _apply_receipt_update(
        existing.member_id,
        body,
        _due_receipt_doc_type(due_data),
        current_doc_id=existing.receipt_document_id,
        exclude_due_id=existing.id,
    )
    _db.session.commit()
    return _json_response(
        {"success": True, "receipt_document_id": existing.receipt_document_id or ""}
    )


def _build_verified_office_document(member_id, item, existing_doc=None):
    OfficeDocument = _models["OfficeDocument"]
    raw_filename = _validate_text(
        item.get("filename", ""), "File name", required=True, max_len=255
    )
    filename = re.sub(r"[\x00-\x1f]", "_", os.path.basename(raw_filename))
    default_type = os.path.splitext(filename)[0][:100] or "Document"
    document_type = _validate_text(
        item.get("document_type")
        or (existing_doc.document_type if existing_doc else default_type),
        "Document type",
        required=True,
        max_len=100,
    )
    issue_date = _validate_date(
        item.get("issue_date")
        if item.get("issue_date") is not None
        else (existing_doc.issue_date if existing_doc else ""),
        "Issue date",
    )
    expiry_date = _validate_date(
        item.get("expiry_date")
        if item.get("expiry_date") is not None
        else (existing_doc.expiry_date if existing_doc else ""),
        "Expiry date",
    )
    mime_type = _validate_text(
        item.get("mime_type", ""), "File type", required=True, max_len=100
    )
    ext = os.path.splitext(filename)[1].lower()
    if ext not in ALLOWED_DOC_EXTENSIONS:
        raise ApiError(f'"{filename}": Upload PDF, JPG, JFIF, or PNG documents only.', 400)
    # Always derive the stored content type from the file extension so JFIF screenshots
    # (which browsers report inconsistently) are saved and displayed as normal JPEG images.
    mime_type = _doc_mime_from_ext(ext)

    b64_content = item.get("content_base64")
    if not isinstance(b64_content, str) or not BASE64_RE.match(b64_content):
        raise ApiError(f'"{filename}": Document file content is invalid.', 400)
    try:
        content = base64.b64decode(b64_content, validate=True)
    except Exception:
        raise ApiError(f'"{filename}": Document file content is invalid.', 400)

    if not content or len(content) > MAX_UPLOAD_BYTES:
        raise ApiError(
            f'"{filename}": Documents must be between 1 byte and 20 MB.', 400
        )

    sig_ok = (
        (ext == ".pdf" and content[:5] == b"%PDF-")
        or (ext in JPEG_EXTENSIONS and content[:3] == b"\xff\xd8\xff")
        or (ext == ".png" and content[:8] == b"\x89PNG\r\n\x1a\n")
    )
    if not sig_ok:
        raise ApiError(
            f'"{filename}": The uploaded file content does not match its file type.',
            400,
        )

    new_uuid = str(uuid.uuid4())
    stored_filename = f"{new_uuid}{ext}"
    if existing_doc:
        existing_doc.document_type = document_type
        existing_doc.original_filename = filename
        existing_doc.stored_filename = stored_filename
        existing_doc.file_data = content
        existing_doc.mime_type = mime_type
        existing_doc.size_bytes = len(content)
        existing_doc.issue_date = issue_date
        existing_doc.expiry_date = expiry_date
        return existing_doc

    return OfficeDocument(
        id=new_uuid,
        member_id=member_id,
        document_type=document_type,
        original_filename=filename,
        stored_filename=stored_filename,
        file_data=content,
        mime_type=mime_type,
        size_bytes=len(content),
        issue_date=issue_date,
        expiry_date=expiry_date,
        created_at=_now_iso(),
    )


@office_db_bp.route("/api/members/<member_id>/documents", methods=["POST"])
@office_db_bp.route("/api/members/<member_id>/documents/batch", methods=["POST"])
def api_member_documents_upload(member_id):
    OfficeMember = _models["OfficeMember"]
    OfficeDocument = _models["OfficeDocument"]
    _require_auth(require_write=True)
    if not UUID_RE.match(member_id) or not _db.session.get(OfficeMember, member_id):
        raise ApiError("Member not found.", 404)

    body = _read_json_body()

    # Batch upload of multiple documents
    if isinstance(body.get("documents"), list):
        items = body["documents"]
        if not items:
            raise ApiError("Choose at least one PDF, JPG, JFIF, or PNG document to upload.", 400)
        if len(items) > 50:
            raise ApiError("You can upload up to 50 documents at a time.", 400)

        created_ids = []
        try:
            for item in items:
                if not isinstance(item, dict):
                    raise ApiError("Invalid document item.", 400)
                doc = _build_verified_office_document(member_id, item)
                _db.session.add(doc)
                created_ids.append(doc.id)
            _db.session.commit()
        except Exception:
            _db.session.rollback()
            raise
        return _json_response({"ids": created_ids, "count": len(created_ids)}, 201)

    doc_id_in = _validate_text(body.get("document_id") or "", "Document ID", max_len=64)
    existing_doc = None
    if doc_id_in:
        existing_doc = OfficeDocument.query.filter_by(
            id=doc_id_in, member_id=member_id
        ).first()
        if not existing_doc:
            raise ApiError("Document not found for this member.", 404)

    doc = _build_verified_office_document(member_id, body, existing_doc=existing_doc)
    if not existing_doc:
        _db.session.add(doc)
    _db.session.commit()
    return _json_response({"id": doc.id}, 200 if existing_doc else 201)


@office_db_bp.route("/api/documents/<document_id>", methods=["GET", "PUT", "DELETE"])
def api_document_item(document_id):
    OfficeDocument = _models["OfficeDocument"]
    _require_auth(require_write=(request.method != "GET"))
    if not UUID_RE.match(document_id):
        raise ApiError("Document not found.", 404)

    doc = _db.session.get(OfficeDocument, document_id)
    if not doc:
        raise ApiError("Document not found.", 404)

    if request.method == "PUT":
        body = _read_json_body()
        doc.document_type = _validate_text(
            body.get("document_type", "") or "",
            "Document type",
            required=True,
            max_len=100,
        )
        doc.issue_date = _validate_date(body.get("issue_date", "") or "", "Issue date")
        doc.expiry_date = _validate_date(
            body.get("expiry_date", "") or "", "Expiry date"
        )
        _db.session.commit()
        return _json_response({"success": True})

    if request.method == "DELETE":
        _models["OfficePayment"].query.filter_by(
            receipt_document_id=doc.id
        ).update({"receipt_document_id": None})
        _models["OfficeMonthlyDue"].query.filter_by(
            receipt_document_id=doc.id
        ).update({"receipt_document_id": None})
        _db.session.delete(doc)
        _db.session.commit()
        return _json_response({"success": True})

    if not doc.file_data:
        raise ApiError(
            "This document is listed in the import workbook but has not been uploaded yet.",
            404,
        )
    encoded_name = quote(doc.original_filename or "member-document")
    return Response(
        doc.file_data,
        status=200,
        headers={
            "Content-Type": doc.mime_type or "application/octet-stream",
            "Content-Length": str(len(doc.file_data)),
            "Content-Disposition": f"attachment; filename*=UTF-8''{encoded_name}",
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@office_db_bp.route("/api/import/preview", methods=["POST"])
@office_db_bp.route("/api/import/commit", methods=["POST"])
def api_import():
    OfficeImportBatch = _models["OfficeImportBatch"]
    _require_auth(require_write=True)

    body = _read_json_body()
    b64 = body.get("workbook_base64")
    if not isinstance(b64, str) or not BASE64_RE.match(b64):
        raise ApiError("Select a valid Excel workbook.", 400)
    try:
        raw_bytes = base64.b64decode(b64, validate=True)
    except Exception:
        raise ApiError("Select a valid Excel workbook.", 400)

    if not raw_bytes or len(raw_bytes) > MAX_UPLOAD_BYTES:
        raise ApiError("Excel workbooks must be between 1 byte and 20 MB.", 400)

    sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
    try:
        imported = _parse_workbook(raw_bytes)
    except Exception:
        raise ApiError(
            "The selected file could not be read as an Excel workbook.", 400
        )

    if not imported["counts"]["members"]:
        imported["errors"].insert(
            0, 'The workbook has no member rows. Add rows to the "Members" sheet.'
        )
    if imported["errors"]:
        return _json_response(
            {"counts": imported["counts"], "errors": imported["errors"]}, 400
        )

    already_imported = bool(_db.session.get(OfficeImportBatch, sha256_hex))
    if request.path.endswith("/commit"):
        if already_imported:
            raise ApiError(
                "This exact workbook has already been imported. Importing it again could duplicate payments.",
                409,
            )
        summary = _apply_import(imported, sha256_hex)
        return _json_response({"imported": summary}, 200)

    return _json_response(
        {
            "counts": imported["counts"],
            "ready": True,
            "alreadyImported": already_imported,
        },
        200,
    )




def _natural_sort_key(text_val):
    norm = re.sub(r"^bacth\b", "batch", (text_val or "").strip(), flags=re.IGNORECASE)
    return [
        (0, int(tok)) if tok.isdigit() else (1, tok.lower())
        for tok in re.split(r"(\d+)", norm)
        if tok
    ]


@office_db_bp.route("/folders")
def folders_page():
    if request.args.get("auto") == "1" and session.get("logged_in"):
        session.pop("office_db_signed_out", None)
    resp = current_app.make_response(render_template("office_folders.html"))
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


@office_db_bp.route("/api/folders", methods=["GET", "POST"])
def api_folders():
    OfficeFolder = _models["OfficeFolder"]
    OfficeFolderDocument = _models["OfficeFolderDocument"]
    _require_auth(require_write=(request.method != "GET"))

    if request.method == "GET":
        folders = OfficeFolder.query.all()
        stats_rows = (
            _db.session.query(
                OfficeFolderDocument.folder_id,
                func.count(OfficeFolderDocument.id),
                func.coalesce(func.sum(OfficeFolderDocument.size_bytes), 0),
            )
            .group_by(OfficeFolderDocument.folder_id)
            .all()
        )
        stats_map = {
            f_id: (int(cnt or 0), int(total_b or 0))
            for f_id, cnt, total_b in stats_rows
        }
        folders_sorted = sorted(folders, key=lambda f: _natural_sort_key(f.name))
        return _json_response(
            {
                "folders": [
                    {
                        "id": f.id,
                        "name": f.name,
                        "description": f.description,
                        "document_count": stats_map.get(f.id, (0, 0))[0],
                        "total_bytes": stats_map.get(f.id, (0, 0))[1],
                        "created_at": f.created_at,
                        "updated_at": f.updated_at,
                    }
                    for f in folders_sorted
                ]
            }
        )

    body = _read_json_body()
    name = _validate_text(body.get("name", ""), "Folder name", required=True, max_len=150)
    description = _validate_text(body.get("description", "") or "", "Description", max_len=500)

    if OfficeFolder.query.filter(func.lower(OfficeFolder.name) == name.lower()).first():
        raise ApiError(f'A folder named "{name}" already exists.', 409)

    folder_id = str(uuid.uuid4())
    ts = _now_iso()
    folder = OfficeFolder(
        id=folder_id,
        name=name,
        description=description,
        created_at=ts,
        updated_at=ts,
    )
    _db.session.add(folder)
    _db.session.commit()
    return _json_response({"id": folder_id, "name": name, "description": description}, 201)


@office_db_bp.route("/api/folders/<folder_id>", methods=["GET", "PUT", "DELETE"])
def api_folder_item(folder_id):
    OfficeFolder = _models["OfficeFolder"]
    OfficeFolderDocument = _models["OfficeFolderDocument"]
    _require_auth(require_write=(request.method != "GET"))
    if not UUID_RE.match(folder_id):
        raise ApiError("Folder not found.", 404)

    folder = _db.session.get(OfficeFolder, folder_id)
    if not folder:
        raise ApiError("Folder not found.", 404)

    if request.method == "GET":
        docs = (
            OfficeFolderDocument.query.filter_by(folder_id=folder.id)
            .order_by(OfficeFolderDocument.created_at.desc())
            .all()
        )
        total_bytes = sum(int(d.size_bytes or 0) for d in docs)
        return _json_response(
            {
                "folder": {
                    "id": folder.id,
                    "name": folder.name,
                    "description": folder.description,
                    "document_count": len(docs),
                    "total_bytes": total_bytes,
                    "created_at": folder.created_at,
                    "updated_at": folder.updated_at,
                },
                "documents": [
                    {
                        "id": d.id,
                        "folder_id": d.folder_id,
                        "title": d.title,
                        "original_filename": d.original_filename,
                        "mime_type": d.mime_type,
                        "size_bytes": d.size_bytes,
                        "notes": d.notes,
                        "created_at": d.created_at,
                    }
                    for d in docs
                ],
            }
        )

    if request.method == "DELETE":
        OfficeFolderDocument.query.filter_by(folder_id=folder.id).delete()
        _db.session.delete(folder)
        _db.session.commit()
        return _json_response({"success": True})

    body = _read_json_body()
    name = _validate_text(body.get("name", ""), "Folder name", required=True, max_len=150)
    description = _validate_text(body.get("description", "") or "", "Description", max_len=500)
    conflict = OfficeFolder.query.filter(
        func.lower(OfficeFolder.name) == name.lower(),
        OfficeFolder.id != folder.id,
    ).first()
    if conflict:
        raise ApiError(f'A folder named "{name}" already exists.', 409)

    folder.name = name
    folder.description = description
    folder.updated_at = _now_iso()
    _db.session.commit()
    return _json_response({"id": folder.id, "name": folder.name, "description": folder.description})


def _build_verified_folder_document(folder_id, item):
    OfficeFolderDocument = _models["OfficeFolderDocument"]
    raw_filename = _validate_text(
        item.get("filename", ""), "File name", required=True, max_len=255
    )
    filename = re.sub(r"[\x00-\x1f]", "_", os.path.basename(raw_filename))
    default_title = os.path.splitext(filename)[0][:200] or filename
    title = _validate_text(
        item.get("title") or default_title,
        "Document title",
        required=True,
        max_len=200,
    )
    notes = _validate_text(item.get("notes") or "", "Notes", max_len=500)
    mime_type = _validate_text(
        item.get("mime_type", ""), "File type", required=True, max_len=120
    )
    ext = os.path.splitext(filename)[1].lower()
    if ext not in ALLOWED_DOC_EXTENSIONS:
        raise ApiError(f'"{filename}": Upload PDF, JPG, JFIF, or PNG documents only.', 400)
    # Always derive the stored content type from the file extension so JFIF screenshots
    # (which browsers report inconsistently) are saved and displayed as normal JPEG images.
    mime_type = _doc_mime_from_ext(ext)

    b64_content = item.get("content_base64")
    if not isinstance(b64_content, str) or not BASE64_RE.match(b64_content):
        raise ApiError(f'"{filename}": Document file content is invalid.', 400)
    try:
        content = base64.b64decode(b64_content, validate=True)
    except Exception:
        raise ApiError(f'"{filename}": Document file content is invalid.', 400)

    if not content or len(content) > MAX_UPLOAD_BYTES:
        raise ApiError(
            f'"{filename}": Documents must be between 1 byte and 20 MB.', 400
        )

    sig_ok = (
        (ext == ".pdf" and content[:5] == b"%PDF-")
        or (ext in JPEG_EXTENSIONS and content[:3] == b"\xff\xd8\xff")
        or (ext == ".png" and content[:8] == b"\x89PNG\r\n\x1a\n")
    )
    if not sig_ok:
        raise ApiError(
            f'"{filename}": The uploaded file content does not match its file type.',
            400,
        )

    return OfficeFolderDocument(
        id=str(uuid.uuid4()),
        folder_id=folder_id,
        title=title,
        original_filename=filename,
        file_data=content,
        mime_type=mime_type,
        size_bytes=len(content),
        notes=notes,
        created_at=_now_iso(),
    )


@office_db_bp.route("/api/folders/<folder_id>/documents", methods=["POST"])
def api_folder_documents_upload(folder_id):
    OfficeFolder = _models["OfficeFolder"]
    _require_auth(require_write=True)
    if not UUID_RE.match(folder_id):
        raise ApiError("Folder not found.", 404)
    folder = _db.session.get(OfficeFolder, folder_id)
    if not folder:
        raise ApiError("Folder not found.", 404)

    body = _read_json_body()
    if isinstance(body.get("documents"), list):
        items = body["documents"]
        if not items:
            raise ApiError("Choose at least one file to upload.", 400)
        created_ids = []
        for item in items:
            doc = _build_verified_folder_document(folder.id, item)
            _db.session.add(doc)
            created_ids.append(doc.id)
        folder.updated_at = _now_iso()
        _db.session.commit()
        return _json_response({"ids": created_ids, "count": len(created_ids)}, 201)

    doc = _build_verified_folder_document(folder.id, body)
    _db.session.add(doc)
    folder.updated_at = _now_iso()
    _db.session.commit()
    return _json_response({"id": doc.id}, 201)


@office_db_bp.route("/api/folder-documents/<doc_id>", methods=["GET", "PUT", "DELETE"])
def api_folder_document_item(doc_id):
    OfficeFolderDocument = _models["OfficeFolderDocument"]
    _require_auth(require_write=(request.method != "GET"))
    if not UUID_RE.match(doc_id):
        raise ApiError("Document not found.", 404)

    doc = _db.session.get(OfficeFolderDocument, doc_id)
    if not doc:
        raise ApiError("Document not found.", 404)

    if request.method == "PUT":
        body = _read_json_body()
        doc.title = _validate_text(
            body.get("title", "") or "", "Document title", required=True, max_len=200
        )
        doc.notes = _validate_text(body.get("notes", "") or "", "Notes", max_len=500)
        _db.session.commit()
        return _json_response({"success": True})

    if request.method == "DELETE":
        _db.session.delete(doc)
        _db.session.commit()
        return _json_response({"success": True})

    if not doc.file_data:
        raise ApiError("Document file content is missing.", 404)
    encoded_name = quote(doc.original_filename or "folder-document")
    disp_type = "attachment" if request.args.get("download") == "1" else "inline"
    return Response(
        doc.file_data,
        status=200,
        headers={
            "Content-Type": doc.mime_type or "application/octet-stream",
            "Content-Length": str(len(doc.file_data)),
            "Content-Disposition": f"{disp_type}; filename*=UTF-8''{encoded_name}",
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@office_db_bp.route("/api/folders/<folder_id>/download", methods=["GET"])
def api_folder_download_zip(folder_id):
    OfficeFolder = _models["OfficeFolder"]
    OfficeFolderDocument = _models["OfficeFolderDocument"]
    _require_auth(require_write=False)
    if not UUID_RE.match(folder_id):
        raise ApiError("Folder not found.", 404)
    folder = _db.session.get(OfficeFolder, folder_id)
    if not folder:
        raise ApiError("Folder not found.", 404)

    docs = (
        OfficeFolderDocument.query.filter_by(folder_id=folder.id)
        .order_by(OfficeFolderDocument.created_at)
        .all()
    )
    if not docs:
        raise ApiError("This folder has no documents to download yet.", 400)

    buf = BytesIO()
    used_names = {}
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for d in docs:
            if not d.file_data:
                continue
            fname = d.original_filename or f"{d.title}.bin"
            base, ext = os.path.splitext(fname)
            key = fname.lower()
            if key in used_names:
                used_names[key] += 1
                fname = f"{base} ({used_names[key]}){ext}"
            else:
                used_names[key] = 1
            zf.writestr(fname, d.file_data)

    zip_bytes = buf.getvalue()
    safe_folder = re.sub(r"[^A-Za-z0-9._ -]+", "_", folder.name).strip() or "Folder"
    encoded_zip = quote(f"{safe_folder}-Documents.zip")
    return Response(
        zip_bytes,
        status=200,
        headers={
            "Content-Type": "application/zip",
            "Content-Length": str(len(zip_bytes)),
            "Content-Disposition": f"attachment; filename*=UTF-8''{encoded_zip}",
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


def _seed_office_db_if_empty(app):
    OfficeMember = _models["OfficeMember"]
    OfficePayment = _models["OfficePayment"]
    OfficeMonthlyDue = _models["OfficeMonthlyDue"]
    OfficeDocument = _models["OfficeDocument"]
    OfficeImportBatch = _models["OfficeImportBatch"]

    if OfficeMember.query.first() is not None:
        return

    seed_path = os.path.join(app.root_path, "seed_office_db.json")
    if not os.path.isfile(seed_path):
        return

    with open(seed_path, "r", encoding="utf-8") as fh:
        seed = json.load(fh)

    for m in seed.get("members", []):
        _db.session.add(
            OfficeMember(
                id=m["id"],
                member_code=m.get("member_code") or f"ENS-{uuid.uuid4().hex[:8].upper()}",
                full_name=m["full_name"],
                address=m.get("address") or "",
                id_number=m.get("id_number") or "",
                driver_license_number=m.get("driver_license_number") or "",
                unit_name=m.get("unit_name") or "",
                vehicle_make=m.get("vehicle_make") or "",
                vehicle_model=m.get("vehicle_model") or "",
                vehicle_year=m.get("vehicle_year") or "",
                plate_number=m.get("plate_number") or "",
                mv_file_number=m.get("mv_file_number") or "",
                motor_number=m.get("motor_number") or "",
                chassis_number=m.get("chassis_number") or "",
                franchise_case_number=m.get("franchise_case_number") or "",
                batch_number=m.get("batch_number") or "",
                franchise_start_date=m.get("franchise_start_date") or "",
                monthly_dues_amount=float(m.get("monthly_dues_amount") or 0.0),
                due_day=m.get("due_day"),
                status=m.get("status") or "Active",
                moa_status=m.get("moa_status") or "",
                lease_status=m.get("lease_status") or "",
                pa_status=m.get("pa_status") or "Not recorded",
                cpc_status=m.get("cpc_status") or "Not recorded",
                pami_status=m.get("pami_status") or "N/A",
                original_or_cr=m.get("original_or_cr") or "",
                facebook_name=m.get("facebook_name") or "",
                terms=m.get("terms") or "",
                notes=m.get("notes") or "",
                created_at=m.get("created_at") or _now_iso(),
                updated_at=m.get("updated_at") or _now_iso(),
            )
        )
    _db.session.flush()

    for p in seed.get("payments", []):
        _db.session.add(
            OfficePayment(
                id=p["id"],
                member_id=p["member_id"],
                payment_date=p.get("payment_date") or "",
                payment_type=p["payment_type"],
                payment_purpose=p.get("payment_purpose") or "",
                period_covered=p.get("period_covered") or "",
                amount=float(p["amount"]),
                receipt_number=p.get("receipt_number") or "",
                voucher=p.get("voucher") or "",
                balance=float(p["balance"]) if p.get("balance") is not None else None,
                payment_method=p.get("payment_method") or "",
                notes=p.get("notes") or "",
                created_at=p.get("created_at") or _now_iso(),
            )
        )

    for d in seed.get("monthly_dues", []):
        _db.session.add(
            OfficeMonthlyDue(
                id=d["id"],
                member_id=d["member_id"],
                period=d["period"],
                status=d.get("status") or "Unpaid",
                amount=float(d.get("amount") or 0.0),
                notes=d.get("notes") or "",
                created_at=d.get("created_at") or _now_iso(),
                updated_at=d.get("updated_at") or _now_iso(),
            )
        )

    for doc in seed.get("documents", []):
        _db.session.add(
            OfficeDocument(
                id=doc["id"],
                member_id=doc["member_id"],
                document_type=doc["document_type"],
                original_filename=doc["original_filename"],
                stored_filename=doc.get("stored_filename"),
                file_data=None,
                mime_type=doc.get("mime_type") or "",
                size_bytes=int(doc.get("size_bytes") or 0),
                issue_date=doc.get("issue_date") or "",
                expiry_date=doc.get("expiry_date") or "",
                created_at=doc.get("created_at") or _now_iso(),
            )
        )

    for batch in seed.get("import_batches", []):
        if not _db.session.get(OfficeImportBatch, batch["workbook_sha256"]):
            _db.session.add(
                OfficeImportBatch(
                    workbook_sha256=batch["workbook_sha256"],
                    imported_at=batch.get("imported_at") or _now_iso(),
                    member_count=int(batch.get("member_count") or 0),
                    payment_count=int(batch.get("payment_count") or 0),
                    dues_count=int(batch.get("dues_count") or 0),
                )
            )

    _db.session.commit()


def init_office_db(app, db, portal_member_model=None):
    """Define SQLAlchemy models, register blueprint, create tables, and seed initial data."""
    global _db, _portal_member_model
    _db = db
    if portal_member_model is not None:
        _portal_member_model = portal_member_model

    if not _models:

        class OfficeUser(db.Model):
            __tablename__ = "office_users"
            id = db.Column(db.String(36), primary_key=True)
            username = db.Column(db.String(50), unique=True, nullable=False)
            password_hash = db.Column(db.String(256), nullable=False)
            role = db.Column(db.String(20), nullable=False, default="Editor")
            created_at = db.Column(db.String(40), nullable=False)

        class OfficeSession(db.Model):
            __tablename__ = "office_sessions"
            token_hash = db.Column(db.String(64), primary_key=True)
            user_id = db.Column(
                db.String(36),
                db.ForeignKey("office_users.id", ondelete="CASCADE"),
                nullable=False,
            )
            expires_at = db.Column(db.BigInteger, nullable=False)

        class OfficeMember(db.Model):
            __tablename__ = "office_members"
            id = db.Column(db.String(36), primary_key=True)
            member_code = db.Column(db.String(100), unique=True, nullable=True)
            full_name = db.Column(db.String(255), nullable=False, index=True)
            address = db.Column(db.Text, nullable=False, default="")
            id_number = db.Column(db.String(255), nullable=False, default="")
            driver_license_number = db.Column(db.String(255), nullable=False, default="")
            unit_name = db.Column(db.String(255), nullable=False, default="")
            vehicle_make = db.Column(db.String(255), nullable=False, default="")
            vehicle_model = db.Column(db.String(255), nullable=False, default="")
            vehicle_year = db.Column(db.String(50), nullable=False, default="")
            plate_number = db.Column(db.String(255), nullable=False, default="", index=True)
            mv_file_number = db.Column(db.String(255), nullable=False, default="", index=True)
            motor_number = db.Column(db.String(255), nullable=False, default="", index=True)
            chassis_number = db.Column(db.String(255), nullable=False, default="", index=True)
            franchise_case_number = db.Column(db.String(255), nullable=False, default="", index=True)
            batch_number = db.Column(db.String(255), nullable=False, default="", index=True)
            franchise_start_date = db.Column(db.String(20), nullable=False, default="")
            monthly_dues_amount = db.Column(db.Float, nullable=False, default=0.0)
            due_day = db.Column(db.Integer, nullable=True)
            status = db.Column(db.String(40), nullable=False, default="Active")
            moa_status = db.Column(db.String(255), nullable=False, default="")
            lease_status = db.Column(db.String(255), nullable=False, default="")
            pa_status = db.Column(db.String(40), nullable=False, default="Not recorded")
            cpc_status = db.Column(db.String(40), nullable=False, default="Not recorded")
            pami_status = db.Column(db.String(255), nullable=False, default="N/A")
            original_or_cr = db.Column(db.String(255), nullable=False, default="")
            facebook_name = db.Column(db.String(255), nullable=False, default="")
            terms = db.Column(db.String(255), nullable=False, default="")
            notes = db.Column(db.Text, nullable=False, default="")
            created_at = db.Column(db.String(40), nullable=False)
            updated_at = db.Column(db.String(40), nullable=False)

        class OfficePayment(db.Model):
            __tablename__ = "office_payments"
            id = db.Column(db.String(36), primary_key=True)
            member_id = db.Column(
                db.String(36),
                db.ForeignKey("office_members.id", ondelete="CASCADE"),
                nullable=False,
                index=True,
            )
            payment_date = db.Column(db.String(20), nullable=False, default="")
            payment_type = db.Column(db.String(80), nullable=False)
            payment_purpose = db.Column(db.String(255), nullable=False, default="")
            period_covered = db.Column(db.String(20), nullable=False, default="")
            amount = db.Column(db.Float, nullable=False)
            receipt_number = db.Column(db.String(100), nullable=False, default="")
            voucher = db.Column(db.String(100), nullable=False, default="")
            balance = db.Column(db.Float, nullable=True)
            payment_method = db.Column(db.String(80), nullable=False, default="")
            notes = db.Column(db.Text, nullable=False, default="")
            receipt_document_id = db.Column(db.String(36), nullable=True, index=True)
            created_at = db.Column(db.String(40), nullable=False)

        class OfficeMonthlyDue(db.Model):
            __tablename__ = "office_monthly_dues"
            __table_args__ = (
                db.UniqueConstraint("member_id", "period", name="uq_office_dues_member_period"),
            )
            id = db.Column(db.String(36), primary_key=True)
            member_id = db.Column(
                db.String(36),
                db.ForeignKey("office_members.id", ondelete="CASCADE"),
                nullable=False,
            )
            period = db.Column(db.String(20), nullable=False, index=True)
            status = db.Column(db.String(40), nullable=False, default="Unpaid")
            amount = db.Column(db.Float, nullable=False, default=0.0)
            notes = db.Column(db.Text, nullable=False, default="")
            receipt_document_id = db.Column(db.String(36), nullable=True, index=True)
            created_at = db.Column(db.String(40), nullable=False)
            updated_at = db.Column(db.String(40), nullable=False)

        class OfficeDocument(db.Model):
            __tablename__ = "office_documents"
            id = db.Column(db.String(36), primary_key=True)
            member_id = db.Column(
                db.String(36),
                db.ForeignKey("office_members.id", ondelete="CASCADE"),
                nullable=False,
                index=True,
            )
            document_type = db.Column(db.String(100), nullable=False)
            original_filename = db.Column(db.String(255), nullable=False)
            stored_filename = db.Column(db.String(255), unique=True, nullable=True)
            file_data = db.Column(db.LargeBinary, nullable=True)
            mime_type = db.Column(db.String(100), nullable=False, default="")
            size_bytes = db.Column(db.Integer, nullable=False, default=0)
            issue_date = db.Column(db.String(20), nullable=False, default="")
            expiry_date = db.Column(db.String(20), nullable=False, default="")
            created_at = db.Column(db.String(40), nullable=False)

        class OfficeImportBatch(db.Model):
            __tablename__ = "office_import_batches"
            workbook_sha256 = db.Column(db.String(64), primary_key=True)
            imported_at = db.Column(db.String(40), nullable=False)
            member_count = db.Column(db.Integer, nullable=False)
            payment_count = db.Column(db.Integer, nullable=False)
            dues_count = db.Column(db.Integer, nullable=False)

        class OfficeFolder(db.Model):
            __tablename__ = "office_folders"
            id = db.Column(db.String(36), primary_key=True)
            name = db.Column(db.String(150), unique=True, nullable=False, index=True)
            description = db.Column(db.String(500), nullable=False, default="")
            created_at = db.Column(db.String(40), nullable=False)
            updated_at = db.Column(db.String(40), nullable=False)

        class OfficeFolderDocument(db.Model):
            __tablename__ = "office_folder_documents"
            id = db.Column(db.String(36), primary_key=True)
            folder_id = db.Column(
                db.String(36),
                db.ForeignKey("office_folders.id", ondelete="CASCADE"),
                nullable=False,
                index=True,
            )
            title = db.Column(db.String(200), nullable=False)
            original_filename = db.Column(db.String(255), nullable=False)
            file_data = db.Column(db.LargeBinary, nullable=False)
            mime_type = db.Column(db.String(120), nullable=False, default="")
            size_bytes = db.Column(db.Integer, nullable=False, default=0)
            notes = db.Column(db.String(500), nullable=False, default="")
            created_at = db.Column(db.String(40), nullable=False)

        _models.update(
            {
                "OfficeUser": OfficeUser,
                "OfficeSession": OfficeSession,
                "OfficeMember": OfficeMember,
                "OfficePayment": OfficePayment,
                "OfficeMonthlyDue": OfficeMonthlyDue,
                "OfficeDocument": OfficeDocument,
                "OfficeImportBatch": OfficeImportBatch,
                "OfficeFolder": OfficeFolder,
                "OfficeFolderDocument": OfficeFolderDocument,
            }
        )

    if "office_db" not in app.blueprints:
        app.register_blueprint(office_db_bp)

    with app.app_context():
        db.create_all()
        try:
            om_columns = {
                col["name"] for col in inspect(db.engine).get_columns("office_members")
            }
            for col_name, col_type, col_default in (
                ("motor_number", "VARCHAR(255)", "''"),
                ("chassis_number", "VARCHAR(255)", "''"),
                ("pami_status", "VARCHAR(255)", "'N/A'"),
            ):
                if col_name not in om_columns:
                    with db.engine.begin() as conn:
                        if db.engine.dialect.name == "postgresql":
                            conn.execute(
                                text(
                                    f"ALTER TABLE office_members ADD COLUMN IF NOT EXISTS {col_name} {col_type} NOT NULL DEFAULT {col_default}"
                                )
                            )
                        else:
                            conn.execute(
                                text(
                                    f"ALTER TABLE office_members ADD COLUMN {col_name} {col_type} NOT NULL DEFAULT {col_default}"
                                )
                            )
        except Exception:
            db.session.rollback()
        try:
            op_columns = {
                col["name"] for col in inspect(db.engine).get_columns("office_payments")
            }
            if "receipt_document_id" not in op_columns:
                with db.engine.begin() as conn:
                    if db.engine.dialect.name == "postgresql":
                        conn.execute(
                            text(
                                "ALTER TABLE office_payments ADD COLUMN IF NOT EXISTS receipt_document_id VARCHAR(36)"
                            )
                        )
                    else:
                        conn.execute(
                            text(
                                "ALTER TABLE office_payments ADD COLUMN receipt_document_id VARCHAR(36)"
                            )
                        )
        except Exception:
            db.session.rollback()
        try:
            omd_columns = {
                col["name"] for col in inspect(db.engine).get_columns("office_monthly_dues")
            }
            if "receipt_document_id" not in omd_columns:
                with db.engine.begin() as conn:
                    if db.engine.dialect.name == "postgresql":
                        conn.execute(
                            text(
                                "ALTER TABLE office_monthly_dues ADD COLUMN IF NOT EXISTS receipt_document_id VARCHAR(36)"
                            )
                        )
                    else:
                        conn.execute(
                            text(
                                "ALTER TABLE office_monthly_dues ADD COLUMN receipt_document_id VARCHAR(36)"
                            )
                        )
        except Exception:
            db.session.rollback()
        try:
            if _models["OfficeUser"].query.count() == 0:
                default_admin = _models["OfficeUser"](
                    id=str(uuid.uuid4()),
                    username="admin",
                    password_hash=generate_password_hash("enasia2026"),
                    role="Admin",
                    created_at=_now_iso(),
                )
                db.session.add(default_admin)
                db.session.commit()
        except Exception:
            db.session.rollback()
        try:
            _seed_office_db_if_empty(app)
        except Exception:
            db.session.rollback()
        try:
            assign_sequential_member_codes_by_batch(force=False)
        except Exception:
            db.session.rollback()
        try:
            sync_all_office_members_to_portal()
        except Exception:
            db.session.rollback()
# Live build: 2026-12-04-unique-short-passwords-v1
