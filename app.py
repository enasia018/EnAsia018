import csv
import json
import math
import os
import re
import smtplib
import statistics
import time
import urllib.request
import uuid
import zipfile
import zlib
import mimetypes
import xml.etree.ElementTree as ET
from io import BytesIO, StringIO
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from urllib.parse import quote
from zoneinfo import ZoneInfo
from flask import (
    Flask,
    Response,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    send_from_directory,
    session,
    url_for,
)
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import inspect, text
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "enasia_secret_key")

database_url = os.environ.get("DATABASE_URL")

if database_url:
    if database_url.startswith("postgres://"):
        database_url = database_url.replace(
            "postgres://", "postgresql+psycopg://", 1
        )
    elif database_url.startswith("postgresql://"):
        database_url = database_url.replace(
            "postgresql://", "postgresql+psycopg://", 1
        )

app.config["SQLALCHEMY_DATABASE_URI"] = database_url or "sqlite:///reservations.db"
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {"pool_pre_ping": True}
app.config["MAX_CONTENT_LENGTH"] = 32 * 1024 * 1024

db = SQLAlchemy(app)

BUSINESS_TIMEZONE = ZoneInfo("Asia/Manila")


@app.template_filter("fmt_date")
def format_date_mdy(value):
    """Display all dates across EnAsia in one consistent Month/Day/Year (MM/DD/YYYY) format."""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%m/%d/%Y %I:%M %p")
    if isinstance(value, date):
        return value.strftime("%m/%d/%Y")
    s = str(value).strip()
    if not s:
        return ""
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})(.*)$", s)
    if m:
        y, mo, d, rest = m.groups()
        rest = rest.strip()
        return f"{mo}/{d}/{y}" + (f" {rest}" if rest else "")
    return s


@app.after_request
def add_admin_no_cache_headers(response):
    """Prevent browsers from serving stale cached admin dashboards or API responses."""
    path = request.path or ""
    if path.startswith("/admin") or path.startswith("/api/") or path.startswith("/members") or path.startswith("/staff"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    if (
        response.status_code == 200
        and not response.direct_passthrough
        and (response.content_type or "").startswith("text/html")
    ):
        try:
            body = response.get_data(as_text=True)
            if 'type="date"' in body and "mdy_date.js" not in body and "</body>" in body:
                body = body.replace(
                    "</body>",
                    '<script defer src="/static/office_db/mdy_date.js?v=1"></script>\n</body>',
                    1,
                )
                response.set_data(body)
        except Exception:
            pass
    return response


def reservation_period(reservation):
    try:
        start_date = datetime.strptime(reservation.pickup_date, "%Y-%m-%d").date()
        days = max(int(reservation.days), 1)
    except (TypeError, ValueError):
        return None
    return start_date, start_date + timedelta(days=days)


def van_manual_period(van):
    if not getattr(van, "schedule_date", None):
        return None
    try:
        start_date = datetime.strptime(van.schedule_date, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None
    days = None
    end_str = getattr(van, "schedule_end_date", None)
    if end_str:
        try:
            end_inclusive = datetime.strptime(end_str, "%Y-%m-%d").date()
            if end_inclusive >= start_date:
                days = (end_inclusive - start_date).days + 1
        except (TypeError, ValueError):
            pass
    if days is None:
        try:
            days = max(int(getattr(van, "schedule_days", None) or 1), 1)
        except (TypeError, ValueError):
            days = 1
    return start_date, start_date + timedelta(days=days)


def find_reservation_conflict(van_name, start_date, days, exclude_reservation_id=None):
    new_end_date = start_date + timedelta(days=days)
    approved_reservations = Reservation.query.filter_by(
        vans=van_name,
        status="Approved",
    ).all()

    for reservation in approved_reservations:
        if reservation.id == exclude_reservation_id:
            continue
        period = reservation_period(reservation)
        if period is None:
            continue
        booked_start, booked_end = period
        if start_date < booked_end and booked_start < new_end_date:
            return reservation

    van_obj = Van.query.filter_by(name=van_name).first()
    if van_obj is not None:
        m_period = van_manual_period(van_obj)
        if m_period is not None:
            m_start, m_end = m_period
            if start_date < m_end and m_start < new_end_date:
                return van_obj
    return None



def sync_van_manual_schedule_to_reservation(van):
    """Ensure a van's active manual schedule is reflected as an Approved row in the Reservation table."""
    if not van or not van.schedule_date:
        return None

    days_int = max(int(van.schedule_days or 1), 1)
    nights_int = max(days_int - 1, 0)
    dest_text = (van.schedule_note or "Manual Schedule").strip()
    time_text = (van.schedule_time or "08:00").strip()
    driver_label = f" ({van.driver_name.strip()})" if (van.driver_name and van.driver_name.strip()) else ""
    default_customer_name = f"Manual Schedule{driver_label}"

    existing_manual = (
        Reservation.query.filter_by(vans=van.name, address="Admin Manual Schedule")
        .order_by(Reservation.id.desc())
        .first()
    )
    if existing_manual is None:
        existing_same_date = (
            Reservation.query.filter_by(vans=van.name, pickup_date=van.schedule_date)
            .order_by(Reservation.id.desc())
            .first()
        )
        if existing_same_date is not None:
            if not existing_same_date.destination and dest_text:
                existing_same_date.destination = dest_text
            existing_same_date.days = str(days_int)
            existing_same_date.nights = str(nights_int)
            if van.schedule_time:
                existing_same_date.pickup_time = van.schedule_time
            existing_same_date.status = "Approved"
            return existing_same_date

    if existing_manual is not None:
        existing_manual.name = default_customer_name[:100]
        existing_manual.contact = van.plate_number or "Manual Entry"
        existing_manual.pickup_date = van.schedule_date
        existing_manual.pickup_time = time_text
        existing_manual.days = str(days_int)
        existing_manual.nights = str(nights_int)
        existing_manual.destination = dest_text
        existing_manual.pickup = dest_text
        existing_manual.dropoff = dest_text
        existing_manual.status = "Approved"
        return existing_manual

    new_res = Reservation(
        name=default_customer_name[:100],
        address="Admin Manual Schedule",
        contact=van.plate_number or "Manual Entry",
        vans=van.name,
        pickup=dest_text[:100] or "Manual Schedule",
        destination=dest_text[:200] or "Manual Schedule",
        pickup_date=van.schedule_date,
        pickup_time=time_text[:5],
        dropoff=dest_text[:100] or "Manual Schedule",
        days=str(days_int),
        nights=str(nights_int),
        receipt="",
        status="Approved",
    )
    db.session.add(new_res)
    return new_res


def sync_all_manual_van_schedules():
    """Backfill/sync all vans that have a manual schedule into the Reservation table."""
    changed = False
    for v in Van.query.all():
        if v.schedule_date:
            sync_van_manual_schedule_to_reservation(v)
            changed = True
    if changed:
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()


def get_van_display_status(van, reservations, today=None):
    if van.status != "Available":
        return "Not Available"

    today = today or datetime.now(BUSINESS_TIMEZONE).date()
    reserved_through = today + timedelta(days=3)
    m_period = van_manual_period(van)
    if m_period is not None:
        m_start, m_end = m_period
        if m_start <= reserved_through and m_end > today:
            return "Not Available"

    for reservation in reservations:
        if reservation.vans != van.name or reservation.status != "Approved":
            continue
        period = reservation_period(reservation)
        if period is None:
            continue
        booked_start, booked_end = period
        if booked_start <= reserved_through and booked_end > today:
            return "Not Available"
    return "Available"


UPLOAD_FOLDER = os.environ.get(
    "UPLOAD_FOLDER",
    os.path.join(app.root_path, "static", "uploads"),
)
app.config["UPLOAD_FOLDER"] = os.path.abspath(UPLOAD_FOLDER)
os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)


class Reservation(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    address = db.Column(db.String(200), nullable=False)
    contact = db.Column(db.String(50), nullable=False)
    vans = db.Column(db.String(50), nullable=False)
    pickup = db.Column(db.String(100), nullable=False)
    destination = db.Column(db.String(200), nullable=True)
    pickup_date = db.Column(db.String(10), nullable=True)
    pickup_time = db.Column(db.String(5), nullable=True)
    dropoff = db.Column(db.String(100), nullable=False)
    days = db.Column(db.String(20), nullable=False)
    nights = db.Column(db.String(20), nullable=False)
    receipt = db.Column(db.String(200), nullable=True)
    receipt_data = db.Column(db.LargeBinary, nullable=True)
    receipt_mimetype = db.Column(db.String(150), nullable=True)
    status = db.Column(db.String(50), default="Pending")


class Van(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    plate_number = db.Column(db.String(50), nullable=True)
    driver_name = db.Column(db.String(100), nullable=True)
    status = db.Column(db.String(50), default="Available")
    schedule_date = db.Column(db.String(10), nullable=True)
    schedule_end_date = db.Column(db.String(10), nullable=True)
    schedule_days = db.Column(db.Integer, nullable=True)
    schedule_time = db.Column(db.String(5), nullable=True)
    schedule_note = db.Column(db.String(500), nullable=True)


class DestinationRate(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    pickup_location = db.Column(db.String(100), nullable=False)
    destination = db.Column(db.String(100), nullable=False)
    rate_per_day = db.Column(db.Float, nullable=False)


class FranchiseOption(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(100), nullable=False)
    details = db.Column(db.Text, nullable=False)


class FranchiseApplication(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    full_name = db.Column(db.String(100), nullable=False)
    address = db.Column(db.String(200), nullable=False)
    contact = db.Column(db.String(50), nullable=False)
    email = db.Column(db.String(100), nullable=True)
    vehicle_type = db.Column(db.String(50), nullable=False)
    vehicle_model = db.Column(db.String(50), nullable=False)
    plate_number = db.Column(db.String(50), nullable=False)
    # Keep the original filenames for compatibility with existing records.
    # New OR/CR uploads are stored directly in Neon PostgreSQL as binary data.
    or_file = db.Column(db.String(200), nullable=False)
    cr_file = db.Column(db.String(200), nullable=False)
    or_file_data = db.Column(db.LargeBinary, nullable=True)
    cr_file_data = db.Column(db.LargeBinary, nullable=True)
    or_file_mimetype = db.Column(db.String(150), nullable=True)
    cr_file_mimetype = db.Column(db.String(150), nullable=True)
    status = db.Column(db.String(50), default="Pending")
    schedule = db.Column(db.String(100), nullable=True)


class TourApplication(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    full_name = db.Column(db.String(100), nullable=False)
    address = db.Column(db.String(200), nullable=False)
    contact = db.Column(db.String(50), nullable=False)
    email = db.Column(db.String(100), nullable=True)
    tour_package = db.Column(db.String(200), nullable=False)
    tour_date = db.Column(db.String(50), nullable=False)
    pax = db.Column(db.Integer, nullable=False)
    receipt = db.Column(db.String(200), nullable=True)
    receipt_data = db.Column(db.LargeBinary, nullable=True)
    receipt_mimetype = db.Column(db.String(150), nullable=True)
    status = db.Column(db.String(50), default="Pending")


class GCashPayment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    full_name = db.Column(db.String(100), nullable=False)
    contact = db.Column(db.String(50), nullable=False)
    receipt = db.Column(db.String(200), nullable=False)
    receipt_data = db.Column(db.LargeBinary, nullable=True)
    receipt_mimetype = db.Column(db.String(150), nullable=True)
    status = db.Column(db.String(50), default="Pending")


DEFAULT_MEMBER_PASSWORD = "Password123"


class Member(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    member_code = db.Column(db.String(30), unique=True, nullable=False)  # e.g. ENS-00017
    full_name = db.Column(db.String(150), nullable=False)
    status = db.Column(db.String(50), default="Active")
    address = db.Column(db.String(250), nullable=True)
    member_id_no = db.Column(db.String(100), nullable=True)
    driver_license = db.Column(db.String(100), nullable=True)
    unit_name = db.Column(db.String(100), nullable=True)
    vehicle = db.Column(db.String(100), nullable=True)
    plate_number = db.Column(db.String(50), nullable=True)
    mv_file_number = db.Column(db.String(100), nullable=True)
    motor_number = db.Column(db.String(100), nullable=True)
    chassis_number = db.Column(db.String(100), nullable=True)
    franchise_case = db.Column(db.String(100), nullable=True)
    batch_number = db.Column(db.String(100), nullable=True)
    franchise_start_date = db.Column(db.String(50), nullable=True)
    monthly_dues = db.Column(db.String(50), nullable=True, default="₱0.00")
    due_day = db.Column(db.String(50), nullable=True)
    moa_status = db.Column(db.String(100), nullable=True)
    lease_status = db.Column(db.String(100), nullable=True)
    pa_status = db.Column(db.String(100), nullable=True, default="Not recorded")
    cpc_status = db.Column(db.String(100), nullable=True, default="Not recorded")
    original_or_cr = db.Column(db.String(100), nullable=True)
    facebook_name = db.Column(db.String(150), nullable=True)
    terms = db.Column(db.String(100), nullable=True)
    password_hash = db.Column(db.String(256), nullable=False)
    must_change_password = db.Column(db.Boolean, default=True, nullable=False)
    initial_password = db.Column(db.String(64), nullable=True)

    def set_password(self, password):
        self.password_hash = generate_password_hash(password, method="pbkdf2:sha256:20000")

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)



class P2PRoute(db.Model):
    __tablename__ = "p2p_route"
    id = db.Column(db.Integer, primary_key=True)
    origin = db.Column(db.String(120), nullable=False)
    destination = db.Column(db.String(120), nullable=False)
    dropoff_points = db.Column(db.String(500), nullable=True)  # Comma-separated drop-off options
    departure_times = db.Column(db.String(300), nullable=False, default="06:00 AM, 02:00 PM, 09:00 PM")
    fare_per_seat = db.Column(db.Float, nullable=False, default=600.0)
    service_charge = db.Column(db.Float, nullable=False, default=50.0)
    van_label = db.Column(db.String(120), nullable=False, default="EnAsia Tourist Van (14-Seater)")
    terminal_address = db.Column(db.String(250), nullable=True, default="EnAsia Main Terminal")
    seat_capacity = db.Column(db.Integer, nullable=False, default=14)
    status = db.Column(db.String(40), nullable=False, default="Active")
    # Optional Van Trip Calculator / DOE Fuel Sync pricing fields
    auto_fuel_pricing = db.Column(db.Boolean, nullable=False, default=False)
    calc_km = db.Column(db.Float, nullable=False, default=0.0)
    calc_kml = db.Column(db.Float, nullable=False, default=9.5)
    calc_fuel_type = db.Column(db.String(20), nullable=False, default="diesel")
    calc_region_addon = db.Column(db.Float, nullable=False, default=0.0)
    calc_toll = db.Column(db.Float, nullable=False, default=0.0)
    calc_driver_fee = db.Column(db.Float, nullable=False, default=2500.0)
    calc_rental_fee = db.Column(db.Float, nullable=False, default=3500.0)
    calc_days = db.Column(db.Integer, nullable=False, default=1)
    calc_divide_pax = db.Column(db.Integer, nullable=False, default=14)


class P2PBooking(db.Model):
    __tablename__ = "p2p_booking"
    id = db.Column(db.Integer, primary_key=True)
    booking_ref = db.Column(db.String(40), unique=True, nullable=False)
    route_id = db.Column(db.Integer, nullable=False)
    origin = db.Column(db.String(120), nullable=False)
    destination = db.Column(db.String(120), nullable=False)
    dropoff_point = db.Column(db.String(150), nullable=True)
    van_label = db.Column(db.String(120), nullable=True)
    departure_date = db.Column(db.String(20), nullable=False)
    departure_time = db.Column(db.String(40), nullable=False)
    is_round_trip = db.Column(db.Boolean, default=False, nullable=False)
    return_date = db.Column(db.String(20), nullable=True)
    seat_count = db.Column(db.Integer, nullable=False, default=1)
    selected_seats = db.Column(db.String(120), nullable=False)  # e.g. "1, 2"
    reserver_name = db.Column(db.String(150), nullable=False)
    reserver_email = db.Column(db.String(150), nullable=True)
    reserver_contact = db.Column(db.String(60), nullable=False)
    reserver_address = db.Column(db.String(250), nullable=True)
    booking_notes = db.Column(db.String(500), nullable=True)
    passengers_json = db.Column(db.Text, nullable=True)  # JSON list of passengers with type/ID/discount
    total_amount = db.Column(db.Float, nullable=False, default=0.0)
    receipt = db.Column(db.String(200), nullable=True)
    receipt_data = db.Column(db.LargeBinary, nullable=True)
    receipt_mimetype = db.Column(db.String(150), nullable=True)
    status = db.Column(db.String(50), nullable=False, default="Pending")
    created_at = db.Column(db.String(40), nullable=True)



class P2PMessage(db.Model):
    __tablename__ = "p2p_message"
    id = db.Column(db.Integer, primary_key=True)
    sender_name = db.Column(db.String(150), nullable=False)
    sender_email = db.Column(db.String(150), nullable=False)
    sender_phone = db.Column(db.String(60), nullable=True)
    message = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(40), nullable=False, default="Unread")
    created_at = db.Column(db.String(40), nullable=True)


class VanTransaction(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    van_id = db.Column(db.Integer, nullable=False)
    van_name = db.Column(db.String(100), nullable=False)
    tx_type = db.Column(db.String(20), nullable=False)  # "earning" or "expense"
    tx_date = db.Column(db.String(10), nullable=False)  # YYYY-MM-DD
    tx_month = db.Column(db.String(7), nullable=False)  # YYYY-MM
    category = db.Column(db.String(100), nullable=False)
    description = db.Column(db.String(300), nullable=True)
    amount = db.Column(db.Float, nullable=False, default=0.0)
    reservation_id = db.Column(db.Integer, nullable=True)


class StaffPortalUser(db.Model):
    """Driver & Coordinator Portal accounts (public Sign In). Created by an Administrator."""
    __tablename__ = "staff_portal_user"
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(50), unique=True, nullable=False)
    full_name = db.Column(db.String(120), nullable=True)
    password_hash = db.Column(db.String(255), nullable=False)
    is_driver = db.Column(db.Boolean, nullable=False, default=False)
    is_coordinator = db.Column(db.Boolean, nullable=False, default=False)
    can_van_schedule = db.Column(db.Boolean, nullable=False, default=False)
    can_tours = db.Column(db.Boolean, nullable=False, default=False)
    can_trip_calculator = db.Column(db.Boolean, nullable=False, default=False)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.String(40), nullable=True)
    last_login_at = db.Column(db.String(40), nullable=True)

    @property
    def is_admin(self):
        return False

    @property
    def role_label(self):
        roles = []
        if self.is_driver:
            roles.append("Driver")
        if self.is_coordinator:
            roles.append("Coordinator")
        return " & ".join(roles) or "No role"


class SalesInvoice(db.Model):
    """Digital Sales Invoice records for EnAsia Tourist Transport Services, Inc."""
    __tablename__ = "sales_invoice"
    id = db.Column(db.Integer, primary_key=True)
    invoice_number = db.Column(db.String(40), unique=True, nullable=False)
    invoice_date = db.Column(db.String(20), nullable=False)
    due_date = db.Column(db.String(20), nullable=False)
    client_name = db.Column(db.String(200), nullable=False)
    client_phone = db.Column(db.String(80), nullable=True)
    client_email = db.Column(db.String(120), nullable=True)
    client_address = db.Column(db.String(300), nullable=True)
    payment_acct_number = db.Column(db.String(80), nullable=True)
    payment_acct_name = db.Column(db.String(120), nullable=True)
    payment_bank_branch = db.Column(db.String(150), nullable=True)
    downpayment_method = db.Column(db.String(80), nullable=True)
    balance_method = db.Column(db.String(80), nullable=True)
    service_title = db.Column(db.String(150), nullable=False, default="VAN SERVICE")
    trip_dates = db.Column(db.String(150), nullable=True)
    trip_route = db.Column(db.String(200), nullable=True)
    trip_duration = db.Column(db.String(100), nullable=True)
    inclusions = db.Column(db.Text, nullable=True)
    exclusions = db.Column(db.Text, nullable=True)
    unit_price = db.Column(db.Float, nullable=False, default=0.0)
    quantity = db.Column(db.Integer, nullable=False, default=1)
    subtotal = db.Column(db.Float, nullable=False, default=0.0)
    vat_enabled = db.Column(db.Boolean, nullable=False, default=True)
    vat_amount = db.Column(db.Float, nullable=False, default=0.0)
    others_amount = db.Column(db.Float, nullable=False, default=0.0)
    total_amount = db.Column(db.Float, nullable=False, default=0.0)
    downpayment_amount = db.Column(db.Float, nullable=False, default=0.0)
    balance_amount = db.Column(db.Float, nullable=False, default=0.0)
    terms = db.Column(db.Text, nullable=True)
    signatory_name = db.Column(db.String(120), nullable=True)
    signatory_title = db.Column(db.String(80), nullable=True)
    company_tin = db.Column(db.String(80), nullable=True)
    status = db.Column(db.String(30), nullable=False, default="Unpaid")
    created_by = db.Column(db.String(80), nullable=True)
    created_at = db.Column(db.String(40), nullable=True)


def generate_next_member_code():
    try:
        return generate_next_office_member_code()
    except Exception:
        existing_codes = [m.member_code for m in Member.query.all() if m.member_code]
        max_num = 0
        for code in existing_codes:
            match = re.match(r"^EA(\d+)$", code.strip(), re.IGNORECASE)
            if match:
                max_num = max(max_num, int(match.group(1)))
        return f"EA{max_num + 1:04d}"


def generate_next_member_id_no():
    try:
        return generate_next_office_id_number()
    except Exception:
        existing_ids = [m.member_id_no for m in Member.query.all() if m.member_id_no]
        max_num = 0
        for id_no in existing_ids:
            match = re.match(r"^2023-(\d+)$", id_no.strip())
            if match:
                max_num = max(max_num, int(match.group(1)))
        return f"2023-{max_num + 1:04d}"


def sync_local_seed_file():
    """When testing locally (no DATABASE_URL), keep seed_members.json synced with local edits."""
    if database_url:
        return
    try:
        seed_file = os.path.join(app.root_path, "seed_members.json")
        all_members = Member.query.order_by(Member.id).all()
        data = []
        for m in all_members:
            data.append({
                "member_code": m.member_code,
                "full_name": m.full_name,
                "status": m.status or "Active",
                "address": m.address or "",
                "member_id_no": m.member_id_no or "",
                "driver_license": m.driver_license or "",
                "unit_name": m.unit_name or "",
                "vehicle": m.vehicle or "",
                "plate_number": m.plate_number or "",
                "mv_file_number": m.mv_file_number or "",
                "motor_number": m.motor_number or "",
                "chassis_number": m.chassis_number or "",
                "franchise_case": m.franchise_case or "",
                "batch_number": m.batch_number or "",
                "franchise_start_date": m.franchise_start_date or "",
                "monthly_dues": m.monthly_dues or "₱0.00",
                "due_day": m.due_day or "",
                "moa_status": m.moa_status or "",
                "lease_status": m.lease_status or "",
                "pa_status": m.pa_status or "Not recorded",
                "cpc_status": m.cpc_status or "Not recorded",
                "original_or_cr": m.original_or_cr or "",
                "facebook_name": m.facebook_name or "",
                "terms": m.terms or "",
            })
        with open(seed_file, "w", encoding="utf-8") as sf:
            json.dump(data, sf, ensure_ascii=False, indent=2)
    except Exception:
        pass


with app.app_context():
    db.create_all()

    # Driver & Coordinator Portal: add role columns if the table was created before roles existed.
    _portal_cols = {c["name"] for c in inspect(db.engine).get_columns("staff_portal_user")}
    for _col in ("is_driver", "is_coordinator"):
        if _col not in _portal_cols:
            with db.engine.begin() as _conn:
                _conn.execute(text(f"ALTER TABLE staff_portal_user ADD COLUMN {_col} BOOLEAN NOT NULL DEFAULT FALSE"))

    # Point-to-Point Routes: safely add Van Trip Calculator / DOE Fuel Sync columns for existing DBs.
    _p2p_cols = {c["name"] for c in inspect(db.engine).get_columns("p2p_route")}
    _is_pg = db.engine.dialect.name == "postgresql"
    _p2p_new_cols = (
        ("auto_fuel_pricing", "BOOLEAN NOT NULL DEFAULT FALSE"),
        ("calc_km", "DOUBLE PRECISION NOT NULL DEFAULT 0.0" if _is_pg else "REAL NOT NULL DEFAULT 0.0"),
        ("calc_kml", "DOUBLE PRECISION NOT NULL DEFAULT 9.5" if _is_pg else "REAL NOT NULL DEFAULT 9.5"),
        ("calc_fuel_type", "VARCHAR(20) NOT NULL DEFAULT 'diesel'"),
        ("calc_region_addon", "DOUBLE PRECISION NOT NULL DEFAULT 0.0" if _is_pg else "REAL NOT NULL DEFAULT 0.0"),
        ("calc_toll", "DOUBLE PRECISION NOT NULL DEFAULT 0.0" if _is_pg else "REAL NOT NULL DEFAULT 0.0"),
        ("calc_driver_fee", "DOUBLE PRECISION NOT NULL DEFAULT 2500.0" if _is_pg else "REAL NOT NULL DEFAULT 2500.0"),
        ("calc_rental_fee", "DOUBLE PRECISION NOT NULL DEFAULT 3500.0" if _is_pg else "REAL NOT NULL DEFAULT 3500.0"),
        ("calc_days", "INTEGER NOT NULL DEFAULT 1"),
        ("calc_divide_pax", "INTEGER NOT NULL DEFAULT 14"),
    )
    for _col_name, _col_def in _p2p_new_cols:
        if _col_name not in _p2p_cols:
            with db.engine.begin() as _conn:
                if _is_pg:
                    _conn.execute(text(f"ALTER TABLE p2p_route ADD COLUMN IF NOT EXISTS {_col_name} {_col_def}"))
                else:
                    _conn.execute(text(f"ALTER TABLE p2p_route ADD COLUMN {_col_name} {_col_def}"))

    # Sales Invoice: safely add downpayment_amount, balance_amount, and payment method columns for existing DBs.
    _inv_cols = {c["name"] for c in inspect(db.engine).get_columns("sales_invoice")}
    _inv_num_type = "DOUBLE PRECISION NOT NULL DEFAULT 0.0" if _is_pg else "REAL NOT NULL DEFAULT 0.0"
    for _col_name, _col_def in (
        ("downpayment_amount", _inv_num_type),
        ("balance_amount", _inv_num_type),
        ("downpayment_method", "VARCHAR(80)"),
        ("balance_method", "VARCHAR(80)"),
    ):
        if _col_name not in _inv_cols:
            with db.engine.begin() as _conn:
                if _is_pg:
                    _conn.execute(text(f"ALTER TABLE sales_invoice ADD COLUMN IF NOT EXISTS {_col_name} {_col_def}"))
                else:
                    _conn.execute(text(f"ALTER TABLE sales_invoice ADD COLUMN {_col_name} {_col_def}"))

    # db.create_all() does not add columns to an existing table, so add the
    # document fields safely for existing SQLite and PostgreSQL databases.
    franchise_columns = {
        column["name"]
        for column in inspect(db.engine).get_columns("franchise_application")
    }
    binary_column_type = "BYTEA" if db.engine.dialect.name == "postgresql" else "BLOB"
    with db.engine.begin() as connection:
        if "or_file_data" not in franchise_columns:
            connection.execute(
                text(f"ALTER TABLE franchise_application ADD COLUMN or_file_data {binary_column_type}")
            )
        if "cr_file_data" not in franchise_columns:
            connection.execute(
                text(f"ALTER TABLE franchise_application ADD COLUMN cr_file_data {binary_column_type}")
            )
        if "or_file_mimetype" not in franchise_columns:
            connection.execute(
                text("ALTER TABLE franchise_application ADD COLUMN or_file_mimetype VARCHAR(150)")
            )
        if "cr_file_mimetype" not in franchise_columns:
            connection.execute(
                text("ALTER TABLE franchise_application ADD COLUMN cr_file_mimetype VARCHAR(150)")
            )

    reservation_columns = {
        column["name"] for column in inspect(db.engine).get_columns("reservation")
    }
    with db.engine.begin() as connection:
        if "pickup_date" not in reservation_columns:
            connection.execute(
                text("ALTER TABLE reservation ADD COLUMN pickup_date VARCHAR(10)")
            )
        if "pickup_time" not in reservation_columns:
            connection.execute(
                text("ALTER TABLE reservation ADD COLUMN pickup_time VARCHAR(5)")
            )
        if "destination" not in reservation_columns:
            connection.execute(
                text("ALTER TABLE reservation ADD COLUMN destination VARCHAR(200)")
            )
        if "receipt_data" not in reservation_columns:
            connection.execute(
                text(f"ALTER TABLE reservation ADD COLUMN receipt_data {binary_column_type}")
            )
        if "receipt_mimetype" not in reservation_columns:
            connection.execute(
                text("ALTER TABLE reservation ADD COLUMN receipt_mimetype VARCHAR(150)")
            )

    tour_columns = {
        column["name"] for column in inspect(db.engine).get_columns("tour_application")
    }
    with db.engine.begin() as connection:
        if "receipt_data" not in tour_columns:
            connection.execute(
                text(f"ALTER TABLE tour_application ADD COLUMN receipt_data {binary_column_type}")
            )
        if "receipt_mimetype" not in tour_columns:
            connection.execute(
                text("ALTER TABLE tour_application ADD COLUMN receipt_mimetype VARCHAR(150)")
            )

    gcash_columns = {
        column["name"] for column in inspect(db.engine).get_columns("g_cash_payment")
    }
    with db.engine.begin() as connection:
        if "receipt_data" not in gcash_columns:
            connection.execute(
                text(f"ALTER TABLE g_cash_payment ADD COLUMN receipt_data {binary_column_type}")
            )
        if "receipt_mimetype" not in gcash_columns:
            connection.execute(
                text("ALTER TABLE g_cash_payment ADD COLUMN receipt_mimetype VARCHAR(150)")
            )


    p2p_msg_columns = {
        column["name"] for column in inspect(db.engine).get_columns("p2p_message")
    }
    with db.engine.begin() as connection:
        if "sender_phone" not in p2p_msg_columns:
            connection.execute(text("ALTER TABLE p2p_message ADD COLUMN sender_phone VARCHAR(60)"))

    van_columns = {column["name"] for column in inspect(db.engine).get_columns("van")}
    with db.engine.begin() as connection:
        if "schedule_date" not in van_columns:
            connection.execute(text("ALTER TABLE van ADD COLUMN schedule_date VARCHAR(10)"))
        if "schedule_time" not in van_columns:
            connection.execute(text("ALTER TABLE van ADD COLUMN schedule_time VARCHAR(5)"))
        if "schedule_note" not in van_columns:
            connection.execute(text("ALTER TABLE van ADD COLUMN schedule_note VARCHAR(500)"))
        if "schedule_end_date" not in van_columns:
            connection.execute(text("ALTER TABLE van ADD COLUMN schedule_end_date VARCHAR(10)"))
        if "schedule_days" not in van_columns:
            connection.execute(text("ALTER TABLE van ADD COLUMN schedule_days INTEGER"))

    member_columns = {column["name"] for column in inspect(db.engine).get_columns("member")}
    if "must_change_password" not in member_columns:
        try:
            with db.engine.begin() as connection:
                if db.engine.dialect.name == "postgresql":
                    connection.execute(
                        text("ALTER TABLE member ADD COLUMN IF NOT EXISTS must_change_password BOOLEAN NOT NULL DEFAULT TRUE")
                    )
                else:
                    connection.execute(
                        text("ALTER TABLE member ADD COLUMN must_change_password BOOLEAN NOT NULL DEFAULT 1")
                    )
        except Exception:
            pass
    if "initial_password" not in member_columns:
        try:
            with db.engine.begin() as connection:
                if db.engine.dialect.name == "postgresql":
                    connection.execute(
                        text("ALTER TABLE member ADD COLUMN IF NOT EXISTS initial_password VARCHAR(64)")
                    )
                else:
                    connection.execute(
                        text("ALTER TABLE member ADD COLUMN initial_password VARCHAR(64)")
                    )
        except Exception:
            pass
    for col_name in ("motor_number", "chassis_number"):
        if col_name not in member_columns:
            try:
                with db.engine.begin() as connection:
                    if db.engine.dialect.name == "postgresql":
                        connection.execute(
                            text(f"ALTER TABLE member ADD COLUMN IF NOT EXISTS {col_name} VARCHAR(100)")
                        )
                    else:
                        connection.execute(
                            text(f"ALTER TABLE member ADD COLUMN {col_name} VARCHAR(100)")
                        )
            except Exception:
                pass

    
    if not P2PRoute.query.first():
        default_p2p_routes = [
            P2PRoute(
                origin="Manila (Eton Centris, QC)",
                destination="Baguio City",
                dropoff_points="SM City Baguio, Burnham Park, Gov. Pack Terminal, Session Road",
                departure_times="05:30 AM, 01:00 PM, 09:30 PM",
                fare_per_seat=650.0,
                service_charge=50.0,
                van_label="EnAsia Tourist Van - High Roof (14-Seater)",
                terminal_address="Eton Centris Station Terminal, EDSA cor. Quezon Ave, Quezon City",
                seat_capacity=14,
                status="Active",
            ),
            P2PRoute(
                origin="Dau / Clark Terminal (Mabalacat)",
                destination="Baguio City",
                dropoff_points="SM City Baguio, Burnham Park, Gov. Pack Terminal",
                departure_times="07:00 AM, 02:00 PM, 08:00 PM",
                fare_per_seat=600.0,
                service_charge=50.0,
                van_label="EnAsia Tourist Van - DAU Express (14-Seater)",
                terminal_address="Dau Bus & Van Terminal, Mabalacat, Pampanga",
                seat_capacity=14,
                status="Active",
            ),
            P2PRoute(
                origin="Manila (Eton Centris, QC)",
                destination="La Union (San Juan / Urbiztondo)",
                dropoff_points="SM City La Union (San Fernando), Urbiztondo Surf Town (San Juan), Sebay Surf Central",
                departure_times="05:00 AM, 02:00 PM, 10:00 PM",
                fare_per_seat=650.0,
                service_charge=50.0,
                van_label="EnAsia Tourist Van - North Coast (14-Seater)",
                terminal_address="Eton Centris Station Terminal, Quezon City",
                seat_capacity=14,
                status="Active",
            ),
            P2PRoute(
                origin="Baguio City",
                destination="Manila (Eton Centris, QC)",
                dropoff_points="SM North EDSA, Eton Centris QC, Cubao Farmers Plaza, Mall of Asia (MOA)",
                departure_times="06:00 AM, 02:00 PM, 08:30 PM",
                fare_per_seat=650.0,
                service_charge=50.0,
                van_label="EnAsia Tourist Van - High Roof (14-Seater)",
                terminal_address="Gov. Pack Road Van Terminal, Baguio City",
                seat_capacity=14,
                status="Active",
            ),
        ]
        for rt in default_p2p_routes:
            db.session.add(rt)
        db.session.commit()



    if not P2PRoute.query.filter(P2PRoute.destination.ilike("%Matnog%")).first():
        db.session.add(
            P2PRoute(
                origin="Manila (Cubao / Eton Centris QC)",
                destination="Bicol — Sorsogon / Matnog",
                dropoff_points="Naga City, Legazpi City (Albay), Sorsogon City, Matnog Port Terminal",
                departure_times="05:30 AM, 01:00 PM, 08:00 PM",
                fare_per_seat=1500.0,
                service_charge=50.0,
                van_label="EnAsia Tourist Van - Bicol / Matnog Express (14-Seater)",
                terminal_address="Eton Centris / Cubao Terminal, Quezon City, Metro Manila",
                seat_capacity=14,
                status="Active",
            )
        )
        db.session.add(
            P2PRoute(
                origin="Bicol — Sorsogon / Matnog",
                destination="Manila (Cubao / Eton Centris QC)",
                dropoff_points="Turbina Calamba, Alabang Starmall, Mall of Asia (MOA), Pasay Rotonda, Cubao Farmers, SM North EDSA, Eton Centris QC",
                departure_times="06:00 AM, 01:00 PM, 07:30 PM",
                fare_per_seat=1500.0,
                service_charge=50.0,
                van_label="EnAsia Tourist Van - Bicol / Matnog Express (14-Seater)",
                terminal_address="EnAsia Matnog / Sorsogon Booking & Dispatch Terminal, Bicol",
                seat_capacity=14,
                status="Active",
            )
        )
        db.session.commit()


    if not P2PRoute.query.filter(P2PRoute.origin.ilike("%Mall of Asia%")).first():
        db.session.add(
            P2PRoute(
                origin="Mall of Asia (MOA) / SM North EDSA",
                destination="Baguio City",
                dropoff_points="SM City Baguio, Burnham Park, Gov. Pack Terminal, Session Road",
                departure_times="05:00 AM, 01:00 PM, 09:00 PM",
                fare_per_seat=650.0,
                service_charge=50.0,
                van_label="EnAsia Tourist Van - High Roof (14-Seater)",
                terminal_address="Mall of Asia (MOA) / SM North EDSA Pick-up Terminal, Metro Manila",
                seat_capacity=14,
                status="Active",
            )
        )
        db.session.add(
            P2PRoute(
                origin="Mall of Asia (MOA) / SM North EDSA",
                destination="Bicol — Sorsogon / Matnog",
                dropoff_points="Naga City, Legazpi City (Albay), Sorsogon City, Matnog Port Terminal",
                departure_times="05:00 AM, 12:30 PM, 07:30 PM",
                fare_per_seat=1500.0,
                service_charge=50.0,
                van_label="EnAsia Tourist Van - Bicol / Matnog Express (14-Seater)",
                terminal_address="Mall of Asia (MOA) / SM North EDSA Pick-up Terminal, Metro Manila",
                seat_capacity=14,
                status="Active",
            )
        )
        db.session.add(
            P2PRoute(
                origin="Baguio City",
                destination="Mall of Asia (MOA) / SM North EDSA",
                dropoff_points="SM North EDSA, Eton Centris QC, Cubao, Mall of Asia (MOA)",
                departure_times="06:00 AM, 02:00 PM, 08:30 PM",
                fare_per_seat=650.0,
                service_charge=50.0,
                van_label="EnAsia Tourist Van - High Roof (14-Seater)",
                terminal_address="Gov. Pack Road Van Terminal, Baguio City",
                seat_capacity=14,
                status="Active",
            )
        )
        db.session.add(
            P2PRoute(
                origin="Bicol — Sorsogon / Matnog",
                destination="Mall of Asia (MOA) / SM North EDSA",
                dropoff_points="Turbina Calamba, Alabang, Mall of Asia (MOA), Cubao, SM North EDSA",
                departure_times="06:00 AM, 01:00 PM, 07:30 PM",
                fare_per_seat=1500.0,
                service_charge=50.0,
                van_label="EnAsia Tourist Van - Bicol / Matnog Express (14-Seater)",
                terminal_address="EnAsia Matnog / Sorsogon Dispatch Terminal, Bicol",
                seat_capacity=14,
                status="Active",
            )
        )
        db.session.commit()

    if not Van.query.first():
        db.session.add(
            Van(
                name="Toyota Hiace",
                plate_number="ABC-1234",
                driver_name="Juan Dela Cruz",
                status="Available",
            )
        )
        db.session.add(
            Van(
                name="Nissan Urvan",
                plate_number="XYZ-5678",
                driver_name="Pedro Santos",
                status="Available",
            )
        )
        db.session.commit()

    if not FranchiseOption.query.first():
        db.session.add(
            FranchiseOption(
                title="Option 1: Full Cash Payment",
                details="Pay the full amount upfront with a special discount and instant approval.",
            )
        )
        db.session.add(
            FranchiseOption(
                title="Option 2: Installment Plan",
                details="Pay a down payment and split the rest into manageable monthly installments.",
            )
        )
        db.session.add(
            FranchiseOption(
                title="Option 3: Revenue Sharing",
                details="Partner with us by sharing a percentage of your monthly earnings.",
            )
        )
        db.session.commit()

    if not Member.query.first():
        seed_file = os.path.join(app.root_path, "seed_members.json")
        if os.path.isfile(seed_file):
            with open(seed_file, "r", encoding="utf-8") as sf:
                seed_data = json.load(sf)
            for item in seed_data:
                m = Member(
                    member_code=item["member_code"],
                    full_name=item["full_name"],
                    status=item.get("status") or "Active",
                    address=item.get("address") or None,
                    member_id_no=item.get("member_id_no") or None,
                    driver_license=item.get("driver_license") or None,
                    unit_name=item.get("unit_name") or None,
                    vehicle=item.get("vehicle") or None,
                    plate_number=item.get("plate_number") or None,
                    mv_file_number=item.get("mv_file_number") or None,
                    motor_number=item.get("motor_number") or None,
                    chassis_number=item.get("chassis_number") or None,
                    franchise_case=item.get("franchise_case") or None,
                    batch_number=item.get("batch_number") or None,
                    franchise_start_date=item.get("franchise_start_date") or None,
                    monthly_dues=item.get("monthly_dues") or "₱0.00",
                    due_day=item.get("due_day") or None,
                    moa_status=item.get("moa_status") or None,
                    lease_status=item.get("lease_status") or None,
                    pa_status=item.get("pa_status") or "Not recorded",
                    cpc_status=item.get("cpc_status") or "Not recorded",
                    original_or_cr=item.get("original_or_cr") or None,
                    facebook_name=item.get("facebook_name") or None,
                    terms=item.get("terms") or None,
                    must_change_password=True,
                )
                from office_db import generate_short_member_password as _gen_pw
                temp_pw = _gen_pw(6)
                m.initial_password = temp_pw
                m.set_password(temp_pw)
                db.session.add(m)
            db.session.commit()

from office_db import (
    init_office_db,
    _models as office_models,
    _now_iso,
    _member_batch_sort_key,
    _sync_office_member_to_portal,
    ensure_unique_member_passwords,
    generate_next_office_member_code,
    generate_next_office_id_number,
    generate_short_member_password,
    sync_all_office_members_to_portal,
    sync_portal_member_to_office,
)

init_office_db(app, db, portal_member_model=Member)

ADMIN_USER = "admin"
ADMIN_PASS = "enasia2026"
STAFF_ROLES = ("Admin", "Editor", "View only", "P2P Admin", "Tour Coordinator", "Driver")


@app.before_request
def enforce_admin_role_permissions():
    """Enforce View-only, Editor, and P2P Admin role restrictions across /admin routes."""
    path = request.path
    if not path.startswith("/admin"):
        return None
    if path in ("/admin", "/admin/logout", "/admin/change-my-password"):
        return None
    if not session.get("logged_in"):
        return None

    role = session.get("admin_role", "Admin")

    # Admin signed in through the main website Login button (/staff/sign-in):
    # restrict to ONLY Van Schedule, Tour Package, and the Driver & Coordinator Portal (/staff).
    if session.get("portal_only"):
        allowed_portal_admin = (
            path == "/admin/vans-schedule"
            or path.startswith("/admin/van/")
            or path == "/admin/tours"
            or path.startswith("/admin/tour/")
            or path.startswith("/admin/receipt/tour/")
            or path.startswith("/admin/upload-receipt/tour/")
        )
        if not allowed_portal_admin:
            return redirect(url_for("staff_portal"))
        return None

    # P2P Admin (e.g. Samar Admin) can ONLY access the Point-to-Point Admin window & its actions
    if role == "P2P Admin":
        allowed_p2p = (
            path == "/admin/point-to-point"
            or path.startswith("/admin/p2p/")
            or path.startswith("/admin/receipt/p2p/")
        )
        if not allowed_p2p:
            return redirect(url_for("admin_p2p_dashboard"))
        return None

    # Tour Coordinator can ONLY access Tour Applications & approve/manage tour bookings
    if role == "Tour Coordinator":
        allowed_tour = (
            path == "/admin/tours"
            or path.startswith("/admin/tour/")
            or path.startswith("/admin/receipt/tour/")
            or path.startswith("/admin/upload-receipt/tour/")
        )
        if not allowed_tour:
            return redirect(url_for("admin_tours_dashboard"))
        return None

    # Driver can ONLY access Van Schedule (view schedule, save/clear van trip schedule, toggle availability)
    if role == "Driver":
        allowed_driver = (
            path == "/admin/vans-schedule"
            or (path.startswith("/admin/van/") and path.endswith("/schedule"))
            or path.startswith("/admin/van/toggle/")
        )
        if not allowed_driver:
            return redirect(url_for("admin_vans_schedule"))
        return None

    if path.startswith("/admin/database"):
        return None

    # Admin-only user management routes
    if path.startswith("/admin/users") and role != "Admin":
        flash("Only an Administrator can manage staff user accounts.", "error")
        return redirect(request.referrer or url_for("admin_dashboard"))

    # View-only accounts cannot perform any modifying actions (POST or GET approve/delete/toggle)
    if role == "View only":
        is_modifying_get = (
            path.startswith("/admin/approve/")
            or path.startswith("/admin/tour/delete/")
            or path.startswith("/admin/van/toggle/")
        )
        if request.method != "GET" or is_modifying_get:
            flash("View-only accounts cannot add, edit, approve, or delete records.", "error")
            return redirect(request.referrer or url_for("admin_dashboard"))
    return None


@app.route("/")
def home():
    return render_template("index.html")


@app.route("/franchise")
def franchise():
    all_options = FranchiseOption.query.all()
    return render_template("franchise.html", options=all_options)


@app.route("/franchise/apply/<int:option_id>", methods=["GET", "POST"])
def franchise_apply(option_id):
    if request.method == "POST":
        full_name = request.form.get("full_name")
        address = request.form.get("address")
        contact = request.form.get("contact")
        email = request.form.get("email")
        vehicle_type = request.form.get("vehicle_type")
        vehicle_model = request.form.get("vehicle_model")
        plate_number = request.form.get("plate_number")

        # Store OR/CR file bytes in the database instead of SnapDeploy's
        # temporary local filesystem. The filenames remain for admin display
        # and compatibility with older application records.
        or_file = request.files.get("or_file")
        or_filename = ""
        or_file_data = None
        or_file_mimetype = None
        if or_file and or_file.filename != "":
            safe_name = secure_filename(or_file.filename)
            or_filename = f"or{option_id}_{uuid.uuid4().hex}_{safe_name}"[:200]
            or_file_data = or_file.read()
            or_file_mimetype = mimetypes.guess_type(safe_name)[0] or "application/octet-stream"

        cr_file = request.files.get("cr_file")
        cr_filename = ""
        cr_file_data = None
        cr_file_mimetype = None
        if cr_file and cr_file.filename != "":
            safe_name = secure_filename(cr_file.filename)
            cr_filename = f"cr{option_id}_{uuid.uuid4().hex}_{safe_name}"[:200]
            cr_file_data = cr_file.read()
            cr_file_mimetype = mimetypes.guess_type(safe_name)[0] or "application/octet-stream"

        new_app = FranchiseApplication(
            full_name=full_name,
            address=address,
            contact=contact,
            email=email,
            vehicle_type=vehicle_type,
            vehicle_model=vehicle_model,
            plate_number=plate_number,
            or_file=or_filename,
            cr_file=cr_filename,
            or_file_data=or_file_data,
            cr_file_data=cr_file_data,
            or_file_mimetype=or_file_mimetype,
            cr_file_mimetype=cr_file_mimetype,
            status=f"Pending (Option {option_id})"
        )
        db.session.add(new_app)
        db.session.commit()

        return render_template("franchise_apply.html", success=True, option_id=option_id)

    return render_template("franchise_apply.html", success=False, option_id=option_id)


VAN_PHOTO_RULES = [
    ("mystique", "images/vans/mystique.jpg"),
    ("majestic", "images/vans/majestic.jpg"),
    ("loki", "images/vans/loki.jpg"),
    ("commius", "images/vans/commius.jpg"),
    ("comius", "images/vans/commius.jpg"),
    ("grey", "images/vans/grey.jpg"),
    ("fortune", "images/vans/fortune.jpg"),
    ("prime", "images/vans/prime.jpg"),
    ("trinity", "images/vans/trinity.jpg"),
    ("phoenix", "images/vans/phoenix.jpg"),
    ("optimus", "images/vans/optimus.jpg"),
    ("travis", "images/vans/travis.jpg"),
]


def get_van_photo_path(van_name):
    if not van_name:
        return None
    name_lower = van_name.strip().lower()
    if re.search(r"\bfortuner\b", name_lower):
        return None
    for keyword, rel_path in VAN_PHOTO_RULES:
        if re.search(rf"\b{re.escape(keyword)}\b", name_lower):
            return rel_path
    return None


@app.route("/vans-list")
def vans_list():
    all_vans = Van.query.all()
    approved_reservations = Reservation.query.filter_by(status="Approved").order_by(
        Reservation.pickup_date, Reservation.pickup_time
    ).all()
    reservations_by_van = {}
    for reservation in approved_reservations:
        period = reservation_period(reservation)
        if period is None:
            continue
        start_date, end_date = period
        if end_date <= datetime.now(BUSINESS_TIMEZONE).date():
            continue
        reservations_by_van.setdefault(reservation.vans, []).append(
            {
                "start_date": start_date.isoformat(),
                "last_reserved_date": (end_date - timedelta(days=1)).isoformat(),
                "pickup_time": reservation.pickup_time,
                "days": reservation.days,
            }
        )
    for van in all_vans:
        m_period = van_manual_period(van)
        if m_period is not None:
            m_start, m_end = m_period
            if m_end > datetime.now(BUSINESS_TIMEZONE).date():
                s_iso = m_start.isoformat()
                e_iso = (m_end - timedelta(days=1)).isoformat()
                existing_list = reservations_by_van.setdefault(van.name, [])
                if not any(item["start_date"] == s_iso and item["last_reserved_date"] == e_iso for item in existing_list):
                    existing_list.append(
                        {
                            "start_date": s_iso,
                            "last_reserved_date": e_iso,
                            "pickup_time": van.schedule_time,
                            "days": (m_end - m_start).days,
                        }
                    )
    van_statuses = {
        van.id: get_van_display_status(van, approved_reservations)
        for van in all_vans
    }
    van_photos = {
        van.id: get_van_photo_path(van.name)
        for van in all_vans
    }

    return render_template(
        "vans_list.html",
        vans=all_vans,
        reservations_by_van=reservations_by_van,
        van_statuses=van_statuses,
        van_photos=van_photos,
    )


@app.route("/vans-list/<int:van_id>")
def van_detail(van_id):
    van = Van.query.get_or_404(van_id)
    approved_reservations = Reservation.query.filter_by(status="Approved").order_by(
        Reservation.pickup_date, Reservation.pickup_time
    ).all()
    van_status = get_van_display_status(van, approved_reservations)
    photo_path = get_van_photo_path(van.name)
    return render_template(
        "van_detail.html",
        van=van,
        van_status=van_status,
        photo_path=photo_path,
    )


@app.route("/tour-package")
def tour_package():
    return render_template("tour_packages.html")


@app.route("/tour-package/<package_slug>")
def tour_package_detail(package_slug):
    packages = {
        "casiguran-aurora-casapsapan-beach": {
            "title": "Casiguran Aurora x Casapsapan Beach (High Roof Van)",
            "available": True,
            "template": "tour_package.html",
        },
        "baguio": {
            "title": "Baguio",
            "available": True,
            "template": "tour_package_baguio.html",
        },
        "ilocos": {
            "title": "Ilocos Sur + Ilocos Norte",
            "available": True,
            "template": "tour_package_ilocos.html",
        },
        "la-union": {"title": "La Union", "available": False},
        "jomalig-island": {
            "title": "Jomalig Island",
            "available": True,
            "template": "tour_package_jomalig.html",
        },
        "calayan": {
            "title": "Calayan Island",
            "available": True,
            "template": "tour_package_calayan.html",
        },
        "kalanggaman-tacloban-matnog-albay": {
            "title": "Kalanggaman Island, Tacloban, Pink Beach Matnog + Albay",
            "available": True,
            "template": "tour_package_kalanggaman.html",
        },
        "burias-island": {
            "title": "Burias Island",
            "available": True,
            "template": "tour_package_burias.html",
        },
        "bolinao-pangasinan": {
            "title": "Bolinao Pangasinan",
            "available": True,
            "template": "tour_package_bolinao.html",
        },
    }
    package = packages.get(package_slug)
    if package is None:
        return "Tour package not found", 404
    if package["available"]:
        return render_template(package["template"])
    return render_template("tour_package_coming_soon.html", package_title=package["title"])


@app.route("/tour/apply", methods=["GET", "POST"])
def tour_apply():
    if request.method == "POST":
        full_name = request.form.get("full_name")
        address = request.form.get("address")
        contact = request.form.get("contact")
        email = request.form.get("email")
        tour_package = request.form.get("tour_package")
        tour_date = request.form.get("tour_date")
        pax = request.form.get("pax")

        new_tour = TourApplication(
            full_name=full_name,
            address=address,
            contact=contact,
            email=email,
            tour_package=tour_package,
            tour_date=tour_date,
            pax=int(pax) if pax else 1,
            status="Pending"
        )
        db.session.add(new_tour)
        db.session.commit()

        return render_template("tour_apply.html", success=True)

    return render_template("tour_apply.html", success=False)


@app.route("/tour-gcash")
def tour_gcash():
    return render_template("tour_gcash.html", success=False)


@app.route("/upload_tour_receipt", methods=["POST"])
def upload_tour_receipt():
    sender_name = request.form.get("sender_name", "").strip().lower()
    file = request.files.get("receipt")

    if file and file.filename != "":
        safe_name = secure_filename(file.filename)
        filename = f"tour_receipt_{uuid.uuid4().hex[:8]}_{safe_name}"[:200]
        file_bytes = file.read()
        file_mimetype = mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
        try:
            with open(os.path.join(app.config["UPLOAD_FOLDER"], filename), "wb") as fp:
                fp.write(file_bytes)
        except Exception:
            pass

        tour_app = TourApplication.query.filter(
            db.func.lower(TourApplication.full_name) == sender_name
        ).order_by(TourApplication.id.desc()).first()

        if tour_app:
            tour_app.receipt = filename
            tour_app.receipt_data = file_bytes
            tour_app.receipt_mimetype = file_mimetype
            tour_app.status = "Receipt Uploaded"
            db.session.commit()

    return render_template("tour_gcash.html", success=True)


@app.route("/rental", methods=["GET", "POST"])
def rental():
    return _handle_rental_booking(office_walkin=False)


@app.route("/admin/walkin-rental", methods=["GET", "POST"])
def admin_walkin_rental():
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    return _handle_rental_booking(office_walkin=True)


def _handle_rental_booking(office_walkin=False):
    available_vans = Van.query.filter_by(status="Available").all()
    all_rates = DestinationRate.query.all()
    approved_reservations = Reservation.query.filter_by(status="Approved").all()
    schedules_by_van = {}
    for reservation in approved_reservations:
        period = reservation_period(reservation)
        if period is None:
            continue
        start_date, end_date = period
        if end_date <= datetime.now(BUSINESS_TIMEZONE).date():
            continue
        schedules_by_van.setdefault(reservation.vans, []).append(
            {
                "start": start_date.isoformat(),
                "end": end_date.isoformat(),
                "time": reservation.pickup_time or "",
            }
        )
    for van in available_vans:
        m_period = van_manual_period(van)
        if m_period is not None:
            m_start, m_end = m_period
            if m_end > datetime.now(BUSINESS_TIMEZONE).date():
                s_iso = m_start.isoformat()
                e_iso = m_end.isoformat()
                existing_list = schedules_by_van.setdefault(van.name, [])
                if not any(item["start"] == s_iso and item["end"] == e_iso for item in existing_list):
                    existing_list.append(
                        {
                            "start": s_iso,
                            "end": e_iso,
                            "time": van.schedule_time or "",
                        }
                    )

    selected_van_name = (request.args.get("van") or "").strip()
    available_by_name = {van.name: van for van in available_vans}
    is_office_walkin = bool(
        office_walkin
        and session.get("logged_in")
        and session.get("admin_role", "Admin") != "View only"
    )

    if request.method == "POST":
        name = (request.form.get("name") or "").strip()
        address = (request.form.get("address") or "").strip()
        contact = (request.form.get("contact") or "").strip()
        raw_vans = [v.strip() for v in request.form.getlist("vans") if (v or "").strip()]
        try:
            requested_van_count = int(request.form.get("van_count") or len(raw_vans) or 1)
        except (TypeError, ValueError):
            requested_van_count = len(raw_vans) or 1
        selected_van_name = raw_vans[0] if raw_vans else selected_van_name

        destination_raw = request.form.get("destination", "").strip()
        other_destination = request.form.get("other_destination", "").strip()
        destination = other_destination if destination_raw == "__other__" else destination_raw
        pickup = (request.form.get("pickup") or "").strip()
        pickup_date = (request.form.get("pickup_date") or "").strip()
        pickup_time = (request.form.get("pickup_time") or "").strip()
        dropoff = (request.form.get("dropoff") or "").strip()
        days = request.form.get("days")

        create_invoice = bool(is_office_walkin and request.form.get("create_invoice") == "on")
        invoice_package = (request.form.get("invoice_package") or "standard").strip()
        if invoice_package not in INVOICE_PACKAGE_PRESETS:
            invoice_package = "standard"
        invoice_unit_price_raw = (request.form.get("invoice_unit_price") or "").strip()
        invoice_downpayment_raw = (request.form.get("invoice_downpayment") or "0").strip()
        invoice_downpayment_method = (request.form.get("invoice_downpayment_method") or "GCash").strip()[:80]
        invoice_balance_method = (request.form.get("invoice_balance_method") or "Cash (After Rent)").strip()[:80]
        invoice_vat = request.form.get("invoice_vat") == "on"

        form_data = {
            "name": name,
            "address": address,
            "contact": contact,
            "destination": destination_raw,
            "other_destination": other_destination,
            "pickup": pickup,
            "pickup_date": pickup_date,
            "pickup_time": pickup_time,
            "dropoff": dropoff,
            "days": str(days or "1"),
            "create_invoice": create_invoice,
            "invoice_package": invoice_package,
            "invoice_unit_price": invoice_unit_price_raw,
            "invoice_downpayment": invoice_downpayment_raw,
            "invoice_downpayment_method": invoice_downpayment_method,
            "invoice_balance_method": invoice_balance_method,
            "invoice_vat": invoice_vat,
        }

        try:
            requested_start = datetime.strptime(pickup_date, "%Y-%m-%d").date()
            rental_days = int(days)
            if rental_days < 1:
                raise ValueError
            rental_nights = max(rental_days - 1, 0)
        except (TypeError, ValueError):
            requested_start = None
            rental_days = 0
            rental_nights = 0

        invoice_unit_price = 0.0
        invoice_downpayment = 0.0
        if create_invoice:
            try:
                invoice_unit_price = float(invoice_unit_price_raw)
            except (TypeError, ValueError):
                invoice_unit_price = 0.0
            try:
                invoice_downpayment = max(float(invoice_downpayment_raw or 0), 0.0)
            except (TypeError, ValueError):
                invoice_downpayment = 0.0

        reservation_error = None
        if not raw_vans or requested_van_count < 1:
            reservation_error = "Please select at least one available van."
        elif len(raw_vans) != requested_van_count:
            reservation_error = f"Please select all {requested_van_count} vans for your booking."
        elif len(set(raw_vans)) != len(raw_vans):
            reservation_error = "You selected the same van more than once. Please choose a different van for each slot."
        elif create_invoice and invoice_unit_price <= 0:
            reservation_error = "Please enter a valid Rent Price per Van greater than 0 to create a Sales Invoice."
        else:
            unavailable_vans = [v for v in raw_vans if v not in available_by_name]
            if unavailable_vans:
                reservation_error = (
                    f"Not currently available for booking: {', '.join(unavailable_vans)}."
                )
            elif requested_start is None:
                reservation_error = (
                    "Enter a valid pickup date and book for at least 1 day."
                )
            else:
                conflicting_vans = [
                    v
                    for v in raw_vans
                    if find_reservation_conflict(v, requested_start, rental_days)
                ]
                if conflicting_vans:
                    label = (
                        f"{conflicting_vans[0]} is already reserved"
                        if len(conflicting_vans) == 1
                        else f"{', '.join(conflicting_vans)} are already reserved"
                    )
                    reservation_error = (
                        f"{label} for one or more of your selected dates. "
                        "Please choose another van or date range."
                    )

        if reservation_error:
            return render_template(
                "rental.html",
                success=False,
                vans_list=available_vans,
                rates=all_rates,
                schedules_by_van=schedules_by_van,
                reservation_error=reservation_error,
                selected_van_name=selected_van_name,
                selected_van_names=raw_vans,
                selected_van_count=max(requested_van_count, 1),
                form_data=form_data,
                is_office_walkin=is_office_walkin,
            )

        file = request.files.get("receipt")
        filename = ""
        receipt_data = None
        receipt_mimetype = None
        if file and file.filename != "":
            safe_name = secure_filename(file.filename)
            filename = f"rental_{uuid.uuid4().hex[:8]}_{safe_name}"[:200]
            receipt_data = file.read()
            receipt_mimetype = mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
            try:
                with open(os.path.join(app.config["UPLOAD_FOLDER"], filename), "wb") as fp:
                    fp.write(receipt_data)
            except Exception:
                pass

        for van_name in raw_vans:
            new_reservation = Reservation(
                name=name,
                address=address,
                contact=contact,
                vans=van_name,
                pickup=pickup,
                destination=destination or None,
                pickup_date=pickup_date,
                pickup_time=pickup_time,
                dropoff=dropoff,
                days=rental_days,
                nights=rental_nights,
                receipt=filename,
                receipt_data=receipt_data,
                receipt_mimetype=receipt_mimetype,
                status="Pending",
            )
            db.session.add(new_reservation)

        created_invoice = None
        if create_invoice:
            today_str = datetime.now(BUSINESS_TIMEZONE).strftime("%Y-%m-%d")
            qty = len(raw_vans)
            subtotal = round(invoice_unit_price * qty, 2)
            vat_amount = round(subtotal * 0.12, 2) if invoice_vat else 0.0
            total_amount = round(subtotal + vat_amount, 2)
            balance_amount = round(max(total_amount - invoice_downpayment, 0.0), 2)
            route_parts = [p for p in [pickup, destination or dropoff] if p]

            pkg = INVOICE_PACKAGE_PRESETS.get(invoice_package, INVOICE_PACKAGE_PRESETS["standard"])
            pkg_prefix = f"VAN SERVICE — {pkg['label']}" if pkg["label"] else "VAN SERVICE"
            service_title_val = f"{pkg_prefix} ({', '.join(raw_vans)})"[:150]

            uses_bank = (
                "bank" in invoice_downpayment_method.lower()
                or "bank" in invoice_balance_method.lower()
            )

            created_invoice = SalesInvoice(
                invoice_number=_next_sales_invoice_number(),
                invoice_date=today_str,
                due_date=pickup_date or today_str,
                client_name=name[:200],
                client_phone=contact[:80] or None,
                client_address=address[:300] or None,
                payment_acct_number="007350487298" if uses_bank else None,
                payment_acct_name="Gabriel L. Asiatico" if uses_bank else None,
                payment_bank_branch="Eastwest Novaliches-Gulod" if uses_bank else None,
                downpayment_method=invoice_downpayment_method if invoice_downpayment > 0 else None,
                balance_method=invoice_balance_method if balance_amount > 0 else "Paid in Full",
                service_title=service_title_val,
                trip_dates=_format_trip_dates_label(pickup_date, rental_days),
                trip_route=" to ".join(route_parts)[:200] or None,
                trip_duration=_format_trip_duration_label(rental_days),
                inclusions=pkg["inclusions"],
                exclusions=pkg["exclusions"] or None,
                unit_price=invoice_unit_price,
                quantity=qty,
                subtotal=subtotal,
                vat_enabled=invoice_vat,
                vat_amount=vat_amount,
                others_amount=0.0,
                total_amount=total_amount,
                downpayment_amount=invoice_downpayment,
                balance_amount=balance_amount,
                terms=DEFAULT_INVOICE_TERMS,
                signatory_name="MAE ASIATICO",
                signatory_title="MANAGER",
                status="Paid" if (total_amount > 0 and invoice_downpayment >= total_amount) else "Unpaid",
                created_by=session.get("admin_username", "admin"),
                created_at=datetime.now(BUSINESS_TIMEZONE).strftime("%Y-%m-%d %I:%M %p"),
            )
            db.session.add(created_invoice)

        db.session.commit()

        if created_invoice is not None:
            flash(
                f"Reservation for {len(raw_vans)} {'van' if len(raw_vans) == 1 else 'vans'} saved and Sales Invoice {created_invoice.invoice_number} created!",
                "success",
            )
            return redirect(url_for("admin_view_invoice", invoice_id=created_invoice.id))

        return render_template(
            "rental.html",
            success=True,
            booked_vans=raw_vans,
            vans_list=available_vans,
            rates=all_rates,
            schedules_by_van=schedules_by_van,
            selected_van_name=selected_van_name,
            selected_van_names=[selected_van_name] if selected_van_name else [],
            selected_van_count=1,
            form_data={},
            is_office_walkin=is_office_walkin,
        )

    return render_template(
        "rental.html",
        success=False,
        vans_list=available_vans,
        rates=all_rates,
        schedules_by_van=schedules_by_van,
        selected_van_name=selected_van_name,
        selected_van_names=[selected_van_name] if selected_van_name else [],
        selected_van_count=1,
        form_data={},
        is_office_walkin=is_office_walkin,
    )


@app.route("/status", methods=["GET", "POST"])
def check_status():
    result = None
    upload_success = session.pop('upload_success', False)

    if request.method == "POST":
        search_name = request.form.get("search_name", "").strip().lower()
        reservation = Reservation.query.filter(
            db.func.lower(Reservation.name) == search_name
        ).first()
        if reservation:
            result = reservation
        else:
            result = "not_found"

    return render_template("status.html", result=result, upload_success=upload_success)


@app.route("/gcash")
def gcash_page():
    return render_template("gcash.html", success=False)


@app.route("/submit-gcash-payment", methods=["POST"])
def submit_gcash_payment():
    full_name = request.form.get("full_name")
    contact = request.form.get("contact")
    file = request.files.get("receipt")

    if file and file.filename != "":
        safe_name = secure_filename(file.filename)
        filename = f"gcash_{uuid.uuid4().hex[:8]}_{safe_name}"[:200]
        file_bytes = file.read()
        file_mimetype = mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
        try:
            with open(os.path.join(app.config["UPLOAD_FOLDER"], filename), "wb") as fp:
                fp.write(file_bytes)
        except Exception:
            pass

        new_payment = GCashPayment(
            full_name=full_name,
            contact=contact,
            receipt=filename,
            receipt_data=file_bytes,
            receipt_mimetype=file_mimetype,
            status="Pending"
        )
        db.session.add(new_payment)
        db.session.commit()

    return render_template("gcash.html", success=True)


@app.route("/upload_receipt/<int:res_id>", methods=["POST"])
def upload_receipt(res_id):
    file = request.files.get("receipt")
    if file and file.filename != "":
        safe_name = secure_filename(file.filename)
        filename = f"receipt_{res_id}_{uuid.uuid4().hex[:6]}_{safe_name}"[:200]
        file_bytes = file.read()
        file_mimetype = mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
        try:
            with open(os.path.join(app.config["UPLOAD_FOLDER"], filename), "wb") as fp:
                fp.write(file_bytes)
        except Exception:
            pass

        reservation = db.session.get(Reservation, res_id)
        if reservation:
            reservation.receipt = filename
            reservation.receipt_data = file_bytes
            reservation.receipt_mimetype = file_mimetype
            db.session.commit()
            session['upload_success'] = True

            try:
                msg = EmailMessage()
                msg.set_subject(f"New Receipt from {reservation.name}")
                msg["From"] = "your_email@gmail.com"
                msg["To"] = "enriquezbilly06@gmail.com"
                
                email_body = f"Someone uploaded a receipt for the van rental.\n\nName: {reservation.name}\nVan: {reservation.vans}"
                msg.set_content(email_body)

                with smtplib.SMTP_SSL("smtp.gmail.com", 465) as smtp:
                    smtp.login("your_email@gmail.com", "your_app_password")
                    smtp.send_message(msg)
            except Exception as e:
                print("Error sending email:", e)

    return redirect(url_for("check_status"))


def parse_xlsx_rows(file_bytes):
    """Pure-Python .xlsx reader (no external library needed)."""
    rows = []
    with zipfile.ZipFile(BytesIO(file_bytes)) as zf:
        shared_strings = []
        if "xl/sharedStrings.xml" in zf.namelist():
            ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in ss_root.findall(".//{http://schemas.openxmlformats.org/spreadsheetml/2006/main}si"):
                texts = [
                    t.text or ""
                    for t in si.findall(".//{http://schemas.openxmlformats.org/spreadsheetml/2006/main}t")
                ]
                shared_strings.append("".join(texts))

        sheet_files = sorted(
            name for name in zf.namelist() if name.startswith("xl/worksheets/sheet") and name.endswith(".xml")
        )
        if not sheet_files:
            return rows

        sheet_root = ET.fromstring(zf.read(sheet_files[0]))
        ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"

        def col_to_idx(cell_ref):
            letters = "".join(ch for ch in cell_ref if ch.isalpha())
            idx = 0
            for ch in letters:
                idx = idx * 26 + (ord(ch.upper()) - ord("A") + 1)
            return idx - 1

        for row_el in sheet_root.findall(f".//{ns}row"):
            row_dict = {}
            max_col = -1
            for c_el in row_el.findall(f"{ns}c"):
                ref = c_el.attrib.get("r", "A1")
                c_idx = col_to_idx(ref)
                max_col = max(max_col, c_idx)
                c_type = c_el.attrib.get("t", "")
                v_el = c_el.find(f"{ns}v")
                is_el = c_el.find(f"{ns}is")
                val = ""
                if c_type == "s" and v_el is not None and v_el.text is not None:
                    s_idx = int(v_el.text)
                    val = shared_strings[s_idx] if 0 <= s_idx < len(shared_strings) else ""
                elif c_type == "inlineStr" and is_el is not None:
                    val = "".join(t.text or "" for t in is_el.findall(f".//{ns}t"))
                elif v_el is not None and v_el.text is not None:
                    val = v_el.text.strip()
                    if re.fullmatch(r"-?\d+\.0+", val):
                        val = val.split(".")[0]
                row_dict[c_idx] = val.strip()
            if max_col >= 0:
                rows.append([row_dict.get(i, "") for i in range(max_col + 1)])
    return rows


def _get_portal_member_financials(member):
    """Return strictly read-only payment and monthly dues rows (plus linked receipt IDs) for this member."""
    empty = {
        "payments": [],
        "monthly_dues": [],
        "payment_totals": {
            "Membership Fee": 0.0,
            "Franchise Processing Fee": 0.0,
            "Monthly Dues": 0.0,
            "Other Payment": 0.0,
        },
    }
    if not member or not (member.member_code or "").strip():
        return empty

    OfficeMember = office_models.get("OfficeMember")
    OfficePayment = office_models.get("OfficePayment")
    OfficeMonthlyDue = office_models.get("OfficeMonthlyDue")
    OfficeDocument = office_models.get("OfficeDocument")
    if not all((OfficeMember, OfficePayment, OfficeMonthlyDue, OfficeDocument)):
        return empty

    om = OfficeMember.query.filter(
        db.func.lower(OfficeMember.member_code) == member.member_code.strip().lower()
    ).first()
    if not om:
        return empty

    payments = (
        OfficePayment.query.filter_by(member_id=om.id)
        .order_by(OfficePayment.payment_date.desc(), OfficePayment.created_at.desc())
        .all()
    )
    dues = (
        OfficeMonthlyDue.query.filter_by(member_id=om.id)
        .order_by(OfficeMonthlyDue.period.desc())
        .all()
    )

    linked_ids = {
        doc_id
        for doc_id in (
            [getattr(p, "receipt_document_id", None) for p in payments]
            + [getattr(d, "receipt_document_id", None) for d in dues]
        )
        if doc_id
    }
    docs_by_id = {}
    if linked_ids:
        docs = OfficeDocument.query.filter(
            OfficeDocument.member_id == om.id,
            OfficeDocument.id.in_(linked_ids),
        ).all()
        docs_by_id = {doc.id: doc for doc in docs if doc.file_data}

    totals = dict(empty["payment_totals"])
    payment_items = []
    for p in payments:
        if p.payment_type != "Monthly Dues":
            totals[p.payment_type] = totals.get(p.payment_type, 0.0) + float(p.amount or 0.0)
        doc = docs_by_id.get(getattr(p, "receipt_document_id", None) or "")
        payment_items.append(
            {
                "payment_date": p.payment_date or "",
                "payment_type": p.payment_type or "",
                "payment_purpose": p.payment_purpose or "",
                "period_covered": p.period_covered or "",
                "amount": float(p.amount or 0.0),
                "receipt_number": p.receipt_number or "",
                "voucher": p.voucher or "",
                "balance": p.balance,
                "payment_method": p.payment_method or "",
                "notes": p.notes or "",
                "receipt_document_id": doc.id if doc else "",
                "receipt_filename": doc.original_filename if doc else "",
            }
        )

    dues_items = []
    for d in dues:
        amt = float(d.amount or 0.0)
        totals["Monthly Dues"] += amt
        doc = docs_by_id.get(getattr(d, "receipt_document_id", None) or "")
        dues_items.append(
            {
                "period": d.period or "",
                "status": d.status or "Unpaid",
                "amount": amt,
                "notes": d.notes or "",
                "receipt_document_id": doc.id if doc else "",
                "receipt_filename": doc.original_filename if doc else "",
            }
        )

    return {
        "payments": payment_items,
        "monthly_dues": dues_items,
        "payment_totals": totals,
    }


@app.route("/members", methods=["GET", "POST"])
def members():
    error = None
    member = None

    if request.method == "POST":
        login_id = request.form.get("member_id", "").strip()
        password = request.form.get("password", "")

        found = Member.query.filter(
            (db.func.upper(Member.member_code) == login_id.upper())
            | (
                (Member.member_id_no.isnot(None))
                & (Member.member_id_no != "")
                & (db.func.upper(Member.member_id_no) == login_id.upper())
            )
        ).first()

        if found and found.check_password(password):
            # Pull latest profile details from EnAsia Database System (OfficeMember) if present
            OfficeMember = office_models.get("OfficeMember")
            if OfficeMember is not None:
                om = OfficeMember.query.filter(
                    db.func.lower(OfficeMember.member_code) == (found.member_code or "").lower()
                ).first()
                if om:
                    _sync_office_member_to_portal(om)
                    db.session.commit()
            session["member_logged_in_id"] = found.id
            member = found
        else:
            error = "Invalid Member ID or password. Please try again."
    elif session.get("member_logged_in_id"):
        member = db.session.get(Member, session.get("member_logged_in_id"))
        if member is None:
            session.pop("member_logged_in_id", None)
        else:
            OfficeMember = office_models.get("OfficeMember")
            if OfficeMember is not None:
                om = OfficeMember.query.filter(
                    db.func.lower(OfficeMember.member_code) == (member.member_code or "").lower()
                ).first()
                if om:
                    _sync_office_member_to_portal(om)
                    db.session.commit()

    fin = _get_portal_member_financials(member)
    return render_template(
        "members.html",
        member=member,
        error=error,
        payments=fin["payments"],
        monthly_dues=fin["monthly_dues"],
        payment_totals=fin["payment_totals"],
    )


@app.route("/members/logout")
def member_logout():
    session.pop("member_logged_in_id", None)
    return redirect(url_for("members"))


@app.route("/members/change-password", methods=["POST"])
def member_change_password():
    member_id = session.get("member_logged_in_id") or request.form.get("member_db_id", type=int)
    member = db.session.get(Member, member_id) if member_id else None
    if member is None:
        return redirect(url_for("members"))

    new_password = request.form.get("new_password", "").strip()
    confirm_password = request.form.get("confirm_password", "").strip()
    pw_error = None
    pw_success = None

    if not new_password:
        pw_error = "Please enter your new password."
    elif new_password != confirm_password:
        pw_error = "New password and confirmation do not match."
    else:
        member.set_password(new_password)
        member.must_change_password = False
        member.initial_password = None
        db.session.commit()
        session["member_logged_in_id"] = member.id
        pw_success = "Your password has been updated! Your account is now secured."

    fin = _get_portal_member_financials(member)
    return render_template(
        "members.html",
        member=member,
        error=None,
        pw_error=pw_error,
        pw_success=pw_success,
        payments=fin["payments"],
        monthly_dues=fin["monthly_dues"],
        payment_totals=fin["payment_totals"],
    )


@app.route("/members/receipt/<doc_id>")
def member_view_receipt(doc_id):
    member_id = session.get("member_logged_in_id")
    if not member_id:
        abort(401)
    if not re.match(r"^[0-9a-fA-F-]+$", doc_id or ""):
        abort(404)

    member = db.session.get(Member, member_id)
    if not member:
        session.pop("member_logged_in_id", None)
        abort(401)

    OfficeMember = office_models.get("OfficeMember")
    OfficePayment = office_models.get("OfficePayment")
    OfficeMonthlyDue = office_models.get("OfficeMonthlyDue")
    OfficeDocument = office_models.get("OfficeDocument")
    if not all((OfficeMember, OfficePayment, OfficeMonthlyDue, OfficeDocument)):
        abort(404)

    om = OfficeMember.query.filter(
        db.func.lower(OfficeMember.member_code) == (member.member_code or "").strip().lower()
    ).first()
    if not om:
        abort(404)

    is_own_payment_receipt = (
        OfficePayment.query.filter_by(
            member_id=om.id, receipt_document_id=doc_id
        ).first()
        is not None
    )
    is_own_due_receipt = (
        OfficeMonthlyDue.query.filter_by(
            member_id=om.id, receipt_document_id=doc_id
        ).first()
        is not None
    )
    if not (is_own_payment_receipt or is_own_due_receipt):
        abort(404)

    doc = OfficeDocument.query.filter_by(id=doc_id, member_id=om.id).first()
    if not doc or not doc.file_data:
        abort(404)

    safe_mime = (
        doc.mime_type
        if doc.mime_type in ("application/pdf", "image/jpeg", "image/png")
        else "application/octet-stream"
    )
    encoded_name = quote(doc.original_filename or "payment-receipt")
    return Response(
        doc.file_data,
        status=200,
        headers={
            "Content-Type": safe_mime,
            "Content-Length": str(len(doc.file_data)),
            "Content-Disposition": f"inline; filename*=UTF-8''{encoded_name}",
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.route("/admin", methods=["GET", "POST"])
def admin_login():
    error = None
    OfficeUser = office_models["OfficeUser"]
    if request.method == "POST":
        username_in = (request.form.get("username") or "").strip()
        password_in = request.form.get("password") or ""

        # Ensure default admin exists in OfficeUser table
        if OfficeUser.query.count() == 0:
            default_admin = OfficeUser(
                id=str(uuid.uuid4()),
                username=ADMIN_USER,
                password_hash=generate_password_hash(ADMIN_PASS),
                role="Admin",
                created_at=_now_iso(),
            )
            db.session.add(default_admin)
            db.session.commit()

        user = OfficeUser.query.filter(
            db.func.lower(OfficeUser.username) == username_in.lower()
        ).first()

        if user and check_password_hash(user.password_hash, password_in):
            session.pop("portal_user_id", None)
            session.pop("portal_only", None)
            session["logged_in"] = True
            session["admin_user_id"] = user.id
            session["admin_username"] = user.username
            session["admin_role"] = user.role
            session.pop("office_db_signed_out", None)
            if user.role == "P2P Admin":
                return redirect(url_for("admin_p2p_dashboard"))
            if user.role == "Tour Coordinator":
                return redirect(url_for("admin_tours_dashboard"))
            if user.role == "Driver":
                return redirect(url_for("admin_vans_schedule"))
            return redirect(url_for("admin_dashboard"))

        portal_user = StaffPortalUser.query.filter(
            db.func.lower(StaffPortalUser.username) == username_in.lower()
        ).first()
        if portal_user and check_password_hash(portal_user.password_hash, password_in):
            if not portal_user.is_active:
                error = "This account has been disabled. Please contact the EnAsia administrator."
            else:
                session.pop("logged_in", None)
                session.pop("admin_user_id", None)
                session.pop("admin_username", None)
                session.pop("admin_role", None)
                session["portal_user_id"] = portal_user.id
                portal_user.last_login_at = datetime.now(BUSINESS_TIMEZONE).strftime("%Y-%m-%d %I:%M %p")
                db.session.commit()
                return redirect(url_for("staff_portal"))
        else:
            # Also allow EnAsia Members (EA0001 / Member ID) to sign in via the top Login button
            member_found = Member.query.filter(
                (db.func.upper(Member.member_code) == username_in.upper())
                | (
                    (Member.member_id_no.isnot(None))
                    & (Member.member_id_no != "")
                    & (db.func.upper(Member.member_id_no) == username_in.upper())
                )
            ).first()
            if member_found and member_found.check_password(password_in):
                OfficeMember = office_models.get("OfficeMember")
                if OfficeMember is not None:
                    om = OfficeMember.query.filter(
                        db.func.lower(OfficeMember.member_code) == (member_found.member_code or "").lower()
                    ).first()
                    if om:
                        _sync_office_member_to_portal(om)
                        db.session.commit()
                session.pop("logged_in", None)
                session.pop("admin_user_id", None)
                session.pop("admin_username", None)
                session.pop("admin_role", None)
                session.pop("portal_user_id", None)
                session.pop("portal_only", None)
                session["member_logged_in_id"] = member_found.id
                return redirect(url_for("members"))
            error = "Invalid username or password!"
    return render_template("admin_login.html", error=error)


def _table_live_stats(model, status_col=None, receipt_col=None):
    total, max_id = db.session.query(
        db.func.count(model.id),
        db.func.coalesce(db.func.max(model.id), 0),
    ).one()
    data = {
        "count": int(total or 0),
        "max_id": int(max_id or 0),
    }
    if status_col is not None:
        rows = (
            db.session.query(status_col, db.func.count(model.id))
            .group_by(status_col)
            .all()
        )
        data["statuses"] = {str(s or ""): int(c or 0) for s, c in sorted(rows, key=lambda x: str(x[0] or ""))}
    if receipt_col is not None:
        receipt_cnt = (
            db.session.query(db.func.count(model.id))
            .filter(receipt_col.isnot(None), receipt_col != "")
            .scalar()
        )
        data["receipts"] = int(receipt_cnt or 0)
    return data


def build_admin_live_status():
    """Lightweight NeonDB snapshot used by Admin Dashboards to detect new submissions in real time."""
    reservations = _table_live_stats(Reservation, Reservation.status, Reservation.receipt)
    franchise_apps = _table_live_stats(FranchiseApplication, FranchiseApplication.status)
    tour_apps = _table_live_stats(TourApplication, TourApplication.status, TourApplication.receipt)
    gcash_payments = _table_live_stats(GCashPayment, GCashPayment.status, GCashPayment.receipt)
    p2p_bookings = _table_live_stats(P2PBooking, P2PBooking.status, P2PBooking.receipt)
    p2p_messages = _table_live_stats(P2PMessage, P2PMessage.status)
    p2p_routes = _table_live_stats(P2PRoute, P2PRoute.status)
    vans = _table_live_stats(Van, Van.status)
    members = _table_live_stats(Member, Member.status)

    counts = {
        "reservations": reservations["count"],
        "franchise_apps": franchise_apps["count"],
        "tour_apps": tour_apps["count"],
        "gcash_payments": gcash_payments["count"],
        "p2p_bookings": p2p_bookings["count"],
        "p2p_messages": p2p_messages["count"],
        "p2p_routes": p2p_routes["count"],
        "vans": vans["count"],
        "members": members["count"],
    }
    full_payload = {
        "reservations": reservations,
        "franchise_apps": franchise_apps,
        "tour_apps": tour_apps,
        "gcash_payments": gcash_payments,
        "p2p_bookings": p2p_bookings,
        "p2p_messages": p2p_messages,
        "p2p_routes": p2p_routes,
        "vans": vans,
        "members": members,
    }
    p2p_payload = {
        "p2p_bookings": p2p_bookings,
        "p2p_messages": p2p_messages,
        "p2p_routes": p2p_routes,
    }
    return {
        "ok": True,
        "counts": counts,
        "signature": json.dumps(full_payload, sort_keys=True, separators=(",", ":")),
        "p2p_signature": json.dumps(p2p_payload, sort_keys=True, separators=(",", ":")),
        "checked_at": datetime.now(BUSINESS_TIMEZONE).strftime("%I:%M:%S %p"),
    }


@app.route("/admin/api/live-status")
def admin_api_live_status():
    if not session.get("logged_in"):
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    return jsonify(build_admin_live_status())


@app.route("/admin/dashboard")
def admin_dashboard():
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    OfficeUser = office_models["OfficeUser"]
    sync_all_manual_van_schedules()
    all_reservations = Reservation.query.all()
    all_vans = Van.query.all()
    all_rates = DestinationRate.query.all()
    all_options = FranchiseOption.query.all()
    all_franchise_apps = FranchiseApplication.query.all()
    all_tour_apps = TourApplication.query.all()
    all_gcash_payments = GCashPayment.query.all()
    staff_users = OfficeUser.query.order_by(db.func.lower(OfficeUser.username)).all()
    van_statuses = {
        van.id: get_van_display_status(van, all_reservations)
        for van in all_vans
    }
    all_p2p_routes = P2PRoute.query.order_by(P2PRoute.destination, P2PRoute.origin).all()
    all_p2p_bookings = P2PBooking.query.order_by(P2PBooking.id.desc()).all()
    all_p2p_messages = P2PMessage.query.order_by(P2PMessage.id.desc()).all()
    p2p_bookings_parsed = []
    for b in all_p2p_bookings:
        try:
            pax_list = json.loads(b.passengers_json or "[]")
        except Exception:
            pax_list = []
        p2p_bookings_parsed.append((b, pax_list))

    return render_template(
        "admin_dashboard.html",
        reservations=all_reservations,
        vans=all_vans,
        rates=all_rates,
        franchise_options=all_options,
        franchise_apps=all_franchise_apps,
        tour_apps=all_tour_apps,
        gcash_payments=all_gcash_payments,
        van_statuses=van_statuses,
        staff_users=staff_users,
        portal_users=StaffPortalUser.query.order_by(db.func.lower(StaffPortalUser.username)).all(),
        p2p_routes=all_p2p_routes,
        p2p_bookings=all_p2p_bookings,
        p2p_bookings_parsed=p2p_bookings_parsed,
        p2p_messages=all_p2p_messages,
        current_username=session.get("admin_username", "admin"),
        current_role=session.get("admin_role", "Admin"),
        initial_live_status=build_admin_live_status(),
    )


@app.route("/admin/users/add", methods=["POST"])
def admin_add_staff_user():
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    if session.get("admin_role", "Admin") != "Admin":
        flash("Only an Administrator can add user accounts.", "error")
        return redirect(url_for("admin_dashboard"))

    OfficeUser = office_models["OfficeUser"]
    username = (request.form.get("username") or "").strip()
    password = (request.form.get("password") or "").strip()
    role = (request.form.get("role") or "Editor").strip()

    if not re.match(r"^[a-zA-Z0-9._-]{3,50}$", username):
        flash("Username must be 3-50 letters, numbers, dots, underscores, or hyphens.", "error")
        return redirect(url_for("admin_dashboard"))
    if len(password) < 6:
        flash("Password must be at least 6 characters.", "error")
        return redirect(url_for("admin_dashboard"))
    if role not in STAFF_ROLES:
        flash("Invalid role selected. Choose Admin, Editor, or View only.", "error")
        return redirect(url_for("admin_dashboard"))
    if OfficeUser.query.filter(db.func.lower(OfficeUser.username) == username.lower()).first():
        flash(f"Username '{username}' is already in use.", "error")
        return redirect(url_for("admin_dashboard"))

    new_user = OfficeUser(
        id=str(uuid.uuid4()),
        username=username,
        password_hash=generate_password_hash(password),
        role=role,
        created_at=_now_iso(),
    )
    db.session.add(new_user)
    db.session.commit()
    flash(f"Created user account '{username}' with role '{role}'.", "success")
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/users/<user_id>/reset-password", methods=["POST"])
def admin_reset_staff_password(user_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    if session.get("admin_role", "Admin") != "Admin":
        flash("Only an Administrator can reset user passwords.", "error")
        return redirect(url_for("admin_dashboard"))

    OfficeUser = office_models["OfficeUser"]
    user = db.session.get(OfficeUser, user_id)
    if user is None:
        flash("User account not found.", "error")
        return redirect(url_for("admin_dashboard"))

    new_password = (request.form.get("new_password") or "").strip()
    if len(new_password) < 6:
        flash("New password must be at least 6 characters.", "error")
        return redirect(url_for("admin_dashboard"))

    user.password_hash = generate_password_hash(new_password)
    db.session.commit()
    flash(f"Password for '{user.username}' ({user.role}) has been updated.", "success")
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/users/<user_id>/role", methods=["POST"])
def admin_update_staff_role(user_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    if session.get("admin_role", "Admin") != "Admin":
        flash("Only an Administrator can change user roles.", "error")
        return redirect(url_for("admin_dashboard"))

    OfficeUser = office_models["OfficeUser"]
    user = db.session.get(OfficeUser, user_id)
    if user is None:
        flash("User account not found.", "error")
        return redirect(url_for("admin_dashboard"))

    new_role = (request.form.get("role") or "").strip()
    if new_role not in STAFF_ROLES:
        flash("Choose Admin, Editor, or View only.", "error")
        return redirect(url_for("admin_dashboard"))

    if user.role == "Admin" and new_role != "Admin":
        admin_count = OfficeUser.query.filter_by(role="Admin").count()
        if admin_count <= 1:
            flash("Cannot remove Admin role from the last remaining Administrator.", "error")
            return redirect(url_for("admin_dashboard"))

    user.role = new_role
    if session.get("admin_user_id") == user.id:
        session["admin_role"] = new_role
    db.session.commit()
    flash(f"Updated role for '{user.username}' to '{new_role}'.", "success")
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/users/<user_id>/delete", methods=["POST"])
def admin_delete_staff_user(user_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    if session.get("admin_role", "Admin") != "Admin":
        flash("Only an Administrator can delete user accounts.", "error")
        return redirect(url_for("admin_dashboard"))

    OfficeUser = office_models["OfficeUser"]
    OfficeSession = office_models["OfficeSession"]
    user = db.session.get(OfficeUser, user_id)
    if user is None:
        flash("User account not found.", "error")
        return redirect(url_for("admin_dashboard"))

    if user.role == "Admin":
        admin_count = OfficeUser.query.filter_by(role="Admin").count()
        if admin_count <= 1:
            flash("Cannot delete the last remaining Administrator account.", "error")
            return redirect(url_for("admin_dashboard"))

    uname = user.username
    OfficeSession.query.filter_by(user_id=user.id).delete()
    db.session.delete(user)
    db.session.commit()
    flash(f"Deleted user account '{uname}'.", "success")
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/change-my-password", methods=["POST"])
def admin_change_my_password():
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))

    OfficeUser = office_models["OfficeUser"]
    current_username = session.get("admin_username", "admin")
    user = OfficeUser.query.filter(
        db.func.lower(OfficeUser.username) == current_username.lower()
    ).first()
    if user is None:
        flash("Account not found.", "error")
        return redirect(url_for("admin_dashboard"))

    current_pw = request.form.get("current_password") or ""
    new_pw = (request.form.get("new_password") or "").strip()
    confirm_pw = (request.form.get("confirm_password") or "").strip()

    if not check_password_hash(user.password_hash, current_pw):
        flash("Current password is incorrect.", "error")
        return redirect(url_for("admin_dashboard"))
    if len(new_pw) < 6:
        flash("New password must be at least 6 characters.", "error")
        return redirect(url_for("admin_dashboard"))
    if new_pw != confirm_pw:
        flash("New password and confirmation do not match.", "error")
        return redirect(url_for("admin_dashboard"))

    user.password_hash = generate_password_hash(new_pw)
    db.session.commit()
    flash("Your login password has been changed successfully.", "success")
    return redirect(url_for("admin_dashboard"))


# ---------------------------------------------------------------------------
# Driver & Coordinator Portal (public "Sign In" button)
# Accounts are created by an Administrator in the Admin Dashboard, who also
# chooses which tools each account can open.
# ---------------------------------------------------------------------------
PORTAL_TOOLS = (
    ("can_van_schedule", "Van Schedule"),
    ("can_tours", "Tour Package"),
    ("can_trip_calculator", "Van Trip Calculator"),
)


PORTAL_ROLES = (
    ("is_driver", "Driver"),
    ("is_coordinator", "Coordinator"),
)


def _portal_redirect_to_dashboard():
    return redirect(url_for("admin_dashboard") + "#portalUsersPanel")


def _require_portal_admin():
    """Only a logged-in Administrator can manage portal accounts. Returns a response if blocked."""
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    if session.get("admin_role", "Admin") != "Admin":
        flash("Only an Administrator can manage Driver & Coordinator Portal accounts.", "error")
        return redirect(url_for("admin_dashboard"))
    return None


def _apply_portal_permissions(user, form):
    for field, _label in PORTAL_TOOLS + PORTAL_ROLES:
        setattr(user, field, form.get(field) == "on")


def _has_portal_role(form):
    return any(form.get(field) == "on" for field, _label in PORTAL_ROLES)


@app.route("/admin/portal-users/add", methods=["POST"])
def admin_add_portal_user():
    blocked = _require_portal_admin()
    if blocked:
        return blocked
    username = (request.form.get("username") or "").strip()
    full_name = (request.form.get("full_name") or "").strip()[:120]
    password = (request.form.get("password") or "").strip()
    if not re.match(r"^[a-zA-Z0-9._-]{3,50}$", username):
        flash("Portal username must be 3-50 letters, numbers, dots, underscores, or hyphens.", "error")
        return _portal_redirect_to_dashboard()
    if len(password) < 6:
        flash("Portal password must be at least 6 characters.", "error")
        return _portal_redirect_to_dashboard()
    if not _has_portal_role(request.form):
        flash("Choose at least one role (Driver and/or Coordinator).", "error")
        return _portal_redirect_to_dashboard()
    OfficeUser = office_models["OfficeUser"]
    if (
        StaffPortalUser.query.filter(db.func.lower(StaffPortalUser.username) == username.lower()).first()
        or OfficeUser.query.filter(db.func.lower(OfficeUser.username) == username.lower()).first()
    ):
        flash(f"Username '{username}' is already in use.", "error")
        return _portal_redirect_to_dashboard()
    user = StaffPortalUser(
        username=username,
        full_name=full_name or None,
        password_hash=generate_password_hash(password),
        is_active=True,
        created_at=datetime.now(BUSINESS_TIMEZONE).strftime("%Y-%m-%d %I:%M %p"),
    )
    _apply_portal_permissions(user, request.form)
    db.session.add(user)
    db.session.commit()
    flash(f"Created Driver & Coordinator Portal account '{username}'.", "success")
    return _portal_redirect_to_dashboard()


@app.route("/admin/portal-users/<int:user_id>/access", methods=["POST"])
def admin_update_portal_user_access(user_id):
    blocked = _require_portal_admin()
    if blocked:
        return blocked
    user = db.session.get(StaffPortalUser, user_id)
    if user is None:
        flash("Portal account not found.", "error")
        return _portal_redirect_to_dashboard()
    if not _has_portal_role(request.form):
        flash(f"'{user.username}' needs at least one role (Driver and/or Coordinator).", "error")
        return _portal_redirect_to_dashboard()
    _apply_portal_permissions(user, request.form)
    user.is_active = request.form.get("is_active") == "on"
    full_name = (request.form.get("full_name") or "").strip()[:120]
    user.full_name = full_name or None
    db.session.commit()
    flash(f"Updated portal access for '{user.username}'.", "success")
    return _portal_redirect_to_dashboard()


@app.route("/admin/portal-users/<int:user_id>/reset-password", methods=["POST"])
def admin_reset_portal_user_password(user_id):
    blocked = _require_portal_admin()
    if blocked:
        return blocked
    user = db.session.get(StaffPortalUser, user_id)
    if user is None:
        flash("Portal account not found.", "error")
        return _portal_redirect_to_dashboard()
    new_password = (request.form.get("new_password") or "").strip()
    if len(new_password) < 6:
        flash("New portal password must be at least 6 characters.", "error")
        return _portal_redirect_to_dashboard()
    user.password_hash = generate_password_hash(new_password)
    db.session.commit()
    flash(f"Portal password for '{user.username}' has been updated.", "success")
    return _portal_redirect_to_dashboard()


@app.route("/admin/portal-users/<int:user_id>/delete", methods=["POST"])
def admin_delete_portal_user(user_id):
    blocked = _require_portal_admin()
    if blocked:
        return blocked
    user = db.session.get(StaffPortalUser, user_id)
    if user is None:
        flash("Portal account not found.", "error")
        return _portal_redirect_to_dashboard()
    uname = user.username
    db.session.delete(user)
    db.session.commit()
    flash(f"Deleted Driver & Coordinator Portal account '{uname}'.", "success")
    return _portal_redirect_to_dashboard()


class _AdminPortalUser:
    """Allows a signed-in Administrator to access and manage all Driver & Coordinator Portal features."""
    def __init__(self, username):
        self.username = username
        self.full_name = username
        self.is_admin = True
        self.is_driver = True
        self.is_coordinator = True
        self.can_van_schedule = True
        self.can_tours = True
        self.can_trip_calculator = True
        self.is_active = True

    @property
    def role_label(self):
        return "Administrator"


def current_portal_user():
    """Return the signed-in portal user, or an Admin proxy if logged in as Administrator."""
    user_id = session.get("portal_user_id")
    if user_id:
        user = db.session.get(StaffPortalUser, user_id)
        if user is None or not user.is_active:
            session.pop("portal_user_id", None)
            return None
        return user
    if session.get("logged_in") and session.get("admin_role") == "Admin":
        return _AdminPortalUser(session.get("admin_username", "admin"))
    return None


def _portal_guard(permission_field=None):
    """Returns (user, None) when allowed, or (None, response) when the visitor must be redirected."""
    user = current_portal_user()
    if user is None:
        return None, redirect(url_for("staff_sign_in"))
    if permission_field and not getattr(user, permission_field, False):
        flash("Your account does not have access to that tool. Please contact the EnAsia administrator.", "error")
        return None, redirect(url_for("staff_portal"))
    return user, None


@app.route("/staff/sign-in", methods=["GET", "POST"])
def staff_sign_in():
    # Only skip the login screen if the user already signed in through this portal
    # (not just because they happen to have /admin/dashboard open in another tab).
    if (session.get("portal_user_id") or session.get("portal_only")) and current_portal_user() is not None:
        return redirect(url_for("staff_portal"))
    error = None
    OfficeUser = office_models["OfficeUser"]
    if request.method == "POST":
        username_in = (request.form.get("username") or "").strip()
        password_in = request.form.get("password") or ""
        admin_user = OfficeUser.query.filter(
            db.func.lower(OfficeUser.username) == username_in.lower()
        ).first()
        if admin_user and admin_user.role == "Admin" and check_password_hash(admin_user.password_hash, password_in):
            session.pop("portal_user_id", None)
            session["logged_in"] = True
            session["admin_user_id"] = admin_user.id
            session["admin_username"] = admin_user.username
            session["admin_role"] = admin_user.role
            session["portal_only"] = True
            session.pop("office_db_signed_out", None)
            return redirect(url_for("staff_portal"))

        user = StaffPortalUser.query.filter(
            db.func.lower(StaffPortalUser.username) == username_in.lower()
        ).first()
        if user and check_password_hash(user.password_hash, password_in):
            if not user.is_active:
                error = "This account has been disabled. Please contact the EnAsia administrator."
            else:
                session.pop("logged_in", None)
                session.pop("admin_user_id", None)
                session.pop("admin_username", None)
                session.pop("admin_role", None)
                session.pop("portal_only", None)
                session["portal_user_id"] = user.id
                user.last_login_at = datetime.now(BUSINESS_TIMEZONE).strftime("%Y-%m-%d %I:%M %p")
                db.session.commit()
                return redirect(url_for("staff_portal"))
        else:
            # Also allow EnAsia Members (EA0001 / Member ID) to sign in via /staff/sign-in
            member_found = Member.query.filter(
                (db.func.upper(Member.member_code) == username_in.upper())
                | (
                    (Member.member_id_no.isnot(None))
                    & (Member.member_id_no != "")
                    & (db.func.upper(Member.member_id_no) == username_in.upper())
                )
            ).first()
            if member_found and member_found.check_password(password_in):
                OfficeMember = office_models.get("OfficeMember")
                if OfficeMember is not None:
                    om = OfficeMember.query.filter(
                        db.func.lower(OfficeMember.member_code) == (member_found.member_code or "").lower()
                    ).first()
                    if om:
                        _sync_office_member_to_portal(om)
                        db.session.commit()
                session.pop("logged_in", None)
                session.pop("admin_user_id", None)
                session.pop("admin_username", None)
                session.pop("admin_role", None)
                session.pop("portal_user_id", None)
                session.pop("portal_only", None)
                session["member_logged_in_id"] = member_found.id
                return redirect(url_for("members"))
            error = "Invalid username or password."
    return render_template("staff_sign_in.html", error=error)


@app.route("/staff/sign-out")
def staff_sign_out():
    session.pop("portal_user_id", None)
    session.pop("portal_only", None)
    if session.get("logged_in"):
        session.pop("logged_in", None)
        session.pop("admin_user_id", None)
        session.pop("admin_username", None)
        session.pop("admin_role", None)
        session.pop("office_db_signed_out", None)
    return redirect(url_for("staff_sign_in"))


@app.route("/staff")
def staff_portal():
    user, blocked = _portal_guard()
    if blocked:
        return blocked
    return render_template("staff_portal.html", user=user)


@app.route("/staff/van-schedule")
def staff_van_schedule():
    user, blocked = _portal_guard("can_van_schedule")
    if blocked:
        return blocked
    sync_all_manual_van_schedules()
    today = datetime.now(BUSINESS_TIMEZONE).date()
    all_reservations = Reservation.query.all()
    vans = Van.query.order_by(Van.name).all()
    van_statuses = {v.id: get_van_display_status(v, all_reservations, today) for v in vans}
    upcoming = []
    pending_trips = []
    for r in all_reservations:
        period = reservation_period(r)
        if r.status == "Approved":
            if period is None or period[1] <= today:
                continue
            upcoming.append((period[0], period[1] - timedelta(days=1), r))
        elif r.status == "Pending":
            if period is not None and period[1] <= today:
                continue
            start_d = period[0] if period else today
            end_d = (period[1] - timedelta(days=1)) if period else today
            pending_trips.append((start_d, end_d, r))
    upcoming.sort(key=lambda item: (item[0], item[2].pickup_time or ""))
    pending_trips.sort(key=lambda item: (item[0], item[2].id), reverse=False)
    driver_tag = f"Driver Schedule ({user.full_name or user.username})"
    return render_template(
        "staff_van_schedule.html",
        user=user,
        vans=vans,
        van_statuses=van_statuses,
        upcoming=upcoming,
        pending_trips=pending_trips,
        driver_tag=driver_tag,
        today=today,
    )


@app.route("/staff/van-schedule/add", methods=["POST"])
def staff_add_van_schedule():
    user, blocked = _portal_guard("can_van_schedule")
    if blocked:
        return blocked

    van_name = (request.form.get("van_name") or "").strip()
    pickup_date_str = (request.form.get("pickup_date") or "").strip()
    pickup_time_str = (request.form.get("pickup_time") or "06:00").strip()[:5]
    pickup_loc = (request.form.get("pickup") or "").strip()[:100]
    destination = (request.form.get("destination") or "").strip()[:200]
    dropoff_loc = (request.form.get("dropoff") or destination).strip()[:100]
    client_name = (request.form.get("client_name") or "").strip()[:100]
    client_contact = (request.form.get("client_contact") or "").strip()[:50]
    try:
        days_int = max(int(request.form.get("days") or 1), 1)
    except (TypeError, ValueError):
        days_int = 1

    van_obj = Van.query.filter_by(name=van_name).first()
    if van_obj is None:
        flash("Please select a valid van.", "error")
        return redirect(url_for("staff_van_schedule"))
    try:
        start_date = datetime.strptime(pickup_date_str, "%Y-%m-%d").date()
    except ValueError:
        flash("Please choose a valid pickup date.", "error")
        return redirect(url_for("staff_van_schedule"))
    if not pickup_loc or not destination or not client_name or not client_contact:
        flash("Please fill in Pickup, Destination, Client Name, and Contact.", "error")
        return redirect(url_for("staff_van_schedule"))

    conflict = find_reservation_conflict(van_obj.name, start_date, days_int)
    if conflict is not None:
        flash(
            f"{van_obj.name} already has an approved booking overlapping {pickup_date_str} ({days_int} day(s)). "
            "Please choose another van or date.",
            "error",
        )
        return redirect(url_for("staff_van_schedule"))

    driver_tag = f"Driver Schedule ({user.full_name or user.username})"[:200]
    new_res = Reservation(
        name=client_name,
        address=driver_tag,
        contact=client_contact,
        vans=van_obj.name,
        pickup=pickup_loc,
        destination=destination,
        pickup_date=pickup_date_str,
        pickup_time=pickup_time_str,
        dropoff=dropoff_loc or destination[:100],
        days=str(days_int),
        nights=str(max(days_int - 1, 0)),
        receipt="",
        status="Pending",
    )
    db.session.add(new_res)
    db.session.commit()
    flash(
        f"Trip schedule submitted for {van_obj.name} on {pickup_date_str} ({days_int} day(s)). "
        "It is now in the Admin Dashboard waiting for Admin approval.",
        "success",
    )
    return redirect(url_for("staff_van_schedule"))


@app.route("/staff/van-schedule/<int:res_id>/cancel", methods=["POST"])
def staff_cancel_own_pending_schedule(res_id):
    user, blocked = _portal_guard("can_van_schedule")
    if blocked:
        return blocked
    res = db.session.get(Reservation, res_id)
    driver_tag = f"Driver Schedule ({user.full_name or user.username})"[:200]
    if res is None or res.status != "Pending" or res.address != driver_tag:
        flash("You can only cancel your own pending trip requests.", "error")
        return redirect(url_for("staff_van_schedule"))
    db.session.delete(res)
    db.session.commit()
    flash("Pending trip request cancelled.", "success")
    return redirect(url_for("staff_van_schedule"))


@app.route("/staff/tours")
def staff_tours():
    user, blocked = _portal_guard("can_tours")
    if blocked:
        return blocked
    tours = TourApplication.query.order_by(TourApplication.id.desc()).all()
    return render_template("staff_tours.html", user=user, tours=tours)


@app.route("/members/van-trip-calculator")
def member_van_trip_calculator():
    member_id = session.get("member_logged_in_id")
    member = db.session.get(Member, member_id) if member_id else None
    if member is None:
        return redirect(url_for("members"))
    return render_template(
        "staff_van_trip_calculator.html",
        user=None,
        member=member,
        member_mode=True,
    )


@app.route("/staff/van-trip-calculator")
def staff_van_trip_calculator():
    user, blocked = _portal_guard("can_trip_calculator")
    if blocked:
        return blocked
    return render_template("staff_van_trip_calculator.html", user=user, member=None, member_mode=False)


_FUEL_PRICE_CACHE = {"ts": 0.0, "data": None}
_DOE_NCR_URL = "https://doe.gov.ph/data-and-prices/liquid-fuels/retail-pump-prices/ncr-pump-prices"


def _fetch_doe_ncr_fuel_prices():
    """Fetch the latest weekly NCR prevailing pump prices directly from doe.gov.ph."""
    headers = {"User-Agent": "Mozilla/5.0 (EnAsiaFuelMonitor/1.0)"}
    html = urllib.request.urlopen(
        urllib.request.Request(_DOE_NCR_URL, headers=headers), timeout=12
    ).read().decode("utf-8", "ignore")

    # Inside the top year row, the first nestedListItem <ul> holds the latest month's weekly PDFs in ascending order.
    tbl_m = re.search(r"<table[^>]*>(.*?)</table>", html, re.I | re.S)
    scope = tbl_m.group(1) if tbl_m else html
    first_month_m = re.search(
        r'<li[^>]*class="nestedListItem"[^>]*>\s*<ul[^>]*>(.*?)</ul>', scope, re.I | re.S
    )
    pdfs = re.findall(
        r"https?://[^\s\"'<>\\]+\.pdf[^\s\"'<>\\]*",
        first_month_m.group(1) if first_month_m else scope,
        re.I,
    )
    if not pdfs:
        pdfs = re.findall(r"https?://[^\s\"'<>\\]+\.pdf[^\s\"'<>\\]*", html, re.I)
    if not pdfs:
        return None
    pdf_url = pdfs[-1]

    pdf_bytes = urllib.request.urlopen(
        urllib.request.Request(pdf_url, headers=headers), timeout=15
    ).read()
    all_tokens = []
    for raw_stream in re.findall(rb"stream\r?\n(.*?)\r?\nendstream", pdf_bytes, re.S):
        try:
            dec = zlib.decompress(raw_stream).decode("latin-1", "ignore")
        except Exception:
            continue
        for m in re.finditer(r"\[(.*?)\]\s*TJ|\(([^()]*)\)\s*Tj", dec, re.S):
            part = (
                "".join(re.findall(r"\(([^()]*)\)", m.group(1)))
                if m.group(1) is not None
                else m.group(2)
            )
            part = part.strip().rstrip("\\")
            if part:
                all_tokens.append(part)

    joined = " | ".join(all_tokens)
    week_m = re.search(r"for the week of\s+([A-Za-z0-9,\-\s]+?)(?:\s*\||$)", joined, re.I)
    week_str = week_m.group(1).strip() if week_m else "Latest DOE Weekly"

    def _median_product(product_label):
        vals = []
        for idx, tok in enumerate(all_tokens):
            if tok.upper() == product_label:
                for j in range(idx + 1, min(idx + 35, len(all_tokens) - 2)):
                    if all_tokens[j] == "-":
                        lo = all_tokens[j - 1]
                        hi = all_tokens[j + 1]
                        nxt = all_tokens[j + 2] if j + 2 < len(all_tokens) else ""
                        if re.match(r"^\d{2,3}\.\d{2}$", nxt):
                            vals.append(float(nxt))
                        elif re.match(r"^\d{2,3}\.\d{2}$", lo) and re.match(r"^\d{2,3}\.\d{2}$", hi):
                            vals.append((float(lo) + float(hi)) / 2.0)
                        break
        return round(statistics.median(vals), 2) if vals else None

    diesel = _median_product("DIESEL")
    gas91 = _median_product("RON 91")
    gas95 = _median_product("RON 95")
    if diesel is None or gas91 is None:
        return None
    return {
        "ok": True,
        "source": "DOE Philippines (doe.gov.ph)",
        "source_url": _DOE_NCR_URL,
        "pdf_url": pdf_url,
        "week": week_str,
        "diesel": diesel,
        "gas91": gas91,
        "gas95": gas95 if gas95 is not None else round(gas91 + 2.0, 2),
    }


def _fetch_gaswatch_fallback():
    headers = {"User-Agent": "Mozilla/5.0"}
    txt = urllib.request.urlopen(
        urllib.request.Request("https://gaswatchph.com/", headers=headers), timeout=10
    ).read().decode("utf-8", "ignore")
    m_d = re.search(r"average diesel price is[^₱]*₱\s?([0-9]+\.[0-9]+)", txt, re.I)
    m_g = re.search(r"unleaded is[^₱]*₱\s?([0-9]+\.[0-9]+)", txt, re.I)
    m_date = re.search(r"As of ([A-Z][a-z]+ \d{1,2}, \d{4})", txt)
    if not (m_d and m_g):
        return None
    gas91 = float(m_g.group(1))
    return {
        "ok": True,
        "source": "GasWatchPH (fallback)",
        "source_url": "https://gaswatchph.com/",
        "week": m_date.group(1) if m_date else "Latest",
        "diesel": float(m_d.group(1)),
        "gas91": gas91,
        "gas95": round(gas91 + 2.0, 2),
    }


_DEFAULT_FUEL_PRICES = {
    "ok": False,
    "source": "Saved Default (DOE NCR)",
    "source_url": _DOE_NCR_URL,
    "week": "Default",
    "diesel": 82.40,
    "gas91": 66.30,
    "gas95": 69.74,
}


def get_cached_doe_fuel_prices(force_refresh=False, max_age_seconds=21600):
    """Return latest DOE NCR fuel prices (cached up to 6h by default). Always safe — never raises."""
    now = time.time()
    if (
        not force_refresh
        and _FUEL_PRICE_CACHE["data"] is not None
        and (now - _FUEL_PRICE_CACHE["ts"]) < max_age_seconds
    ):
        return _FUEL_PRICE_CACHE["data"]
    data = None
    try:
        data = _fetch_doe_ncr_fuel_prices()
    except Exception:
        data = None
    if data is None:
        try:
            data = _fetch_gaswatch_fallback()
        except Exception:
            data = None
    if data is not None:
        _FUEL_PRICE_CACHE["ts"] = now
        _FUEL_PRICE_CACHE["data"] = data
        return data
    if _FUEL_PRICE_CACHE["data"] is not None:
        return _FUEL_PRICE_CACHE["data"]
    return dict(_DEFAULT_FUEL_PRICES)


def compute_p2p_calculator_fare(
    km,
    kml=9.5,
    fuel_type="diesel",
    region_addon=0.0,
    toll=0.0,
    driver_fee=2500.0,
    rental_fee=3500.0,
    days=1,
    divide_pax=14,
    fuel_prices=None,
):
    """Same Van Trip Calculator formula (Luzon/DOE) divided by pax and rounded up to nearest ₱10."""
    fp = fuel_prices or get_cached_doe_fuel_prices()
    ft = (fuel_type or "diesel").strip().lower()
    if ft == "gas91":
        base_price = float(fp.get("gas91", 66.30))
    elif ft == "gas95":
        base_price = float(fp.get("gas95", 69.74))
    else:
        ft = "diesel"
        base_price = float(fp.get("diesel", 82.40))

    km_v = max(float(km or 0.0), 0.0)
    kml_v = max(float(kml or 9.5), 0.1)
    addon_v = max(float(region_addon or 0.0), 0.0)
    toll_v = max(float(toll or 0.0), 0.0)
    driver_v = max(float(driver_fee or 0.0), 0.0)
    rental_v = max(float(rental_fee or 0.0), 0.0)
    days_v = max(int(days or 1), 1)
    pax_v = max(int(divide_pax or 14), 1)

    price_per_liter = round(base_price + addon_v, 2)
    liters = km_v / kml_v
    fuel_cost = liters * price_per_liter
    trip_total = fuel_cost + toll_v + driver_v + (rental_v * days_v)
    raw_per_seat = trip_total / pax_v
    rounded_fare = round(math.ceil(raw_per_seat / 10.0) * 10.0, 2) if raw_per_seat > 0 else 0.0
    return rounded_fare, {
        "fuel_type": ft,
        "base_price": base_price,
        "price_per_liter": price_per_liter,
        "liters": round(liters, 2),
        "fuel_cost": round(fuel_cost, 2),
        "trip_total": round(trip_total, 2),
        "raw_per_seat": round(raw_per_seat, 2),
        "fare_per_seat": rounded_fare,
        "divide_pax": pax_v,
        "week": fp.get("week", "Latest"),
        "source": fp.get("source", "DOE Philippines"),
    }


def get_effective_p2p_fare(route, fuel_prices=None):
    """Return live DOE-calculated fare when auto_fuel_pricing is ON; otherwise fixed fare_per_seat."""
    if getattr(route, "auto_fuel_pricing", False) and float(getattr(route, "calc_km", 0.0) or 0.0) > 0:
        fare, _info = compute_p2p_calculator_fare(
            km=route.calc_km,
            kml=route.calc_kml,
            fuel_type=route.calc_fuel_type,
            region_addon=route.calc_region_addon,
            toll=route.calc_toll,
            driver_fee=route.calc_driver_fee,
            rental_fee=route.calc_rental_fee,
            days=route.calc_days,
            divide_pax=route.calc_divide_pax,
            fuel_prices=fuel_prices,
        )
        if fare > 0:
            return fare
    return float(route.fare_per_seat or 0.0)


@app.route("/api/fuel-prices")
def api_fuel_prices():
    if (
        current_portal_user() is None
        and not session.get("logged_in")
        and not session.get("member_logged_in_id")
    ):
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    force_refresh = request.args.get("refresh") == "1"
    now = time.time()
    if (
        not force_refresh
        and _FUEL_PRICE_CACHE["data"] is not None
        and (now - _FUEL_PRICE_CACHE["ts"]) < 1800
    ):
        return jsonify(_FUEL_PRICE_CACHE["data"])

    data = None
    try:
        data = _fetch_doe_ncr_fuel_prices()
    except Exception:
        data = None
    if data is None:
        try:
            data = _fetch_gaswatch_fallback()
        except Exception:
            data = None
    if data is not None:
        _FUEL_PRICE_CACHE["ts"] = now
        _FUEL_PRICE_CACHE["data"] = data
        return jsonify(data)
    if _FUEL_PRICE_CACHE["data"] is not None:
        return jsonify(_FUEL_PRICE_CACHE["data"])
    return jsonify({"ok": False, "error": "Could not fetch live fuel prices"}), 502


@app.route("/admin/members")
def admin_members_page():
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    all_members = sorted(Member.query.all(), key=_member_batch_sort_key)
    selected_id = request.args.get("selected_id", type=int)
    selected_member = None
    if selected_id:
        selected_member = db.session.get(Member, selected_id)
    if selected_member is None and all_members:
        selected_member = all_members[0]
    next_code = generate_next_member_code()
    next_id_no = generate_next_member_id_no()
    return render_template(
        "admin_members.html",
        members=all_members,
        selected_member=selected_member,
        next_code=next_code,
        next_id_no=next_id_no,
    )


@app.route("/admin/members/add", methods=["POST"])
def admin_add_member():
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))

    member_code = request.form.get("member_code", "").strip().upper()
    if not member_code:
        member_code = generate_next_member_code()

    member_id_no = request.form.get("member_id_no", "").strip()
    if not member_id_no:
        member_id_no = generate_next_member_id_no()

    full_name = request.form.get("full_name", "").strip().upper()
    password = request.form.get("password", "").strip() or generate_short_member_password(6)

    if not full_name:
        flash("Full name is required.", "error")
        return redirect(url_for("admin_members_page"))

    if Member.query.filter(db.func.upper(Member.member_code) == member_code).first():
        flash(f"Member code '{member_code}' already exists.", "error")
        return redirect(url_for("admin_members_page"))

    new_member = Member(
        member_code=member_code,
        full_name=full_name,
        status=request.form.get("status", "Active").strip() or "Active",
        address=request.form.get("address", "").strip() or None,
        member_id_no=member_id_no,
        driver_license=request.form.get("driver_license", "").strip() or None,
        unit_name=request.form.get("unit_name", "").strip() or None,
        vehicle=request.form.get("vehicle", "").strip() or None,
        plate_number=request.form.get("plate_number", "").strip() or None,
        mv_file_number=request.form.get("mv_file_number", "").strip() or None,
        motor_number=request.form.get("motor_number", "").strip() or None,
        chassis_number=request.form.get("chassis_number", "").strip() or None,
        franchise_case=request.form.get("franchise_case", "").strip() or None,
        batch_number=request.form.get("batch_number", "").strip() or None,
        franchise_start_date=request.form.get("franchise_start_date", "").strip() or None,
        monthly_dues=request.form.get("monthly_dues", "").strip() or "₱0.00",
        due_day=request.form.get("due_day", "").strip() or None,
        moa_status=request.form.get("moa_status", "").strip() or None,
        lease_status=request.form.get("lease_status", "").strip() or None,
        pa_status=request.form.get("pa_status", "").strip() or "Not recorded",
        cpc_status=request.form.get("cpc_status", "").strip() or "Not recorded",
        original_or_cr=request.form.get("original_or_cr", "").strip() or None,
        facebook_name=request.form.get("facebook_name", "").strip() or None,
        terms=request.form.get("terms", "").strip() or None,
        must_change_password=True,
        initial_password=password,
    )
    new_member.set_password(password)
    db.session.add(new_member)
    sync_portal_member_to_office(new_member)
    db.session.commit()
    sync_local_seed_file()
    flash(f"Member {full_name} ({member_code}) added successfully.", "success")
    return redirect(url_for("admin_members_page", selected_id=new_member.id))


@app.route("/admin/members/edit/<int:member_db_id>", methods=["POST"])
def admin_edit_member(member_db_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))

    member = db.session.get(Member, member_db_id)
    if member is None:
        flash("Member not found.", "error")
        return redirect(url_for("admin_members_page"))

    old_code = member.member_code
    new_code = request.form.get("member_code", "").strip().upper()
    if new_code and new_code != member.member_code:
        conflict = Member.query.filter(
            db.func.upper(Member.member_code) == new_code,
            Member.id != member.id,
        ).first()
        if conflict:
            flash(f"Member code '{new_code}' is already in use.", "error")
            return redirect(url_for("admin_members_page", selected_id=member.id))
        member.member_code = new_code

    member.full_name = request.form.get("full_name", member.full_name).strip().upper()
    member.status = request.form.get("status", member.status).strip() or "Active"
    member.address = request.form.get("address", "").strip() or None
    member.member_id_no = request.form.get("member_id_no", "").strip() or None
    member.driver_license = request.form.get("driver_license", "").strip() or None
    member.unit_name = request.form.get("unit_name", "").strip() or None
    member.vehicle = request.form.get("vehicle", "").strip() or None
    member.plate_number = request.form.get("plate_number", "").strip() or None
    member.mv_file_number = request.form.get("mv_file_number", "").strip() or None
    member.motor_number = request.form.get("motor_number", "").strip() or None
    member.chassis_number = request.form.get("chassis_number", "").strip() or None
    member.franchise_case = request.form.get("franchise_case", "").strip() or None
    member.batch_number = request.form.get("batch_number", "").strip() or None
    member.franchise_start_date = request.form.get("franchise_start_date", "").strip() or None
    member.monthly_dues = request.form.get("monthly_dues", "").strip() or "₱0.00"
    member.due_day = request.form.get("due_day", "").strip() or None
    member.moa_status = request.form.get("moa_status", "").strip() or None
    member.lease_status = request.form.get("lease_status", "").strip() or None
    member.pa_status = request.form.get("pa_status", "").strip() or "Not recorded"
    member.cpc_status = request.form.get("cpc_status", "").strip() or "Not recorded"
    member.original_or_cr = request.form.get("original_or_cr", "").strip() or None
    member.facebook_name = request.form.get("facebook_name", "").strip() or None
    member.terms = request.form.get("terms", "").strip() or None

    new_password = request.form.get("password", "").strip()
    if new_password:
        member.set_password(new_password)
        member.initial_password = new_password
        member.must_change_password = True

    sync_portal_member_to_office(member, old_code=old_code)
    db.session.commit()
    sync_local_seed_file()
    flash(f"Updated profile for {member.full_name}.", "success")
    return redirect(url_for("admin_members_page", selected_id=member.id))


@app.route("/admin/members/reset-password/<int:member_db_id>", methods=["POST"])
def admin_reset_member_password(member_db_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))

    member = db.session.get(Member, member_db_id)
    if member is None:
        flash("Member not found.", "error")
        return redirect(url_for("admin_members_page"))

    new_password = request.form.get("new_password", "").strip() or generate_short_member_password(6)
    member.set_password(new_password)
    member.initial_password = new_password
    member.must_change_password = True
    db.session.commit()
    flash(
        f"Password for {member.full_name} ({member.member_code}) has been reset to temporary password: {new_password}",
        "success",
    )
    return redirect(url_for("admin_members_page", selected_id=member.id))


@app.route("/admin/members/reset-all-passwords", methods=["POST"])
def admin_reset_all_member_passwords():
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))

    count = ensure_unique_member_passwords(force_all=True)
    flash(
        f"Generated unique 6-character temporary passwords for all {count} members. Download them using Export Credentials in the Office Database.",
        "success",
    )
    return redirect(url_for("admin_members_page"))


@app.route("/admin/members/delete/<int:member_db_id>", methods=["POST"])
def admin_delete_member(member_db_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))

    member = db.session.get(Member, member_db_id)
    if member is None:
        flash("Member not found.", "error")
        return redirect(url_for("admin_members_page"))

    name = member.full_name
    db.session.delete(member)
    db.session.commit()
    sync_local_seed_file()
    flash(f"Deleted member {name}.", "success")
    return redirect(url_for("admin_members_page"))


@app.route("/admin/members/export")
def admin_export_members():
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))

    all_members = sorted(Member.query.all(), key=_member_batch_sort_key)
    output = StringIO()
    output.write("\ufeff")  # UTF-8 BOM for Excel
    writer = csv.writer(output)
    writer.writerow([
        "Member Code",
        "Full Name",
        "Status",
        "Address",
        "Member ID",
        "Driver License",
        "Unit Name",
        "Vehicle",
        "Plate Number",
        "MV File Number",
        "Motor Number",
        "Chassis Number",
        "Franchise Case",
        "Batch Number",
        "Franchise Start Date",
        "Monthly Dues",
        "Due Day",
        "MOA Status",
        "Lease Status",
        "PA Status",
        "CPC Status",
        "Original OR/CR",
        "Facebook Name",
        "Terms",
    ])
    for m in all_members:
        writer.writerow([
            m.member_code or "",
            m.full_name or "",
            m.status or "Active",
            m.address or "",
            m.member_id_no or "",
            m.driver_license or "",
            m.unit_name or "",
            m.vehicle or "",
            m.plate_number or "",
            m.mv_file_number or "",
            m.motor_number or "",
            m.chassis_number or "",
            m.franchise_case or "",
            m.batch_number or "",
            m.franchise_start_date or "",
            m.monthly_dues or "₱0.00",
            m.due_day or "",
            m.moa_status or "",
            m.lease_status or "",
            m.pa_status or "Not recorded",
            m.cpc_status or "Not recorded",
            m.original_or_cr or "",
            m.facebook_name or "",
            m.terms or "",
        ])

    mem = BytesIO(output.getvalue().encode("utf-8"))
    return send_file(
        mem,
        mimetype="text/csv",
        as_attachment=True,
        download_name="enasia_members_export.csv",
    )


@app.route("/admin/members/import", methods=["POST"])
def admin_import_members():
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))

    file = request.files.get("excel_file")
    default_pw = request.form.get("default_password", "").strip()
    if not file or not file.filename:
        flash("Please choose an Excel (.xlsx) or CSV (.csv) file to import.", "error")
        return redirect(url_for("admin_members_page"))

    raw_bytes = file.read()
    filename_lower = file.filename.lower()
    rows = []
    try:
        if filename_lower.endswith(".xlsx"):
            rows = parse_xlsx_rows(raw_bytes)
        else:
            text_data = raw_bytes.decode("utf-8-sig", errors="replace")
            rows = list(csv.reader(StringIO(text_data)))
    except Exception as exc:
        flash(f"Could not read file: {exc}", "error")
        return redirect(url_for("admin_members_page"))

    if not rows or len(rows) < 2:
        flash("The uploaded file has no data rows.", "error")
        return redirect(url_for("admin_members_page"))

    headers = [re.sub(r"[^a-z0-9]+", "_", h.strip().lower()).strip("_") for h in rows[0]]

    def get_col(row_vals, *candidates):
        for cand in candidates:
            if cand in headers:
                idx = headers.index(cand)
                if idx < len(row_vals):
                    return row_vals[idx].strip()
        return ""

    added = 0
    updated = 0
    for r in rows[1:]:
        if not any(cell.strip() for cell in r):
            continue
        full_name = get_col(r, "full_name", "name", "member_name", "member").upper()
        if not full_name:
            continue
        code = get_col(r, "member_code", "code", "ens_code").upper()
        existing = None
        if code:
            existing = Member.query.filter(db.func.upper(Member.member_code) == code).first()
        if not existing:
            existing = Member.query.filter(db.func.upper(Member.full_name) == full_name).first()

        if existing:
            target = existing
            updated += 1
        else:
            if not code:
                code = generate_next_member_code()
            row_pw = get_col(r, "password") or default_pw or generate_short_member_password(6)
            target = Member(
                member_code=code,
                full_name=full_name,
                must_change_password=True,
                initial_password=row_pw,
            )
            target.set_password(row_pw)
            db.session.add(target)
            db.session.flush()
            added += 1

        target.status = get_col(r, "status") or target.status or "Active"
        target.address = get_col(r, "address") or target.address
        target.member_id_no = get_col(r, "member_id", "member_id_no") or target.member_id_no or generate_next_member_id_no()
        target.driver_license = get_col(r, "driver_license", "license") or target.driver_license
        target.unit_name = get_col(r, "unit_name", "unit") or target.unit_name
        target.vehicle = get_col(r, "vehicle", "unit_vehicle", "year_model") or target.vehicle
        target.plate_number = get_col(r, "plate_number", "plate") or target.plate_number
        target.mv_file_number = get_col(r, "mv_file_number", "mv_file") or target.mv_file_number
        target.motor_number = get_col(r, "motor_number", "motor_no", "engine_number", "engine_no") or target.motor_number
        target.chassis_number = get_col(r, "chassis_number", "chassis_no", "vin") or target.chassis_number
        target.franchise_case = get_col(r, "franchise_case", "case", "case_number") or target.franchise_case
        target.batch_number = get_col(r, "batch_number", "batch") or target.batch_number
        target.franchise_start_date = get_col(r, "franchise_start_date", "start_date") or target.franchise_start_date
        target.monthly_dues = get_col(r, "monthly_dues") or target.monthly_dues or "₱0.00"
        target.due_day = get_col(r, "due_day") or target.due_day
        target.moa_status = get_col(r, "moa_status", "moa") or target.moa_status
        target.lease_status = get_col(r, "lease_status", "lease") or target.lease_status
        target.pa_status = get_col(r, "pa_status", "pa") or target.pa_status or "Not recorded"
        target.cpc_status = get_col(r, "cpc_status", "cpc") or target.cpc_status or "Not recorded"
        target.original_or_cr = get_col(r, "original_or_cr", "or_cr") or target.original_or_cr
        target.facebook_name = get_col(r, "facebook_name", "facebook", "fb_name") or target.facebook_name
        target.terms = get_col(r, "terms") or target.terms
        row_pw = get_col(r, "password")
        if row_pw:
            target.set_password(row_pw)

    db.session.commit()
    flash(f"Import complete: {added} added, {updated} updated.", "success")
    return redirect(url_for("admin_members_page"))


@app.route("/admin/approve/<int:res_id>")
def approve_reservation(res_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    reservation = Reservation.query.get(res_id)
    if reservation:
        period = reservation_period(reservation)
        if period is not None:
            start_date, end_date = period
            conflict = find_reservation_conflict(
                reservation.vans,
                start_date,
                (end_date - start_date).days,
                exclude_reservation_id=reservation.id,
            )
            if conflict:
                flash(
                    "This reservation overlaps an already approved booking for the same van. "
                    "Update its van or schedule before approving.",
                    "error",
                )
                return redirect(url_for("admin_dashboard"))
        reservation.status = "Approved"
        db.session.commit()
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/reservation/<int:res_id>/schedule", methods=["POST"])
def update_reservation_schedule(res_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))

    pickup_date = request.form.get("pickup_date", "").strip()
    pickup_time = request.form.get("pickup_time", "").strip()
    days_raw = request.form.get("days", "").strip()
    end_date_raw = request.form.get("end_date", "").strip()
    try:
        start_dt = datetime.strptime(pickup_date, "%Y-%m-%d").date()
        datetime.strptime(pickup_time, "%H:%M")
    except ValueError:
        flash("Enter a valid pickup date and time.", "error")
        return redirect(url_for("admin_dashboard"))

    reservation = db.session.get(Reservation, res_id)
    if reservation is None:
        flash("Reservation not found.", "error")
        return redirect(url_for("admin_dashboard"))

    rental_days = None
    if days_raw:
        try:
            rental_days = int(days_raw)
            if rental_days < 1:
                raise ValueError
        except ValueError:
            flash("Number of days must be at least 1.", "error")
            return redirect(url_for("admin_dashboard"))
    elif end_date_raw:
        try:
            end_dt = datetime.strptime(end_date_raw, "%Y-%m-%d").date()
            if end_dt < start_dt:
                flash("End date cannot be earlier than the pickup date.", "error")
                return redirect(url_for("admin_dashboard"))
            rental_days = (end_dt - start_dt).days + 1
        except ValueError:
            flash("Enter a valid end date.", "error")
            return redirect(url_for("admin_dashboard"))

    old_pickup_date = reservation.pickup_date
    reservation.pickup_date = pickup_date
    reservation.pickup_time = pickup_time
    if rental_days is not None:
        reservation.days = str(rental_days)
        reservation.nights = str(max(rental_days - 1, 0))
    for v in Van.query.filter_by(name=reservation.vans).all():
        if reservation.address == "Admin Manual Schedule" or (v.schedule_date and v.schedule_date == old_pickup_date):
            v.schedule_date = pickup_date
            v.schedule_time = pickup_time
            if rental_days is not None:
                v.schedule_days = rental_days
                v.schedule_end_date = (start_dt + timedelta(days=rental_days - 1)).isoformat()
    db.session.commit()
    flash(f"Reservation schedule updated for {reservation.name}.", "success")
    return redirect(request.referrer or url_for("admin_dashboard"))


@app.route("/admin/reservation/<int:res_id>/delete", methods=["POST"])
def delete_reservation(res_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))

    reservation = db.session.get(Reservation, res_id)
    if reservation is None:
        flash("Reservation not found.", "error")
        return redirect(url_for("admin_dashboard"))

    reservation_name = reservation.name
    van_name = reservation.vans
    res_pickup_date = reservation.pickup_date
    is_manual = (reservation.address == "Admin Manual Schedule")
    db.session.delete(reservation)
    for v in Van.query.filter_by(name=van_name).all():
        if is_manual or (v.schedule_date and v.schedule_date == res_pickup_date):
            v.schedule_date = None
            v.schedule_end_date = None
            v.schedule_days = None
            v.schedule_time = None
            v.schedule_note = None
    db.session.commit()
    flash(
        f"Deleted {reservation_name}'s reservation for {van_name}.",
        "success",
    )
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/van/<int:van_id>/reservations/delete", methods=["POST"])
def delete_van_reservations(van_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))

    van = db.session.get(Van, van_id)
    if van is None:
        flash("Van not found.", "error")
        return redirect(url_for("admin_dashboard"))

    if Van.query.filter_by(name=van.name).count() > 1:
        flash(
            "Reservations cannot be safely cleared because multiple vans share "
            "this name. Give each van a unique name first.",
            "error",
        )
        return redirect(url_for("admin_dashboard"))

    deleted_count = Reservation.query.filter_by(vans=van.name).delete(
        synchronize_session=False
    )
    van.schedule_date = None
    van.schedule_end_date = None
    van.schedule_days = None
    van.schedule_time = None
    van.schedule_note = None
    db.session.commit()
    flash(
        f"Deleted {deleted_count} reservation(s) for {van.name}.",
        "success" if deleted_count else "info",
    )
    return redirect(request.referrer or url_for("admin_vans_schedule"))


@app.route("/admin/franchise/approve/<int:app_id>", methods=["POST"])
def approve_franchise(app_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    app_entry = FranchiseApplication.query.get(app_id)
    if app_entry:
        app_entry.status = "Approved"
        app_entry.schedule = request.form.get("schedule")
        db.session.commit()
    return redirect(url_for("admin_dashboard"))




def _find_local_fallback_bytes(filename):
    """Check static/uploads and static/images for legacy files and return (bytes, mimetype) if found."""
    if not filename:
        return None, None
    candidates = [
        os.path.join(app.config["UPLOAD_FOLDER"], filename),
        os.path.join(app.root_path, "static", "images", filename),
    ]
    if filename.startswith("tour_receipt_"):
        stripped = filename[len("tour_receipt_"):]
        candidates.append(os.path.join(app.root_path, "static", "images", stripped))
    for path in candidates:
        if os.path.isfile(path):
            try:
                with open(path, "rb") as fp:
                    data = fp.read()
                mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
                return data, mime
            except Exception:
                pass
    return None, None


def _send_binary_receipt(file_data, stored_mimetype, filename):
    guessed_mimetype = mimetypes.guess_type(filename or "receipt.jpg")[0] or "application/octet-stream"
    safe_inline_types = {"application/pdf", "image/jpeg", "image/png", "image/webp", "image/gif"}
    mimetype = stored_mimetype if stored_mimetype in safe_inline_types else guessed_mimetype
    can_display_inline = mimetype in safe_inline_types
    return send_file(
        BytesIO(file_data),
        mimetype=mimetype,
        as_attachment=not can_display_inline,
        download_name=filename or "receipt",
        max_age=0,
    )


def _render_missing_legacy_receipt_page(record_type, record_id, filename, summary_lines):
    summary_html = "".join(f"<li>{line}</li>" for line in summary_lines)
    upload_url = url_for("admin_upload_receipt", record_type=record_type, record_id=record_id)
    dash_url = url_for("admin_dashboard")
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Receipt Viewer - EnAsia Admin</title>
    <style>
        body {{
            font-family: Inter, "Segoe UI", Arial, sans-serif;
            background: #eae5e3;
            color: #231717;
            margin: 0;
            padding: 40px 20px;
            display: flex;
            justify-content: center;
        }}
        .card {{
            background: #faf8f7;
            border: 1px solid #dfd3cf;
            border-top: 4px solid #c9a227;
            border-radius: 14px;
            max-width: 560px;
            width: 100%;
            padding: 28px 30px;
            box-shadow: 0 12px 32px rgba(66, 12, 16, 0.10);
        }}
        .eyebrow {{
            font-size: 11px;
            font-weight: 800;
            letter-spacing: 0.1em;
            text-transform: uppercase;
            color: #9a730c;
            margin: 0 0 6px 0;
        }}
        h2 {{
            margin: 0 0 12px 0;
            color: #420c10;
            font-size: 22px;
        }}
        p {{
            font-size: 14px;
            line-height: 1.55;
            color: #4e3838;
        }}
        ul {{
            background: #f3ecea;
            border: 1px solid #dfd3cf;
            border-radius: 10px;
            padding: 14px 18px 14px 34px;
            margin: 14px 0 18px 0;
            font-size: 13.5px;
            line-height: 1.65;
        }}
        .upload-box {{
            background: linear-gradient(135deg, #f7f0e2 0%, #f5e6e7 100%);
            border: 1px solid rgba(201, 162, 39, 0.55);
            border-radius: 10px;
            padding: 16px 18px;
            margin-top: 16px;
        }}
        .upload-box strong {{
            display: block;
            color: #420c10;
            margin-bottom: 10px;
            font-size: 14px;
        }}
        input[type="file"] {{
            width: 100%;
            margin-bottom: 12px;
            font-size: 13px;
        }}
        .btn {{
            background: linear-gradient(135deg, #420c10 0%, #68181f 100%);
            color: #fffdf9;
            border: 1px solid rgba(212, 175, 55, 0.55);
            padding: 10px 16px;
            border-radius: 7px;
            font-weight: 700;
            font-size: 13.5px;
            cursor: pointer;
            text-decoration: none;
            display: inline-block;
        }}
        .btn-secondary {{
            background: #f6f0ec;
            color: #420c10;
            border: 1px solid #d1bfae;
            margin-left: 8px;
        }}
    </style>
</head>
<body>
    <div class="card">
        <p class="eyebrow">EnAsia NeonDB Receipt Storage</p>
        <h2>🧾 Legacy Receipt Needs Re-Attachment</h2>
        <p>
            The receipt filename <strong>{filename}</strong> was uploaded before <strong>NeonDB binary receipt storage</strong> was enabled, and the temporary container file was cleared during an earlier server redeploy.
        </p>
        <ul>{summary_html}</ul>
        <p>
            All new client and admin receipt uploads are now permanently stored directly inside <strong>NeonDB PostgreSQL (BYTEA)</strong> so they will never be lost on any future redeploy.
        </p>
        <div class="upload-box">
            <strong>📤 Re-attach / Upload Receipt Screenshot to NeonDB Now:</strong>
            <form action="{upload_url}" method="POST" enctype="multipart/form-data">
                <input type="file" name="receipt" accept="image/*,.pdf" required>
                <button type="submit" class="btn">💾 Save Receipt to NeonDB</button>
                <a href="{dash_url}" class="btn btn-secondary">← Back to Dashboard</a>
            </form>
        </div>
    </div>
</body>
</html>""", 200


@app.route("/admin/reservation/<int:res_id>/receipt")
def view_reservation_receipt(res_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    r = db.session.get(Reservation, res_id)
    if r is None or not r.receipt:
        abort(404)
    if r.receipt_data:
        return _send_binary_receipt(r.receipt_data, r.receipt_mimetype, r.receipt)
    data, mime = _find_local_fallback_bytes(r.receipt)
    if data:
        r.receipt_data = data
        r.receipt_mimetype = mime
        db.session.commit()
        return _send_binary_receipt(data, mime, r.receipt)
    return _render_missing_legacy_receipt_page(
        "reservation",
        r.id,
        r.receipt,
        [
            f"<strong>Reservation ID:</strong> #{r.id}",
            f"<strong>Customer:</strong> {r.name} ({r.contact})",
            f"<strong>Van &amp; Destination:</strong> {r.vans} — {r.destination or 'N/A'}",
            f"<strong>Schedule:</strong> {r.pickup_date or 'Not set'} ({r.days} days) · {r.status}",
        ],
    )


@app.route("/admin/tour/<int:app_id>/receipt")
def view_tour_receipt(app_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    t = db.session.get(TourApplication, app_id)
    if t is None or not t.receipt:
        abort(404)
    if t.receipt_data:
        return _send_binary_receipt(t.receipt_data, t.receipt_mimetype, t.receipt)
    data, mime = _find_local_fallback_bytes(t.receipt)
    if data:
        t.receipt_data = data
        t.receipt_mimetype = mime
        db.session.commit()
        return _send_binary_receipt(data, mime, t.receipt)
    return _render_missing_legacy_receipt_page(
        "tour",
        t.id,
        t.receipt,
        [
            f"<strong>Tour Booking ID:</strong> #{t.id}",
            f"<strong>Customer:</strong> {t.full_name} ({t.contact})",
            f"<strong>Tour Package:</strong> {t.tour_package} ({t.tour_date}, {t.pax} pax)",
        ],
    )


@app.route("/admin/gcash/<int:payment_id>/receipt")
def view_gcash_receipt(payment_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    p = db.session.get(GCashPayment, payment_id)
    if p is None or not p.receipt:
        abort(404)
    if p.receipt_data:
        return _send_binary_receipt(p.receipt_data, p.receipt_mimetype, p.receipt)
    data, mime = _find_local_fallback_bytes(p.receipt)
    if data:
        p.receipt_data = data
        p.receipt_mimetype = mime
        db.session.commit()
        return _send_binary_receipt(data, mime, p.receipt)
    return _render_missing_legacy_receipt_page(
        "gcash",
        p.id,
        p.receipt,
        [
            f"<strong>GCash Payment ID:</strong> #{p.id}",
            f"<strong>Sender:</strong> {p.full_name} ({p.contact})",
        ],
    )


@app.route("/admin/receipt/<record_type>/<int:record_id>/upload", methods=["POST"])
def admin_upload_receipt(record_type, record_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    file = request.files.get("receipt")
    if not file or not file.filename:
        flash("Please choose a receipt image or PDF file to upload.", "error")
        return redirect(url_for("admin_dashboard"))

    safe_name = secure_filename(file.filename)
    file_bytes = file.read()
    file_mimetype = mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
    if not file_bytes:
        flash("Uploaded file is empty.", "error")
        return redirect(url_for("admin_dashboard"))

    filename = f"{record_type}_{record_id}_{uuid.uuid4().hex[:6]}_{safe_name}"[:200]
    try:
        with open(os.path.join(app.config["UPLOAD_FOLDER"], filename), "wb") as fp:
            fp.write(file_bytes)
    except Exception:
        pass

    if record_type == "reservation":
        rec = db.session.get(Reservation, record_id)
        if rec is None:
            abort(404)
        rec.receipt = filename
        rec.receipt_data = file_bytes
        rec.receipt_mimetype = file_mimetype
        db.session.commit()
        flash(f"Receipt saved to NeonDB for reservation #{rec.id} ({rec.name}).", "success")
        return redirect(url_for("view_reservation_receipt", res_id=rec.id))
    elif record_type == "tour":
        rec = db.session.get(TourApplication, record_id)
        if rec is None:
            abort(404)
        rec.receipt = filename
        rec.receipt_data = file_bytes
        rec.receipt_mimetype = file_mimetype
        rec.status = "Receipt Uploaded"
        db.session.commit()
        flash(f"Receipt saved to NeonDB for tour application #{rec.id} ({rec.full_name}).", "success")
        return redirect(url_for("view_tour_receipt", app_id=rec.id))
    elif record_type == "gcash":
        rec = db.session.get(GCashPayment, record_id)
        if rec is None:
            abort(404)
        rec.receipt = filename
        rec.receipt_data = file_bytes
        rec.receipt_mimetype = file_mimetype
        db.session.commit()
        flash(f"Receipt saved to NeonDB for GCash payment #{rec.id} ({rec.full_name}).", "success")
        return redirect(url_for("view_gcash_receipt", payment_id=rec.id))
    elif record_type == "p2p":
        rec = db.session.get(P2PBooking, record_id)
        if rec is None:
            abort(404)
        rec.receipt = filename
        rec.receipt_data = file_bytes
        rec.receipt_mimetype = file_mimetype
        if rec.status == "Pending":
            rec.status = "Receipt Uploaded"
        db.session.commit()
        flash(f"Receipt saved to NeonDB for Point-to-Point booking {rec.booking_ref}.", "success")
        return redirect(url_for("view_p2p_receipt", booking_id=rec.id))
    abort(404)


@app.route("/static/uploads/<path:filename>")
def serve_uploaded_file_from_neondb(filename):
    """Intercept /static/uploads/<filename> so files stored in NeonDB are served seamlessly even after container restarts."""
    res = Reservation.query.filter_by(receipt=filename).order_by(Reservation.id.desc()).first()
    if res and res.receipt_data:
        return _send_binary_receipt(res.receipt_data, res.receipt_mimetype, res.receipt)

    tour = TourApplication.query.filter_by(receipt=filename).order_by(TourApplication.id.desc()).first()
    if tour and tour.receipt_data:
        return _send_binary_receipt(tour.receipt_data, tour.receipt_mimetype, tour.receipt)

    gcash = GCashPayment.query.filter_by(receipt=filename).order_by(GCashPayment.id.desc()).first()
    if gcash and gcash.receipt_data:
        return _send_binary_receipt(gcash.receipt_data, gcash.receipt_mimetype, gcash.receipt)

    data, mime = _find_local_fallback_bytes(filename)
    if data:
        if res and not res.receipt_data:
            res.receipt_data = data
            res.receipt_mimetype = mime
            db.session.commit()
        elif tour and not tour.receipt_data:
            tour.receipt_data = data
            tour.receipt_mimetype = mime
            db.session.commit()
        elif gcash and not gcash.receipt_data:
            gcash.receipt_data = data
            gcash.receipt_mimetype = mime
            db.session.commit()
        return _send_binary_receipt(data, mime, filename)

    if res and session.get("logged_in"):
        return redirect(url_for("view_reservation_receipt", res_id=res.id))
    if tour and session.get("logged_in"):
        return redirect(url_for("view_tour_receipt", app_id=tour.id))
    if gcash and session.get("logged_in"):
        return redirect(url_for("view_gcash_receipt", payment_id=gcash.id))
    abort(404)


@app.route("/admin/franchise/<int:app_id>/document/<document_type>")
def view_franchise_document(app_id, document_type):
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    if document_type not in {"or", "cr"}:
        abort(404)

    application = db.session.get(FranchiseApplication, app_id)
    if application is None:
        abort(404)

    filename = getattr(application, f"{document_type}_file")
    if not filename:
        abort(404)

    # New uploads are read from NeonDB. Older applications are served from
    # the previous local upload folder if that file is still present.
    file_data = getattr(application, f"{document_type}_file_data", None)
    if file_data:
        stored_mimetype = getattr(application, f"{document_type}_file_mimetype", None)
        guessed_mimetype = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        safe_inline_types = {"application/pdf", "image/jpeg", "image/png", "image/webp"}
        mimetype = stored_mimetype if stored_mimetype in safe_inline_types else guessed_mimetype
        can_display_inline = mimetype in safe_inline_types
        return send_file(
            BytesIO(file_data),
            mimetype=mimetype,
            as_attachment=not can_display_inline,
            download_name=filename,
            max_age=0,
        )

    # Backward compatibility for records uploaded before this update.
    legacy_path = os.path.join(app.config["UPLOAD_FOLDER"], filename)
    if os.path.isfile(legacy_path):
        return send_from_directory(app.config["UPLOAD_FOLDER"], filename)

    abort(404)


@app.route("/admin/franchise/delete/<int:app_id>", methods=["POST"])
def delete_franchise_application(app_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))

    application = db.session.get(FranchiseApplication, app_id)
    if application is None:
        flash("Franchise application not found.", "error")
        return redirect(url_for("admin_dashboard"))

    applicant_name = application.full_name
    db.session.delete(application)
    db.session.commit()
    flash(f"Deleted the franchise application for {applicant_name}.", "success")
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/tours")
def admin_tours_dashboard():
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    all_tour_apps = TourApplication.query.order_by(TourApplication.id.desc()).all()
    approved_count = sum(1 for t in all_tour_apps if (t.status or "").strip().lower() == "approved")
    pending_count = len(all_tour_apps) - approved_count
    return render_template(
        "admin_tours.html",
        tour_apps=all_tour_apps,
        approved_count=approved_count,
        pending_count=pending_count,
        admin_username=session.get("admin_username", "Coordinator"),
        admin_role=session.get("admin_role", "Tour Coordinator"),
    )


@app.route("/admin/tour/approve/<int:app_id>", methods=["POST"])
def approve_tour(app_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    tour_app = db.session.get(TourApplication, app_id)
    if tour_app:
        tour_app.status = "Approved"
        db.session.commit()
        flash(f"Approved tour application #{tour_app.id} for {tour_app.full_name}.", "success")
    else:
        flash("Tour application not found.", "error")
    if session.get("admin_role") == "Tour Coordinator":
        return redirect(url_for("admin_tours_dashboard"))
    return redirect(request.referrer or url_for("admin_dashboard"))


@app.route("/admin/tour/delete/<int:app_id>")
def delete_tour(app_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    tour_app = TourApplication.query.get(app_id)
    if tour_app:
        db.session.delete(tour_app)
        db.session.commit()
    if session.get("admin_role") == "Tour Coordinator":
        return redirect(url_for("admin_tours_dashboard"))
    return redirect(url_for("admin_dashboard"))



def _serialize_p2p_route(r, fuel_prices=None):
    dropoffs = [d.strip() for d in (r.dropoff_points or "").split(",") if d.strip()]
    times = [t.strip() for t in (r.departure_times or "").split(",") if t.strip()]
    effective_fare = get_effective_p2p_fare(r, fuel_prices=fuel_prices)
    return {
        "id": r.id,
        "origin": r.origin,
        "destination": r.destination,
        "dropoff_points": dropoffs,
        "dropoff_points_raw": r.dropoff_points or "",
        "departure_times": times,
        "departure_times_raw": r.departure_times or "",
        "fare_per_seat": float(effective_fare or 0.0),
        "auto_fuel_pricing": bool(getattr(r, "auto_fuel_pricing", False)),
        "service_charge": float(r.service_charge or 0.0),
        "van_label": r.van_label or "EnAsia Tourist Van (14-Seater)",
        "terminal_address": r.terminal_address or "EnAsia Terminal",
        "seat_capacity": int(r.seat_capacity or 14),
        "status": r.status or "Active",
    }


def _get_occupied_seats(route_id, departure_date, departure_time):
    bookings = P2PBooking.query.filter(
        P2PBooking.route_id == route_id,
        P2PBooking.departure_date == departure_date,
        P2PBooking.departure_time == departure_time,
        P2PBooking.status != "Cancelled",
    ).all()
    occupied = set()
    for b in bookings:
        for tok in (b.selected_seats or "").split(","):
            tok = tok.strip()
            if tok.isdigit():
                occupied.add(int(tok))
    return sorted(occupied)


@app.route("/point-to-point")
def point_to_point_page():
    active_routes = P2PRoute.query.filter_by(status="Active").order_by(
        P2PRoute.destination, P2PRoute.origin
    ).all()
    has_auto = any(getattr(r, "auto_fuel_pricing", False) for r in active_routes)
    fuel_prices = get_cached_doe_fuel_prices() if has_auto else None
    routes_data = [_serialize_p2p_route(r, fuel_prices=fuel_prices) for r in active_routes]
    ref_code = request.args.get("ref", "").strip().upper()
    looked_up_booking = None
    looked_up_passengers = []
    if ref_code:
        looked_up_booking = P2PBooking.query.filter(
            db.func.upper(P2PBooking.booking_ref) == ref_code
        ).first()
        if looked_up_booking:
            try:
                looked_up_passengers = json.loads(looked_up_booking.passengers_json or "[]")
            except Exception:
                looked_up_passengers = []
    return render_template(
        "point_to_point.html",
        routes_data=routes_data,
        looked_up_booking=looked_up_booking,
        looked_up_passengers=looked_up_passengers,
        ref_code=ref_code,
    )


@app.route("/api/p2p/occupied-seats")
def api_p2p_occupied_seats():
    route_id = request.args.get("route_id", type=int)
    departure_date = request.args.get("date", "").strip()
    departure_time = request.args.get("time", "").strip()
    if not route_id or not departure_date or not departure_time:
        return {"occupied_seats": [], "remaining_seats": 14}
    route = db.session.get(P2PRoute, route_id)
    cap = int(route.seat_capacity or 14) if route else 14
    occupied = _get_occupied_seats(route_id, departure_date, departure_time)
    return {
        "occupied_seats": occupied,
        "remaining_seats": max(cap - len(occupied), 0),
        "seat_capacity": cap,
    }


@app.route("/point-to-point/book", methods=["POST"])
def submit_p2p_booking():
    route_id = request.form.get("route_id", type=int)
    route = db.session.get(P2PRoute, route_id) if route_id else None
    if route is None or route.status != "Active":
        flash("Please select a valid active Point-to-Point route.", "error")
        return redirect(url_for("point_to_point_page"))

    departure_date = request.form.get("departure_date", "").strip()
    departure_time = request.form.get("departure_time", "").strip()
    dropoff_point = request.form.get("dropoff_point", "").strip()
    is_round_trip = request.form.get("is_round_trip") == "1"
    return_date = request.form.get("return_date", "").strip() if is_round_trip else ""
    selected_seats_raw = request.form.get("selected_seats", "").strip()

    seat_numbers = []
    for tok in selected_seats_raw.split(","):
        tok = tok.strip()
        if tok.isdigit():
            n = int(tok)
            if 1 <= n <= int(route.seat_capacity or 14) and n not in seat_numbers:
                seat_numbers.append(n)
    seat_numbers.sort()

    if not departure_date or not departure_time or not seat_numbers:
        flash("Please choose your departure date, schedule time, and at least one seat.", "error")
        return redirect(url_for("point_to_point_page"))

    already_occupied = set(_get_occupied_seats(route.id, departure_date, departure_time))
    conflict_seats = [s for s in seat_numbers if s in already_occupied]
    if conflict_seats:
        flash(
            f"Seat(s) {', '.join(map(str, conflict_seats))} were just reserved. Please pick another available seat.",
            "error",
        )
        return redirect(url_for("point_to_point_page"))

    reserver_first = request.form.get("reserver_first_name", "").strip()
    reserver_last = request.form.get("reserver_last_name", "").strip()
    reserver_name = f"{reserver_first} {reserver_last}".strip() or request.form.get("reserver_name", "").strip() or "Passenger"
    reserver_email = request.form.get("reserver_email", "").strip()
    reserver_contact = request.form.get("reserver_contact", "").strip()
    reserver_address = request.form.get("reserver_address", "").strip()
    booking_notes = request.form.get("booking_notes", "").strip()

    passengers_raw = request.form.get("passengers_json", "[]")
    try:
        passengers_list = json.loads(passengers_raw)
        if not isinstance(passengers_list, list):
            passengers_list = []
    except Exception:
        passengers_list = []

    base_fare = float(get_effective_p2p_fare(route) or 600.0)
    srv_charge = float(route.service_charge or 50.0)
    trip_multiplier = 2 if (is_round_trip and return_date) else 1

    total_amount = 0.0
    normalized_passengers = []
    for idx, seat_num in enumerate(seat_numbers):
        p_info = passengers_list[idx] if idx < len(passengers_list) and isinstance(passengers_list[idx], dict) else {}
        p_type = (p_info.get("passenger_type") or "Regular").strip()
        is_discounted = p_type in ("Senior Citizen", "PWD")
        seat_fare = round(base_fare * (0.80 if is_discounted else 1.0), 2) * trip_multiplier
        seat_srv = round(srv_charge * (0.8333 if is_discounted else 1.0), 2) * trip_multiplier
        seat_total = round(seat_fare + seat_srv, 2)
        total_amount += seat_total
        normalized_passengers.append({
            "seat": seat_num,
            "first_name": (p_info.get("first_name") or reserver_first or "Passenger").strip(),
            "last_name": (p_info.get("last_name") or reserver_last or "").strip(),
            "age": str(p_info.get("age") or "").strip(),
            "gender": (p_info.get("gender") or "").strip(),
            "dropoff": (p_info.get("dropoff") or dropoff_point or route.destination).strip(),
            "passenger_type": p_type,
            "id_number": (p_info.get("id_number") or "").strip(),
            "fare": seat_total,
        })

    booking_ref = f"P2P-{datetime.now(BUSINESS_TIMEZONE).strftime('%Y%m%d')}-{uuid.uuid4().hex[:4].upper()}"

    file = request.files.get("receipt")
    filename = ""
    receipt_data = None
    receipt_mimetype = None
    if file and file.filename != "":
        safe_name = secure_filename(file.filename)
        filename = f"p2p_{booking_ref}_{safe_name}"[:200]
        receipt_data = file.read()
        receipt_mimetype = mimetypes.guess_type(safe_name)[0] or "application/octet-stream"

    new_booking = P2PBooking(
        booking_ref=booking_ref,
        route_id=route.id,
        origin=route.origin,
        destination=route.destination,
        dropoff_point=dropoff_point or route.destination,
        van_label=route.van_label,
        departure_date=departure_date,
        departure_time=departure_time,
        is_round_trip=bool(is_round_trip and return_date),
        return_date=return_date or None,
        seat_count=len(seat_numbers),
        selected_seats=", ".join(map(str, seat_numbers)),
        reserver_name=reserver_name[:150],
        reserver_email=reserver_email[:150],
        reserver_contact=reserver_contact[:60],
        reserver_address=reserver_address[:250],
        booking_notes=booking_notes[:500],
        passengers_json=json.dumps(normalized_passengers, ensure_ascii=False),
        total_amount=round(total_amount, 2),
        receipt=filename,
        receipt_data=receipt_data,
        receipt_mimetype=receipt_mimetype,
        status="Receipt Uploaded" if receipt_data else "Pending",
        created_at=datetime.now(BUSINESS_TIMEZONE).strftime("%Y-%m-%d %H:%M"),
    )
    db.session.add(new_booking)
    db.session.commit()
    flash(f"Seat booking confirmed! Your Reference Code is {booking_ref}.", "success")
    return redirect(url_for("point_to_point_page", ref=booking_ref))


@app.route("/point-to-point/upload-receipt/<booking_ref>", methods=["POST"])
def upload_p2p_receipt(booking_ref):
    booking = P2PBooking.query.filter(
        db.func.upper(P2PBooking.booking_ref) == booking_ref.strip().upper()
    ).first()
    if booking is None:
        flash("Booking reference not found.", "error")
        return redirect(url_for("point_to_point_page"))
    file = request.files.get("receipt")
    if file and file.filename != "":
        safe_name = secure_filename(file.filename)
        file_bytes = file.read()
        if file_bytes:
            booking.receipt = f"p2p_{booking.booking_ref}_{safe_name}"[:200]
            booking.receipt_data = file_bytes
            booking.receipt_mimetype = mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
            if booking.status == "Pending":
                booking.status = "Receipt Uploaded"
            db.session.commit()
            flash("GCash payment receipt uploaded and saved to NeonDB!", "success")
    return redirect(url_for("point_to_point_page", ref=booking.booking_ref))



@app.route("/admin/point-to-point")
def admin_p2p_dashboard():
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    all_p2p_routes = P2PRoute.query.order_by(P2PRoute.origin, P2PRoute.destination).all()
    all_p2p_bookings = P2PBooking.query.order_by(P2PBooking.id.desc()).all()
    p2p_bookings_parsed = []
    total_revenue = 0.0
    approved_count = 0
    pending_count = 0
    for b in all_p2p_bookings:
        try:
            pax_list = json.loads(b.passengers_json or "[]")
        except Exception:
            pax_list = []
        p2p_bookings_parsed.append((b, pax_list))
        if b.status != "Cancelled":
            total_revenue += float(b.total_amount or 0.0)
        if b.status == "Approved":
            approved_count += 1
        elif b.status != "Cancelled":
            pending_count += 1

    all_p2p_messages = P2PMessage.query.order_by(P2PMessage.id.desc()).all()
    fuel_prices = get_cached_doe_fuel_prices()
    routes_json = [_serialize_p2p_route(r, fuel_prices=fuel_prices) for r in all_p2p_routes]
    route_breakdowns = {}
    for rt in all_p2p_routes:
        if getattr(rt, "auto_fuel_pricing", False) and float(getattr(rt, "calc_km", 0.0) or 0.0) > 0:
            _fare, info = compute_p2p_calculator_fare(
                km=rt.calc_km,
                kml=rt.calc_kml,
                fuel_type=rt.calc_fuel_type,
                region_addon=rt.calc_region_addon,
                toll=rt.calc_toll,
                driver_fee=rt.calc_driver_fee,
                rental_fee=rt.calc_rental_fee,
                days=rt.calc_days,
                divide_pax=rt.calc_divide_pax,
                fuel_prices=fuel_prices,
            )
            route_breakdowns[rt.id] = info
    return render_template(
        "admin_p2p.html",
        p2p_messages=all_p2p_messages,
        p2p_routes=all_p2p_routes,
        routes_json=routes_json,
        route_breakdowns=route_breakdowns,
        fuel_prices=fuel_prices,
        p2p_bookings=all_p2p_bookings,
        p2p_bookings_parsed=p2p_bookings_parsed,
        total_revenue=total_revenue,
        approved_count=approved_count,
        pending_count=pending_count,
        current_username=session.get("admin_username", "admin"),
        current_role=session.get("admin_role", "Admin"),
        initial_live_status=build_admin_live_status(),
    )


def _apply_p2p_fuel_calc_fields(route, form):
    auto_on = form.get("auto_fuel_pricing") == "on"
    route.auto_fuel_pricing = auto_on
    try:
        route.calc_km = max(float(form.get("calc_km") or 0.0), 0.0)
    except (TypeError, ValueError):
        route.calc_km = 0.0
    try:
        route.calc_kml = max(float(form.get("calc_kml") or 9.5), 0.1)
    except (TypeError, ValueError):
        route.calc_kml = 9.5
    ft = (form.get("calc_fuel_type") or "diesel").strip().lower()
    route.calc_fuel_type = ft if ft in ("diesel", "gas91", "gas95") else "diesel"
    try:
        route.calc_region_addon = max(float(form.get("calc_region_addon") or 0.0), 0.0)
    except (TypeError, ValueError):
        route.calc_region_addon = 0.0
    try:
        route.calc_toll = max(float(form.get("calc_toll") or 0.0), 0.0)
    except (TypeError, ValueError):
        route.calc_toll = 0.0
    try:
        route.calc_driver_fee = max(float(form.get("calc_driver_fee") or 0.0), 0.0)
    except (TypeError, ValueError):
        route.calc_driver_fee = 2500.0
    try:
        route.calc_rental_fee = max(float(form.get("calc_rental_fee") or 0.0), 0.0)
    except (TypeError, ValueError):
        route.calc_rental_fee = 3500.0
    try:
        route.calc_days = max(int(form.get("calc_days") or 1), 1)
    except (TypeError, ValueError):
        route.calc_days = 1
    try:
        route.calc_divide_pax = max(int(form.get("calc_divide_pax") or 14), 1)
    except (TypeError, ValueError):
        route.calc_divide_pax = 14
    if auto_on and route.calc_km > 0:
        computed_fare, _info = compute_p2p_calculator_fare(
            km=route.calc_km,
            kml=route.calc_kml,
            fuel_type=route.calc_fuel_type,
            region_addon=route.calc_region_addon,
            toll=route.calc_toll,
            driver_fee=route.calc_driver_fee,
            rental_fee=route.calc_rental_fee,
            days=route.calc_days,
            divide_pax=route.calc_divide_pax,
        )
        if computed_fare > 0:
            route.fare_per_seat = computed_fare


@app.route("/admin/p2p/sync-fuel-prices", methods=["POST"])
def admin_p2p_sync_fuel_prices():
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    fp = get_cached_doe_fuel_prices(force_refresh=True)
    updated_count = 0
    for rt in P2PRoute.query.filter_by(auto_fuel_pricing=True).all():
        if float(rt.calc_km or 0.0) > 0:
            new_fare, _info = compute_p2p_calculator_fare(
                km=rt.calc_km,
                kml=rt.calc_kml,
                fuel_type=rt.calc_fuel_type,
                region_addon=rt.calc_region_addon,
                toll=rt.calc_toll,
                driver_fee=rt.calc_driver_fee,
                rental_fee=rt.calc_rental_fee,
                days=rt.calc_days,
                divide_pax=rt.calc_divide_pax,
                fuel_prices=fp,
            )
            if new_fare > 0:
                rt.fare_per_seat = new_fare
                updated_count += 1
    db.session.commit()
    flash(
        f"Synced DOE fuel prices ({fp.get('week', 'Latest')}): Diesel ₱{fp['diesel']:.2f}/L, "
        f"Gas 91 ₱{fp['gas91']:.2f}/L, Gas 95 ₱{fp['gas95']:.2f}/L — updated {updated_count} auto-priced route(s).",
        "success",
    )
    return redirect(request.referrer or url_for("admin_p2p_dashboard"))


@app.route("/admin/p2p/route/add", methods=["POST"])
def admin_add_p2p_route():
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    origin = request.form.get("origin", "").strip()
    destination = request.form.get("destination", "").strip()
    dropoff_points = request.form.get("dropoff_points", "").strip()
    departure_times = request.form.get("departure_times", "").strip() or "06:00 AM, 02:00 PM, 09:00 PM"
    fare_per_seat = request.form.get("fare_per_seat", type=float) or 600.0
    service_charge = request.form.get("service_charge", type=float)
    if service_charge is None:
        service_charge = 50.0
    van_label = request.form.get("van_label", "").strip() or "EnAsia Tourist Van (14-Seater)"
    terminal_address = request.form.get("terminal_address", "").strip() or "EnAsia Main Terminal"

    if not origin or not destination:
        flash("Origin and Destination are required for a Point-to-Point route.", "error")
        return redirect(request.referrer or url_for("admin_p2p_dashboard"))

    new_route = P2PRoute(
        origin=origin[:120],
        destination=destination[:120],
        dropoff_points=dropoff_points[:500],
        departure_times=departure_times[:300],
        fare_per_seat=fare_per_seat,
        service_charge=service_charge,
        van_label=van_label[:120],
        terminal_address=terminal_address[:250],
        seat_capacity=14,
        status="Active",
    )
    _apply_p2p_fuel_calc_fields(new_route, request.form)
    db.session.add(new_route)
    db.session.commit()
    mode_tag = " [Auto DOE Fuel Price]" if new_route.auto_fuel_pricing else ""
    flash(f"Added Point-to-Point Route: {origin} → {destination} (₱{new_route.fare_per_seat:,.2f}/seat{mode_tag}).", "success")
    return redirect(request.referrer or url_for("admin_p2p_dashboard"))


@app.route("/admin/p2p/route/edit/<int:route_id>", methods=["POST"])
def admin_edit_p2p_route(route_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    rt = db.session.get(P2PRoute, route_id)
    if rt is None:
        flash("Point-to-Point route not found.", "error")
        return redirect(request.referrer or url_for("admin_p2p_dashboard"))

    rt.origin = request.form.get("origin", rt.origin).strip()[:120]
    rt.destination = request.form.get("destination", rt.destination).strip()[:120]
    rt.dropoff_points = request.form.get("dropoff_points", rt.dropoff_points or "").strip()[:500]
    rt.departure_times = request.form.get("departure_times", rt.departure_times or "").strip()[:300]
    fare_val = request.form.get("fare_per_seat", type=float)
    if fare_val is not None:
        rt.fare_per_seat = fare_val
    srv_val = request.form.get("service_charge", type=float)
    if srv_val is not None:
        rt.service_charge = srv_val
    rt.van_label = request.form.get("van_label", rt.van_label or "").strip()[:120]
    rt.terminal_address = request.form.get("terminal_address", rt.terminal_address or "").strip()[:250]
    rt.status = request.form.get("status", rt.status or "Active").strip()
    if "calc_km" in request.form or "auto_fuel_pricing" in request.form:
        _apply_p2p_fuel_calc_fields(rt, request.form)
    db.session.commit()
    mode_tag = f" (Auto DOE Fare: ₱{rt.fare_per_seat:,.2f}/seat)" if rt.auto_fuel_pricing else ""
    flash(f"Updated Point-to-Point route: {rt.origin} → {rt.destination}{mode_tag}.", "success")
    return redirect(request.referrer or url_for("admin_p2p_dashboard"))


@app.route("/admin/p2p/route/delete/<int:route_id>", methods=["POST"])
def admin_delete_p2p_route(route_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    rt = db.session.get(P2PRoute, route_id)
    if rt:
        label = f"{rt.origin} → {rt.destination}"
        db.session.delete(rt)
        db.session.commit()
        flash(f"Deleted Point-to-Point route: {label}.", "info")
    return redirect(request.referrer or url_for("admin_p2p_dashboard"))


@app.route("/admin/p2p/booking/<int:booking_id>/status", methods=["POST"])
def admin_update_p2p_booking_status(booking_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    b = db.session.get(P2PBooking, booking_id)
    if b:
        new_status = request.form.get("status", "Approved").strip()
        b.status = new_status
        db.session.commit()
        flash(f"Updated seat booking {b.booking_ref} ({b.reserver_name}) to {new_status}.", "success")
    return redirect(request.referrer or url_for("admin_p2p_dashboard"))


@app.route("/admin/p2p/booking/<int:booking_id>/delete", methods=["POST"])
def admin_delete_p2p_booking(booking_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    b = db.session.get(P2PBooking, booking_id)
    if b:
        ref = b.booking_ref
        db.session.delete(b)
        db.session.commit()
        flash(f"Deleted Point-to-Point seat booking {ref}.", "info")
    return redirect(request.referrer or url_for("admin_p2p_dashboard"))


@app.route("/admin/p2p/booking/<int:booking_id>/receipt")
def view_p2p_receipt(booking_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    b = db.session.get(P2PBooking, booking_id)
    if b is None or not b.receipt:
        abort(404)
    if b.receipt_data:
        return _send_binary_receipt(b.receipt_data, b.receipt_mimetype, b.receipt)
    return _render_missing_legacy_receipt_page(
        "p2p",
        b.id,
        b.receipt,
        [
            f"<strong>Booking Ref:</strong> {b.booking_ref}",
            f"<strong>Reserver:</strong> {b.reserver_name} ({b.reserver_contact})",
            f"<strong>Route:</strong> {b.origin} → {b.destination} (Seats: {b.selected_seats})",
        ],
    )



@app.route("/api/p2p/messages", methods=["POST"])
def api_submit_p2p_message():
    data = request.get_json(silent=True) or request.form
    sender_name = (data.get("name") or "").strip()
    sender_email = (data.get("email") or "").strip()
    sender_phone = (data.get("phone") or "").strip()
    message_body = (data.get("message") or "").strip()

    if not sender_name or not sender_email or not sender_phone or not message_body:
        return {"error": "Please fill in your Name, Email, Cellphone Number, and Message."}, 400

    msg = P2PMessage(
        sender_name=sender_name[:150],
        sender_email=sender_email[:150],
        sender_phone=sender_phone[:60],
        message=message_body[:2000],
        status="Unread",
        created_at=datetime.now(BUSINESS_TIMEZONE).strftime("%Y-%m-%d %H:%M"),
    )
    db.session.add(msg)
    db.session.commit()
    return {"ok": True, "id": msg.id, "message": "Thank you! Your message has been sent to EnAsia Admin."}, 201


@app.route("/admin/p2p/message/<int:msg_id>/status", methods=["POST"])
def admin_update_p2p_message_status(msg_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    m = db.session.get(P2PMessage, msg_id)
    if m:
        m.status = request.form.get("status", "Read").strip()
        db.session.commit()
        flash(f"Marked message from {m.sender_name} as {m.status}.", "success")
    return redirect(request.referrer or url_for("admin_p2p_dashboard"))


@app.route("/admin/p2p/message/<int:msg_id>/delete", methods=["POST"])
def admin_delete_p2p_message(msg_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    m = db.session.get(P2PMessage, msg_id)
    if m:
        sender = m.sender_name
        db.session.delete(m)
        db.session.commit()
        flash(f"Deleted message from {sender}.", "info")
    return redirect(request.referrer or url_for("admin_p2p_dashboard"))


@app.route("/admin/vans-schedule")
def admin_vans_schedule():
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    sync_all_manual_van_schedules()
    all_reservations = Reservation.query.all()
    all_vans = Van.query.all()
    van_statuses = {
        van.id: get_van_display_status(van, all_reservations)
        for van in all_vans
    }
    customer_reservations = [
        r for r in all_reservations if r.address != "Admin Manual Schedule"
    ]
    return render_template(
        "admin_vans_schedule.html",
        reservations=customer_reservations,
        vans=all_vans,
        van_statuses=van_statuses,
        admin_role=session.get("admin_role", "Admin"),
        admin_username=session.get("admin_username", ""),
    )


@app.route("/admin/van/toggle/<int:van_id>")
def toggle_van_status(van_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    van = Van.query.get(van_id)
    if van:
        if van.status == "Available":
            van.status = "Not Available"
        else:
            van.status = "Available"
        db.session.commit()
    return redirect(request.referrer or url_for("admin_vans_schedule"))


@app.route("/admin/van/<int:van_id>/schedule", methods=["POST"])
def update_van_schedule(van_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))

    van = db.session.get(Van, van_id)
    if van is None:
        flash("Van not found.", "error")
        return redirect(request.referrer or url_for("admin_vans_schedule"))

    if request.form.get("clear_schedule") == "1":
        Reservation.query.filter_by(vans=van.name, address="Admin Manual Schedule").delete(synchronize_session=False)
        van.schedule_date = None
        van.schedule_end_date = None
        van.schedule_days = None
        van.schedule_time = None
        van.schedule_note = None
        db.session.commit()
        flash(f"Cleared manual schedule for {van.name} and removed it from the Reservation List.", "info")
        return redirect(request.referrer or url_for("admin_vans_schedule"))

    schedule_date = request.form.get("schedule_date", "").strip()
    schedule_end_date = request.form.get("schedule_end_date", "").strip()
    schedule_days_raw = request.form.get("schedule_days", "").strip()
    schedule_time = request.form.get("schedule_time", "").strip()
    schedule_note = request.form.get("schedule_note", "").strip()

    start_dt = None
    end_dt = None
    days_val = None

    try:
        if schedule_date:
            start_dt = datetime.strptime(schedule_date, "%Y-%m-%d").date()
        if schedule_end_date:
            end_dt = datetime.strptime(schedule_end_date, "%Y-%m-%d").date()
        if schedule_time:
            datetime.strptime(schedule_time, "%H:%M")
        if schedule_days_raw:
            days_val = int(schedule_days_raw)
            if days_val < 1:
                raise ValueError
    except ValueError:
        flash("Enter a valid start date, number of days, end date, and time.", "error")
        return redirect(request.referrer or url_for("admin_vans_schedule"))

    if start_dt is not None:
        if end_dt is not None:
            if end_dt < start_dt:
                flash("Reservation end date cannot be earlier than the pick-up / start date.", "error")
                return redirect(request.referrer or url_for("admin_vans_schedule"))
            # If user entered both, keep them consistent:
            computed_days = (end_dt - start_dt).days + 1
            if days_val is not None and days_val != computed_days:
                # Recompute end_dt from days_val if user typed days, unless end_dt was specifically set
                end_dt = start_dt + timedelta(days=days_val - 1)
            else:
                days_val = computed_days
        elif days_val is not None:
            end_dt = start_dt + timedelta(days=days_val - 1)
        else:
            days_val = 1
            end_dt = start_dt
        schedule_end_date = end_dt.isoformat()
    else:
        schedule_end_date = ""
        days_val = None

    van.schedule_date = schedule_date or None
    van.schedule_end_date = schedule_end_date or None
    van.schedule_days = days_val
    van.schedule_time = schedule_time or None
    van.schedule_note = schedule_note or None
    if van.schedule_date:
        sync_van_manual_schedule_to_reservation(van)
    else:
        Reservation.query.filter_by(vans=van.name, address="Admin Manual Schedule").delete(synchronize_session=False)
    db.session.commit()
    if van.schedule_date:
        flash(
            f"Manual schedule saved for {van.name} ({van.schedule_date} to {van.schedule_end_date}, {van.schedule_days} day{'s' if van.schedule_days != 1 else ''}) and added to the Reservation List.",
            "success",
        )
    else:
        flash(f"Manual schedule updated for {van.name}.", "success")
    return redirect(request.referrer or url_for("admin_vans_schedule"))


@app.route("/admin/van/add", methods=["POST"])
def add_van():
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    van_name = request.form.get("van_name")
    plate_number = request.form.get("plate_number")
    driver_name = request.form.get("driver_name")

    if van_name:
        new_van = Van(
            name=van_name,
            plate_number=plate_number,
            driver_name=driver_name,
            status="Available",
        )
        db.session.add(new_van)
        db.session.commit()
        flash(f"Added new van '{van_name}'.", "success")
    return redirect(request.referrer or url_for("admin_vans_schedule"))


@app.route("/admin/van/edit/<int:van_id>", methods=["POST"])
def edit_van(van_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    van = Van.query.get(van_id)
    if van:
        van.name = request.form.get("van_name")
        van.plate_number = request.form.get("plate_number")
        van.driver_name = request.form.get("driver_name")
        db.session.commit()
        flash(f"Updated details for '{van.name}'.", "success")
    return redirect(request.referrer or url_for("admin_vans_schedule"))


@app.route("/admin/rate/add", methods=["POST"])
def add_rate():
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    pickup_location = request.form.get("pickup_location")
    destination = request.form.get("destination")
    rate_per_day = request.form.get("rate_per_day")

    if pickup_location and destination and rate_per_day:
        new_rate = DestinationRate(
            pickup_location=pickup_location,
            destination=destination,
            rate_per_day=float(rate_per_day)
        )
        db.session.add(new_rate)
        db.session.commit()
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/rate/edit/<int:rate_id>", methods=["POST"])
def edit_rate(rate_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    rate_entry = DestinationRate.query.get(rate_id)
    if rate_entry:
        rate_entry.pickup_location = request.form.get("pickup_location")
        rate_entry.destination = request.form.get("destination")
        rate_entry.rate_per_day = float(request.form.get("rate_per_day"))
        db.session.commit()
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/franchise/add", methods=["POST"])
def add_franchise_option():
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    title = request.form.get("title")
    details = request.form.get("details")

    if title and details:
        new_option = FranchiseOption(title=title, details=details)
        db.session.add(new_option)
        db.session.commit()
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/franchise/edit/<int:option_id>", methods=["POST"])
def edit_franchise_option(option_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    option_entry = FranchiseOption.query.get(option_id)
    if option_entry:
        option_entry.title = request.form.get("title")
        option_entry.details = request.form.get("details")
        db.session.commit()
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/van-finances")
def admin_van_finances():
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))

    all_vans = Van.query.order_by(Van.id).all()
    selected_van_id = request.args.get("van_id", type=int)
    month_filter = request.args.get("month", "").strip()

    selected_van = None
    if selected_van_id:
        selected_van = db.session.get(Van, selected_van_id)
    if selected_van is None and all_vans:
        selected_van = all_vans[0]

    all_txs = VanTransaction.query.order_by(VanTransaction.tx_date.desc(), VanTransaction.id.desc()).all()
    available_months = sorted({tx.tx_month for tx in all_txs if tx.tx_month}, reverse=True)
    current_month = datetime.now(BUSINESS_TIMEZONE).strftime("%Y-%m")
    if current_month not in available_months:
        available_months.insert(0, current_month)

    # Compute per-van totals (filtered by month_filter if set, otherwise all time)
    van_summaries = {}
    fleet_earnings = 0.0
    fleet_expenses = 0.0

    for v in all_vans:
        van_summaries[v.id] = {"earnings": 0.0, "expenses": 0.0, "net": 0.0}

    for tx in all_txs:
        if month_filter and tx.tx_month != month_filter:
            continue
        if tx.van_id in van_summaries:
            if tx.tx_type == "earning":
                van_summaries[tx.van_id]["earnings"] += tx.amount
                fleet_earnings += tx.amount
            else:
                van_summaries[tx.van_id]["expenses"] += tx.amount
                fleet_expenses += tx.amount

    for v_id, s in van_summaries.items():
        s["net"] = s["earnings"] - s["expenses"]

    fleet_net = fleet_earnings - fleet_expenses

    # Selected van transactions and monthly breakdown
    selected_txs = []
    monthly_breakdown = []
    van_rentals = []
    recorded_res_ids = {tx.reservation_id for tx in all_txs if tx.reservation_id}

    if selected_van:
        van_all_txs = [tx for tx in all_txs if tx.van_id == selected_van.id]
        selected_txs = [
            tx for tx in van_all_txs
            if (not month_filter or tx.tx_month == month_filter)
        ]

        month_map = {}
        for tx in van_all_txs:
            m_key = tx.tx_month or "Unknown"
            if m_key not in month_map:
                month_map[m_key] = {"month": m_key, "earnings": 0.0, "expenses": 0.0, "net": 0.0}
            if tx.tx_type == "earning":
                month_map[m_key]["earnings"] += tx.amount
            else:
                month_map[m_key]["expenses"] += tx.amount
        for m_key in sorted(month_map.keys(), reverse=True):
            item = month_map[m_key]
            item["net"] = item["earnings"] - item["expenses"]
            monthly_breakdown.append(item)

        # Find reservations for this van and estimate their rental fee
        rates_by_dest = {
            r.destination.strip().lower(): r.rate_per_day
            for r in DestinationRate.query.all()
            if r.destination
        }
        reservations = Reservation.query.filter_by(vans=selected_van.name).order_by(Reservation.id.desc()).all()
        for res in reservations:
            try:
                r_days = max(int(res.days), 2)
            except (TypeError, ValueError):
                r_days = 2
            dest_key = (res.destination or "").strip().lower()
            base_rate = rates_by_dest.get(dest_key, 0.0)
            est_amount = (base_rate + max(r_days - 2, 0) * 3000.0) if base_rate > 0 else 0.0
            van_rentals.append({
                "reservation": res,
                "estimated_amount": est_amount,
                "already_recorded": res.id in recorded_res_ids,
                "default_date": res.pickup_date or datetime.now(BUSINESS_TIMEZONE).strftime("%Y-%m-%d"),
            })

    today_str = datetime.now(BUSINESS_TIMEZONE).strftime("%Y-%m-%d")

    return render_template(
        "admin_van_finances.html",
        vans=all_vans,
        selected_van=selected_van,
        van_summaries=van_summaries,
        fleet_earnings=fleet_earnings,
        fleet_expenses=fleet_expenses,
        fleet_net=fleet_net,
        selected_txs=selected_txs,
        monthly_breakdown=monthly_breakdown,
        van_rentals=van_rentals,
        available_months=available_months,
        month_filter=month_filter,
        today_str=today_str,
    )


@app.route("/admin/van-finances/add-van", methods=["POST"])
def admin_finances_add_van():
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))

    van_name = request.form.get("van_name", "").strip()
    plate_number = request.form.get("plate_number", "").strip()
    driver_name = request.form.get("driver_name", "").strip()

    if not van_name:
        flash("Van name is required.", "error")
        return redirect(url_for("admin_van_finances"))

    new_van = Van(
        name=van_name,
        plate_number=plate_number or None,
        driver_name=driver_name or None,
        status="Available",
    )
    db.session.add(new_van)
    db.session.commit()
    flash(f"Added new van '{van_name}' ({plate_number or 'No plate'}).", "success")
    return redirect(url_for("admin_van_finances", van_id=new_van.id))


@app.route("/admin/van-finances/edit-van/<int:van_id>", methods=["POST"])
def admin_finances_edit_van(van_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))

    van = db.session.get(Van, van_id)
    if van is None:
        flash("Van not found.", "error")
        return redirect(url_for("admin_van_finances"))

    old_name = van.name
    new_name = request.form.get("van_name", "").strip() or van.name
    van.name = new_name
    van.plate_number = request.form.get("plate_number", "").strip() or None
    van.driver_name = request.form.get("driver_name", "").strip() or None

    if old_name != new_name:
        for tx in VanTransaction.query.filter_by(van_id=van.id).all():
            tx.van_name = new_name

    db.session.commit()
    flash(f"Updated details for '{van.name}'.", "success")
    return redirect(url_for("admin_van_finances", van_id=van.id))


@app.route("/admin/van-finances/transaction/add", methods=["POST"])
def admin_finances_add_tx():
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))

    van_id = request.form.get("van_id", type=int)
    van = db.session.get(Van, van_id) if van_id else None
    if van is None:
        flash("Please select a valid van.", "error")
        return redirect(url_for("admin_van_finances"))

    tx_type = request.form.get("tx_type", "earning").strip().lower()
    if tx_type not in ("earning", "expense"):
        tx_type = "earning"

    tx_date = request.form.get("tx_date", "").strip()
    if not tx_date:
        tx_date = datetime.now(BUSINESS_TIMEZONE).strftime("%Y-%m-%d")
    tx_month = tx_date[:7]

    category = request.form.get("category", "").strip() or (
        "Van Rental (Arkila)" if tx_type == "earning" else "Expense"
    )
    description = request.form.get("description", "").strip()
    amount_raw = request.form.get("amount", "0").replace(",", "").replace("₱", "").strip()
    reservation_id = request.form.get("reservation_id", type=int)
    month_filter = request.form.get("month_filter", "").strip()

    try:
        amount = float(amount_raw)
        if amount <= 0:
            raise ValueError
    except ValueError:
        flash("Please enter a valid amount greater than 0.", "error")
        return redirect(url_for("admin_van_finances", van_id=van.id, month=month_filter or None))

    new_tx = VanTransaction(
        van_id=van.id,
        van_name=van.name,
        tx_type=tx_type,
        tx_date=tx_date,
        tx_month=tx_month,
        category=category,
        description=description or None,
        amount=amount,
        reservation_id=reservation_id,
    )
    db.session.add(new_tx)
    db.session.commit()

    label = "Earning" if tx_type == "earning" else "Expense"
    flash(f"Recorded {label} of ₱{amount:,.2f} for {van.name}.", "success")
    return redirect(url_for("admin_van_finances", van_id=van.id, month=month_filter or None))


@app.route("/admin/van-finances/transaction/delete/<int:tx_id>", methods=["POST"])
def admin_finances_delete_tx(tx_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))

    tx = db.session.get(VanTransaction, tx_id)
    if tx is None:
        flash("Record not found.", "error")
        return redirect(url_for("admin_van_finances"))

    van_id = tx.van_id
    month_filter = request.form.get("month_filter", "").strip()
    db.session.delete(tx)
    db.session.commit()
    flash("Deleted transaction record.", "success")
    return redirect(url_for("admin_van_finances", van_id=van_id, month=month_filter or None))


# ---------------------------------------------------------------------------
# Digital Sales Invoice Generator (/admin/invoices)
# ---------------------------------------------------------------------------
DEFAULT_INVOICE_INCLUSIONS = "Vehicle\nFuel & Toll Fees\nPassenger Insurance\nProfessional Driver"
DEFAULT_INVOICE_EXCLUSIONS = "Driver's Meal & Accommodation\nParking Fees"
INVOICE_PACKAGE_PRESETS = {
    "all_in": {
        "label": "ALL-IN",
        "inclusions": (
            "Vehicle\nFuel & Toll Fees\nPassenger Insurance\n"
            "Professional Driver\nDriver's Meal & Accommodation\nParking Fees"
        ),
        "exclusions": "",
    },
    "all_out": {
        "label": "ALL-OUT",
        "inclusions": "Vehicle\nPassenger Insurance\nProfessional Driver",
        "exclusions": "Fuel & Toll Fees\nDriver's Meal & Accommodation\nParking Fees",
    },
    "standard": {
        "label": "",
        "inclusions": DEFAULT_INVOICE_INCLUSIONS,
        "exclusions": DEFAULT_INVOICE_EXCLUSIONS,
    },
}
DEFAULT_INVOICE_TERMS = (
    "Please send down payment within 2 days of receiving this invoice. "
    "Balance is payable upon pickup."
)


def _next_sales_invoice_number():
    max_num = 1200
    for inv in SalesInvoice.query.with_entities(SalesInvoice.invoice_number).all():
        m = re.search(r"(\d+)", inv[0] or "")
        if m:
            max_num = max(max_num, int(m.group(1)))
    return f"#{max_num + 1:05d}"


def _format_invoice_date_display(iso_str):
    return format_date_mdy(iso_str)


def _format_trip_dates_label(pickup_date_str, rental_days):
    try:
        start_dt = datetime.strptime(pickup_date_str, "%Y-%m-%d").date()
        d = max(int(rental_days or 1), 1)
    except (TypeError, ValueError):
        return pickup_date_str or ""
    if d == 1:
        return start_dt.strftime("%B %d, %Y")
    end_dt = start_dt + timedelta(days=d - 1)
    if start_dt.year == end_dt.year and start_dt.month == end_dt.month:
        return f"{start_dt.strftime('%B %d')} to {end_dt.day}, {end_dt.year}"
    if start_dt.year == end_dt.year:
        return f"{start_dt.strftime('%B %d')} to {end_dt.strftime('%B %d')}, {end_dt.year}"
    return f"{start_dt.strftime('%B %d, %Y')} to {end_dt.strftime('%B %d, %Y')}"


def _format_trip_duration_label(rental_days):
    try:
        d = max(int(rental_days or 1), 1)
    except (TypeError, ValueError):
        d = 1
    if d == 1:
        return "1 day (Day Tour)"
    nights = d - 1
    return f"{d} days & {nights} {'night' if nights == 1 else 'nights'}"


@app.route("/admin/invoices")
def admin_invoices():
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    today = datetime.now(BUSINESS_TIMEZONE).date()
    edit_id = request.args.get("edit", type=int)
    editing = db.session.get(SalesInvoice, edit_id) if edit_id else None
    prefill = None
    if editing is None:
        from_res_id = request.args.get("from_reservation", type=int)
        if from_res_id:
            res = db.session.get(Reservation, from_res_id)
            if res is not None:
                # Group sibling reservations from the same multi-van booking if present
                siblings = Reservation.query.filter_by(
                    name=res.name,
                    contact=res.contact,
                    pickup_date=res.pickup_date,
                    pickup_time=res.pickup_time,
                    destination=res.destination,
                ).order_by(Reservation.id.asc()).all()
                van_names = [s.vans for s in siblings if s.vans] or ([res.vans] if res.vans else [])
                qty = max(len(van_names), 1)
                route_parts = [p for p in [res.pickup, res.destination or res.dropoff] if p]
                prefill = {
                    "client_name": res.name or "",
                    "client_phone": res.contact or "",
                    "client_address": res.address or "",
                    "service_title": f"VAN SERVICE ({', '.join(van_names)})"[:150] if van_names else "VAN SERVICE",
                    "trip_dates": _format_trip_dates_label(res.pickup_date, res.days),
                    "trip_route": " to ".join(route_parts)[:200],
                    "trip_duration": _format_trip_duration_label(res.days),
                    "quantity": qty,
                    "due_date": res.pickup_date or (today + timedelta(days=2)).strftime("%Y-%m-%d"),
                }
    invoices = SalesInvoice.query.order_by(SalesInvoice.id.desc()).all()
    return render_template(
        "admin_invoices.html",
        invoices=invoices,
        editing=editing,
        prefill=prefill,
        next_invoice_number=_next_sales_invoice_number(),
        default_invoice_date=today.strftime("%Y-%m-%d"),
        default_due_date=(today + timedelta(days=2)).strftime("%Y-%m-%d"),
        default_inclusions=DEFAULT_INVOICE_INCLUSIONS,
        default_exclusions=DEFAULT_INVOICE_EXCLUSIONS,
        default_terms=DEFAULT_INVOICE_TERMS,
        current_username=session.get("admin_username", "admin"),
        current_role=session.get("admin_role", "Admin"),
    )


@app.route("/admin/invoices/save", methods=["POST"])
def admin_save_invoice():
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    inv_id = request.form.get("invoice_id", type=int)
    invoice_number = (request.form.get("invoice_number") or "").strip()[:40] or _next_sales_invoice_number()
    if not invoice_number.startswith("#") and invoice_number.isdigit():
        invoice_number = f"#{invoice_number}"
    client_name = (request.form.get("client_name") or "").strip()[:200]
    if not client_name:
        flash("Client / Company Name is required.", "error")
        return redirect(url_for("admin_invoices"))

    try:
        unit_price = max(float(request.form.get("unit_price") or 0), 0.0)
    except (TypeError, ValueError):
        unit_price = 0.0
    try:
        quantity = max(int(request.form.get("quantity") or 1), 1)
    except (TypeError, ValueError):
        quantity = 1
    try:
        others_amount = max(float(request.form.get("others_amount") or 0), 0.0)
    except (TypeError, ValueError):
        others_amount = 0.0
    try:
        downpayment_amount = max(float(request.form.get("downpayment_amount") or 0), 0.0)
    except (TypeError, ValueError):
        downpayment_amount = 0.0

    vat_enabled = request.form.get("vat_enabled") == "on"
    subtotal = round(unit_price * quantity, 2)
    vat_amount = round(subtotal * 0.12, 2) if vat_enabled else 0.0
    total_amount = round(subtotal + vat_amount + others_amount, 2)
    balance_amount = round(max(total_amount - downpayment_amount, 0.0), 2)

    existing_same_no = SalesInvoice.query.filter(
        db.func.lower(SalesInvoice.invoice_number) == invoice_number.lower()
    ).first()
    if existing_same_no and existing_same_no.id != inv_id:
        flash(f"Invoice number {invoice_number} already exists. Please use a unique number.", "error")
        return redirect(url_for("admin_invoices", edit=inv_id) if inv_id else url_for("admin_invoices"))

    inv = db.session.get(SalesInvoice, inv_id) if inv_id else SalesInvoice()
    if inv is None:
        inv = SalesInvoice()

    today_str = datetime.now(BUSINESS_TIMEZONE).strftime("%Y-%m-%d")
    inv.invoice_number = invoice_number
    inv.invoice_date = (request.form.get("invoice_date") or today_str).strip()[:20]
    inv.due_date = (request.form.get("due_date") or inv.invoice_date).strip()[:20]
    inv.client_name = client_name
    inv.client_phone = (request.form.get("client_phone") or "").strip()[:80] or None
    inv.client_email = (request.form.get("client_email") or "").strip()[:120] or None
    inv.client_address = (request.form.get("client_address") or "").strip()[:300] or None
    inv.payment_acct_number = (request.form.get("payment_acct_number") or "").strip()[:80] or None
    inv.payment_acct_name = (request.form.get("payment_acct_name") or "").strip()[:120] or None
    inv.payment_bank_branch = (request.form.get("payment_bank_branch") or "").strip()[:150] or None
    inv.downpayment_method = (request.form.get("downpayment_method") or "").strip()[:80] or None
    inv.balance_method = (request.form.get("balance_method") or "").strip()[:80] or None
    inv.service_title = (request.form.get("service_title") or "VAN SERVICE").strip()[:150]
    inv.trip_dates = (request.form.get("trip_dates") or "").strip()[:150] or None
    inv.trip_route = (request.form.get("trip_route") or "").strip()[:200] or None
    inv.trip_duration = (request.form.get("trip_duration") or "").strip()[:100] or None
    inv.inclusions = (request.form.get("inclusions") or "").strip() or None
    inv.exclusions = (request.form.get("exclusions") or "").strip() or None
    inv.unit_price = unit_price
    inv.quantity = quantity
    inv.subtotal = subtotal
    inv.vat_enabled = vat_enabled
    inv.vat_amount = vat_amount
    inv.others_amount = others_amount
    inv.total_amount = total_amount
    inv.downpayment_amount = downpayment_amount
    inv.balance_amount = balance_amount
    inv.terms = (request.form.get("terms") or "").strip() or None
    inv.signatory_name = (request.form.get("signatory_name") or "MAE ASIATICO").strip()[:120]
    inv.signatory_title = (request.form.get("signatory_title") or "MANAGER").strip()[:80]
    inv.company_tin = (request.form.get("company_tin") or "").strip()[:80] or None
    inv.status = (request.form.get("status") or inv.status or "Unpaid").strip()[:30]
    if not inv.id:
        inv.created_by = session.get("admin_username", "admin")
        inv.created_at = datetime.now(BUSINESS_TIMEZONE).strftime("%Y-%m-%d %I:%M %p")
        db.session.add(inv)
    db.session.commit()
    flash(f"Saved Sales Invoice {inv.invoice_number} for {inv.client_name}.", "success")
    return redirect(url_for("admin_view_invoice", invoice_id=inv.id))


@app.route("/admin/invoices/<int:invoice_id>")
def admin_view_invoice(invoice_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    inv = db.session.get(SalesInvoice, invoice_id)
    if inv is None:
        flash("Sales Invoice not found.", "error")
        return redirect(url_for("admin_invoices"))
    inclusions_list = [ln.strip() for ln in (inv.inclusions or "").splitlines() if ln.strip()]
    exclusions_list = [ln.strip() for ln in (inv.exclusions or "").splitlines() if ln.strip()]

    # Split "VAN SERVICE (Van 1, Van 2, ...)" into clean title + vertical van list
    service_heading = (inv.service_title or "VAN SERVICE").strip()
    service_vans = []
    m_vans = re.match(r"^(.*?)\s*\(([^()]+)\)\s*$", service_heading)
    if m_vans:
        head_part = m_vans.group(1).strip()
        inner_part = m_vans.group(2).strip()
        parts = [p.strip() for p in inner_part.split(",") if p.strip()]
        if parts:
            service_heading = head_part or "VAN SERVICE"
            service_vans = parts

    return render_template(
        "admin_invoice_print.html",
        inv=inv,
        service_heading=service_heading,
        service_vans=service_vans,
        invoice_date_display=_format_invoice_date_display(inv.invoice_date),
        due_date_display=_format_invoice_date_display(inv.due_date),
        inclusions_list=inclusions_list,
        exclusions_list=exclusions_list,
        current_role=session.get("admin_role", "Admin"),
    )


@app.route("/admin/invoices/<int:invoice_id>/status", methods=["POST"])
def admin_update_invoice_status(invoice_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    inv = db.session.get(SalesInvoice, invoice_id)
    if inv is None:
        flash("Sales Invoice not found.", "error")
        return redirect(url_for("admin_invoices"))
    new_status = (request.form.get("status") or "Paid").strip()
    if new_status not in ("Unpaid", "Paid", "Cancelled"):
        new_status = "Unpaid"
    inv.status = new_status
    db.session.commit()
    flash(f"Invoice {inv.invoice_number} marked as {new_status}.", "success")
    return redirect(request.referrer or url_for("admin_invoices"))


@app.route("/admin/invoices/<int:invoice_id>/delete", methods=["POST"])
def admin_delete_invoice(invoice_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin_login"))
    inv = db.session.get(SalesInvoice, invoice_id)
    if inv is not None:
        num = inv.invoice_number
        db.session.delete(inv)
        db.session.commit()
        flash(f"Deleted Sales Invoice {num}.", "success")
    return redirect(url_for("admin_invoices"))


@app.route("/admin/logout")
def admin_logout():
    session.pop("logged_in", None)
    session.pop("admin_user_id", None)
    session.pop("admin_username", None)
    session.pop("admin_role", None)
    session.pop("portal_only", None)
    session.pop("portal_user_id", None)
    session.pop("office_db_signed_out", None)
    return redirect(url_for("admin_login"))


@app.route("/health")
def health():
    """Simple health-check endpoint for the hosting platform."""
    return "ok", 200


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, debug=False)
# Live build: 2026-12-18-staff-member-signin-v1
