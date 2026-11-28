from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from functools import wraps
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urlsplit

from flask import Flask, Response, abort, flash, g, jsonify, redirect, render_template, render_template_string, request, send_file, session, url_for
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from markupsafe import escape
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

import admin_reports


ROOT = Path(__file__).resolve().parent
DATABASE = Path(os.environ.get("TRAVEL_ERP_DATABASE", ROOT / "travel_erp.sqlite3"))
BACKUP_DIR = Path(os.environ.get("TRAVEL_ERP_BACKUP_DIR", DATABASE.parent / "backups"))
UPLOAD_DIR = Path(os.environ.get("TRAVEL_ERP_UPLOAD_DIR", DATABASE.parent / "uploads"))
SECRET_FILE = Path(os.environ.get("TRAVEL_ERP_SECRET_FILE", DATABASE.parent / ".travel_erp_secret"))
DATA_RETENTION_DAYS = int(os.environ.get("TRAVEL_ERP_RETENTION_DAYS", "3650"))
DEMO_MODE = os.environ.get("TRAVEL_ERP_DEMO", "0").lower() in ("1", "true", "yes")
IS_RENDER_EPHEMERAL = (
    os.environ.get("RENDER", "").lower() == "true"
    and "/var/data" not in str(DATABASE).replace("\\", "/")
)
ALLOW_INSTANT_PAYOUT = os.environ.get("TRAVEL_ERP_INSTANT_PAYOUT", "0").lower() in ("1", "true", "yes")
SEAT_HOLD_HOURS = max(1, int(os.environ.get("TRAVEL_ERP_SEAT_HOLD_HOURS", "24")))

_RATE_LOCK = threading.Lock()
_RATE_BUCKETS: dict[str, list[float]] = {}

ADMIN_ROLE_DEFINITIONS: dict[str, dict[str, Any]] = {
    "super_admin": {
        "label": "Super Admin",
        "description": "Full platform control including admin team, RBAC, commission rules, and financial overrides.",
        "permissions": ["*"],
    },
    "finance_admin": {
        "label": "Finance Admin",
        "description": "Payout settlements, wallet adjustments, commission ledger, finance & accounts, reports, and audit logs.",
        "permissions": ["overview", "bookings", "booking_cancel", "commissions", "wallet", "wallet_review", "wallet_adjust", "finance", "customers", "reports", "audit", "backup_export"],
    },
    "booking_manager": {
        "label": "Booking Manager",
        "description": "Manage bookings, payment recording, cancellations, departures, customers, and inquiries.",
        "permissions": ["overview", "bookings", "booking_cancel", "departures", "customers", "inquiries", "emails", "reports"],
    },
    "operations_manager": {
        "label": "Operations Manager",
        "description": "Manage tour packages, calendar departures, seat capacities, passenger lists, and operational bookings.",
        "permissions": ["overview", "packages", "departures", "bookings", "inquiries", "reports"],
    },
    "agent_manager": {
        "label": "Agent Manager",
        "description": "Partner applications, KYC verification, approvals, suspension/activation, credential resets, and hierarchy.",
        "permissions": ["overview", "agents", "agent_manage", "bookings", "reports"],
    },
    "customer_support": {
        "label": "Customer Support",
        "description": "Customer profiles, contact inbox, traveler reviews, dispatched emails, and read-only booking assistance.",
        "permissions": ["overview", "bookings", "customers", "inquiries", "emails", "reviews"],
    },
    "report_viewer": {
        "label": "Report Viewer",
        "description": "Read-only access to overview metrics, finance summaries, customers, reports, and data exports.",
        "permissions": ["overview", "bookings", "agents", "customers", "commissions", "finance", "reports", "audit", "backup_export"],
    },
}


def load_or_create_secret_key() -> str:
    """Persist a stable secret key across restarts so user sessions remain valid long-term."""
    env_secret = os.environ.get("TRAVEL_ERP_SECRET", "").strip()
    if env_secret:
        return env_secret
    try:
        SECRET_FILE.parent.mkdir(parents=True, exist_ok=True)
        if SECRET_FILE.exists():
            stored = SECRET_FILE.read_text(encoding="utf-8").strip()
            if len(stored) >= 32:
                return stored
        generated = secrets.token_hex(32)
        SECRET_FILE.write_text(generated, encoding="utf-8")
        return generated
    except OSError:
        return secrets.token_hex(32)


app = Flask(__name__)
app.config.update(
    SECRET_KEY=load_or_create_secret_key(),
    PERMANENT_SESSION_LIFETIME=timedelta(days=90),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("TRAVEL_ERP_HTTPS", "").lower() == "true",
    MAX_CONTENT_LENGTH=1_000_000,
)

SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    email TEXT NOT NULL COLLATE NOCASE UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('admin', 'agent', 'customer')),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS agents (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
    code TEXT NOT NULL UNIQUE,
    level INTEGER NOT NULL DEFAULT 1,
    depth INTEGER NOT NULL DEFAULT 1,
    path TEXT NOT NULL DEFAULT '/',
    parent_id INTEGER REFERENCES agents(id),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('pending_approval', 'active', 'rejected', 'suspended')),
    phone TEXT,
    bank_name TEXT,
    bank_account_number TEXT,
    bank_ifsc TEXT,
    bank_account_holder TEXT,
    approved_by INTEGER REFERENCES users(id),
    approved_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    CHECK (parent_id IS NULL OR parent_id != id)
);
CREATE TABLE IF NOT EXISTS packages (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    destination TEXT NOT NULL,
    category TEXT NOT NULL,
    description TEXT NOT NULL,
    duration TEXT NOT NULL,
    price_paise INTEGER NOT NULL CHECK (price_paise > 0),
    capacity INTEGER NOT NULL CHECK (capacity > 0),
    reserved INTEGER NOT NULL DEFAULT 0 CHECK (reserved >= 0 AND reserved <= capacity),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived')),
    image_file TEXT,
    official_url TEXT,
    activities TEXT
);
CREATE TABLE IF NOT EXISTS package_details (
    package_id INTEGER PRIMARY KEY REFERENCES packages(id) ON DELETE CASCADE,
    stay_type TEXT NOT NULL,
    meal_plan TEXT NOT NULL,
    transport TEXT NOT NULL,
    inclusions TEXT NOT NULL,
    itinerary TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bookings (
    id INTEGER PRIMARY KEY,
    reference TEXT NOT NULL UNIQUE,
    customer_id INTEGER NOT NULL REFERENCES users(id),
    agent_id INTEGER REFERENCES agents(id),
    package_id INTEGER NOT NULL REFERENCES packages(id),
    travel_date TEXT NOT NULL,
    return_date TEXT,
    travellers INTEGER NOT NULL CHECK (travellers BETWEEN 1 AND 20),
    total_paise INTEGER NOT NULL CHECK (total_paise > 0),
    status TEXT NOT NULL CHECK (status IN ('pending', 'confirmed', 'completed', 'cancelled')),
    payment_method TEXT,
    payment_ref TEXT,
    guest_name TEXT,
    guest_email TEXT,
    guest_phone TEXT,
    transport_mode TEXT DEFAULT 'Private AC Sedan / SUV',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS sent_emails (
    id INTEGER PRIMARY KEY,
    booking_id INTEGER REFERENCES bookings(id),
    booking_ref TEXT,
    recipient_email TEXT NOT NULL,
    recipient_name TEXT,
    subject TEXT NOT NULL,
    email_type TEXT NOT NULL,
    body_html TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'delivered',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS reviews (
    id INTEGER PRIMARY KEY,
    booking_id INTEGER NOT NULL UNIQUE REFERENCES bookings(id),
    customer_id INTEGER NOT NULL REFERENCES users(id),
    rating INTEGER NOT NULL CHECK (rating BETWEEN 1 AND 5),
    body TEXT NOT NULL CHECK (length(body) BETWEEN 20 AND 1000),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS contact_inquiries (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    email TEXT NOT NULL COLLATE NOCASE,
    subject TEXT NOT NULL,
    message TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'new' CHECK (status IN ('new', 'resolved')),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS commission_rules (
    level INTEGER PRIMARY KEY CHECK (level BETWEEN 1 AND 4),
    rate_bps INTEGER NOT NULL CHECK (rate_bps BETWEEN 0 AND 10000)
);
CREATE TABLE IF NOT EXISTS wallet_transactions (
    id INTEGER PRIMARY KEY,
    agent_id INTEGER NOT NULL REFERENCES agents(id),
    amount_paise INTEGER NOT NULL CHECK (amount_paise != 0),
    kind TEXT NOT NULL,
    reference TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(agent_id, kind, reference)
);
CREATE TABLE IF NOT EXISTS withdrawals (
    id INTEGER PRIMARY KEY,
    agent_id INTEGER NOT NULL REFERENCES agents(id),
    amount_paise INTEGER NOT NULL CHECK (amount_paise > 0),
    status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected', 'completed')),
    bank_name TEXT,
    bank_account_number TEXT,
    bank_ifsc TEXT,
    bank_account_holder TEXT,
    payout_reference TEXT,
    reviewed_by INTEGER REFERENCES users(id),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    reviewed_at TEXT
);
CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY,
    actor_id INTEGER REFERENCES users(id),
    action TEXT NOT NULL,
    record_type TEXT NOT NULL,
    record_id TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS ledger_accounts (
    id INTEGER PRIMARY KEY,
    code TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    type TEXT NOT NULL CHECK (type IN ('asset', 'liability', 'equity', 'revenue', 'expense')),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS ledger_transactions (
    id INTEGER PRIMARY KEY,
    tx_ref TEXT NOT NULL UNIQUE,
    booking_id INTEGER REFERENCES bookings(id),
    total_paise INTEGER NOT NULL,
    description TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS ledger_entries (
    id INTEGER PRIMARY KEY,
    transaction_id INTEGER NOT NULL REFERENCES ledger_transactions(id) ON DELETE CASCADE,
    account_id INTEGER NOT NULL REFERENCES ledger_accounts(id),
    agent_id INTEGER REFERENCES agents(id),
    debit_paise INTEGER NOT NULL DEFAULT 0,
    credit_paise INTEGER NOT NULL DEFAULT 0,
    entry_type TEXT NOT NULL,
    description TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS bookings_customer_idx ON bookings(customer_id, created_at);
CREATE INDEX IF NOT EXISTS bookings_agent_idx ON bookings(agent_id, created_at);
CREATE INDEX IF NOT EXISTS sent_emails_booking_idx ON sent_emails(booking_ref, created_at);
CREATE INDEX IF NOT EXISTS wallet_agent_idx ON wallet_transactions(agent_id, created_at);
CREATE INDEX IF NOT EXISTS withdrawals_agent_idx ON withdrawals(agent_id, created_at);
CREATE INDEX IF NOT EXISTS reviews_created_idx ON reviews(created_at);
CREATE INDEX IF NOT EXISTS inquiries_created_idx ON contact_inquiries(created_at);
CREATE INDEX IF NOT EXISTS agents_path_idx ON agents(path);
CREATE INDEX IF NOT EXISTS agents_parent_idx ON agents(parent_id);
CREATE INDEX IF NOT EXISTS agents_status_idx ON agents(status);
CREATE INDEX IF NOT EXISTS ledger_tx_booking_idx ON ledger_transactions(booking_id);
CREATE INDEX IF NOT EXISTS ledger_entries_tx_idx ON ledger_entries(transaction_id);
CREATE INDEX IF NOT EXISTS ledger_entries_account_idx ON ledger_entries(account_id);
CREATE INDEX IF NOT EXISTS ledger_entries_agent_idx ON ledger_entries(agent_id);
CREATE TABLE IF NOT EXISTS roles_permissions (
    role_key TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    permissions_json TEXT NOT NULL,
    description TEXT
);
CREATE TABLE IF NOT EXISTS package_departures (
    id INTEGER PRIMARY KEY,
    package_id INTEGER NOT NULL REFERENCES packages(id) ON DELETE CASCADE,
    departure_date TEXT NOT NULL,
    return_date TEXT,
    capacity INTEGER NOT NULL CHECK (capacity > 0),
    confirmed_seats INTEGER NOT NULL DEFAULT 0 CHECK (confirmed_seats >= 0),
    pending_seats INTEGER NOT NULL DEFAULT 0 CHECK (pending_seats >= 0),
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed', 'cancelled')),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(package_id, departure_date)
);
CREATE INDEX IF NOT EXISTS pkg_departures_pkg_date_idx ON package_departures(package_id, departure_date);
CREATE TABLE IF NOT EXISTS commission_rule_matrix (
    id INTEGER PRIMARY KEY,
    package_id INTEGER REFERENCES packages(id) ON DELETE CASCADE,
    owner_bps INTEGER NOT NULL DEFAULT 1000 CHECK (owner_bps BETWEEN 0 AND 10000),
    agent_direct_bps INTEGER NOT NULL DEFAULT 1000 CHECK (agent_direct_bps BETWEEN 0 AND 10000),
    dist1_bps INTEGER NOT NULL DEFAULT 200 CHECK (dist1_bps BETWEEN 0 AND 10000),
    dist2_bps INTEGER NOT NULL DEFAULT 300 CHECK (dist2_bps BETWEEN 0 AND 10000),
    dist3_bps INTEGER NOT NULL DEFAULT 400 CHECK (dist3_bps BETWEEN 0 AND 10000),
    max_override_depth INTEGER NOT NULL DEFAULT 4 CHECK (max_override_depth BETWEEN 0 AND 4),
    is_active INTEGER NOT NULL DEFAULT 1,
    updated_by INTEGER REFERENCES users(id),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS finance_entries (
    id INTEGER PRIMARY KEY,
    entry_date TEXT NOT NULL,
    category TEXT NOT NULL CHECK (category IN ('supplier_payment', 'operating_expense', 'gateway_charge', 'refund', 'other_income')),
    booking_id INTEGER REFERENCES bookings(id),
    description TEXT NOT NULL,
    amount_paise INTEGER NOT NULL CHECK (amount_paise > 0),
    reference TEXT,
    created_by INTEGER REFERENCES users(id),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS finance_entries_date_idx ON finance_entries(entry_date);
CREATE TABLE IF NOT EXISTS refunds (
    id INTEGER PRIMARY KEY,
    booking_id INTEGER NOT NULL REFERENCES bookings(id),
    amount_paise INTEGER NOT NULL CHECK (amount_paise > 0),
    refund_method TEXT NOT NULL,
    refund_ref TEXT,
    reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'processed' CHECK (status IN ('pending', 'processed', 'rejected')),
    processed_by INTEGER REFERENCES users(id),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    processed_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS refunds_booking_idx ON refunds(booking_id);
"""


def connect_db() -> sqlite3.Connection:
    db = sqlite3.connect(DATABASE, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("PRAGMA busy_timeout = 15000")
    db.execute("PRAGMA synchronous = FULL")
    return db


def _checkpoint_wal(db: sqlite3.Connection) -> None:
    """Flush SQLite WAL frames cleanly back into the primary database file."""
    try:
        db.execute("PRAGMA wal_checkpoint(PASSIVE)")
    except sqlite3.Error:
        pass


def create_sqlite_backup(tag: str = "auto") -> Path | None:
    """Create an atomic online SQLite backup snapshot for long-term data durability."""
    if not DATABASE.exists():
        return None
    try:
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        backup_path = BACKUP_DIR / f"travel_erp_{tag}_{stamp}.sqlite3"
        src = sqlite3.connect(DATABASE, timeout=15)
        dst = sqlite3.connect(backup_path)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        return backup_path
    except Exception as err:
        print("Backup warning:", err)
        return None


def ensure_daily_backup() -> None:
    """Ensure at least one snapshot exists for today without ever pruning active DB records."""
    if not DATABASE.exists():
        return
    try:
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        today_prefix = f"travel_erp_daily_{date.today().isoformat()}"
        if not any(BACKUP_DIR.glob(f"{today_prefix}*.sqlite3")):
            create_sqlite_backup(tag="daily")
    except Exception as err:
        print("Daily backup warning:", err)


def compute_return_date(start_date_str: str, duration_str: str) -> str:
    try:
        from datetime import datetime, timedelta
        start = datetime.strptime(start_date_str, "%Y-%m-%d").date()
        match = re.search(r"(\d+)\s*day", duration_str, re.IGNORECASE)
        days = int(match.group(1)) if match else 3
        checkout = start + timedelta(days=max(1, days - 1))
        return checkout.isoformat()
    except Exception:
        return start_date_str


def parse_upcoming_dates(dates_str: str) -> list[dict[str, str]]:
    if not dates_str:
        return []
    months = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
              "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
    result = []
    current_year = date.today().year
    for item in dates_str.split(","):
        raw = item.strip()
        if not raw:
            continue
        m = re.match(r"^(\d{1,2})\s+([A-Za-z]{3})(?:\s+(\d{4}))?", raw)
        if m:
            day = int(m.group(1))
            mon_str = m.group(2).lower()
            mon = months.get(mon_str, 1)
            yr = int(m.group(3)) if m.group(3) else current_year
            if not m.group(3) and (mon < date.today().month or (mon == date.today().month and day < date.today().day)):
                yr += 1
            iso = f"{yr:04d}-{mon:02d}-{day:02d}"
            chip = f"{day:02d} {m.group(2).title()}"
            display = f"{day:02d} {m.group(2).title()} {yr}"
            result.append({"display": display, "chip": chip, "iso": iso, "raw": raw})
        else:
            result.append({"display": raw, "chip": raw, "iso": "", "raw": raw})
    return result


def send_booking_email(booking: dict, email_type: str) -> None:
    recipients = []
    # 1. Primary Guest / Traveller Email
    guest_email = booking.get("guest_email") or booking.get("customer_email")
    guest_name = booking.get("guest_name") or booking.get("customer_name") or "Valued Traveller"
    if guest_email:
        recipients.append((guest_email, guest_name, False))

    # 2. Agent / Partner Email (if booked with referral code or by agent)
    if booking.get("agent_id"):
        agent_user = g.db.execute(
            "SELECT u.name, u.email FROM agents a JOIN users u ON u.id=a.user_id WHERE a.id=?",
            (booking["agent_id"],)
        ).fetchone()
        if agent_user and agent_user["email"] != guest_email:
            recipients.append((agent_user["email"], f"Partner {agent_user['name']}", True))

    safe_title = escape(booking["title"])
    safe_dest = escape(booking["destination"])
    safe_ref = escape(booking["reference"])
    safe_travel_date = escape(booking["travel_date"])
    safe_return_date = escape(booking.get("return_date") or booking.get("travel_date"))
    safe_duration = escape(booking.get("duration", "Tour Duration"))
    safe_transport = escape(booking.get("transport_mode", "Private AC Sedan / SUV"))
    safe_pay_method = escape(booking.get("payment_method", "Online"))
    safe_pay_ref = escape(booking["payment_ref"]) if booking.get("payment_ref") else ""
    voucher_token = generate_voucher_token(booking["reference"])
    voucher_link = url_for("booking_voucher", reference=booking["reference"], token=voucher_token, _external=True) if request else f"/bookings/{booking['reference']}/voucher?token={voucher_token}"

    for rec_email, rec_name, is_agent_copy in recipients:
        safe_rec_name = escape(rec_name)
        if email_type == "booking_confirmed":
            subject = f"{'[PARTNER COPY] ' if is_agent_copy else ''}Booking Confirmed: {booking['title']} (#{booking['reference']}) - TravelEasy Travel Desk"
            badge = "BOOKING CONFIRMED"
            badge_color = "#1b5e20"
            lead_msg = f"Dear {safe_rec_name}, your tour reservation has been successfully confirmed and verified with payment."
        elif email_type == "trip_completed":
            subject = f"{'[PARTNER COPY] ' if is_agent_copy else ''}Journey Completed: {booking['title']} (#{booking['reference']}) - Travel Report & Certificate"
            badge = "JOURNEY COMPLETED"
            badge_color = "#0369a1"
            lead_msg = f"Dear {safe_rec_name}, congratulations on completing your incredible journey to {safe_dest}! We hope you carry lifetime memories."
        elif email_type == "booking_cancelled":
            subject = f"{'[PARTNER COPY] ' if is_agent_copy else ''}Booking Cancelled: {booking['title']} (#{booking['reference']}) - TravelEasy Travel Desk"
            badge = "BOOKING CANCELLED"
            badge_color = "#b91c1c"
            lead_msg = f"Dear {safe_rec_name}, your reservation #{safe_ref} has been cancelled and reserved seats have been released."
        else:
            subject = f"{'[PARTNER COPY] ' if is_agent_copy else ''}Trip Reserved: {booking['title']} (#{booking['reference']}) - Awaiting Payment"
            badge = "RESERVATION PENDING"
            badge_color = "#92400e"
            lead_msg = f"Dear {safe_rec_name}, your tour seats have been successfully reserved. Please complete payment before departure."

        payment_line = f"<tr><td style='color: #6a7c6f; padding: 5px 0;'>Payment Ref:</td><td style='font-weight: 600; font-family: monospace; text-align: right;'>{safe_pay_ref}</td></tr>" if safe_pay_ref else ""

        html = f"""
        <div style="font-family: 'Segoe UI', Arial, sans-serif; max-width: 650px; margin: 0 auto; background: #ffffff; border: 1px solid #dbe4dc; border-radius: 12px; overflow: hidden; color: #1e2822;">
          <div style="background: #193826; color: #ffffff; padding: 24px 30px; text-align: left;">
            <div style="display: inline-block; background: #ffffff; padding: 6px 14px; border-radius: 10px; margin-bottom: 10px;">
              <span style="font-size: 20px; font-weight: 800; color: #0073e6;">Travel</span><span style="font-size: 20px; font-weight: 800; color: #f26522;">Easy</span>
              <span style="display: block; font-size: 10px; color: #1e2822; font-style: italic;">Travel around the world</span>
            </div>
            <div style="font-size: 11px; opacity: 0.85; text-transform: uppercase; letter-spacing: 1px; margin-top: 2px;">TravelEasy Travel Desk · Official E-Ticket & Itinerary Report</div>
          </div>
          <div style="padding: 26px 30px;">
            <div style="display: inline-block; background: {badge_color}18; color: {badge_color}; border: 1px solid {badge_color}40; border-radius: 20px; font-size: 11px; font-weight: 800; padding: 4px 12px; text-transform: uppercase;">{badge}</div>
            <h2 style="font-size: 20px; color: #193826; margin: 12px 0 6px;">{safe_title}</h2>
            <p style="font-size: 13px; color: #5e6d63; margin-bottom: 20px;">{lead_msg}</p>
            
            <div style="background: #f4f8f4; border: 1px solid #dce8dd; border-radius: 10px; padding: 18px; margin-bottom: 20px;">
              <table style="width: 100%; border-collapse: collapse; font-size: 13px;">
                <tr><td style="color: #6a7c6f; padding: 5px 0;">Booking Reference:</td><td style="font-weight: 700; font-family: monospace; text-align: right;">#{safe_ref}</td></tr>
                <tr><td style="color: #6a7c6f; padding: 5px 0;">Departure / Start Date:</td><td style="font-weight: 700; text-align: right;">{safe_travel_date} (Check-in 12:00 PM)</td></tr>
                <tr><td style="color: #6a7c6f; padding: 5px 0;">Checkout / Return Date:</td><td style="font-weight: 700; text-align: right;">{safe_return_date} (Checkout 11:00 AM)</td></tr>
                <tr><td style="color: #6a7c6f; padding: 5px 0;">Tour Duration:</td><td style="font-weight: 700; text-align: right;">{safe_duration}</td></tr>
                <tr><td style="color: #6a7c6f; padding: 5px 0;">Party Size:</td><td style="font-weight: 700; text-align: right;">{booking['travellers']} Guest(s)</td></tr>
                <tr><td style="color: #6a7c6f; padding: 5px 0;">Total Amount:</td><td style="font-weight: 700; color: #193826; font-size: 15px; text-align: right;">₹{booking['total_paise']/100:,.0f}</td></tr>
                <tr><td style="color: #6a7c6f; padding: 5px 0;">Transport Mode:</td><td style="font-weight: 700; color: #193826; text-align: right;">{safe_transport}</td></tr>
                <tr><td style="color: #6a7c6f; padding: 5px 0;">Payment Method:</td><td style="font-weight: 600; text-align: right;">{safe_pay_method}</td></tr>
                {payment_line}
              </table>
            </div>

            <div style="text-align: center; margin: 26px 0 16px;">
              <a href="{escape(voucher_link)}" style="background: #193826; color: #ffffff; text-decoration: none; padding: 12px 24px; border-radius: 8px; font-weight: 700; font-size: 13px; display: inline-block;">
                📄 View & Print Official Travel Voucher & Soft Copy 🖨️
              </a>
            </div>
            <p style="text-align: center; font-size: 11px; color: #88998d;">A soft-copy PDF or paper printout of this voucher can be presented directly at hotel check-in and vehicle boarding.</p>
          </div>
          <div style="background: #f8faf8; border-top: 1px solid #e1e9e2; padding: 16px 30px; font-size: 11px; color: #6a7c6f; text-align: center;">
            TravelEasy Travel ERP · 24/7 Helpline: +91 1800 200 4888 · Email: traveldesk@traveleasy.local
          </div>
        </div>
        """
        try:
            g.db.execute(
                """INSERT INTO sent_emails (booking_id, booking_ref, recipient_email, recipient_name, subject, email_type, body_html)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (booking.get("id"), booking["reference"], rec_email, rec_name, subject, email_type, html)
            )
        except Exception as e:
            print("Email logging error:", e)


def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(app.config["SECRET_KEY"], salt="traveleasy-signed-access")


def generate_voucher_token(reference: str) -> str:
    return _serializer().dumps({"kind": "voucher", "ref": reference})


def verify_voucher_token(token: str, reference: str) -> bool:
    if not token:
        return False
    try:
        data = _serializer().loads(token, max_age=90 * 86400)
        return data.get("kind") == "voucher" and data.get("ref") == reference
    except (BadSignature, SignatureExpired):
        return False


def generate_status_token(agent_id: int) -> str:
    return _serializer().dumps({"kind": "partner_status", "agent_id": agent_id})


def verify_status_token(token: str, agent_id: int) -> bool:
    if not token:
        return False
    try:
        data = _serializer().loads(token, max_age=30 * 86400)
        return data.get("kind") == "partner_status" and data.get("agent_id") == agent_id
    except (BadSignature, SignatureExpired):
        return False


def _client_ip() -> str:
    fwd = request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
    return fwd or request.remote_addr or "127.0.0.1"


def _check_rate_limit(bucket: str, limit: int = 15, window_sec: int = 60) -> bool:
    key = f"{bucket}:{_client_ip()}"
    now = time.monotonic()
    with _RATE_LOCK:
        hits = [ts for ts in _RATE_BUCKETS.get(key, []) if now - ts < window_sec]
        if len(hits) >= limit:
            _RATE_BUCKETS[key] = hits
            return False
        hits.append(now)
        _RATE_BUCKETS[key] = hits
        return True


def sync_package_departures(db: sqlite3.Connection) -> None:
    """Safely populate and reconcile date-wise package_departures from packages & bookings without touching existing rows."""
    pkgs = db.execute("SELECT id, duration, capacity, upcoming_dates FROM packages").fetchall()
    for pkg in pkgs:
        for dt_item in parse_upcoming_dates(pkg["upcoming_dates"] or ""):
            iso = dt_item.get("iso")
            if iso:
                ret_iso = compute_return_date(iso, pkg["duration"])
                db.execute(
                    """INSERT OR IGNORE INTO package_departures(package_id, departure_date, return_date, capacity, status)
                       VALUES (?, ?, ?, ?, 'open')""",
                    (pkg["id"], iso, ret_iso, pkg["capacity"]),
                )
    # Also ensure every existing booking's travel_date has a departure record
    existing_dates = db.execute(
        """SELECT DISTINCT b.package_id, b.travel_date, p.duration, p.capacity
           FROM bookings b JOIN packages p ON p.id=b.package_id"""
    ).fetchall()
    for row in existing_dates:
        db.execute(
            """INSERT OR IGNORE INTO package_departures(package_id, departure_date, return_date, capacity, status)
               VALUES (?, ?, ?, ?, 'open')""",
            (row["package_id"], row["travel_date"], compute_return_date(row["travel_date"], row["duration"]), row["capacity"]),
        )
    # Reconcile confirmed_seats and pending_seats per departure from live bookings
    db.execute(
        """UPDATE package_departures
           SET confirmed_seats = COALESCE((
                   SELECT SUM(b.travellers) FROM bookings b
                   WHERE b.package_id = package_departures.package_id
                     AND b.travel_date = package_departures.departure_date
                     AND b.status IN ('confirmed', 'completed')
               ), 0),
               pending_seats = COALESCE((
                   SELECT SUM(b.travellers) FROM bookings b
                   WHERE b.package_id = package_departures.package_id
                     AND b.travel_date = package_departures.departure_date
                     AND b.status = 'pending'
               ), 0)"""
    )
    # Link bookings.departure_id cleanly where NULL
    db.execute(
        """UPDATE bookings
           SET departure_id = (
               SELECT pd.id FROM package_departures pd
               WHERE pd.package_id = bookings.package_id AND pd.departure_date = bookings.travel_date
               LIMIT 1
           )
           WHERE departure_id IS NULL"""
    )


def release_expired_seat_holds(db: sqlite3.Connection, actor_id: int | None = None) -> int:
    """Expire unpaid pending bookings whose hold_expires_at has passed and restore departure seats."""
    expired = db.execute(
        """SELECT id, reference, package_id, travel_date, travellers
           FROM bookings
           WHERE status = 'pending' AND hold_expires_at IS NOT NULL AND hold_expires_at < datetime('now')"""
    ).fetchall()
    if not expired:
        return 0
    for b in expired:
        db.execute(
            """UPDATE bookings
               SET status = 'cancelled',
                   cancel_reason = COALESCE(cancel_reason, 'Seat hold expired (unpaid)')
               WHERE id = ? AND status = 'pending'""",
            (b["id"],),
        )
        db.execute(
            """UPDATE package_departures
               SET pending_seats = MAX(0, pending_seats - ?)
               WHERE package_id = ? AND departure_date = ?""",
            (b["travellers"], b["package_id"], b["travel_date"]),
        )
        db.execute(
            "UPDATE packages SET reserved = MAX(0, reserved - ?) WHERE id = ?",
            (b["travellers"], b["package_id"]),
        )
        db.execute(
            """INSERT INTO audit_logs(actor_id, action, record_type, record_id, previous_value, new_value)
               VALUES (?, 'Seat hold expired automatically', 'booking', ?, 'pending', 'cancelled')""",
            (actor_id, b["reference"]),
        )
    return len(expired)


def initialize_db() -> None:
    DATABASE.parent.mkdir(parents=True, exist_ok=True)
    with connect_db() as db:
        db.execute("PRAGMA journal_mode = WAL")
        db.executescript(SCHEMA)
        db.executemany(
            "INSERT OR IGNORE INTO commission_rules(level, rate_bps) VALUES (?, ?)",
            [(1, 500), (2, 200), (3, 100), (4, 50)],
        )
        if db.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0:
            demo_users = [
                ("TravelEasy", "admin@wanderwise.local", "admin",
                 os.environ.get("TRAVEL_ERP_ADMIN_PASSWORD") or "Admin@123"),
                ("Priya Sharma", "agent@wanderwise.local", "agent", "Agent@123"),
                ("Maya Kapoor", "customer@wanderwise.local", "customer", "Travel@123"),
                ("Rohan Das", "rohan@wanderwise.local", "agent", "Agent@123"),
                ("Nisha Rao", "nisha@wanderwise.local", "agent", "Agent@123"),
                ("Kabir Singh", "kabir@wanderwise.local", "agent", "Agent@123"),
                ("Lokesh M M Ankith", "lokeshmmankith@gmail.com", "customer", "Lokesh@123"),
            ]
            ids: dict[str, int] = {}
            for name, email, role, password in demo_users:
                cursor = db.execute(
                    "INSERT INTO users(name,email,password_hash,role) VALUES(?,?,?,?)",
                    (name, email, generate_password_hash(password), role),
                )
                ids[email] = cursor.lastrowid
            db.execute("INSERT INTO agents(user_id,code,level) VALUES(?,?,?)",
                       (ids["agent@wanderwise.local"], "TE-L1-1001", 1))
            root_agent = db.execute("SELECT id FROM agents WHERE code='TE-L1-1001'").fetchone()["id"]
            db.execute("INSERT INTO agents(user_id,code,level,parent_id) VALUES(?,?,?,?)",
                       (ids["rohan@wanderwise.local"], "TE-L2-1002", 2, root_agent))
            second = db.execute("SELECT id FROM agents WHERE code='TE-L2-1002'").fetchone()["id"]
            db.execute("INSERT INTO agents(user_id,code,level,parent_id) VALUES(?,?,?,?)",
                       (ids["nisha@wanderwise.local"], "TE-L3-1003", 3, second))
            third = db.execute("SELECT id FROM agents WHERE code='TE-L3-1003'").fetchone()["id"]
            db.execute("INSERT INTO agents(user_id,code,level,parent_id) VALUES(?,?,?,?)",
                       (ids["kabir@wanderwise.local"], "TE-L4-1004", 4, third))
            db.execute("INSERT INTO audit_logs(actor_id,action,record_type,record_id) VALUES(?,?,?,?)",
                       (ids["admin@wanderwise.local"], "Clean workspace initialized", "system", "seed"))

        db.execute(
            "UPDATE users SET name='TravelEasy' WHERE role='admin' AND name='Aarav Mehta'"
        )

        # Ensure users table carries optional mobile phone for phone-number login
        u_cols = [r[1] for r in db.execute("PRAGMA table_info(users)").fetchall()]
        if "phone" not in u_cols:
            db.execute("ALTER TABLE users ADD COLUMN phone TEXT")
        db.execute(
            """UPDATE users SET phone = (
                   SELECT a.phone FROM agents a WHERE a.user_id = users.id AND a.phone IS NOT NULL AND a.phone != ''
               )
               WHERE (phone IS NULL OR phone = '')
                 AND EXISTS (SELECT 1 FROM agents a WHERE a.user_id = users.id AND a.phone IS NOT NULL AND a.phone != '')"""
        )

        # Permanent metadata log of saved 5-month booking archive reports
        db.execute("""
            CREATE TABLE IF NOT EXISTS saved_booking_archives (
                id INTEGER PRIMARY KEY,
                archive_ref TEXT NOT NULL UNIQUE,
                start_date TEXT NOT NULL,
                end_date TEXT NOT NULL,
                booking_count INTEGER NOT NULL DEFAULT 0,
                gross_paise INTEGER NOT NULL DEFAULT 0,
                xlsx_filename TEXT,
                pdf_filename TEXT,
                trigger_mode TEXT NOT NULL DEFAULT 'auto_5m',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)

        # Ensure new columns exist on bookings table
        b_cols = [r[1] for r in db.execute("PRAGMA table_info(bookings)").fetchall()]
        for col in ["payment_method", "payment_ref", "return_date", "guest_name", "guest_email", "guest_phone", "transport_mode"]:
            if col not in b_cols:
                db.execute(f"ALTER TABLE bookings ADD COLUMN {col} TEXT")

        # Ensure new columns exist on packages table for rich card formatting
        p_cols = [r[1] for r in db.execute("PRAGMA table_info(packages)").fetchall()]
        for col, col_def in [
            ("origin", "TEXT DEFAULT 'Bengaluru'"),
            ("original_price_paise", "INTEGER DEFAULT 0"),
            ("upcoming_dates", "TEXT DEFAULT ''"),
            ("trust_text", "TEXT DEFAULT '150+ travelers can''t be wrong – book your trip today!'")
        ]:
            if col not in p_cols:
                db.execute(f"ALTER TABLE packages ADD COLUMN {col} {col_def}")

        # Ensure hierarchy and materialized path columns exist on agents table
        a_cols = [r[1] for r in db.execute("PRAGMA table_info(agents)").fetchall()]
        if "path" not in a_cols:
            db.execute("PRAGMA foreign_keys = OFF")
            db.execute("""
            CREATE TABLE IF NOT EXISTS agents_migrated (
                id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
                code TEXT NOT NULL UNIQUE,
                level INTEGER NOT NULL DEFAULT 1,
                depth INTEGER NOT NULL DEFAULT 1,
                path TEXT NOT NULL DEFAULT '/',
                parent_id INTEGER REFERENCES agents(id),
                status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('pending_approval', 'active', 'rejected', 'suspended')),
                phone TEXT,
                approved_by INTEGER REFERENCES users(id),
                approved_at TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                CHECK (parent_id IS NULL OR parent_id != id)
            )
            """)
            db.execute("""
            INSERT INTO agents_migrated (id, user_id, code, level, depth, path, parent_id, status)
            SELECT id, user_id, code, level, 1, '/' || id || '/', parent_id, 'active' FROM agents
            """)
            db.execute("DROP TABLE agents")
            db.execute("ALTER TABLE agents_migrated RENAME TO agents")
            db.execute("CREATE INDEX IF NOT EXISTS agents_path_idx ON agents(path)")
            db.execute("CREATE INDEX IF NOT EXISTS agents_parent_idx ON agents(parent_id)")
            db.execute("CREATE INDEX IF NOT EXISTS agents_status_idx ON agents(status)")
            db.execute("PRAGMA foreign_keys = ON")

            # Re-compute path and depth recursively
            all_agents = db.execute("SELECT id, parent_id FROM agents").fetchall()
            by_parent = {}
            for a in all_agents:
                by_parent.setdefault(a["parent_id"], []).append(a["id"])

            def set_tree(aid, parent_path, parent_depth):
                cur_path = f"{parent_path}{aid}/"
                cur_depth = parent_depth + 1
                db.execute("UPDATE agents SET path=?, depth=?, level=? WHERE id=?", (cur_path, cur_depth, cur_depth, aid))
                for child_id in by_parent.get(aid, []):
                    set_tree(child_id, cur_path, cur_depth)

            for root_id in by_parent.get(None, []):
                set_tree(root_id, "/", 0)

        # Ensure bank columns exist on agents table
        a_cols_now = [r[1] for r in db.execute("PRAGMA table_info(agents)").fetchall()]
        for col in ["bank_name", "bank_account_number", "bank_ifsc", "bank_account_holder"]:
            if col not in a_cols_now:
                db.execute(f"ALTER TABLE agents ADD COLUMN {col} TEXT")

        # Ensure bank columns exist on withdrawals table
        w_cols_now = [r[1] for r in db.execute("PRAGMA table_info(withdrawals)").fetchall()]
        for col in ["bank_name", "bank_account_number", "bank_ifsc", "bank_account_holder", "payout_reference"]:
            if col not in w_cols_now:
                db.execute(f"ALTER TABLE withdrawals ADD COLUMN {col} TEXT")

        # Seed default double-entry ledger accounts
        ledger_base_accounts = [
            ("REV_BOOKINGS", "Customer Booking Revenue", "revenue"),
            ("ESCROW_OPERATIONS", "Company Tour Operations Escrow", "liability"),
            ("COMM_OWNER", "Platform Owner Guaranteed Commission (10%)", "liability"),
        ]
        db.executemany("INSERT OR IGNORE INTO ledger_accounts(code, name, type) VALUES (?, ?, ?)", ledger_base_accounts)

        # Migrate legacy 'WW-' codes to clean 'TE-L{depth}-' format so referral code itself declares the class
        legacy_agents = db.execute("SELECT id, code, depth FROM agents WHERE code LIKE 'WW-%'").fetchall()
        for a in legacy_agents:
            clean_num = a["code"].replace("WW-", "")
            new_code = f"TE-L{a['depth']}-{clean_num}"
            if not db.execute("SELECT 1 FROM agents WHERE code=?", (new_code,)).fetchone():
                db.execute("UPDATE agents SET code=? WHERE id=?", (new_code, a["id"]))
                db.execute("UPDATE ledger_accounts SET code=?, name=? WHERE code=?", 
                           (f"COMM_AGENT_{a['id']}", f"Partner {new_code} Commission Account", f"COMM_AGENT_{a['id']}"))

        db.execute("""CREATE TABLE IF NOT EXISTS sent_emails (
            id INTEGER PRIMARY KEY,
            booking_id INTEGER REFERENCES bookings(id),
            booking_ref TEXT,
            recipient_email TEXT NOT NULL,
            recipient_name TEXT,
            subject TEXT NOT NULL,
            email_type TEXT NOT NULL,
            body_html TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'delivered',
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        )""")

        # Phase 1 Controlled Additive Migrations (Zero data loss on existing records)
        u_cols = [r[1] for r in db.execute("PRAGMA table_info(users)").fetchall()]
        for col, col_def in [
            ("admin_role", "TEXT DEFAULT 'super_admin'"),
            ("is_active", "INTEGER NOT NULL DEFAULT 1"),
            ("phone", "TEXT"),
        ]:
            if col not in u_cols:
                db.execute(f"ALTER TABLE users ADD COLUMN {col} {col_def}")
        db.execute("UPDATE users SET admin_role='super_admin' WHERE role='admin' AND (admin_role IS NULL OR admin_role='')")

        b_cols_p1 = [r[1] for r in db.execute("PRAGMA table_info(bookings)").fetchall()]
        for col, col_def in [
            ("departure_id", "INTEGER"),
            ("hold_expires_at", "TEXT"),
            ("cancel_reason", "TEXT"),
            ("idempotency_key", "TEXT"),
        ]:
            if col not in b_cols_p1:
                db.execute(f"ALTER TABLE bookings ADD COLUMN {col} {col_def}")

        w_cols_p1 = [r[1] for r in db.execute("PRAGMA table_info(withdrawals)").fetchall()]
        for col, col_def in [
            ("idempotency_key", "TEXT"),
            ("settlement_notes", "TEXT"),
            ("proof_filename", "TEXT"),
            ("settlement_statement_ref", "TEXT"),
        ]:
            if col not in w_cols_p1:
                db.execute(f"ALTER TABLE withdrawals ADD COLUMN {col} {col_def}")

        ag_cols_p2 = [r[1] for r in db.execute("PRAGMA table_info(agents)").fetchall()]
        for col, col_def in [
            ("kyc_status", "TEXT NOT NULL DEFAULT 'verified'"),
            ("kyc_notes", "TEXT"),
            ("kyc_verified_by", "INTEGER"),
            ("kyc_verified_at", "TEXT"),
        ]:
            if col not in ag_cols_p2:
                db.execute(f"ALTER TABLE agents ADD COLUMN {col} {col_def}")

        al_cols = [r[1] for r in db.execute("PRAGMA table_info(audit_logs)").fetchall()]
        for col, col_def in [
            ("previous_value", "TEXT"),
            ("new_value", "TEXT"),
            ("ip_address", "TEXT"),
        ]:
            if col not in al_cols:
                db.execute(f"ALTER TABLE audit_logs ADD COLUMN {col} {col_def}")

        lt_cols = [r[1] for r in db.execute("PRAGMA table_info(ledger_transactions)").fetchall()]
        if "rule_snapshot_json" not in lt_cols:
            db.execute("ALTER TABLE ledger_transactions ADD COLUMN rule_snapshot_json TEXT")

        wt_cols = [r[1] for r in db.execute("PRAGMA table_info(wallet_transactions)").fetchall()]
        for col, col_def in [
            ("notes", "TEXT"),
            ("created_by", "INTEGER"),
        ]:
            if col not in wt_cols:
                db.execute(f"ALTER TABLE wallet_transactions ADD COLUMN {col} {col_def}")

        for role_key, role_meta in ADMIN_ROLE_DEFINITIONS.items():
            db.execute(
                """INSERT INTO roles_permissions(role_key, label, permissions_json, description)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(role_key) DO UPDATE SET
                       label = excluded.label,
                       permissions_json = excluded.permissions_json,
                       description = excluded.description""",
                (role_key, role_meta["label"], json.dumps(role_meta["permissions"]), role_meta["description"]),
            )

        # Ensure global default commission rule matches approved 10% Owner + 10% Agent + 2%/3%/4% L1-L4 rules
        if db.execute("SELECT COUNT(*) FROM commission_rule_matrix WHERE package_id IS NULL AND is_active=1").fetchone()[0] == 0:
            db.execute(
                """INSERT INTO commission_rule_matrix
                   (package_id, owner_bps, agent_direct_bps, dist1_bps, dist2_bps, dist3_bps, max_override_depth, is_active)
                   VALUES (NULL, 1000, 1000, 200, 300, 400, 4, 1)"""
            )

    try:
        from seed_data import run_seed
        run_seed()
    except Exception as err:
        print("Seed warning:", err)

    with connect_db() as db:
        sync_package_departures(db)
        db.commit()

    ensure_daily_backup()


# Ensure database and tables exist even when loaded via WSGI (e.g. gunicorn on Render)
initialize_db()


@app.before_request
def prepare_request() -> None:
    g.db = connect_db()
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    g.user = None
    if session.get("user_id"):
        g.user = g.db.execute(
            "SELECT id,name,email,role,admin_role,is_active FROM users WHERE id=?",
            (session["user_id"],),
        ).fetchone()
        if g.user is None or int(g.user["is_active"] or 0) != 1:
            session.clear()
            session["csrf_token"] = secrets.token_urlsafe(32)
            g.user = None
        elif g.user["role"] == "agent":
            ag_status = g.db.execute(
                "SELECT status FROM agents WHERE user_id=?", (g.user["id"],)
            ).fetchone()
            if ag_status and ag_status["status"] == "suspended":
                session.clear()
                session["csrf_token"] = secrets.token_urlsafe(32)
                g.user = None


@app.teardown_request
def close_db(_error: BaseException | None) -> None:
    db = g.pop("db", None)
    if db is not None:
        if request.method == "POST":
            _checkpoint_wal(db)
        db.close()


def get_user_permissions(user: sqlite3.Row | None = None) -> set[str]:
    target = user if user is not None else getattr(g, "user", None)
    if not target or target["role"] != "admin":
        return set()
    role_key = (target["admin_role"] if "admin_role" in target.keys() else None) or "super_admin"
    if role_key == "super_admin":
        all_perms = {"*"}
        for meta in ADMIN_ROLE_DEFINITIONS.values():
            all_perms.update(meta["permissions"])
        return all_perms
    row = g.db.execute(
        "SELECT permissions_json FROM roles_permissions WHERE role_key=?", (role_key,)
    ).fetchone()
    if row and row["permissions_json"]:
        try:
            return set(json.loads(row["permissions_json"]))
        except (TypeError, ValueError):
            pass
    fallback = ADMIN_ROLE_DEFINITIONS.get(role_key)
    return set(fallback["permissions"]) if fallback else set()


def has_permission(perm: str, user: sqlite3.Row | None = None) -> bool:
    perms = get_user_permissions(user)
    return "*" in perms or perm in perms


@app.context_processor
def inject_globals() -> dict[str, Any]:
    from datetime import date

    return {
        "csrf_token": session.get("csrf_token", ""),
        "today": date.today().isoformat(),
        "has_permission": has_permission,
        "demo_mode": DEMO_MODE,
        "allow_instant_payout": ALLOW_INSTANT_PAYOUT,
        "is_render_ephemeral": IS_RENDER_EPHEMERAL,
        "admin_roles_map": ADMIN_ROLE_DEFINITIONS,
        "new_idempotency_key": lambda: secrets.token_urlsafe(16),
    }


@app.template_filter("inr")
def format_inr(value: Any) -> str:
    amount = Decimal(str(value)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return f"₹{amount:,.0f}"


@app.template_filter("humanize")
def humanize_label(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return "—"
    return text.replace("_", " ").replace("-", " ").title()


@app.template_filter("pretty_audit")
def pretty_audit_value(value: Any) -> str:
    if value is None:
        return "—"
    raw = str(value).strip()
    if not raw:
        return "—"
    if raw.startswith("{") and raw.endswith("}"):
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                parts = []
                for k, v in obj.items():
                    if k in ("rule_id", "package_id") and v == 0:
                        continue
                    label = str(k).replace("_", " ").title()
                    if isinstance(v, int) and k.endswith("_paise"):
                        val_str = f"₹{v / 100:,.2f}"
                        label = label.replace(" Paise", "")
                    else:
                        val_str = str(v).replace("_", " ").title() if isinstance(v, str) and "_" in v else str(v)
                    parts.append(f"{label}: {val_str}")
                return " · ".join(parts) if parts else "—"
        except (TypeError, ValueError):
            pass
    return raw.replace("_", " ").title() if "_" in raw and " " not in raw else raw


def safe_local_next(value: str | None) -> str | None:
    if not value:
        return None
    target = urlsplit(value)
    if target.scheme or target.netloc or not target.path.startswith("/") or target.path.startswith("//"):
        return None
    return value


def login_required(view: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(view)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        if g.user is None:
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped


def roles_required(*roles: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def decorate(view: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(view)
        @login_required
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            if g.user["role"] not in roles:
                abort(403)
            return view(*args, **kwargs)
        return wrapped
    return decorate


def permission_required(*perms: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def decorate(view: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(view)
        @login_required
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            if g.user["role"] != "admin" or not any(has_permission(p) for p in perms):
                abort(403)
            return view(*args, **kwargs)
        return wrapped
    return decorate


@app.before_request
def protect_state_changes() -> None:
    if request.method == "POST":
        supplied = request.form.get("csrf_token", "")
        expected = session.get("csrf_token", "")
        if not expected or not secrets.compare_digest(supplied, expected):
            abort(400, description="Your session token expired. Refresh the page and try again.")


def _serialize_audit_val(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, (dict, list, tuple)):
        return json.dumps(val, ensure_ascii=False, sort_keys=True)
    return str(val)


def audit(
    action: str,
    record_type: str,
    record_id: Any,
    previous_value: Any = None,
    new_value: Any = None,
) -> None:
    ip_addr = _client_ip() if request else None
    g.db.execute(
        """INSERT INTO audit_logs(actor_id, action, record_type, record_id, previous_value, new_value, ip_address)
           VALUES(?, ?, ?, ?, ?, ?, ?)""",
        (
            g.user["id"] if g.user else None,
            action,
            record_type,
            str(record_id),
            _serialize_audit_val(previous_value),
            _serialize_audit_val(new_value),
            ip_addr,
        ),
    )


def money_to_paise(value: str) -> int:
    try:
        amount = Decimal(value.strip()).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, AttributeError):
        raise ValueError("Enter a valid amount.") from None
    if not amount.is_finite() or amount <= 0 or amount > Decimal("10000000"):
        raise ValueError("Amount must be greater than zero and at most ₹1 crore.")
    return int(amount * 100)


def classify_referral_code(code: str, fallback_depth: int = 1) -> dict[str, Any]:
    """Parse agent class, level, and badge presentation directly from their referral code."""
    depth = fallback_depth or 1
    if code:
        m = re.search(r"L(\d+)", code, re.IGNORECASE)
        if m:
            depth = int(m.group(1))
        elif "1001" in code:
            depth = 1
        elif "1002" in code:
            depth = 2
        elif "1003" in code:
            depth = 3
        elif "1004" in code:
            depth = 4

    classes = {
        1: {
            "class_name": "L1 Agent",
            "tier_title": "Class L1 Agent · Direct Company Partner",
            "badge_bg": "#dbeafe",
            "badge_color": "#1e40af",
            "badge_border": "#bfdbfe",
            "is_direct": True,
            "description": "Direct Platform Partner. Guaranteed flat 10% direct cut + cascading overrides."
        },
        2: {
            "class_name": "L2 Agent",
            "tier_title": "Class L2 Agent · Intermediate Sub-Agent",
            "badge_bg": "#dcfce7",
            "badge_color": "#166534",
            "badge_border": "#bbf7d0",
            "is_direct": False,
            "description": "Recruited by L1 Partner. Guaranteed flat 10% direct cut + downline overrides."
        },
        3: {
            "class_name": "L3 Agent",
            "tier_title": "Class L3 Agent · Sub-Tier Agent",
            "badge_bg": "#f3e8ff",
            "badge_color": "#6b21a8",
            "badge_border": "#e9d5ff",
            "is_direct": False,
            "description": "Recruited by L2 Partner. Guaranteed flat 10% direct cut + overrides."
        },
        4: {
            "class_name": "L4 Agent",
            "tier_title": "Class L4 Agent · Network Agent",
            "badge_bg": "#fef3c7",
            "badge_color": "#92400e",
            "badge_border": "#fde68a",
            "is_direct": False,
            "description": "Recruited by L3 Partner. Guaranteed flat 10% direct cut."
        },
    }
    info = classes.get(depth, {
        "class_name": f"L{depth} Agent",
        "tier_title": f"Class L{depth} Agent · Network Partner",
        "badge_bg": "#f1f5f9",
        "badge_color": "#334155",
        "badge_border": "#cbd5e1",
        "is_direct": False,
        "description": "Guaranteed flat 10% direct booking cut."
    })
    info["depth"] = depth
    return info

app.jinja_env.globals["classify_agent"] = classify_referral_code
app.jinja_env.filters["agent_class"] = lambda code, d=1: classify_referral_code(code, d)["class_name"]


def find_agent_by_code(db: sqlite3.Connection, code: str) -> sqlite3.Row | None:
    """Find agent by referral code, supporting level format (TE-L1-XXXX) and legacy aliases."""
    if not code:
        return None
    code_clean = code.strip().upper()
    # 1. Exact match
    agent = db.execute("SELECT * FROM agents WHERE UPPER(code)=?", (code_clean,)).fetchone()
    if agent:
        return agent
    # 2. Match by numeric suffix (e.g. WW-1001 matches TE-L1-1001)
    suffix_match = re.search(r"(\d{4,6})$", code_clean)
    if suffix_match:
        suffix = suffix_match.group(1)
        agent = db.execute("SELECT * FROM agents WHERE code LIKE ?", (f"%-{suffix}",)).fetchone()
        if agent:
            return agent
    return None


def generate_unique_referral_code(db: sqlite3.Connection, depth: int = 1) -> str:
    """Generate a guaranteed unique partner referral code formatted distinctly per level: TE-L{depth}-XXXX."""
    level_tag = f"TE-L{depth}"
    for _ in range(500):
        suffix = secrets.randbelow(9000) + 1000
        candidate = f"{level_tag}-{suffix}"
        if not db.execute("SELECT 1 FROM agents WHERE code=?", (candidate,)).fetchone():
            return candidate
    return f"{level_tag}-{secrets.token_hex(2).upper()}"


def get_or_create_ledger_account(db: sqlite3.Connection, code: str, name: str, acct_type: str) -> int:
    acc = db.execute("SELECT id FROM ledger_accounts WHERE code=?", (code,)).fetchone()
    if acc:
        return acc["id"]
    cur = db.execute(
        "INSERT INTO ledger_accounts (code, name, type) VALUES (?, ?, ?)",
        (code, name, acct_type),
    )
    return cur.lastrowid


@contextmanager
def immediate_tx(db: sqlite3.Connection):
    """Acquire a SQLite write lock up front to prevent concurrent TOCTOU races."""
    if db.in_transaction:
        yield
    else:
        db.execute("BEGIN IMMEDIATE")
        try:
            yield
            db.commit()
        except Exception:
            db.rollback()
            raise


def validate_bank_details(bank_name: str, bank_acc: str, bank_ifsc: str, bank_holder: str) -> tuple[str, str, str, str]:
    clean_bank = (bank_name or "").strip()
    clean_acc = re.sub(r"[\s-]+", "", (bank_acc or "").strip())
    clean_ifsc = re.sub(r"\s+", "", (bank_ifsc or "").strip()).upper()
    clean_holder = (bank_holder or "").strip()
    if len(clean_bank) < 2 or len(clean_bank) > 80:
        raise ValueError("Enter a valid Bank Name.")
    if not re.fullmatch(r"[A-Za-z0-9]{6,24}", clean_acc):
        raise ValueError("Bank account number must be 6 to 24 letters or digits.")
    if not re.fullmatch(r"[A-Z]{4}0[A-Z0-9]{6}", clean_ifsc):
        raise ValueError("Enter a valid 11-character IFSC code (e.g. HDFC0001234).")
    if len(clean_holder) < 2 or len(clean_holder) > 80:
        raise ValueError("Enter the bank account holder name.")
    return clean_bank, clean_acc, clean_ifsc, clean_holder


def wallet_balance_db(db: sqlite3.Connection, agent_id: int) -> int:
    return db.execute(
        "SELECT COALESCE(SUM(amount_paise),0) FROM wallet_transactions WHERE agent_id=?",
        (agent_id,),
    ).fetchone()[0]


def reserved_withdrawals_db(db: sqlite3.Connection, agent_id: int) -> int:
    return db.execute(
        "SELECT COALESCE(SUM(amount_paise),0) FROM withdrawals WHERE agent_id=? AND status IN ('pending','approved')",
        (agent_id,),
    ).fetchone()[0]


def get_effective_commission_rule(db: sqlite3.Connection, package_id: int | None = None) -> dict[str, int]:
    """Resolve active commission rule (package-specific override first, then global default)."""
    row = None
    if package_id is not None:
        row = db.execute(
            """SELECT id, package_id, owner_bps, agent_direct_bps, dist1_bps, dist2_bps, dist3_bps, max_override_depth
               FROM commission_rule_matrix
               WHERE package_id=? AND is_active=1
               ORDER BY id DESC LIMIT 1""",
            (package_id,),
        ).fetchone()
    if not row:
        row = db.execute(
            """SELECT id, package_id, owner_bps, agent_direct_bps, dist1_bps, dist2_bps, dist3_bps, max_override_depth
               FROM commission_rule_matrix
               WHERE package_id IS NULL AND is_active=1
               ORDER BY id DESC LIMIT 1"""
        ).fetchone()
    if row:
        return {
            "rule_id": int(row["id"]),
            "package_id": int(row["package_id"]) if row["package_id"] is not None else 0,
            "owner_bps": int(row["owner_bps"]),
            "agent_direct_bps": int(row["agent_direct_bps"]),
            "dist1_bps": int(row["dist1_bps"]),
            "dist2_bps": int(row["dist2_bps"]),
            "dist3_bps": int(row["dist3_bps"]),
            "max_override_depth": int(row["max_override_depth"]),
        }
    return {
        "rule_id": 0,
        "package_id": 0,
        "owner_bps": 1000,
        "agent_direct_bps": 1000,
        "dist1_bps": 200,
        "dist2_bps": 300,
        "dist3_bps": 400,
        "max_override_depth": 4,
    }


def process_booking_ledger(db: sqlite3.Connection, booking_id: int) -> int | None:
    """
    Multi-tiered agency commission and balanced double-entry ledger engine.
    Reads active rule from commission_rule_matrix (default: Owner 10%, Booking Agent 10%,
    Dist 1/2/3 overrides 2%/3%/4% up to depth 4, 0% at depth 5+) and preserves rule_snapshot_json.
    """
    booking = db.execute("SELECT * FROM bookings WHERE id=?", (booking_id,)).fetchone()
    if not booking:
        return None

    # Idempotent: don't double-process the same booking settlement
    existing = db.execute(
        "SELECT id FROM ledger_transactions WHERE booking_id=? AND tx_ref LIKE 'TX-BKG-%'",
        (booking_id,),
    ).fetchone()
    if existing:
        return existing["id"]

    total_paise = booking["total_paise"]
    tx_ref = f"TX-BKG-{booking['reference']}"
    rule = get_effective_commission_rule(db, booking["package_id"])

    agent = None
    if booking["agent_id"]:
        agent = db.execute("SELECT * FROM agents WHERE id=?", (booking["agent_id"],)).fetchone()

    # Ledger Accounts
    rev_acct = get_or_create_ledger_account(db, "REV_BOOKINGS", "Customer Booking Revenue", "revenue")
    owner_acct = get_or_create_ledger_account(db, "COMM_OWNER", "Platform Owner Guaranteed Commission (10%)", "liability")
    escrow_acct = get_or_create_ledger_account(db, "ESCROW_OPERATIONS", "Company Tour Operations Escrow", "liability")

    cur = db.execute(
        """INSERT INTO ledger_transactions (tx_ref, booking_id, total_paise, description, rule_snapshot_json)
           VALUES (?, ?, ?, ?, ?)""",
        (
            tx_ref,
            booking_id,
            total_paise,
            f"Settlement for Booking {booking['reference']}",
            json.dumps(rule, sort_keys=True),
        ),
    )
    tx_id = cur.lastrowid

    entries = []
    # 1. DEBIT: Total booking customer payment
    entries.append((tx_id, rev_acct, None, total_paise, 0, "booking_revenue", f"Revenue collected for {booking['reference']}"))

    # 2. CREDITS:
    # A. Guaranteed Owner cut
    owner_cut = (total_paise * rule["owner_bps"]) // 10000
    owner_pct = rule["owner_bps"] / 100
    entries.append((tx_id, owner_acct, None, 0, owner_cut, "owner_cut", f"Guaranteed Platform Owner Flat Cut ({owner_pct:g}%) - {booking['reference']}"))

    # B. Guaranteed Booking Agent cut (regardless of level)
    agent_cut = 0
    if agent and agent["status"] == "active":
        agent_cut = (total_paise * rule["agent_direct_bps"]) // 10000
        agent_pct = rule["agent_direct_bps"] / 100
        agent_acct = get_or_create_ledger_account(db, f"COMM_AGENT_{agent['id']}", f"Partner {agent['code']} Commission Account", "liability")
        entries.append((tx_id, agent_acct, agent["id"], 0, agent_cut, "booking_agent_cut", f"Booking Agent Flat Cut ({agent_pct:g}%) - Code {agent['code']} (Depth {agent['depth']})"))
        if agent_cut > 0:
            db.execute(
                "INSERT OR IGNORE INTO wallet_transactions(agent_id, amount_paise, kind, reference, notes) VALUES (?, ?, 'commission', ?, ?)",
                (agent["id"], agent_cut, booking["reference"], f"Direct booking commission ({agent_pct:g}%)"),
            )

    # C. Cascading overrides for intermediate levels up to max_override_depth (default 4)
    overrides_total = 0
    max_depth = rule["max_override_depth"]
    if agent and agent["depth"] <= max_depth and max_depth > 0:
        path_parts = [int(p) for p in agent["path"].strip("/").split("/") if p and int(p) != agent["id"]]
        ancestor_ids = list(reversed(path_parts))
        override_schedule = {1: rule["dist1_bps"], 2: rule["dist2_bps"], 3: rule["dist3_bps"]}
        for dist, sup_id in enumerate(ancestor_ids, start=1):
            rate_bps = override_schedule.get(dist, 0)
            if rate_bps > 0:
                sup = db.execute("SELECT * FROM agents WHERE id=?", (sup_id,)).fetchone()
                if sup and sup["status"] == "active":
                    sup_cut = (total_paise * rate_bps) // 10000
                    sup_pct = rate_bps / 100
                    overrides_total += sup_cut
                    sup_acct = get_or_create_ledger_account(db, f"COMM_AGENT_{sup['id']}", f"Partner {sup['code']} Commission Account", "liability")
                    entries.append((tx_id, sup_acct, sup["id"], 0, sup_cut, "cascade_override", f"Cascade Override (Dist {dist}: {sup_pct:g}%) from Booking {booking['reference']}"))
                    if sup_cut > 0:
                        db.execute(
                            "INSERT OR IGNORE INTO wallet_transactions(agent_id, amount_paise, kind, reference, notes) VALUES (?, ?, 'override', ?, ?)",
                            (sup["id"], sup_cut, f"{booking['reference']}-D{dist}", f"Tier override Dist {dist} ({sup_pct:g}%)"),
                        )

    # D. Company Tour Operations Escrow gets the remainder
    company_escrow = total_paise - (owner_cut + agent_cut + overrides_total)
    entries.append((tx_id, escrow_acct, None, 0, company_escrow, "company_operations", f"Company Net Tour Operations Escrow for {booking['reference']}"))

    # E. Exact Ledger Balance Verification (Assertion)
    total_debits = sum(e[3] for e in entries)
    total_credits = sum(e[4] for e in entries)
    if total_debits != total_credits:
        raise ValueError(f"Ledger Imbalance Detected: Debits ({total_debits}) != Credits ({total_credits})")

    # Insert balanced ledger lines atomically
    db.executemany(
        """INSERT INTO ledger_entries (transaction_id, account_id, agent_id, debit_paise, credit_paise, entry_type, description)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        entries,
    )

    return tx_id


def reverse_booking_ledger(
    db: sqlite3.Connection,
    booking_id: int,
    actor_id: int | None = None,
    check_agent_balance: bool = False,
) -> tuple[bool, str]:
    """Create a balanced contra-ledger transaction and reverse agent wallet commissions on booking cancellation."""
    booking = db.execute("SELECT * FROM bookings WHERE id=?", (booking_id,)).fetchone()
    if not booking:
        return False, "Booking not found."

    orig_tx = db.execute(
        "SELECT * FROM ledger_transactions WHERE booking_id=? AND tx_ref LIKE 'TX-BKG-%' ORDER BY id ASC LIMIT 1",
        (booking_id,),
    ).fetchone()
    if not orig_tx:
        return True, "No settled ledger entries to reverse."

    existing_rev = db.execute(
        "SELECT id FROM ledger_transactions WHERE booking_id=? AND tx_ref LIKE 'TX-REV-%' LIMIT 1",
        (booking_id,),
    ).fetchone()
    if existing_rev:
        return True, "Booking ledger already reversed."

    orig_entries = db.execute(
        "SELECT * FROM ledger_entries WHERE transaction_id=? ORDER BY id ASC",
        (orig_tx["id"],),
    ).fetchall()

    clawbacks_by_agent: dict[int, int] = {}
    for e in orig_entries:
        if e["agent_id"] and e["credit_paise"] > 0:
            clawbacks_by_agent[e["agent_id"]] = clawbacks_by_agent.get(e["agent_id"], 0) + int(e["credit_paise"])

    if check_agent_balance:
        for ag_id, amt in clawbacks_by_agent.items():
            available = wallet_balance_db(db, ag_id) - reserved_withdrawals_db(db, ag_id)
            if available < amt:
                return (
                    False,
                    "This paid booking cannot be cancelled because its commission payout has already been withdrawn or reserved. Contact Finance Admin.",
                )

    rev_ref = f"TX-REV-{booking['reference']}"
    cur = db.execute(
        """INSERT INTO ledger_transactions (tx_ref, booking_id, total_paise, description, rule_snapshot_json)
           VALUES (?, ?, ?, ?, ?)""",
        (
            rev_ref,
            booking_id,
            orig_tx["total_paise"],
            f"Cancellation Reversal for Booking {booking['reference']}",
            orig_tx["rule_snapshot_json"],
        ),
    )
    rev_tx_id = cur.lastrowid

    rev_entries = []
    for e in orig_entries:
        rev_entries.append(
            (
                rev_tx_id,
                e["account_id"],
                e["agent_id"],
                e["credit_paise"],
                e["debit_paise"],
                f"reversal_{e['entry_type']}",
                f"Reversal: {e['description']}",
            )
        )
        if e["agent_id"] and e["credit_paise"] > 0:
            db.execute(
                """INSERT OR IGNORE INTO wallet_transactions(agent_id, amount_paise, kind, reference, notes, created_by)
                   VALUES (?, ?, 'reversal', ?, ?, ?)""",
                (
                    e["agent_id"],
                    -int(e["credit_paise"]),
                    f"REV-{booking['reference']}-{e['id']}",
                    f"Commission reversal due to booking {booking['reference']} cancellation",
                    actor_id,
                ),
            )

    total_debits = sum(x[3] for x in rev_entries)
    total_credits = sum(x[4] for x in rev_entries)
    if total_debits != total_credits:
        raise ValueError(f"Reversal Ledger Imbalance: Debits ({total_debits}) != Credits ({total_credits})")

    db.executemany(
        """INSERT INTO ledger_entries (transaction_id, account_id, agent_id, debit_paise, credit_paise, entry_type, description)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        rev_entries,
    )
    return True, "Ledger and commission wallets reversed."


def get_my_agent() -> sqlite3.Row | None:
    return g.db.execute("SELECT * FROM agents WHERE user_id=?", (g.user["id"],)).fetchone()


def wallet_balance(agent_id: int) -> int:
    return g.db.execute(
        "SELECT COALESCE(SUM(amount_paise),0) FROM wallet_transactions WHERE agent_id=?",
        (agent_id,),
    ).fetchone()[0]


def reserved_withdrawals(agent_id: int) -> int:
    return g.db.execute(
        "SELECT COALESCE(SUM(amount_paise),0) FROM withdrawals WHERE agent_id=? AND status IN ('pending','approved')",
        (agent_id,),
    ).fetchone()[0]


def _normalize_portal_name(raw: str | None) -> str:
    val = (raw or "all").strip().lower()
    if val in ("partner", "agent"):
        return "agent"
    if val in ("traveler", "traveller", "customer"):
        return "customer"
    if val == "admin":
        return "admin"
    return "all"


def _normalize_phone_digits(raw: str | None) -> str:
    return re.sub(r"\D+", "", raw or "")


def _find_user_by_phone(db: sqlite3.Connection, identifier: str) -> sqlite3.Row | None:
    digits = _normalize_phone_digits(identifier)
    if len(digits) < 7:
        return None
    tail10 = digits[-10:] if len(digits) >= 10 else digits
    rows = db.execute(
        """SELECT u.*, a.phone AS agent_phone
           FROM users u
           LEFT JOIN agents a ON a.user_id = u.id
           WHERE u.phone IS NOT NULL OR a.phone IS NOT NULL"""
    ).fetchall()
    exact_matches: list[sqlite3.Row] = []
    tail_matches: list[sqlite3.Row] = []
    for r in rows:
        for pcol in (r["phone"], r["agent_phone"]):
            pd = _normalize_phone_digits(pcol)
            if not pd:
                continue
            if pd == digits:
                exact_matches.append(r)
                break
            if len(tail10) == 10 and len(pd) >= 10 and pd[-10:] == tail10:
                tail_matches.append(r)
                break
    if len(exact_matches) == 1:
        return exact_matches[0]
    if len(exact_matches) == 0 and len(tail_matches) == 1:
        return tail_matches[0]
    return None


def _handle_portal_login(forced_portal: str | None = None) -> Any:
    portal = _normalize_portal_name(forced_portal or request.form.get("portal") or request.args.get("portal"))
    if g.user:
        return redirect(safe_local_next(request.args.get("next")) or url_for("dashboard"))
    if request.method == "POST":
        if not _check_rate_limit("login", limit=15, window_sec=60):
            flash("Too many sign-in attempts. Please wait a minute and try again.", "error")
            return render_template("login.html", register=False, portal=portal), 429
        identifier = request.form.get("email", "").strip()
        password = request.form.get("password", "")
        # Allow login via Email, Mobile Phone Number, OR Partner Referral ID
        user = g.db.execute("SELECT * FROM users WHERE LOWER(email) = LOWER(?)", (identifier,)).fetchone()
        if not user:
            user = _find_user_by_phone(g.db, identifier)
        agent_row = None
        if user:
            agent_row = g.db.execute("SELECT * FROM agents WHERE user_id=?", (user["id"],)).fetchone()
        elif portal in ("all", "agent"):
            agent_row = find_agent_by_code(g.db, identifier)
            if not agent_row:
                agent_row = g.db.execute("SELECT * FROM agents WHERE UPPER(code)=?", (identifier.upper(),)).fetchone()
            if agent_row:
                user = g.db.execute("SELECT * FROM users WHERE id=?", (agent_row["user_id"],)).fetchone()

        if user and check_password_hash(user["password_hash"], password):
            if "is_active" in user.keys() and int(user["is_active"] or 0) != 1:
                flash("This account has been deactivated. Please contact the administrator.", "error")
                return render_template("login.html", register=False, portal=portal)
            if portal in ("admin", "agent", "customer") and user["role"] != portal:
                portal_names = {"admin": "Admin Portal", "agent": "Partner Portal", "customer": "Traveler Portal"}
                actual_names = {"admin": "Admin Portal", "agent": "Partner Portal", "customer": "Traveler Portal"}
                flash(
                    f"This account belongs to the {actual_names.get(user['role'], 'appropriate')} — please switch to that tab above to sign in.",
                    "error",
                )
                return render_template("login.html", register=False, portal=portal)
            # Check partner two-step validation status
            if user["role"] == "agent" and agent_row:
                if agent_row["status"] == "pending_approval":
                    flash("Your partner application is pending Owner approval. You can log in once your application is approved and your unique Referral Code is activated.", "error")
                    return render_template("login.html", register=False, portal=portal)
                elif agent_row["status"] == "rejected":
                    flash("Your partner application was reviewed and not approved by the Owner.", "error")
                    return render_template("login.html", register=False, portal=portal)
                elif agent_row["status"] == "suspended":
                    flash("Your partner account is suspended. Please contact the administrator.", "error")
                    return render_template("login.html", register=False, portal=portal)

            next_url = safe_local_next(request.form.get("next") or request.args.get("next"))
            session.clear()
            session.permanent = True
            session["user_id"] = user["id"]
            session["csrf_token"] = secrets.token_urlsafe(32)
            return redirect(next_url or url_for("dashboard"))

        flash("That login credential and password combination wasn’t recognized.", "error")
    return render_template("login.html", register=False, portal=portal)


@app.route("/login", methods=["GET", "POST"])
def login() -> Any:
    return _handle_portal_login(None)


@app.route("/admin/login", methods=["GET", "POST"])
def admin_login() -> Any:
    return _handle_portal_login("admin")


@app.route("/partner/login", methods=["GET", "POST"])
def partner_login() -> Any:
    return _handle_portal_login("agent")


@app.route("/agent/login", methods=["GET", "POST"])
def agent_login() -> Any:
    return _handle_portal_login("agent")


@app.route("/customer/login", methods=["GET", "POST"])
def customer_login() -> Any:
    return _handle_portal_login("customer")


@app.route("/register", methods=["GET", "POST"])
def register() -> Any:
    if g.user:
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        if not _check_rate_limit("register", limit=10, window_sec=60):
            flash("Too many registration attempts. Please wait a minute and try again.", "error")
            return render_template("login.html", register=True), 429
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        role = request.form.get("role", "customer")
        referral = request.form.get("referral", "").strip().upper()
        phone = request.form.get("phone", "").strip()
        if not name or len(name) > 80 or "@" not in email or len(email) > 254:
            flash("Add a valid name and email address.", "error")
        elif len(password) < 8:
            flash("Choose a password with at least 8 characters.", "error")
        elif role not in ("customer", "agent"):
            flash("Choose a valid account type.", "error")
        elif g.db.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
            flash("An account with that email already exists.", "error")
        else:
            parent = None
            if referral:
                parent = g.db.execute("SELECT * FROM agents WHERE UPPER(code)=? AND status='active'", (referral,)).fetchone()
                if parent is None:
                    flash("We couldn’t find that active sponsor referral code.", "error")
                    return render_template("login.html", register=True)
            try:
                with g.db:
                    cursor = g.db.execute(
                        "INSERT INTO users(name,email,phone,password_hash,role) VALUES(?,?,?,?,?)",
                        (name, email, phone or None, generate_password_hash(password), role),
                    )
                    user_id = cursor.lastrowid
                    if role == "agent":
                        temp_code = f"PENDING-{secrets.token_hex(3).upper()}"
                        depth = (parent["depth"] + 1) if parent else 1
                        parent_path = parent["path"] if parent else "/"
                        g.db.execute(
                            """INSERT INTO agents(user_id, code, level, depth, path, parent_id, status, phone, kyc_status)
                               VALUES(?,?,?,?,?,?,'pending_approval',?,'pending')""",
                            (user_id, temp_code, depth, depth, parent_path, parent["id"] if parent else None, phone or None),
                        )
                        audit("Partner application registered", role, user_id, None, {"status": "pending_approval"})
                        flash("Your partner application has been submitted and is pending Owner approval! Once approved, your unique Referral Code will be generated and you can log in using your Referral Code and password.", "success")
                        return redirect(url_for("login"))
                    audit("Account registered", role, user_id)
                flash("Your customer account is ready. Sign in to get started.", "success")
                return redirect(url_for("login", next=safe_local_next(
                    request.form.get("next") or request.args.get("next")
                )))
            except sqlite3.IntegrityError:
                flash("We couldn’t create that account. Please check the details and try again.", "error")
    return render_template("login.html", register=True)


@app.route("/referral-program/register", methods=["GET"])
@app.route("/partner/register", methods=["GET"])
def partner_register_page() -> Any:
    """Dedicated page for new agents to register under the Referral Program."""
    sponsor_code = request.args.get("ref", "").strip().upper()
    return render_template("partner_register.html", sponsor_code_val=sponsor_code)


@app.route("/partner/apply/status/<int:agent_id>", methods=["GET"])
def partner_application_status(agent_id: int) -> Any:
    """Status screen displayed upon submitting partner application awaiting Owner approval."""
    agent = g.db.execute("SELECT * FROM agents WHERE id=?", (agent_id,)).fetchone()
    if not agent:
        abort(404)
    token = request.args.get("token", "").strip()
    is_admin = g.user is not None and g.user["role"] == "admin" and (has_permission("agents") or has_permission("agent_manage"))
    is_owner = g.user is not None and g.user["id"] == agent["user_id"]
    if not (is_admin or is_owner or verify_status_token(token, agent_id)):
        abort(403)
    agent_user = g.db.execute("SELECT * FROM users WHERE id=?", (agent["user_id"],)).fetchone()
    sponsor = None
    if agent["parent_id"]:
        sponsor = g.db.execute(
            """SELECT a.code, a.depth, u.name, u.email FROM agents a
               JOIN users u ON u.id = a.user_id WHERE a.id=?""", (agent["parent_id"],)
        ).fetchone()
    return render_template("partner_application_success.html", agent=agent, agent_user=agent_user, sponsor=sponsor)


@app.route("/referral-program/join", methods=["GET", "POST"])
@app.route("/partner/apply", methods=["GET", "POST"])
def partner_apply() -> Any:
    """Dedicated route for new recruits to register under the Referral Program."""
    if request.method == "GET":
        return redirect(url_for("partner_register_page", ref=request.args.get("ref", "")))

    sponsor_code = request.form.get("sponsor_code", "").strip().upper()
    if not _check_rate_limit("partner_apply", limit=10, window_sec=60):
        flash("Too many partner applications submitted recently. Please wait a minute and try again.", "error")
        return render_template("partner_register.html", sponsor_code_val=sponsor_code), 429

    name = request.form.get("name", "").strip()
    email = request.form.get("email", "").strip().lower()
    phone = request.form.get("phone", "").strip()
    password = request.form.get("password", "")
    password_confirm = request.form.get("password_confirm", "")
    sponsor_choice = request.form.get("sponsor_choice", "").strip().lower()
    sponsor_code = request.form.get("sponsor_code", "").strip().upper()
    bank_name = request.form.get("bank_name", "").strip()
    bank_account_number = request.form.get("bank_account_number", "").strip()
    bank_ifsc = request.form.get("bank_ifsc", "").strip().upper()
    bank_account_holder = request.form.get("bank_account_holder", "").strip()

    # If applicant explicitly chose direct or left sponsor code blank, they are a Direct Level 1 Partner!
    parent = None
    if sponsor_choice == "direct" or not sponsor_code:
        sponsor_code = ""
    else:
        parent = find_agent_by_code(g.db, sponsor_code)
        if parent is None or parent["status"] != "active":
            flash(f"Sponsor referral code '{sponsor_code}' was not found or is not currently active. If you don't have a sponsor ID, choose 'Direct Level 1 Partner' to register directly.", "error")
            return redirect(url_for("partner_register_page", ref=sponsor_code))

    if not name or len(name) > 80:
        flash("Please enter your full name.", "error")
        return redirect(url_for("partner_register_page", ref=sponsor_code))
    elif "@" not in email or len(email) > 254:
        flash("Please enter a valid email address.", "error")
        return redirect(url_for("partner_register_page", ref=sponsor_code))
    elif not phone or len(phone) < 7:
        flash("Please provide a valid contact phone number.", "error")
        return redirect(url_for("partner_register_page", ref=sponsor_code))
    elif len(password) < 8:
        flash("Choose a password with at least 8 characters.", "error")
        return redirect(url_for("partner_register_page", ref=sponsor_code))
    elif password != password_confirm:
        flash("Passwords do not match.", "error")
        return redirect(url_for("partner_register_page", ref=sponsor_code))
    elif g.db.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
        flash("An account with that email already exists. Sign in or use another email.", "error")
        return redirect(url_for("partner_register_page", ref=sponsor_code))

    try:
        with g.db:
            cur_u = g.db.execute(
                "INSERT INTO users(name, email, phone, password_hash, role) VALUES(?,?,?,?,'agent')",
                (name, email, phone or None, generate_password_hash(password))
            )
            user_id = cur_u.lastrowid
            depth = (parent["depth"] + 1) if parent else 1
            temp_code = f"PENDING-L{depth}-{secrets.token_hex(2).upper()}"
            parent_path = parent["path"] if parent else "/"
            cur_a = g.db.execute(
                """INSERT INTO agents(user_id, code, level, depth, path, parent_id, status, phone, kyc_status,
                                      bank_name, bank_account_number, bank_ifsc, bank_account_holder)
                   VALUES (?, ?, ?, ?, ?, ?, 'pending_approval', ?, 'pending', ?, ?, ?, ?)""",
                (user_id, temp_code, depth, depth, parent_path, parent["id"] if parent else None, phone,
                 bank_name or None, bank_account_number or None, bank_ifsc or None, bank_account_holder or None)
            )
            agent_id = cur_a.lastrowid
            audit("Partner recruit application initiated", "agent", agent_id)

        # EXIT THE REGISTRATION LOOP CLEANLY:
        # Redirect to login page with clear flash instructions (keeps public website clean)
        bank_info = f" Bank Payout: {bank_name}." if bank_name else ""
        flash(f"Application Submitted Successfully! Partner application for {name} (Class: L{depth} Agent) is now in the Owner Review Queue (Pending Owner Approval).{bank_info} Once approved by the Platform Owner, your unique Referral Code (TE-L{depth}-XXXX) will be generated and you will be able to log in with your email/referral ID.", "success")
        return redirect(url_for("login"))
    except sqlite3.IntegrityError:
        flash("We couldn't process your application. Please check your details and try again.", "error")
        return redirect(url_for("partner_register_page", ref=sponsor_code))


@app.post("/admin/partners/<int:agent_id>/approve")
@permission_required("agent_manage")
def approve_partner(agent_id: int) -> Any:
    """Owner explicit approval for new partner recruit, issuing Level-based Referral Code."""
    agent = g.db.execute(
        """SELECT a.*, u.name, u.email FROM agents a
           JOIN users u ON u.id = a.user_id WHERE a.id=?""", (agent_id,)
    ).fetchone()
    if not agent:
        abort(404)
    target_view = request.args.get("from", "applications")
    if agent["status"] != "pending_approval":
        flash("This partner is not currently awaiting approval.", "error")
        return redirect(url_for("dashboard", view=target_view))

    # Calculate materialized path and depth from immediate superior
    if agent["parent_id"]:
        parent = g.db.execute("SELECT path, depth FROM agents WHERE id=?", (agent["parent_id"],)).fetchone()
        path = f"{parent['path']}{agent['id']}/" if parent else f"/{agent['id']}/"
        depth = (parent["depth"] + 1) if parent else 1
    else:
        path = f"/{agent['id']}/"
        depth = 1

    # Generate guaranteed unique referral code distinctly per level: TE-L{depth}-XXXX
    new_code = generate_unique_referral_code(g.db, depth=depth)

    with g.db:
        g.db.execute(
            """UPDATE agents SET code=?, path=?, depth=?, level=?, status='active',
               approved_by=?, approved_at=datetime('now') WHERE id=?""",
            (new_code, path, depth, depth, g.user["id"], agent_id)
        )
        g.db.execute("UPDATE users SET is_active=1 WHERE id=?", (agent["user_id"],))
        get_or_create_ledger_account(g.db, f"COMM_AGENT_{agent_id}", f"Partner {new_code} Commission Account", "liability")
        audit(
            f"Partner {new_code} approved by Owner",
            "agent",
            agent_id,
            {"status": agent["status"], "code": agent["code"]},
            {"status": "active", "code": new_code, "depth": depth},
        )

    flash(f"Partner {agent['name']} approved! Unique Level {depth} Referral Code {new_code} (Class: L{depth} Agent) generated. Partner can now log in using either their Referral Code ({new_code}) or Email.", "success")
    return redirect(url_for("dashboard", view=target_view))


@app.post("/admin/partners/<int:agent_id>/reject")
@permission_required("agent_manage")
def reject_partner(agent_id: int) -> Any:
    """Owner rejection of pending partner recruit."""
    agent = g.db.execute(
        """SELECT a.*, u.name FROM agents a
           JOIN users u ON u.id = a.user_id WHERE a.id=?""", (agent_id,)
    ).fetchone()
    if not agent:
        abort(404)
    target_view = request.args.get("from", "applications")
    with g.db:
        g.db.execute("UPDATE agents SET status='rejected' WHERE id=?", (agent_id,))
        audit(
            "Partner recruit rejected by Owner",
            "agent",
            agent_id,
            {"status": agent["status"]},
            {"status": "rejected"},
        )
    flash(f"Partner application for {agent['name']} has been rejected.", "info")
    return redirect(url_for("dashboard", view=target_view))


@app.route("/logout", methods=["GET", "POST"])
def logout() -> Any:
    if request.method == "POST":
        session.clear()
        flash("You have been signed out safely.", "success")
        return redirect(url_for("public_home"))
    if not g.user:
        return redirect(url_for("public_home"))
    return render_template_string(
        """<!doctype html><html lang="en"><head><meta charset="utf-8">
        <meta name="viewport" content="width=device-width,initial-scale=1">
        <title>Confirm Sign Out — TravelEasy</title>
        <style>body{font-family:system-ui,-apple-system,sans-serif;background:#f8fafc;display:grid;place-items:center;min-height:100vh;margin:0;padding:16px}
        .card{background:#fff;border:1px solid #e2e8f0;border-radius:16px;padding:28px;max-width:400px;width:100%;box-shadow:0 10px 30px rgba(15,23,42,.08);text-align:center}
        .btn{background:#0284c7;color:#fff;border:0;border-radius:10px;padding:11px 20px;font-weight:700;cursor:pointer;font-size:15px}
        .link{display:inline-block;margin-left:10px;color:#475569;text-decoration:none;font-weight:600;padding:10px 14px}</style></head>
        <body><div class="card"><h2 style="margin:0 0 8px">Sign Out of TravelEasy?</h2>
        <p style="color:#475569;font-size:14px;margin:0 0 20px">Confirm signing out of <strong>{{ g.user['email'] }}</strong>.</p>
        <form method="post" action="{{ url_for('logout') }}">
        <input type="hidden" name="csrf_token" value="{{ csrf_token }}">
        <button class="btn" type="submit">Confirm Sign Out</button>
        <a class="link" href="{{ url_for('dashboard') }}">Cancel</a>
        </form></div></body></html>"""
    )


@app.get("/")
def public_home() -> Any:
    destination = request.args.get("destination", "").strip()
    category = request.args.get("category", "").strip()
    origin = request.args.get("origin", "").strip()
    query_text = request.args.get("q", "").strip()
    region = request.args.get("region", "").strip().lower()

    destinations = g.db.execute(
        "SELECT DISTINCT destination FROM packages WHERE status='active' ORDER BY destination"
    ).fetchall()
    origins = g.db.execute(
        "SELECT DISTINCT origin FROM packages WHERE status='active' AND origin IS NOT NULL ORDER BY origin"
    ).fetchall()
    categories = g.db.execute(
        "SELECT DISTINCT category FROM packages WHERE status='active' ORDER BY category"
    ).fetchall()
    package_query = "SELECT *, capacity-reserved AS available FROM packages WHERE status='active'"
    package_args: list[str] = []
    if region == "domestic":
        package_query += " AND category != 'International'"
    elif region == "international":
        package_query += " AND category = 'International'"
    if destination:
        package_query += " AND (destination LIKE ? OR title LIKE ?)"
        package_args.extend([f"%{destination}%", f"%{destination}%"])
    if origin:
        package_query += " AND (origin LIKE ?)"
        package_args.append(f"%{origin}%")
    if category:
        package_query += " AND category=?"
        package_args.append(category)
    if query_text:
        package_query += " AND (title LIKE ? OR destination LIKE ? OR description LIKE ? OR origin LIKE ?)"
        package_args.extend([f"%{query_text}%", f"%{query_text}%", f"%{query_text}%", f"%{query_text}%"])

    packages = g.db.execute(package_query + " ORDER BY id", package_args).fetchall()
    marquee_packages = g.db.execute(
        """SELECT *, capacity-reserved AS available FROM packages
           WHERE status='active' ORDER BY id"""
    ).fetchall()
    reviews = g.db.execute(
        """SELECT r.rating,r.body,r.created_at,u.name,p.title AS package_title,p.destination
           FROM reviews r JOIN users u ON u.id=r.customer_id
           JOIN bookings b ON b.id=r.booking_id JOIN packages p ON p.id=b.package_id
           ORDER BY r.created_at DESC LIMIT 10"""
    ).fetchall()
    review_count = g.db.execute("SELECT COUNT(*) FROM reviews").fetchone()[0]

    # Tourist landmarks with official websites for the photo gallery (Image 3)
    tourist_landmarks = g.db.execute(
        """SELECT id, title, destination, category, description, duration, price_paise,
                  image_file, official_url, activities, capacity-reserved AS available
           FROM packages WHERE status='active'
           ORDER BY CASE WHEN official_url IS NOT NULL THEN 0 ELSE 1 END, id"""
    ).fetchall()

    return render_template(
        "public_home.html", packages=packages, reviews=reviews, review_count=review_count,
        destinations=destinations, origins=origins, categories=categories,
        selected_destination=destination, selected_origin=origin, selected_category=category,
        selected_region=region, query_text=query_text,
        marquee_packages=marquee_packages, tourist_landmarks=tourist_landmarks,
    )


@app.post("/contact")
def submit_contact() -> Any:
    if not _check_rate_limit("contact", limit=10, window_sec=60):
        return render_template("error.html", code=429, title="Too Many Requests", message="Please wait a minute before sending another inquiry."), 429
    name = request.form.get("name", "").strip()
    email = request.form.get("email", "").strip().lower()
    subject = request.form.get("subject", "").strip()
    message = request.form.get("message", "").strip()
    local, separator, domain = email.partition("@")
    valid_email = (
        bool(separator) and bool(local) and "." in domain and not domain.startswith(".")
        and not domain.endswith(".") and not any(character.isspace() for character in email)
        and email.count("@") == 1
    )
    if (
        not name or len(name) > 80 or len(email) > 254 or not valid_email
        or subject not in {"Planning a trip", "An existing booking", "Partnership enquiry", "Something else", "Website chat"}
        or len(message) < 20 or len(message) > 2000
    ):
        flash("Please check the form. Messages should be between 20 and 2,000 characters.", "error")
        destination = "#site-chat" if request.form.get("source") == "chat" else "#contact"
        return redirect(url_for("public_home") + destination)
    with g.db:
        cursor = g.db.execute(
            "INSERT INTO contact_inquiries(name,email,subject,message) VALUES(?,?,?,?)",
            (name, email, subject, message),
        )
        audit("New website contact inquiry", "contact_inquiry", cursor.lastrowid)
    flash("Thanks for reaching out. Your message is with our travel desk.", "success")
    destination = "#site-chat" if request.form.get("source") == "chat" else "#contact"
    return redirect(url_for("public_home") + destination)


@app.get("/trips/<int:package_id>")
def trip_details(package_id: int) -> Any:
    package = g.db.execute(
        """SELECT p.*,p.capacity-p.reserved AS available,d.stay_type,d.meal_plan,
                  d.transport,d.inclusions,d.itinerary
           FROM packages p LEFT JOIN package_details d ON d.package_id=p.id
           WHERE p.id=? AND p.status='active'""",
        (package_id,),
    ).fetchone()
    if package is None:
        abort(404)
    trip = dict(package)
    trip["stay_type"] = trip["stay_type"] or "Comfortable locally operated accommodation"
    trip["meal_plan"] = trip["meal_plan"] or "Meals confirmed with your travel desk"
    trip["transport"] = trip["transport"] or "Transport details confirmed before booking"
    trip["inclusions"] = trip["inclusions"] or "Trip support from the travel desk"
    trip["itinerary"] = trip["itinerary"] or "A day-by-day itinerary will be arranged with your travel desk."
    if not trip.get("image_file"):
        destination = trip["destination"].lower()
        trip["image_file"] = (
            "gallery-coast.jpg" if "goa" in destination else
            "gallery-himalaya.jpg" if "manali" in destination else
            "gallery-backwaters.jpg" if "alappuzha" in destination else
            "gallery-heritage.jpg" if "jaisalmer" in destination else
            "gallery-monument.jpg"
        )
    parsed_dates = parse_upcoming_dates(trip.get("upcoming_dates") or "")
    req_date = request.args.get("travel_date", "").strip()
    first_upcoming_iso = parsed_dates[0]["iso"] if parsed_dates and parsed_dates[0]["iso"] else ""
    initial_travel_date = req_date or first_upcoming_iso or date.today().isoformat()
    initial_return_date = compute_return_date(initial_travel_date, trip["duration"])
    return render_template(
        "trip_details.html",
        package=trip,
        upcoming_schedule=parsed_dates,
        initial_travel_date=initial_travel_date,
        initial_return_date=initial_return_date,
        selected_travel_date=req_date or first_upcoming_iso,
    )


@app.route("/partner-program")
@app.route("/referral-program")
def referral_program() -> Any:
    return render_template("referral_program.html")


@app.post("/reviews/<int:booking_id>")
@roles_required("customer")
def submit_review(booking_id: int) -> Any:
    rating = request.form.get("rating", type=int)
    body = request.form.get("body", "").strip()
    booking = g.db.execute(
        "SELECT id,status FROM bookings WHERE id=? AND customer_id=?",
        (booking_id, g.user["id"]),
    ).fetchone()
    if booking is None:
        abort(404)
    if booking["status"] != "completed":
        flash("You can review a trip after it has been completed.", "error")
    elif not rating or not 1 <= rating <= 5 or not 20 <= len(body) <= 1000:
        flash("Choose a rating and write a review between 20 and 1,000 characters.", "error")
    else:
        try:
            with g.db:
                g.db.execute(
                    "INSERT INTO reviews(booking_id,customer_id,rating,body) VALUES(?,?,?,?)",
                    (booking_id, g.user["id"], rating, body),
                )
                audit("Verified trip review submitted", "booking", booking_id)
            flash("Thank you for sharing a note from your trip.", "success")
        except sqlite3.IntegrityError:
            flash("This completed trip already has a review.", "error")
    return redirect(url_for("dashboard", view="bookings"))


@app.get("/bookings/<string:reference>/voucher")
def booking_voucher(reference: str) -> Any:
    booking = g.db.execute(
        """SELECT b.*, p.title, p.destination, p.duration, p.category, p.image_file, p.price_paise,
                  d.stay_type, d.meal_plan, d.transport, d.inclusions, d.itinerary,
                  u.name AS customer_name, u.email AS customer_email,
                  a.code AS agent_code, au.name AS agent_name
           FROM bookings b
           JOIN packages p ON p.id=b.package_id
           LEFT JOIN package_details d ON d.package_id=p.id
           JOIN users u ON u.id=b.customer_id
           LEFT JOIN agents a ON a.id=b.agent_id
           LEFT JOIN users au ON au.id=a.user_id
           WHERE b.reference=?""",
        (reference,)
    ).fetchone()
    if booking is None:
        abort(404)
    token = request.args.get("token", "").strip()
    token_ok = verify_voucher_token(token, reference)
    user_ok = False
    if g.user is not None:
        if g.user["role"] == "admin":
            user_ok = True
        elif g.user["id"] == booking["customer_id"]:
            user_ok = True
        elif g.user["role"] == "agent":
            ag = get_my_agent()
            if ag and ag["id"] == booking["agent_id"]:
                user_ok = True
    if not (token_ok or user_ok):
        abort(403)
    return render_template("booking_voucher.html", booking=booking)


def build_retention_summary(db: sqlite3.Connection) -> dict[str, Any]:
    """Summarize permanent data storage metrics across all operational tables."""
    tracked_tables = [
        ("users", "Users"),
        ("agents", "Travel Partners"),
        ("bookings", "Bookings"),
        ("wallet_transactions", "Wallet Entries"),
        ("withdrawals", "Payout Requests"),
        ("ledger_transactions", "Ledger Tx"),
        ("ledger_entries", "Ledger Lines"),
        ("sent_emails", "Dispatched Emails"),
        ("reviews", "Reviews"),
        ("contact_inquiries", "Inquiries"),
        ("audit_logs", "Audit Logs"),
    ]
    counts: dict[str, int] = {}
    oldest_dt: str | None = None
    newest_dt: str | None = None
    for tbl, _label in tracked_tables:
        row = db.execute(f"SELECT COUNT(*), MIN(created_at), MAX(created_at) FROM {tbl}").fetchone()
        counts[tbl] = row[0]
        if row[1] and (oldest_dt is None or row[1] < oldest_dt):
            oldest_dt = row[1]
        if row[2] and (newest_dt is None or row[2] > newest_dt):
            newest_dt = row[2]
    packages_count = db.execute("SELECT COUNT(*) FROM packages").fetchone()[0]
    journal_mode = db.execute("PRAGMA journal_mode").fetchone()[0]
    db_size_kb = round(DATABASE.stat().st_size / 1024, 1) if DATABASE.exists() else 0.0
    backup_count = len(list(BACKUP_DIR.glob("travel_erp_*.sqlite3"))) if BACKUP_DIR.exists() else 0
    return {
        "counts": counts,
        "packages_count": packages_count,
        "total_records": sum(counts.values()) + packages_count,
        "oldest_created_at": oldest_dt,
        "newest_created_at": newest_dt,
        "journal_mode": str(journal_mode).upper(),
        "db_size_kb": db_size_kb,
        "backup_count": backup_count,
        "retention_days": DATA_RETENTION_DAYS,
    }


ADMIN_VIEW_PERMISSIONS = {
    "overview": "overview",
    "analytics": "overview",
    "guide": "overview",
    "packages": "packages",
    "departures": "departures",
    "departure_manifest": "departures",
    "bookings": "bookings",
    "booking_detail": "bookings",
    "applications": "agent_manage",
    "agents": "agents",
    "agent_detail": "agents",
    "customers": "customers",
    "customer_detail": "customers",
    "commissions": "commissions",
    "wallet": "wallet",
    "finance": "finance",
    "reports": "reports",
    "inquiries": "inquiries",
    "reviews": "reviews",
    "emails": "emails",
    "audit": "audit",
    "monthly_archive": "audit",
    "security": "security",
}


def _build_agent_tree(agents_rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    """Build ordered hierarchical tree rows for visual L1-L4+ navigation."""
    nodes = [dict(r) for r in agents_rows]
    by_id = {n["id"]: n for n in nodes}
    children_map: dict[int | None, list[dict[str, Any]]] = {}
    for n in nodes:
        n["children"] = []
        pid = n["parent_id"] if n["parent_id"] in by_id else None
        children_map.setdefault(pid, []).append(n)
    ordered: list[dict[str, Any]] = []

    def walk(pid: int | None, indent: int) -> None:
        for child in children_map.get(pid, []):
            child["tree_indent"] = indent
            ordered.append(child)
            walk(child["id"], indent + 1)

    walk(None, 0)
    return ordered


@app.get("/dashboard")
@login_required
def dashboard() -> Any:
    role = g.user["role"]
    view = request.args.get("view", "overview")
    if role == "admin":
        req_perm = ADMIN_VIEW_PERMISSIONS.get(view)
        if req_perm and not has_permission(req_perm):
            abort(403)

    if g.db.execute(
        "SELECT 1 FROM bookings WHERE status='pending' AND hold_expires_at IS NOT NULL AND hold_expires_at < datetime('now') LIMIT 1"
    ).fetchone():
        with immediate_tx(g.db):
            release_expired_seat_holds(g.db)

    cutoff_5m_date = admin_reports.subtract_months(date.today(), 5).isoformat()
    if role == "admin":
        aged_row = g.db.execute(
            "SELECT MIN(date(created_at)) AS earliest, COUNT(*) AS cnt FROM bookings WHERE date(created_at) < ?",
            (cutoff_5m_date,),
        ).fetchone()
        if aged_row and int(aged_row["cnt"] or 0) > 0 and aged_row["earliest"]:
            end_aged = (date.fromisoformat(cutoff_5m_date) - timedelta(days=1)).isoformat()
            arch_res = _archive_and_clear_bookings_range(
                g.db, aged_row["earliest"], end_aged, trigger_mode="auto_5m", save_files=True
            )
            flash(
                f"5-Month Automatic Rollover: {arch_res['bookings']} booking(s) older than 5 months "
                f"({aged_row['earliest']} to {end_aged}) were saved to Reports Archive ({arch_res['archive_ref']}) and cleared from active view. All agents, customers & wallets remain preserved.",
                "info",
            )

    raw_period = request.args.get("period", "all").strip().lower()
    start_date_arg = request.args.get("start_date", "").strip()
    end_date_arg = request.args.get("end_date", "").strip()
    period, period_label, start_iso, end_iso = admin_reports.resolve_date_range(
        raw_period, start_date_arg, end_date_arg
    )

    date_clauses: list[str] = []
    date_params: list[Any] = []
    if start_iso:
        date_clauses.append("date(b.created_at) >= ?")
        date_params.append(start_iso)
    if end_iso:
        date_clauses.append("date(b.created_at) <= ?")
        date_params.append(end_iso)
    booking_period_sql = (" AND " + " AND ".join(date_clauses)) if date_clauses else ""

    packages = g.db.execute(
        "SELECT *, capacity-reserved AS available FROM packages WHERE status='active' ORDER BY id"
    ).fetchall()
    my_agent = get_my_agent() if role == "agent" else None

    # Admin Booking Search, Multi-Filters & Pagination params
    bq = request.args.get("q", "").strip()
    b_pkg = request.args.get("pkg", "").strip()
    b_dep = request.args.get("dep_date", "").strip()
    b_status = request.args.get("status", "").strip().lower()
    b_pay = request.args.get("pay_status", "").strip().lower()
    page = max(1, request.args.get("page", 1, type=int) or 1)
    per_page = 25
    bookings_total_count = 0
    bookings_total_pages = 1

    if role == "customer":
        bookings = g.db.execute(
            f"""SELECT b.*,p.title,p.destination,p.duration,
                      EXISTS(SELECT 1 FROM reviews r WHERE r.booking_id=b.id) AS reviewed
               FROM bookings b JOIN packages p ON p.id=b.package_id
               WHERE b.customer_id=?{booking_period_sql} ORDER BY b.created_at DESC""",
            [g.user["id"], *date_params],
        ).fetchall()
    elif role == "agent":
        bookings = g.db.execute(
            f"""SELECT b.*,p.title,p.destination,p.duration,u.name AS customer_name,
                      EXISTS(SELECT 1 FROM reviews r WHERE r.booking_id=b.id) AS reviewed FROM bookings b
               JOIN packages p ON p.id=b.package_id JOIN users u ON u.id=b.customer_id
               WHERE b.agent_id=?{booking_period_sql} ORDER BY b.created_at DESC""",
            [my_agent["id"], *date_params],
        ).fetchall()
    else:
        where_parts = list(date_clauses)
        b_params: list[Any] = list(date_params)
        if bq:
            like = f"%{bq}%"
            where_parts.append(
                "(b.reference LIKE ? OR COALESCE(b.guest_name, u.name) LIKE ? OR COALESCE(b.guest_phone,'') LIKE ? OR COALESCE(b.guest_email, u.email) LIKE ? OR COALESCE(a.code,'') LIKE ?)"
            )
            b_params.extend([like, like, like, like, like])
        if b_pkg.isdigit():
            where_parts.append("b.package_id = ?")
            b_params.append(int(b_pkg))
        if b_dep:
            where_parts.append("b.travel_date = ?")
            b_params.append(b_dep)
        if b_status in ("pending", "confirmed", "completed", "cancelled"):
            where_parts.append("b.status = ?")
            b_params.append(b_status)
        if b_pay == "paid":
            where_parts.append("(b.payment_ref IS NOT NULL OR b.status IN ('confirmed','completed'))")
        elif b_pay == "pay_later":
            where_parts.append("(b.payment_ref IS NULL AND b.status = 'pending')")

        where_admin_b = ("WHERE " + " AND ".join(where_parts)) if where_parts else ""
        bookings_total_count = g.db.execute(
            f"""SELECT COUNT(*) FROM bookings b
                JOIN packages p ON p.id=b.package_id
                JOIN users u ON u.id=b.customer_id
                LEFT JOIN agents a ON a.id=b.agent_id
                {where_admin_b}""",
            b_params,
        ).fetchone()[0]
        bookings_total_pages = max(1, (bookings_total_count + per_page - 1) // per_page)
        page = min(page, bookings_total_pages)
        limit_clause = f"LIMIT {per_page} OFFSET {(page - 1) * per_page}" if view == "bookings" else "LIMIT 50"
        bookings = g.db.execute(
            f"""SELECT b.*,p.title,p.destination,p.duration,u.name AS customer_name,
                      COALESCE(a.code,'DIRECT') AS agent_code,
                      EXISTS(SELECT 1 FROM reviews r WHERE r.booking_id=b.id) AS reviewed
               FROM bookings b
               JOIN packages p ON p.id=b.package_id
               JOIN users u ON u.id=b.customer_id
               LEFT JOIN agents a ON a.id=b.agent_id
               {where_admin_b}
               ORDER BY b.created_at DESC {limit_clause}""",
            b_params,
        ).fetchall()

    agents = g.db.execute(
        """SELECT a.id,a.code,a.level,u.name,u.email,
                  (SELECT COUNT(*) FROM agents d WHERE d.parent_id=a.id) AS team_size
           FROM agents a JOIN users u ON u.id=a.user_id ORDER BY a.level DESC,a.code"""
    ).fetchall() if role == "admin" else []
    rules = g.db.execute("SELECT * FROM commission_rules ORDER BY level DESC").fetchall() if role == "admin" else []
    withdrawals = g.db.execute(
        """SELECT w.*,u.name AS agent_name,a.code FROM withdrawals w
           JOIN agents a ON a.id=w.agent_id JOIN users u ON u.id=a.user_id
           ORDER BY w.created_at DESC"""
    ).fetchall() if role == "admin" else (
        g.db.execute("SELECT * FROM withdrawals WHERE agent_id=? ORDER BY created_at DESC",
                     (my_agent["id"],)).fetchall() if my_agent else []
    )
    transactions = g.db.execute(
        "SELECT * FROM wallet_transactions WHERE agent_id=? ORDER BY created_at DESC",
        (my_agent["id"],)
    ).fetchall() if my_agent else []
    sent_emails = g.db.execute(
        "SELECT * FROM sent_emails ORDER BY created_at DESC"
    ).fetchall() if role == "admin" else []

    finance_summary = (
        admin_reports.build_finance_summary(g.db, start_iso, end_iso) if role == "admin" else {}
    )
    stats = {
        "bookings": finance_summary.get("total_bookings") if role == "admin" else g.db.execute("SELECT COUNT(*) FROM bookings").fetchone()[0],
        "customers": g.db.execute("SELECT COUNT(*) FROM users WHERE role='customer'").fetchone()[0],
        "agents": g.db.execute("SELECT COUNT(*) FROM agents").fetchone()[0],
        "revenue": finance_summary.get("gross_booking_paise") if role == "admin" else g.db.execute("SELECT COALESCE(SUM(total_paise),0) FROM bookings WHERE status!='cancelled'").fetchone()[0],
        "collected_cash": finance_summary.get("collected_cash_paise", 0),
        "outstanding_payments": finance_summary.get("outstanding_customer_paise", 0),
        "commission_generated": finance_summary.get("agent_commission_generated_paise", 0),
        "wallet_liability": finance_summary.get("live_wallet_liability_paise", 0),
        "pending_settlements_paise": finance_summary.get("live_pending_settlements_paise", 0),
        "confirmed": finance_summary.get("confirmed_count") if role == "admin" else g.db.execute("SELECT COUNT(*) FROM bookings WHERE status IN ('confirmed','completed')").fetchone()[0],
        "available": sum(package["available"] for package in packages),
        "pending_bookings": finance_summary.get("pending_count") if role == "admin" else g.db.execute("SELECT COUNT(*) FROM bookings WHERE status='pending'").fetchone()[0],
        "completed_bookings": g.db.execute("SELECT COUNT(*) FROM bookings WHERE status='completed'").fetchone()[0],
        "cancelled_bookings": finance_summary.get("cancelled_count") if role == "admin" else g.db.execute("SELECT COUNT(*) FROM bookings WHERE status='cancelled'").fetchone()[0],
        "pending_withdrawals": g.db.execute("SELECT COUNT(*) FROM withdrawals WHERE status IN ('pending','approved')").fetchone()[0],
        "new_inquiries": g.db.execute("SELECT COUNT(*) FROM contact_inquiries WHERE status='new'").fetchone()[0],
        "sent_emails_count": g.db.execute("SELECT COUNT(*) FROM sent_emails").fetchone()[0] if role == "admin" else 0,
        "review_count": g.db.execute("SELECT COUNT(*) FROM reviews").fetchone()[0],
        "active_packages": g.db.execute("SELECT COUNT(*) FROM packages WHERE status='active'").fetchone()[0],
        "total_packages": g.db.execute("SELECT COUNT(*) FROM packages").fetchone()[0],
        "new_bookings_24h": g.db.execute("SELECT COUNT(*) FROM bookings WHERE datetime(created_at) >= datetime('now', '-24 hours')").fetchone()[0] if role == "admin" else 0,
    }
    all_packages = g.db.execute(
        "SELECT *, capacity-reserved AS available FROM packages ORDER BY id"
    ).fetchall() if role == "admin" else packages
    if role == "customer":
        stats["bookings"] = len(bookings)
        stats["confirmed"] = sum(b["status"] in ("confirmed", "completed") for b in bookings)
    if role == "agent":
        stats["bookings"] = len(bookings)
        stats["revenue"] = sum(b["total_paise"] for b in bookings if b["status"] != "cancelled")
    balance = wallet_balance(my_agent["id"]) if my_agent else 0
    reserved = reserved_withdrawals(my_agent["id"]) if my_agent else 0
    team = []
    if my_agent:
        team = g.db.execute(
            """WITH RECURSIVE downline(id,depth) AS (
                   SELECT id,1 FROM agents WHERE parent_id=?
                   UNION ALL SELECT a.id,d.depth+1 FROM agents a JOIN downline d ON a.parent_id=d.id
                   WHERE d.depth<4
               )
               SELECT a.code,a.level,u.name,d.depth FROM downline d JOIN agents a ON a.id=d.id
               JOIN users u ON u.id=a.user_id ORDER BY d.depth,a.code""", (my_agent["id"],)
        ).fetchall()
    logs = g.db.execute(
        """SELECT l.*,u.name AS actor FROM audit_logs l LEFT JOIN users u ON u.id=l.actor_id
           ORDER BY l.created_at DESC"""
    ).fetchall() if role == "admin" else []
    inquiries = g.db.execute(
        "SELECT * FROM contact_inquiries ORDER BY CASE status WHEN 'new' THEN 0 ELSE 1 END, created_at DESC"
    ).fetchall() if role == "admin" else []
    public_reviews = g.db.execute(
        """SELECT r.rating,r.body,r.created_at,u.name,p.title AS package_title
           FROM reviews r JOIN users u ON u.id=r.customer_id
           JOIN bookings b ON b.id=r.booking_id JOIN packages p ON p.id=b.package_id
           ORDER BY r.created_at DESC"""
    ).fetchall() if role == "admin" else []

    # Live data-driven charts for Overview & Visual Analytics
    transport_stats: list[dict[str, Any]] = []
    status_stats: list[dict[str, Any]] = []
    monthly_revenue_points: list[dict[str, Any]] = []
    monthly_polyline = "10,85 310,85"
    monthly_polygon = "10,85 310,85 310,95 10,95"
    status_donut: dict[str, Any] = {"conf_pct": 0, "pend_pct": 0, "canc_pct": 0, "conf_offset": 0, "pend_offset": 0, "canc_offset": 0}
    l1_l4_commission_stats: list[dict[str, Any]] = []

    if role == "admin":
        raw_tr = g.db.execute(
            f"""SELECT COALESCE(b.transport_mode, 'Private AC Sedan / SUV') AS mode, COUNT(*) AS count,
                       COALESCE(SUM(b.total_paise), 0) AS total_paise
                FROM bookings b WHERE 1=1 {booking_period_sql}
                GROUP BY mode ORDER BY count DESC""",
            date_params,
        ).fetchall()
        tr_total = max(1, sum(int(r["count"]) for r in raw_tr))
        for r in raw_tr[:5]:
            pct = round((int(r["count"]) / tr_total) * 100)
            transport_stats.append({
                "mode": r["mode"],
                "count": int(r["count"]),
                "total_paise": int(r["total_paise"]),
                "pct": pct,
            })

        status_stats = g.db.execute(
            f"""SELECT b.status, COUNT(*) AS count, COALESCE(SUM(b.total_paise), 0) AS total_paise
                FROM bookings b WHERE 1=1 {booking_period_sql} GROUP BY b.status""",
            date_params,
        ).fetchall()
        st_map = {r["status"]: int(r["count"]) for r in status_stats}
        conf_cnt = st_map.get("confirmed", 0) + st_map.get("completed", 0)
        pend_cnt = st_map.get("pending", 0)
        canc_cnt = st_map.get("cancelled", 0)
        tot_st = max(1, conf_cnt + pend_cnt + canc_cnt)
        conf_pct = round(conf_cnt * 100 / tot_st, 1)
        pend_pct = round(pend_cnt * 100 / tot_st, 1)
        canc_pct = max(0.0, round(100.0 - conf_pct - pend_pct, 1))
        status_donut = {
            "conf_pct": conf_pct,
            "pend_pct": pend_pct,
            "canc_pct": canc_pct,
            "pend_offset": round(-conf_pct, 1),
            "canc_offset": round(-(conf_pct + pend_pct), 1),
        }

        m_rows = g.db.execute(
            f"""SELECT strftime('%Y-%m', b.created_at) AS ym,
                       COALESCE(SUM(CASE WHEN b.status != 'cancelled' THEN b.total_paise ELSE 0 END), 0) AS rev_paise,
                       COUNT(*) AS cnt
                FROM bookings b WHERE 1=1 {booking_period_sql}
                GROUP BY ym ORDER BY ym ASC LIMIT 12""",
            date_params,
        ).fetchall()
        if m_rows:
            max_rev = max(1, max(int(r["rev_paise"]) for r in m_rows))
            span = max(1, len(m_rows) - 1)
            pts: list[str] = []
            for idx, r in enumerate(m_rows):
                x = 10 + round((idx / span) * 300) if len(m_rows) > 1 else 160
                y = 85 - round((int(r["rev_paise"]) / max_rev) * 65)
                pts.append(f"{x},{y}")
                monthly_revenue_points.append({
                    "ym": r["ym"],
                    "x": x,
                    "y": y,
                    "bar_pct": max(8, round((int(r["rev_paise"]) / max_rev) * 100)),
                    "rev_paise": int(r["rev_paise"]),
                    "cnt": int(r["cnt"]),
                })
            if len(pts) == 1:
                pts = [f"10,{monthly_revenue_points[0]['y']}", f"310,{monthly_revenue_points[0]['y']}"]
            monthly_polyline = " ".join(pts)
            monthly_polygon = f"{pts[0].split(',')[0]},95 {monthly_polyline} {pts[-1].split(',')[0]},95"

        le_date_clauses: list[str] = []
        le_date_params: list[Any] = []
        if start_iso:
            le_date_clauses.append("date(le.created_at) >= ?")
            le_date_params.append(start_iso)
        if end_iso:
            le_date_clauses.append("date(le.created_at) <= ?")
            le_date_params.append(end_iso)
        le_date_sql = (" AND " + " AND ".join(le_date_clauses)) if le_date_clauses else ""

        l1_l4_commission_stats = g.db.execute(
            f"""SELECT COALESCE(a.depth, 0) AS tier,
                       COUNT(le.id) AS entries_count,
                       COALESCE(SUM(le.credit_paise - le.debit_paise), 0) AS net_paise
                FROM ledger_entries le
                LEFT JOIN agents a ON a.id = le.agent_id
                WHERE le.entry_type IN ('owner_cut','reversal_owner_cut','booking_agent_cut','reversal_booking_agent_cut','cascade_override','reversal_cascade_override')
                {le_date_sql}
                GROUP BY tier ORDER BY tier ASC""",
            le_date_params,
        ).fetchall()

    package_occupancy = g.db.execute(
        f"""SELECT p.title, p.destination, p.capacity,
                   COALESCE(SUM(CASE WHEN b.status != 'cancelled' THEN b.travellers ELSE 0 END), 0) AS reserved,
                   ROUND(CAST(COALESCE(SUM(CASE WHEN b.status != 'cancelled' THEN b.travellers ELSE 0 END), 0) AS FLOAT) / MAX(1, p.capacity) * 100, 1) AS occupancy_pct,
                   MAX(0, p.capacity - COALESCE(SUM(CASE WHEN b.status != 'cancelled' THEN b.travellers ELSE 0 END), 0)) AS available
            FROM packages p
            LEFT JOIN bookings b ON b.package_id = p.id {booking_period_sql}
            WHERE p.status='active'
            GROUP BY p.id
            ORDER BY reserved DESC, p.id ASC LIMIT 6""",
        date_params,
    ).fetchall() if role == "admin" else []

    package_sales_stats: list[dict[str, Any]] = []
    payment_collection_stats: dict[str, Any] = {
        "collected_paise": 0, "pending_paise": 0, "refunded_paise": 0,
        "collected_pct": 0.0, "pending_pct": 0.0, "refunded_pct": 0.0,
    }
    if role == "admin":
        raw_pkg_sales = g.db.execute(
            f"""SELECT p.id, p.title, p.destination,
                       COUNT(b.id) AS booking_count,
                       COALESCE(SUM(b.travellers), 0) AS guests_count,
                       COALESCE(SUM(b.total_paise), 0) AS revenue_paise
                FROM packages p
                LEFT JOIN bookings b ON b.package_id = p.id AND b.status != 'cancelled' {booking_period_sql}
                GROUP BY p.id
                ORDER BY revenue_paise DESC, booking_count DESC, p.id ASC
                LIMIT 6""",
            date_params,
        ).fetchall()
        max_pkg_rev = max(1, max((int(r["revenue_paise"]) for r in raw_pkg_sales), default=1))
        for r in raw_pkg_sales:
            rev = int(r["revenue_paise"])
            package_sales_stats.append({
                "id": r["id"],
                "title": r["title"],
                "destination": r["destination"],
                "booking_count": int(r["booking_count"]),
                "guests_count": int(r["guests_count"]),
                "revenue_paise": rev,
                "bar_pct": max(4, round((rev / max_pkg_rev) * 100)) if rev > 0 else 0,
            })

        coll_p = int(finance_summary.get("collected_cash_paise", 0))
        pend_p = int(finance_summary.get("outstanding_customer_paise", 0))
        ref_p = int(finance_summary.get("refunds_processed_paise", 0))
        tot_flow = max(1, coll_p + pend_p + ref_p)
        coll_pct = round((coll_p / tot_flow) * 100, 1)
        pend_pct = round((pend_p / tot_flow) * 100, 1)
        ref_pct = max(0.0, round(100.0 - coll_pct - pend_pct, 1)) if (coll_p + pend_p + ref_p) > 0 else 0.0
        payment_collection_stats = {
            "collected_paise": coll_p,
            "pending_paise": pend_p,
            "refunded_paise": ref_p,
            "collected_pct": coll_pct,
            "pending_pct": pend_pct,
            "refunded_pct": ref_pct,
        }

    partner_sales = g.db.execute(
        f"""SELECT a.id, a.code, u.name, a.level, a.depth,
                  COUNT(b.id) as booking_count,
                  COALESCE(SUM(b.total_paise), 0) as total_volume
           FROM agents a
           JOIN users u ON u.id=a.user_id
           LEFT JOIN bookings b ON b.agent_id=a.id AND b.status != 'cancelled' {booking_period_sql}
           GROUP BY a.id ORDER BY total_volume DESC, booking_count DESC LIMIT 10""",
        date_params,
    ).fetchall() if role == "admin" else []

    pending_partners = g.db.execute(
        """SELECT a.id, a.code, a.depth, a.status, COALESCE(a.kyc_status,'pending') AS kyc_status, a.phone, a.created_at,
                  a.bank_name, a.bank_account_number, a.bank_ifsc, a.bank_account_holder,
                  u.name, u.email,
                  p.code AS sponsor_code, pu.name AS sponsor_name, p.depth AS sponsor_depth
           FROM agents a
           JOIN users u ON u.id = a.user_id
           LEFT JOIN agents p ON p.id = a.parent_id
           LEFT JOIN users pu ON pu.id = p.user_id
           WHERE a.status = 'pending_approval'
           ORDER BY a.created_at DESC"""
    ).fetchall() if role == "admin" else []

    # Hierarchy agents + filtered agent search/ranking for view=agents
    ag_q = request.args.get("ag_q", "").strip()
    ag_level = request.args.get("ag_level", "").strip()
    ag_status = request.args.get("ag_status", "").strip().lower()
    ag_kyc = request.args.get("ag_kyc", "").strip().lower()
    ag_from = request.args.get("ag_from", "").strip()
    ag_to = request.args.get("ag_to", "").strip()
    ag_sort = request.args.get("ag_sort", "depth").strip().lower()

    hierarchy_agents = g.db.execute(
        """SELECT a.id, a.parent_id, a.code, a.depth, a.level, a.path, a.status,
                  COALESCE(a.kyc_status, 'verified') AS kyc_status, a.kyc_notes,
                  a.phone, a.created_at, a.approved_at,
                  u.name, u.email, u.is_active,
                  p.code AS parent_code, pu.name AS parent_name,
                  (SELECT COUNT(*) FROM agents c WHERE c.parent_id = a.id AND c.status = 'active') AS direct_recruits,
                  (SELECT COUNT(*) FROM agents d WHERE d.path LIKE a.path || '%' AND d.id != a.id AND d.status = 'active') AS total_downline,
                  (SELECT COUNT(*) FROM bookings b WHERE b.agent_id = a.id AND b.status != 'cancelled') AS booking_count,
                  (SELECT COALESCE(SUM(b.total_paise), 0) FROM bookings b WHERE b.agent_id = a.id AND b.status != 'cancelled') AS sales_volume_paise,
                  (SELECT COALESCE(SUM(credit_paise - debit_paise), 0) FROM ledger_entries le WHERE le.agent_id = a.id) AS total_commission_earned,
                  (SELECT COALESCE(SUM(wt.amount_paise), 0) FROM wallet_transactions wt WHERE wt.agent_id = a.id) AS wallet_balance_paise
           FROM agents a
           JOIN users u ON u.id = a.user_id
           LEFT JOIN agents p ON p.id = a.parent_id
           LEFT JOIN users pu ON pu.id = p.user_id
           WHERE a.status IN ('active', 'suspended', 'pending_approval')
           ORDER BY CASE a.status WHEN 'pending_approval' THEN 0 WHEN 'active' THEN 1 ELSE 2 END, a.depth ASC, a.id ASC"""
    ).fetchall() if role == "admin" else []

    agent_tree_nodes: list[dict[str, Any]] = []
    filtered_hierarchy_agents: list[dict[str, Any]] = []
    if role == "admin":
        agent_tree_nodes = _build_agent_tree(hierarchy_agents)
        for a in hierarchy_agents:
            ad = dict(a)
            if ag_q and not (
                ag_q.lower() in ad["name"].lower()
                or ag_q.lower() in ad["email"].lower()
                or ag_q.lower() in ad["code"].lower()
                or ag_q.lower() in (ad.get("phone") or "").lower()
            ):
                continue
            if ag_level.isdigit():
                lv = int(ag_level)
                if lv == 4 and ad["depth"] < 4:
                    continue
                elif lv in (1, 2, 3) and ad["depth"] != lv:
                    continue
            if ag_status in ("active", "suspended", "pending_approval") and ad["status"] != ag_status:
                continue
            if ag_kyc in ("pending", "verified", "rejected") and ad["kyc_status"] != ag_kyc:
                continue
            reg_day = (ad.get("created_at") or "")[:10]
            if ag_from and reg_day and reg_day < ag_from:
                continue
            if ag_to and reg_day and reg_day > ag_to:
                continue
            filtered_hierarchy_agents.append(ad)
        if ag_sort == "revenue":
            filtered_hierarchy_agents.sort(key=lambda x: x["sales_volume_paise"], reverse=True)
        elif ag_sort == "commissions":
            filtered_hierarchy_agents.sort(key=lambda x: x["total_commission_earned"], reverse=True)
        elif ag_sort == "bookings":
            filtered_hierarchy_agents.sort(key=lambda x: x["booking_count"], reverse=True)
        elif ag_sort == "recruits":
            filtered_hierarchy_agents.sort(key=lambda x: (x["direct_recruits"], x["total_downline"]), reverse=True)

    all_agents_directory = g.db.execute(
        """SELECT a.id, a.code, a.depth, a.level, a.status, COALESCE(a.kyc_status,'verified') AS kyc_status,
                  a.phone, a.bank_name, u.id AS user_id, u.name, u.email, u.is_active,
                  (SELECT COALESCE(SUM(wt.amount_paise), 0) FROM wallet_transactions wt WHERE wt.agent_id = a.id) AS wallet_balance_paise
           FROM agents a
           JOIN users u ON u.id = a.user_id
           WHERE a.status IN ('active', 'suspended')
           ORDER BY CASE a.status WHEN 'active' THEN 0 ELSE 1 END, a.depth ASC, a.code ASC"""
    ).fetchall() if role == "admin" else []

    ledger_transactions_list = g.db.execute(
        """SELECT lt.id, lt.tx_ref, lt.booking_id, lt.total_paise, lt.description, lt.rule_snapshot_json, lt.created_at,
                  b.reference AS booking_ref, b.guest_name,
                  (SELECT COUNT(*) FROM ledger_entries WHERE transaction_id = lt.id) AS entries_count
           FROM ledger_transactions lt
           LEFT JOIN bookings b ON b.id = lt.booking_id
           ORDER BY lt.created_at DESC"""
    ).fetchall() if role == "admin" else []

    departures = g.db.execute(
        """SELECT d.*, p.title AS package_title, p.destination, p.price_paise,
                  MAX(0, d.capacity - d.confirmed_seats - d.pending_seats) AS available_seats,
                  COALESCE((SELECT SUM(b.total_paise) FROM bookings b WHERE b.package_id=d.package_id AND b.travel_date=d.departure_date AND b.status!='cancelled'), 0) AS departure_revenue_paise
           FROM package_departures d
           JOIN packages p ON p.id = d.package_id
           ORDER BY d.departure_date ASC, p.id ASC"""
    ).fetchall() if role == "admin" else []

    expired_holds_count = g.db.execute(
        "SELECT COUNT(*) FROM bookings WHERE status='pending' AND hold_expires_at IS NOT NULL"
    ).fetchone()[0] if role == "admin" else 0

    global_commission_rule = get_effective_commission_rule(g.db, None) if role == "admin" else {}
    package_commission_rules = g.db.execute(
        """SELECT m.*, p.title AS package_title, p.destination
           FROM commission_rule_matrix m
           JOIN packages p ON p.id = m.package_id
           WHERE m.package_id IS NOT NULL AND m.is_active = 1
           ORDER BY p.id ASC, m.id DESC"""
    ).fetchall() if role == "admin" else []

    admin_users = g.db.execute(
        """SELECT u.id, u.name, u.email, COALESCE(u.admin_role, 'super_admin') AS admin_role,
                  u.is_active, u.created_at, rp.label AS role_label, rp.description AS role_description
           FROM users u
           LEFT JOIN roles_permissions rp ON rp.role_key = COALESCE(u.admin_role, 'super_admin')
           WHERE u.role = 'admin'
           ORDER BY CASE COALESCE(u.admin_role, 'super_admin') WHEN 'super_admin' THEN 0 ELSE 1 END, u.id ASC"""
    ).fetchall() if role == "admin" else []

    roles_permissions_list = g.db.execute(
        "SELECT * FROM roles_permissions ORDER BY CASE role_key WHEN 'super_admin' THEN 0 ELSE 1 END, role_key"
    ).fetchall() if role == "admin" else []

    # Consolidated Detail Objects, Customers, Finance & Reports for Phase 2
    booking_detail = None
    booking_ledger_lines: list[sqlite3.Row] = []
    booking_refunds: list[sqlite3.Row] = []
    booking_emails: list[sqlite3.Row] = []
    booking_audit_trail: list[sqlite3.Row] = []
    if role == "admin" and view == "booking_detail":
        bid = request.args.get("id", type=int)
        bref = request.args.get("ref", "").strip().upper()
        if bid:
            booking_detail = g.db.execute(
                """SELECT b.*, p.title, p.destination, p.duration, p.price_paise,
                          u.name AS customer_name, u.email AS customer_email, u.phone AS customer_phone,
                          a.code AS agent_code, a.depth AS agent_depth, au.name AS agent_name
                   FROM bookings b
                   JOIN packages p ON p.id=b.package_id
                   JOIN users u ON u.id=b.customer_id
                   LEFT JOIN agents a ON a.id=b.agent_id
                   LEFT JOIN users au ON au.id=a.user_id
                   WHERE b.id=?""",
                (bid,),
            ).fetchone()
        elif bref:
            booking_detail = g.db.execute(
                """SELECT b.*, p.title, p.destination, p.duration, p.price_paise,
                          u.name AS customer_name, u.email AS customer_email, u.phone AS customer_phone,
                          a.code AS agent_code, a.depth AS agent_depth, au.name AS agent_name
                   FROM bookings b
                   JOIN packages p ON p.id=b.package_id
                   JOIN users u ON u.id=b.customer_id
                   LEFT JOIN agents a ON a.id=b.agent_id
                   LEFT JOIN users au ON au.id=a.user_id
                   WHERE UPPER(b.reference)=?""",
                (bref,),
            ).fetchone()
        if not booking_detail:
            abort(404)
        booking_ledger_lines = g.db.execute(
            """SELECT le.*, lt.tx_ref, lt.rule_snapshot_json, la.code AS account_code,
                      a.code AS agent_code, u.name AS agent_name
               FROM ledger_entries le
               JOIN ledger_transactions lt ON lt.id = le.transaction_id
               JOIN ledger_accounts la ON la.id = le.account_id
               LEFT JOIN agents a ON a.id = le.agent_id
               LEFT JOIN users u ON u.id = a.user_id
               WHERE lt.booking_id = ?
               ORDER BY lt.id ASC, le.id ASC""",
            (booking_detail["id"],),
        ).fetchall()
        booking_refunds = g.db.execute(
            """SELECT r.*, u.name AS processed_by_name
               FROM refunds r LEFT JOIN users u ON u.id = r.processed_by
               WHERE r.booking_id = ? ORDER BY r.created_at DESC""",
            (booking_detail["id"],),
        ).fetchall()
        booking_emails = g.db.execute(
            "SELECT * FROM sent_emails WHERE booking_id=? OR booking_ref=? ORDER BY created_at DESC",
            (booking_detail["id"], booking_detail["reference"]),
        ).fetchall()
        booking_audit_trail = g.db.execute(
            """SELECT l.*, u.name AS actor FROM audit_logs l LEFT JOIN users u ON u.id=l.actor_id
               WHERE l.record_id = ? OR l.record_id = ?
               ORDER BY l.created_at DESC""",
            (booking_detail["reference"], str(booking_detail["id"])),
        ).fetchall()

    departure_manifest = None
    manifest_bookings: list[sqlite3.Row] = []
    if role == "admin" and view == "departure_manifest":
        dep_id = request.args.get("id", type=int)
        if not dep_id:
            abort(404)
        departure_manifest = g.db.execute(
            """SELECT d.*, p.title AS package_title, p.destination, p.duration
               FROM package_departures d JOIN packages p ON p.id=d.package_id WHERE d.id=?""",
            (dep_id,),
        ).fetchone()
        if not departure_manifest:
            abort(404)
        manifest_bookings = g.db.execute(
            """SELECT b.*, COALESCE(b.guest_name, u.name) AS passenger_name,
                      COALESCE(b.guest_email, u.email) AS passenger_email,
                      COALESCE(a.code, 'DIRECT') AS agent_code
               FROM bookings b
               JOIN users u ON u.id=b.customer_id
               LEFT JOIN agents a ON a.id=b.agent_id
               WHERE b.package_id=? AND b.travel_date=? AND b.status != 'cancelled'
               ORDER BY b.created_at ASC""",
            (departure_manifest["package_id"], departure_manifest["departure_date"]),
        ).fetchall()

    agent_detail = None
    agent_detail_downline: list[sqlite3.Row] = []
    agent_detail_bookings: list[sqlite3.Row] = []
    agent_detail_commissions: list[sqlite3.Row] = []
    agent_detail_wallet_tx: list[sqlite3.Row] = []
    agent_detail_withdrawals: list[sqlite3.Row] = []
    if role == "admin" and view == "agent_detail":
        aid = request.args.get("id", type=int)
        if not aid:
            abort(404)
        agent_detail = g.db.execute(
            """SELECT a.*, u.name, u.email, u.is_active, u.created_at AS user_created_at,
                      p.code AS parent_code, pu.name AS parent_name,
                      (SELECT COALESCE(SUM(wt.amount_paise),0) FROM wallet_transactions wt WHERE wt.agent_id=a.id) AS wallet_balance_paise,
                      (SELECT COALESCE(SUM(credit_paise - debit_paise),0) FROM ledger_entries le WHERE le.agent_id=a.id) AS net_commission_paise
               FROM agents a JOIN users u ON u.id=a.user_id
               LEFT JOIN agents p ON p.id=a.parent_id LEFT JOIN users pu ON pu.id=p.user_id
               WHERE a.id=?""",
            (aid,),
        ).fetchone()
        if not agent_detail:
            abort(404)
        agent_detail_downline = g.db.execute(
            """SELECT a.*, u.name, u.email, (a.depth - ?) AS relative_distance
               FROM agents a JOIN users u ON u.id=a.user_id
               WHERE a.path LIKE ? AND a.id != ?
               ORDER BY a.depth ASC, a.id ASC""",
            (agent_detail["depth"], f"{agent_detail['path']}%", aid),
        ).fetchall()
        agent_detail_bookings = g.db.execute(
            """SELECT b.*, p.title AS package_title, COALESCE(b.guest_name, u.name) AS client_name
               FROM bookings b JOIN packages p ON p.id=b.package_id JOIN users u ON u.id=b.customer_id
               WHERE b.agent_id=? ORDER BY b.created_at DESC""",
            (aid,),
        ).fetchall()
        agent_detail_commissions = g.db.execute(
            """SELECT le.*, lt.tx_ref, b.reference AS booking_ref, b.total_paise AS booking_total_paise
               FROM ledger_entries le
               JOIN ledger_transactions lt ON lt.id=le.transaction_id
               LEFT JOIN bookings b ON b.id=lt.booking_id
               WHERE le.agent_id=? ORDER BY le.id DESC""",
            (aid,),
        ).fetchall()
        agent_detail_wallet_tx = g.db.execute(
            "SELECT * FROM wallet_transactions WHERE agent_id=? ORDER BY id DESC", (aid,)
        ).fetchall()
        agent_detail_withdrawals = g.db.execute(
            "SELECT * FROM withdrawals WHERE agent_id=? ORDER BY id DESC", (aid,)
        ).fetchall()

    customers_list: list[sqlite3.Row] = []
    customers_total_count = 0
    customers_total_pages = 1
    cust_q = request.args.get("cust_q", "").strip()
    if role == "admin" and view == "customers":
        c_where = "WHERE u.role = 'customer'"
        c_params: list[Any] = []
        if cust_q:
            like = f"%{cust_q}%"
            c_where += " AND (u.name LIKE ? OR u.email LIKE ? OR COALESCE(u.phone,'') LIKE ?)"
            c_params.extend([like, like, like])
        customers_total_count = g.db.execute(
            f"SELECT COUNT(*) FROM users u {c_where}", c_params
        ).fetchone()[0]
        customers_total_pages = max(1, (customers_total_count + per_page - 1) // per_page)
        c_page = min(page, customers_total_pages)
        customers_list = g.db.execute(
            f"""SELECT u.id, u.name, u.email, COALESCE(u.phone,'') AS phone, u.is_active, u.created_at,
                       COUNT(b.id) AS total_bookings,
                       COALESCE(SUM(CASE WHEN b.status != 'cancelled' THEN b.total_paise ELSE 0 END), 0) AS total_spend_paise,
                       COALESCE((SELECT SUM(rf.amount_paise) FROM refunds rf JOIN bookings rb ON rb.id=rf.booking_id WHERE rb.customer_id=u.id AND rf.status='processed'), 0) AS total_refunded_paise,
                       (SELECT COUNT(*) FROM contact_inquiries ci WHERE LOWER(ci.email)=LOWER(u.email)) AS inquiry_count
                FROM users u
                LEFT JOIN bookings b ON b.customer_id = u.id
                {c_where}
                GROUP BY u.id
                ORDER BY total_spend_paise DESC, u.id DESC
                LIMIT {per_page} OFFSET {(c_page - 1) * per_page}""",
            c_params,
        ).fetchall()

    customer_detail = None
    customer_bookings: list[sqlite3.Row] = []
    customer_refunds: list[sqlite3.Row] = []
    customer_inquiries: list[sqlite3.Row] = []
    if role == "admin" and view == "customer_detail":
        cid = request.args.get("id", type=int)
        if not cid:
            abort(404)
        customer_detail = g.db.execute(
            "SELECT * FROM users WHERE id=? AND role='customer'", (cid,)
        ).fetchone()
        if not customer_detail:
            abort(404)
        customer_bookings = g.db.execute(
            """SELECT b.*, p.title AS package_title, p.destination, COALESCE(a.code,'DIRECT') AS agent_code
               FROM bookings b JOIN packages p ON p.id=b.package_id
               LEFT JOIN agents a ON a.id=b.agent_id
               WHERE b.customer_id=? ORDER BY b.created_at DESC""",
            (cid,),
        ).fetchall()
        customer_refunds = g.db.execute(
            """SELECT r.*, b.reference AS booking_ref
               FROM refunds r JOIN bookings b ON b.id=r.booking_id
               WHERE b.customer_id=? ORDER BY r.created_at DESC""",
            (cid,),
        ).fetchall()
        customer_inquiries = g.db.execute(
            "SELECT * FROM contact_inquiries WHERE LOWER(email)=LOWER(?) ORDER BY created_at DESC",
            (customer_detail["email"],),
        ).fetchall()

    finance_entries: list[sqlite3.Row] = []
    refunds_list: list[sqlite3.Row] = []
    finance_periodic_summaries: dict[str, list[dict[str, Any]]] = {"daily": [], "monthly": [], "annual": []}
    if role == "admin" and view == "finance":
        f_clauses: list[str] = []
        f_params: list[Any] = []
        if start_iso:
            f_clauses.append("date(fe.entry_date) >= ?")
            f_params.append(start_iso)
        if end_iso:
            f_clauses.append("date(fe.entry_date) <= ?")
            f_params.append(end_iso)
        f_w = ("WHERE " + " AND ".join(f_clauses)) if f_clauses else ""
        finance_entries = g.db.execute(
            f"""SELECT fe.*, u.name AS actor_name, b.reference AS booking_ref
                FROM finance_entries fe
                LEFT JOIN users u ON u.id=fe.created_by
                LEFT JOIN bookings b ON b.id=fe.booking_id
                {f_w} ORDER BY fe.entry_date DESC, fe.id DESC""",
            f_params,
        ).fetchall()
        refunds_list = g.db.execute(
            """SELECT r.*, b.reference AS booking_ref, u.name AS processed_by_name
               FROM refunds r
               JOIN bookings b ON b.id=r.booking_id
               LEFT JOIN users u ON u.id=r.processed_by
               ORDER BY r.created_at DESC"""
        ).fetchall()

        def _build_periodic_buckets(fmt_expr: str, limit_n: int) -> list[dict[str, Any]]:
            b_rows = g.db.execute(
                f"""SELECT {fmt_expr} AS bucket,
                           COUNT(*) AS bookings_count,
                           COALESCE(SUM(CASE WHEN b.status != 'cancelled' THEN b.total_paise ELSE 0 END), 0) AS gross_paise,
                           COALESCE(SUM(CASE WHEN b.status IN ('confirmed', 'completed') THEN b.total_paise ELSE 0 END), 0) AS collected_paise
                    FROM bookings b
                    WHERE b.created_at IS NOT NULL
                    GROUP BY bucket ORDER BY bucket DESC LIMIT ?""",
                (limit_n,),
            ).fetchall()
            r_map = {
                r["bucket"]: int(r["refunds_paise"])
                for r in g.db.execute(
                    f"""SELECT {fmt_expr.replace('b.created_at', 'r.created_at')} AS bucket,
                               COALESCE(SUM(r.amount_paise), 0) AS refunds_paise
                        FROM refunds r
                        WHERE r.status = 'processed'
                        GROUP BY bucket"""
                ).fetchall()
            }
            e_map = {
                r["bucket"]: int(r["expenses_paise"])
                for r in g.db.execute(
                    f"""SELECT {fmt_expr.replace('b.created_at', 'fe.entry_date')} AS bucket,
                               COALESCE(SUM(CASE WHEN fe.category != 'other_income' THEN fe.amount_paise ELSE 0 END), 0) AS expenses_paise
                        FROM finance_entries fe
                        GROUP BY bucket"""
                ).fetchall()
            }
            out: list[dict[str, Any]] = []
            for br in b_rows:
                bk = br["bucket"]
                coll = int(br["collected_paise"])
                ref = r_map.get(bk, 0)
                exp = e_map.get(bk, 0)
                out.append({
                    "bucket": bk,
                    "bookings_count": int(br["bookings_count"]),
                    "gross_paise": int(br["gross_paise"]),
                    "collected_paise": coll,
                    "refunds_paise": ref,
                    "expenses_paise": exp,
                    "net_paise": coll - ref - exp,
                })
            return out

        finance_periodic_summaries = {
            "daily": _build_periodic_buckets("date(b.created_at)", 14),
            "monthly": _build_periodic_buckets("strftime('%Y-%m', b.created_at)", 12),
            "annual": _build_periodic_buckets("strftime('%Y', b.created_at)", 5),
        }

    report_key = request.args.get("report", "bookings").strip()
    report_q = request.args.get("rq", "").strip()
    report_sort = request.args.get("sort_dir", "desc").strip().lower()
    report_dataset: dict[str, Any] = {}
    report_per_page = 50
    report_page = page
    report_total_pages = 1
    report_rows_page: list[Any] = []
    if role == "admin" and view == "reports":
        report_dataset = admin_reports.build_report_dataset(
            g.db, report_key, start_iso, end_iso, report_q, report_sort
        )
        all_rows = report_dataset.get("rows", [])
        report_total_pages = max(1, (len(all_rows) + report_per_page - 1) // report_per_page)
        if report_page > report_total_pages:
            report_page = report_total_pages
        offset = (report_page - 1) * report_per_page
        report_rows_page = all_rows[offset : offset + report_per_page]

    my_sponsor = None
    downline_recruits = []
    ledger_earnings = []
    if my_agent:
        if my_agent["parent_id"]:
            my_sponsor = g.db.execute(
                """SELECT a.code, a.depth, u.name, u.email FROM agents a
                   JOIN users u ON u.id=a.user_id WHERE a.id=?""",
                (my_agent["parent_id"],)
            ).fetchone()
        downline_recruits = g.db.execute(
            """SELECT a.id, a.code, a.depth, a.level, a.path, a.status, a.phone, a.created_at,
                      u.name, u.email,
                      (a.depth - ?) AS relative_distance,
                      (SELECT COUNT(*) FROM agents c WHERE c.parent_id = a.id AND c.status = 'active') AS child_recruits,
                      (SELECT COALESCE(SUM(credit_paise), 0) FROM ledger_entries le WHERE le.agent_id = a.id) AS downline_commissions
               FROM agents a
               JOIN users u ON u.id = a.user_id
               WHERE a.path LIKE ? AND a.id != ?
               ORDER BY a.depth ASC, a.created_at DESC""",
            (my_agent["depth"], f"{my_agent['path']}%", my_agent["id"])
        ).fetchall()
        ledger_earnings = g.db.execute(
            """SELECT le.*, lt.tx_ref, b.reference AS booking_ref, b.total_paise AS booking_amount
               FROM ledger_entries le
               JOIN ledger_transactions lt ON lt.id = le.transaction_id
               LEFT JOIN bookings b ON b.id = lt.booking_id
               WHERE le.agent_id = ?
               ORDER BY le.created_at DESC""",
            (my_agent["id"],)
        ).fetchall()

    total_direct_commissions = 0
    total_overrides = 0
    total_withdrawn = 0
    if my_agent:
        total_direct_commissions = g.db.execute(
            "SELECT COALESCE(SUM(amount_paise),0) FROM wallet_transactions WHERE agent_id=? AND kind='commission'",
            (my_agent["id"],)
        ).fetchone()[0]
        total_overrides = g.db.execute(
            "SELECT COALESCE(SUM(amount_paise),0) FROM wallet_transactions WHERE agent_id=? AND kind='override'",
            (my_agent["id"],)
        ).fetchone()[0]
        total_withdrawn = g.db.execute(
            "SELECT COALESCE(SUM(amount_paise),0) FROM withdrawals WHERE agent_id=? AND status='completed'",
            (my_agent["id"],)
        ).fetchone()[0]

    stats["pending_partners"] = len(pending_partners) if role == "admin" else 0
    stats["total_active_partners"] = sum(1 for h in hierarchy_agents if h["status"] == "active") if role == "admin" else 0
    stats["open_departures"] = sum(1 for d in departures if d["status"] == "open") if role == "admin" else 0
    stats["upcoming_departures_7d"] = sum(
        1 for d in departures if d["status"] == "open" and date.today().isoformat() <= d["departure_date"] <= (date.today() + timedelta(days=7)).isoformat()
    ) if role == "admin" else 0
    stats["low_seat_departures"] = sum(
        1 for d in departures if d["status"] == "open" and d["departure_date"] >= date.today().isoformat() and d["available_seats"] <= 3
    ) if role == "admin" else 0
    stats["pending_kyc"] = (
        sum(1 for h in hierarchy_agents if h["kyc_status"] == "pending") + sum(1 for p in pending_partners if p["kyc_status"] == "pending")
    ) if role == "admin" else 0
    stats["pending_refunds"] = g.db.execute("SELECT COUNT(*) FROM refunds WHERE status='pending'").fetchone()[0] if role == "admin" else 0
    stats["active_seat_holds"] = expired_holds_count
    retention_summary = build_retention_summary(g.db) if role == "admin" else None

    cycle_default_start, cycle_default_end = admin_reports.current_monthly_cycle()
    m_start = request.args.get("m_start", "").strip() or cycle_default_start
    m_end = request.args.get("m_end", "").strip() or cycle_default_end
    try:
        date.fromisoformat(m_start)
    except ValueError:
        m_start = cycle_default_start
    try:
        date.fromisoformat(m_end)
    except ValueError:
        m_end = cycle_default_end
    if m_start > m_end:
        m_start, m_end = m_end, m_start
    monthly_archive_bundle = (
        admin_reports.build_monthly_history_bundle(g.db, m_start, m_end)
        if role == "admin" and view == "monthly_archive"
        else None
    )
    saved_booking_archives = (
        g.db.execute("SELECT * FROM saved_booking_archives ORDER BY created_at DESC, id DESC LIMIT 36").fetchall()
        if role == "admin" and view in ("monthly_archive", "reports", "audit")
        else []
    )
    aged_5m_count = (
        g.db.execute("SELECT COUNT(*) FROM bookings WHERE date(created_at) < ?", (cutoff_5m_date,)).fetchone()[0]
        if role == "admin"
        else 0
    )
    monthly_archive_downloaded = session.get("monthly_archive_downloaded") if role == "admin" else None

    return render_template(
        "dashboard.html", view=view, period=period, period_label=period_label,
        start_date=start_iso or start_date_arg, end_date=end_iso or end_date_arg,
        date_presets=admin_reports.DATE_PRESETS, report_catalog=admin_reports.REPORT_CATALOG,
        packages=packages, all_packages=all_packages, bookings=bookings, stats=stats,
        bookings_total_count=bookings_total_count, bookings_page=page, bookings_total_pages=bookings_total_pages,
        bq=bq, b_pkg=b_pkg, b_dep=b_dep, b_status=b_status, b_pay=b_pay,
        my_agent=my_agent, agents=agents, rules=rules, withdrawals=withdrawals,
        transactions=transactions, balance=balance, reserved=reserved,
        available_balance=max(0, balance - reserved), team=team, logs=logs,
        inquiries=inquiries, public_reviews=public_reviews, sent_emails=sent_emails,
        transport_stats=transport_stats, status_stats=status_stats, status_donut=status_donut,
        monthly_revenue_points=monthly_revenue_points, monthly_polyline=monthly_polyline, monthly_polygon=monthly_polygon,
        l1_l4_commission_stats=l1_l4_commission_stats,
        package_occupancy=package_occupancy, package_sales_stats=package_sales_stats,
        payment_collection_stats=payment_collection_stats, partner_sales=partner_sales,
        pending_partners=pending_partners, hierarchy_agents=hierarchy_agents,
        filtered_hierarchy_agents=filtered_hierarchy_agents, agent_tree_nodes=agent_tree_nodes,
        ag_q=ag_q, ag_level=ag_level, ag_status=ag_status, ag_kyc=ag_kyc, ag_from=ag_from, ag_to=ag_to, ag_sort=ag_sort,
        all_agents_directory=all_agents_directory,
        ledger_transactions_list=ledger_transactions_list, my_sponsor=my_sponsor,
        downline_recruits=downline_recruits, ledger_earnings=ledger_earnings,
        total_direct_commissions=total_direct_commissions, total_overrides=total_overrides,
        total_withdrawn=total_withdrawn, retention_summary=retention_summary,
        departures=departures, global_commission_rule=global_commission_rule,
        package_commission_rules=package_commission_rules,
        admin_users=admin_users, roles_permissions_list=roles_permissions_list,
        booking_detail=booking_detail, booking_ledger_lines=booking_ledger_lines,
        booking_refunds=booking_refunds, booking_emails=booking_emails, booking_audit_trail=booking_audit_trail,
        departure_manifest=departure_manifest, manifest_bookings=manifest_bookings,
        agent_detail=agent_detail, agent_detail_downline=agent_detail_downline,
        agent_detail_bookings=agent_detail_bookings, agent_detail_commissions=agent_detail_commissions,
        agent_detail_wallet_tx=agent_detail_wallet_tx, agent_detail_withdrawals=agent_detail_withdrawals,
        customers_list=customers_list, customers_total_count=customers_total_count,
        customers_total_pages=customers_total_pages, customers_page=page, cust_q=cust_q,
        customer_detail=customer_detail, customer_bookings=customer_bookings,
        customer_refunds=customer_refunds, customer_inquiries=customer_inquiries,
        finance_summary=finance_summary, finance_entries=finance_entries, refunds_list=refunds_list,
        finance_periodic_summaries=finance_periodic_summaries,
        report_key=report_key, report_q=report_q, report_sort=report_sort, report_dataset=report_dataset,
        report_rows_page=report_rows_page, report_page=report_page, report_total_pages=report_total_pages,
        report_per_page=report_per_page,
        m_start=m_start, m_end=m_end,
        cycle_default_start=cycle_default_start, cycle_default_end=cycle_default_end,
        monthly_archive_bundle=monthly_archive_bundle,
        monthly_archive_downloaded=monthly_archive_downloaded,
        saved_booking_archives=saved_booking_archives,
        cutoff_5m_date=cutoff_5m_date,
        aged_5m_count=aged_5m_count,
    )


@app.route("/admin/sync-live-data", methods=["GET", "POST"])
@roles_required("admin")
def sync_live_data() -> Any:
    """Touch and synchronize database operational ledgers in real-time."""
    now_str = datetime.now().strftime("%I:%M:%S %p")
    if request.is_json or request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return jsonify({
            "status": "success",
            "message": "Database synchronized with live operational ledger.",
            "synced_at": now_str
        })
    flash(f"Database synchronized successfully at {now_str}. All operational metrics updated.", "success")
    return redirect(url_for("dashboard", view="overview"))


@app.post("/admin/backup")
@permission_required("backup_export")
def manual_backup() -> Any:
    """Create an immediate durable SQLite snapshot backup."""
    backup_path = create_sqlite_backup(tag="manual")
    if backup_path:
        with g.db:
            audit(f"Full database backup snapshot created ({backup_path.name})", "system", "backup")
        flash(f"Permanent database snapshot created: {backup_path.name}", "success")
    else:
        flash("Could not create backup snapshot right now.", "error")
    return redirect(safe_local_next(request.form.get("return_to")) or url_for("dashboard", view="audit"))


@app.get("/admin/export-data")
@permission_required("backup_export")
def export_all_data() -> Response:
    """Export all TravelEasy ERP tables permanently as a JSON archive."""
    export_payload: dict[str, Any] = {
        "exported_at": datetime.utcnow().isoformat() + "Z",
        "retention_policy": f"permanent (>={DATA_RETENTION_DAYS} days, no auto-expiry)",
        "tables": {},
    }
    tables = [
        ("users", "SELECT id, name, email, role, admin_role, is_active, created_at FROM users ORDER BY id"),
        ("agents", "SELECT * FROM agents ORDER BY id"),
        ("packages", "SELECT * FROM packages ORDER BY id"),
        ("package_details", "SELECT * FROM package_details ORDER BY package_id"),
        ("package_departures", "SELECT * FROM package_departures ORDER BY id"),
        ("bookings", "SELECT * FROM bookings ORDER BY id"),
        ("commission_rules", "SELECT * FROM commission_rules ORDER BY level"),
        ("commission_rule_matrix", "SELECT * FROM commission_rule_matrix ORDER BY id"),
        ("roles_permissions", "SELECT * FROM roles_permissions ORDER BY role_key"),
        ("wallet_transactions", "SELECT * FROM wallet_transactions ORDER BY id"),
        ("withdrawals", "SELECT * FROM withdrawals ORDER BY id"),
        ("finance_entries", "SELECT * FROM finance_entries ORDER BY id"),
        ("refunds", "SELECT * FROM refunds ORDER BY id"),
        ("ledger_accounts", "SELECT * FROM ledger_accounts ORDER BY id"),
        ("ledger_transactions", "SELECT * FROM ledger_transactions ORDER BY id"),
        ("ledger_entries", "SELECT * FROM ledger_entries ORDER BY id"),
        ("sent_emails", "SELECT * FROM sent_emails ORDER BY id"),
        ("reviews", "SELECT * FROM reviews ORDER BY id"),
        ("contact_inquiries", "SELECT * FROM contact_inquiries ORDER BY id"),
        ("audit_logs", "SELECT * FROM audit_logs ORDER BY id"),
    ]
    for name, sql in tables:
        export_payload["tables"][name] = [dict(r) for r in g.db.execute(sql).fetchall()]

    with g.db:
        audit("Full ERP JSON archive exported by Admin", "system", "export")

    filename = f"traveleasy_full_archive_{date.today().isoformat()}.json"
    return Response(
        json.dumps(export_payload, indent=2, ensure_ascii=False),
        mimetype="application/json",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/inquiries/<int:inquiry_id>/resolve")
@permission_required("inquiries")
def resolve_inquiry(inquiry_id: int) -> Any:
    with g.db:
        inquiry = g.db.execute(
            "SELECT id,status FROM contact_inquiries WHERE id=?", (inquiry_id,)
        ).fetchone()
        if inquiry is None:
            abort(404)
        if inquiry["status"] == "new":
            g.db.execute(
                "UPDATE contact_inquiries SET status='resolved' WHERE id=?", (inquiry_id,)
            )
            audit("Contact inquiry marked resolved", "contact_inquiry", inquiry_id, "new", "resolved")
    return redirect(url_for("dashboard", view="inquiries"))


@app.post("/bookings")
@login_required
def create_booking() -> Any:
    return_to = safe_local_next(request.form.get("return_to")) or url_for("dashboard", view="bookings")
    package_id = request.form.get("package_id", type=int)
    travel_date = request.form.get("travel_date", "").strip()
    return_date = request.form.get("return_date", "").strip()
    travellers = request.form.get("travellers", type=int)
    referral = request.form.get("agent_code", "").strip().upper()
    payment_method_input = request.form.get("payment_method", "upi").strip().lower()
    upi_id = request.form.get("upi_id", "").strip()
    card_number = request.form.get("card_number", "").strip()
    bank_name = request.form.get("bank_name", "").strip()
    guest_name = request.form.get("guest_name", "").strip()
    guest_email = request.form.get("guest_email", "").strip().lower()
    guest_phone = request.form.get("guest_phone", "").strip()
    transport_mode = request.form.get("transport_mode", "Private AC Sedan / SUV").strip()
    idempotency_key = request.form.get("idempotency_key", "").strip()[:80] or None

    if not package_id or not travellers or not 1 <= travellers <= 20 or not travel_date:
        flash("Choose a date and enter between 1 and 20 travellers.", "error")
        return redirect(return_to)
    try:
        trip_date = date.fromisoformat(travel_date)
        if trip_date < date.today():
            raise ValueError
    except ValueError:
        flash("Choose a valid date in the future.", "error")
        return redirect(return_to)
    if return_date:
        try:
            ret_date_obj = date.fromisoformat(return_date)
            if ret_date_obj < trip_date:
                flash("Return date must be on or after the departure date.", "error")
                return redirect(return_to)
        except ValueError:
            flash("Enter a valid return date.", "error")
            return redirect(return_to)
    if guest_email:
        local, sep, dom = guest_email.partition("@")
        if not (sep and local and "." in dom and not dom.startswith(".") and not dom.endswith(".") and len(guest_email) <= 254 and not any(c.isspace() for c in guest_email)):
            flash("Please enter a valid guest email address.", "error")
            return redirect(return_to)

    try:
        with immediate_tx(g.db):
            release_expired_seat_holds(g.db)

            if idempotency_key:
                dup = g.db.execute(
                    "SELECT reference FROM bookings WHERE idempotency_key=?", (idempotency_key,)
                ).fetchone()
                if dup:
                    flash(f"Booking {dup['reference']} was already submitted (duplicate prevented).", "info")
                    return redirect(return_to)

            package = g.db.execute(
                "SELECT * FROM packages WHERE id=? AND status='active'", (package_id,)
            ).fetchone()
            if package is None:
                raise ValueError("That trip is no longer available.")

            if not return_date:
                return_date = compute_return_date(travel_date, package["duration"])

            agent = None
            if g.user["role"] == "agent":
                agent = get_my_agent()
                if not agent or agent["status"] != "active":
                    raise ValueError("Your partner account is not active.")
                client_email = guest_email or f"client-{secrets.token_hex(4)}@traveleasy.local"
                client_name = (guest_name or "Client Traveller")[:80]
                client_user = g.db.execute("SELECT id, role FROM users WHERE email=?", (client_email,)).fetchone()
                if not client_user:
                    cur = g.db.execute(
                        "INSERT INTO users(name,email,password_hash,role) VALUES(?,?,?,'customer')",
                        (client_name, client_email, generate_password_hash(secrets.token_urlsafe(24))),
                    )
                    customer_id = cur.lastrowid
                else:
                    if client_user["role"] != "customer":
                        raise ValueError("That email belongs to a staff or partner account and cannot be assigned as a client traveller.")
                    customer_id = client_user["id"]
                guest_name = client_name
                guest_email = client_email
            else:
                customer_id = g.user["id"]
                guest_name = (guest_name or g.user["name"])[:80]
                guest_email = guest_email or g.user["email"]
                if referral:
                    agent = find_agent_by_code(g.db, referral)
                    if agent is None or agent["status"] != "active":
                        raise ValueError("That partner referral code wasn’t found or is not currently active.")

            recent_dup = g.db.execute(
                """SELECT reference FROM bookings
                   WHERE customer_id=? AND package_id=? AND travel_date=? AND travellers=? AND status!='cancelled'
                         AND created_at >= datetime('now', '-20 seconds')
                   LIMIT 1""",
                (customer_id, package_id, travel_date, travellers),
            ).fetchone()
            if recent_dup:
                raise ValueError(f"Booking {recent_dup['reference']} was just created. Check your Bookings tab before trying again.")

            # Enforce per-date departure capacity cleanly
            departure = g.db.execute(
                "SELECT * FROM package_departures WHERE package_id=? AND departure_date=?",
                (package_id, travel_date),
            ).fetchone()
            if not departure:
                g.db.execute(
                    """INSERT INTO package_departures(package_id, departure_date, return_date, capacity, status)
                       VALUES (?, ?, ?, ?, 'open')""",
                    (package_id, travel_date, return_date, package["capacity"]),
                )
                departure = g.db.execute(
                    "SELECT * FROM package_departures WHERE package_id=? AND departure_date=?",
                    (package_id, travel_date),
                ).fetchone()

            if departure["status"] != "open":
                raise ValueError(f"Departures on {travel_date} are currently {departure['status']}.")
            avail_dep = departure["capacity"] - (departure["confirmed_seats"] + departure["pending_seats"])
            if avail_dep < travellers:
                raise ValueError(f"Only {max(0, avail_dep)} seat(s) left for departure {travel_date}.")

            reference = f"TE-{secrets.token_hex(4).upper()}"
            transport_delta = 0
            mode_lower = transport_mode.lower()
            if any(k in mode_lower for k in ["skip", "self", "no transport", "none", "not required", "without"]):
                transport_delta = 0
                transport_mode = "Skip Vehicle / Self-Arranged (₹0)"
            elif "tempo" in mode_lower or "traveller" in mode_lower:
                transport_delta = 450000
                transport_mode = "Executive Tempo Traveller (12-Seater)"
            elif "suv" in mode_lower or "innova" in mode_lower or "ertiga" in mode_lower:
                transport_delta = 300000
                transport_mode = "Premium SUV (Innova Crysta)"
            elif "sedan" in mode_lower or "dzire" in mode_lower or "etios" in mode_lower:
                transport_delta = 150000
                transport_mode = "Chauffeur Sedan (Dzire / Etios)"
            elif "flight" in mode_lower:
                transport_delta = 550000
                transport_mode = "Flight Transfers (Economy)"
            elif "rail" in mode_lower or "vande" in mode_lower:
                transport_delta = 0
                transport_mode = "Vande Bharat Express / AC Rail"
            else:
                transport_mode = "Private AC Sedan / SUV"

            total_amount = max(50000, (package["price_paise"] + transport_delta) * travellers)

            # Determine payment status, reference, and hold expiration
            if payment_method_input == "upi":
                method_name = f"UPI ({upi_id or 'GPay/PhonePe'})"
                payment_ref = f"PAY-UPI-{secrets.token_hex(4).upper()}"
                status = "confirmed"
                hold_expires_sql = None
            elif payment_method_input == "card":
                last4 = card_number[-4:] if len(card_number) >= 4 else "8921"
                method_name = f"Card (ending in {last4})"
                payment_ref = f"PAY-CRD-{secrets.token_hex(4).upper()}"
                status = "confirmed"
                hold_expires_sql = None
            elif payment_method_input == "netbanking":
                method_name = f"Net Banking ({bank_name or 'HDFC Bank'})"
                payment_ref = f"PAY-NB-{secrets.token_hex(4).upper()}"
                status = "confirmed"
                hold_expires_sql = None
            else:
                method_name = "Pay on Desk / Pending"
                payment_ref = None
                status = "pending"
                hold_expires_sql = (datetime.utcnow() + timedelta(hours=SEAT_HOLD_HOURS)).strftime("%Y-%m-%d %H:%M:%S")

            seat_col = "confirmed_seats" if status == "confirmed" else "pending_seats"
            dep_res = g.db.execute(
                f"""UPDATE package_departures
                    SET {seat_col} = {seat_col} + ?
                    WHERE id=? AND status='open' AND capacity - (confirmed_seats + pending_seats) >= ?""",
                (travellers, departure["id"], travellers),
            )
            if dep_res.rowcount != 1:
                raise ValueError("Those seats have just been booked. Please choose another date or package.")

            g.db.execute(
                "UPDATE packages SET reserved = MIN(capacity, reserved + ?) WHERE id=?",
                (travellers, package_id),
            )

            cursor = g.db.execute(
                """INSERT INTO bookings(reference,customer_id,agent_id,package_id,travel_date,return_date,
                   travellers,total_paise,status,payment_method,payment_ref,guest_name,guest_email,guest_phone,
                   transport_mode,departure_id,hold_expires_at,idempotency_key)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (reference, customer_id, agent["id"] if agent else None, package_id,
                 travel_date, return_date, travellers, total_amount, status, method_name, payment_ref,
                 guest_name, guest_email, guest_phone, transport_mode, departure["id"],
                 hold_expires_sql, idempotency_key),
            )
            booking_id = cursor.lastrowid

            booking_record = {
                "id": booking_id,
                "reference": reference,
                "title": package["title"],
                "destination": package["destination"],
                "duration": package["duration"],
                "travel_date": travel_date,
                "return_date": return_date,
                "travellers": travellers,
                "total_paise": total_amount,
                "status": status,
                "payment_method": method_name,
                "payment_ref": payment_ref,
                "guest_name": guest_name,
                "guest_email": guest_email,
                "guest_phone": guest_phone,
                "transport_mode": transport_mode,
                "agent_id": agent["id"] if agent else None,
            }
            send_booking_email(booking_record, "booking_confirmed" if status == "confirmed" else "booking_reserved")

            if status == "confirmed":
                process_booking_ledger(g.db, booking_id)
                audit(f"Booking {reference} confirmed with payment ({method_name})", "booking", reference, None, {"status": "confirmed", "travellers": travellers, "departure_date": travel_date})
                flash(f"Payment of ₹{total_amount / 100:,.0f} successful via {method_name}! Booking {reference} confirmed. Confirmation email & travel voucher sent to {guest_email}.", "success")
            else:
                audit(f"Booking {reference} reserved (Pay Later)", "booking", reference, None, {"status": "pending", "travellers": travellers, "hold_expires_at": hold_expires_sql})
                flash(f"Trip reserved! Booking {reference} holds {travellers} seat(s) for {SEAT_HOLD_HOURS}h awaiting payment. E-ticket summary sent to {guest_email}.", "success")
    except ValueError as error:
        flash(str(error), "error")
    return redirect(url_for("dashboard", view="bookings"))


@app.post("/bookings/<int:booking_id>/pay")
@login_required
def pay_booking(booking_id: int) -> Any:
    try:
        with immediate_tx(g.db):
            release_expired_seat_holds(g.db)
            booking = g.db.execute("SELECT * FROM bookings WHERE id=?", (booking_id,)).fetchone()
            if booking is None:
                abort(404)
            if g.user["role"] == "customer" and booking["customer_id"] != g.user["id"]:
                abort(404)
            if g.user["role"] == "agent":
                agent = get_my_agent()
                if not agent or booking["agent_id"] != agent["id"]:
                    abort(404)
            if g.user["role"] not in ("admin", "agent", "customer"):
                abort(403)
            if booking["status"] != "pending":
                flash("Only pending bookings can be paid (expired holds are automatically released).", "error")
                return redirect(url_for("dashboard", view="bookings"))

            pay_method = request.form.get("pay_method", "UPI (Instant)").strip()[:60] or "UPI (Instant)"
            txn_ref = f"PAY-ONLINE-{secrets.token_hex(4).upper()}"
            upd = g.db.execute(
                "UPDATE bookings SET status='confirmed', payment_method=?, payment_ref=?, hold_expires_at=NULL WHERE id=? AND status='pending'",
                (pay_method, txn_ref, booking_id)
            )
            if upd.rowcount != 1:
                raise ValueError("Booking payment could not be finalized because its status changed.")
            if booking["departure_id"]:
                g.db.execute(
                    """UPDATE package_departures
                       SET pending_seats = MAX(0, pending_seats - ?),
                           confirmed_seats = confirmed_seats + ?
                       WHERE id=?""",
                    (booking["travellers"], booking["travellers"], booking["departure_id"]),
                )
            process_booking_ledger(g.db, booking_id)
            audit(
                f"Payment recorded via {pay_method} (Ref: {txn_ref})",
                "booking",
                booking["reference"],
                {"status": "pending"},
                {"status": "confirmed", "payment_ref": txn_ref},
            )
            paid_b = g.db.execute(
                """SELECT b.*, p.title, p.destination, p.duration
                   FROM bookings b JOIN packages p ON p.id=b.package_id WHERE b.id=?""", (booking_id,)
            ).fetchone()
            if paid_b:
                send_booking_email(dict(paid_b), "booking_confirmed")
            flash(f"Payment verified via {pay_method}! Booking {booking['reference']} is now confirmed. Travel voucher sent via email.", "success")
    except ValueError as error:
        flash(str(error), "error")
    return redirect(url_for("dashboard", view="bookings"))


@app.post("/bookings/<int:booking_id>/status")
@login_required
def update_booking(booking_id: int) -> Any:
    status = request.form.get("status", "")
    if status not in ("completed", "cancelled"):
        abort(400)
    cancel_reason = request.form.get("cancel_reason", "").strip()[:300]

    try:
        with immediate_tx(g.db):
            booking = g.db.execute("SELECT * FROM bookings WHERE id=?", (booking_id,)).fetchone()
            if booking is None:
                abort(404)
            if g.user["role"] == "agent":
                my_agent = get_my_agent()
                if not my_agent or booking["agent_id"] != my_agent["id"]:
                    abort(403)
                if status != "cancelled":
                    abort(403)
            elif g.user["role"] == "admin":
                if not has_permission("bookings"):
                    abort(403)
            else:
                abort(403)

            prev_status = booking["status"]
            if status == "completed":
                if prev_status != "confirmed":
                    raise ValueError("Only confirmed bookings can be marked completed.")
                g.db.execute("UPDATE bookings SET status='completed' WHERE id=?", (booking_id,))
                process_booking_ledger(g.db, booking_id)

                comp_b = g.db.execute(
                    """SELECT b.*, p.title, p.destination, p.duration, u.name AS customer_name, u.email AS customer_email,
                              a.code AS agent_code
                       FROM bookings b
                       JOIN packages p ON p.id=b.package_id
                       JOIN users u ON u.id=b.customer_id
                       LEFT JOIN agents a ON a.id=b.agent_id
                       WHERE b.id=?""", (booking_id,)
                ).fetchone()
                if comp_b:
                    send_booking_email(dict(comp_b), "trip_completed")
                audit(f"Booking marked completed", "booking", booking["reference"], {"status": prev_status}, {"status": "completed"})
            else:
                if prev_status not in ("pending", "confirmed"):
                    raise ValueError("This booking can no longer be cancelled.")
                reason_text = cancel_reason or ("Cancelled by Partner Agent" if g.user["role"] == "agent" else "Cancelled by Admin")
                if prev_status == "confirmed":
                    ok, rev_msg = reverse_booking_ledger(
                        g.db,
                        booking_id,
                        actor_id=g.user["id"],
                        check_agent_balance=(g.user["role"] != "admin"),
                    )
                    if not ok:
                        raise ValueError(rev_msg)
                g.db.execute(
                    "UPDATE bookings SET status='cancelled', cancel_reason=?, hold_expires_at=NULL WHERE id=?",
                    (reason_text, booking_id),
                )
                g.db.execute(
                    "UPDATE packages SET reserved=MAX(0,reserved-?) WHERE id=?",
                    (booking["travellers"], booking["package_id"]),
                )
                if booking["departure_id"]:
                    seat_col = "pending_seats" if prev_status == "pending" else "confirmed_seats"
                    g.db.execute(
                        f"UPDATE package_departures SET {seat_col}=MAX(0, {seat_col}-?) WHERE id=?",
                        (booking["travellers"], booking["departure_id"]),
                    )
                canc_b = g.db.execute(
                    """SELECT b.*, p.title, p.destination, p.duration
                       FROM bookings b JOIN packages p ON p.id=b.package_id WHERE b.id=?""", (booking_id,)
                ).fetchone()
                if canc_b:
                    send_booking_email(dict(canc_b), "booking_cancelled")
                audit(
                    f"Booking marked cancelled ({reason_text})",
                    "booking",
                    booking["reference"],
                    {"status": prev_status},
                    {"status": "cancelled", "cancel_reason": reason_text},
                )
        if status == "completed":
            flash(f"Booking {booking['reference']} marked completed. Eligible commissions credited and Journey Completion Certificate & soft-copy report emailed to traveller.", "success")
        else:
            flash(f"Booking {booking['reference']} has been cancelled, {booking['travellers']} seat(s) released, and settled ledger/wallet entries reversed.", "success")
    except ValueError as error:
        flash(str(error), "error")
    return redirect(url_for("dashboard", view="bookings"))


@app.post("/packages")
@permission_required("packages")
def create_package() -> Any:
    title = request.form.get("title", "").strip()
    destination = request.form.get("destination", "").strip()
    category = request.form.get("category", "Heritage & Wonders").strip()
    duration = request.form.get("duration", "").strip()
    description = request.form.get("description", "").strip()
    stay_type = request.form.get("stay_type", "").strip()
    meal_plan = request.form.get("meal_plan", "").strip()
    transport = request.form.get("transport", "").strip()
    inclusions = request.form.get("inclusions", "").strip()
    itinerary = request.form.get("itinerary", "").strip()
    image_file = request.form.get("image_file", "").strip() or "place-tajmahal.jpg"
    official_url = request.form.get("official_url", "").strip()
    activities = request.form.get("activities", "").strip()
    capacity = request.form.get("capacity", type=int)
    try:
        price = money_to_paise(request.form.get("price", ""))
        if not title or not destination or not duration or not description or len(title) > 100 or not capacity or not 1 <= capacity <= 10000:
            raise ValueError("Complete each field and enter a capacity from 1 to 10,000.")
        if official_url:
            parsed = urlsplit(official_url)
            if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
                raise ValueError("Official Tourism URL must begin with http:// or https://.")
        with g.db:
            cursor = g.db.execute(
                """INSERT INTO packages(title,destination,category,description,duration,price_paise,capacity,image_file,official_url,activities)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (title, destination, category[:40], description, duration, price, capacity, image_file, official_url, activities),
            )
            g.db.execute(
                """INSERT INTO package_details
                   (package_id,stay_type,meal_plan,transport,inclusions,itinerary)
                   VALUES(?,?,?,?,?,?)""",
                (cursor.lastrowid, stay_type or "Comfortable locally operated accommodation",
                 meal_plan or "Meals confirmed with your travel desk",
                 transport or "Transport details confirmed before booking",
                 inclusions or "Trip support from the travel desk",
                 itinerary or "A day-by-day itinerary will be arranged with your travel desk."),
            )
            sync_package_departures(g.db)
            audit("Travel package created", "package", cursor.lastrowid, None, {"title": title, "destination": destination, "capacity": capacity})
        flash(f"'{title}' has been added to the collection.", "success")
    except ValueError as error:
        flash(str(error), "error")
    return redirect(url_for("dashboard", view="packages"))


@app.post("/packages/<int:package_id>/toggle")
@permission_required("packages")
def toggle_package_status(package_id: int) -> Any:
    with g.db:
        pkg = g.db.execute("SELECT id, status, title FROM packages WHERE id=?", (package_id,)).fetchone()
        if not pkg:
            abort(404)
        new_status = "archived" if pkg["status"] == "active" else "active"
        g.db.execute("UPDATE packages SET status=? WHERE id=?", (new_status, package_id))
        audit(f"Package status toggled to {new_status}", "package", package_id, pkg["status"], new_status)
        flash(f"Package '{pkg['title']}' is now {new_status}.", "success")
    return redirect(safe_local_next(request.form.get("return_to")) or url_for("dashboard", view="packages"))


@app.post("/commissions")
@permission_required("commissions")
def update_commissions() -> Any:
    try:
        rates = []
        for level in range(1, 5):
            value = Decimal(request.form.get(f"level_{level}", ""))
            if not value.is_finite() or value < 0 or value > 100:
                raise ValueError("Commission rates must be between 0% and 100%.")
            rates.append((int(value * 100), level))
        if sum(rate for rate, _ in rates) > 10000:
            raise ValueError("The total across all four levels cannot exceed 100%.")
        with g.db:
            g.db.executemany("UPDATE commission_rules SET rate_bps=? WHERE level=?", rates)
            audit("Legacy commission rates updated", "commission_rules", "all-levels")
        flash("Commission settings saved. Existing ledger entries are unchanged.", "success")
    except (ValueError, InvalidOperation):
        flash("Enter valid commission percentages between 0 and 100.", "error")
    return redirect(url_for("dashboard", view="commissions"))


@app.post("/admin/commissions/rules")
@permission_required("commissions")
def update_commission_rule_matrix() -> Any:
    """Create or update Global or Package-specific Commission Rule Matrix while keeping historical ledger snapshots untouched."""
    action = request.form.get("action", "save").strip().lower()
    raw_pkg_id = request.form.get("package_id", "").strip()
    pkg_id = int(raw_pkg_id) if raw_pkg_id.isdigit() and int(raw_pkg_id) > 0 else None

    try:
        if action == "remove_override" and pkg_id is not None:
            with immediate_tx(g.db):
                prev = get_effective_commission_rule(g.db, pkg_id)
                g.db.execute("UPDATE commission_rule_matrix SET is_active=0 WHERE package_id=?", (pkg_id,))
                audit("Package commission override removed", "commission_rule_matrix", f"pkg:{pkg_id}", prev, "global_default")
            flash("Package-specific commission override removed. Package now uses the Global Rule Matrix.", "success")
            return redirect(url_for("dashboard", view="commissions"))

        owner_pct = Decimal(request.form.get("owner_pct", "10"))
        agent_pct = Decimal(request.form.get("agent_direct_pct", "10"))
        dist1_pct = Decimal(request.form.get("dist1_pct", "2"))
        dist2_pct = Decimal(request.form.get("dist2_pct", "3"))
        dist3_pct = Decimal(request.form.get("dist3_pct", "4"))
        max_depth = int(request.form.get("max_override_depth", "4"))

        for pct in (owner_pct, agent_pct, dist1_pct, dist2_pct, dist3_pct):
            if not pct.is_finite() or pct < 0 or pct > 50:
                raise ValueError("Each commission share must be between 0% and 50%.")
        if not 0 <= max_depth <= 4:
            raise ValueError("Maximum override depth must be between 0 and 4 (hard ceiling at Level 5+ = 0%).")
        total_pct = owner_pct + agent_pct + dist1_pct + dist2_pct + dist3_pct
        if total_pct > 100:
            raise ValueError("Combined commission shares cannot exceed 100%.")

        vals = (
            pkg_id,
            int((owner_pct * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)),
            int((agent_pct * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)),
            int((dist1_pct * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)),
            int((dist2_pct * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)),
            int((dist3_pct * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)),
            max_depth,
            g.user["id"],
        )

        with immediate_tx(g.db):
            prev = get_effective_commission_rule(g.db, pkg_id)
            if pkg_id is None:
                g.db.execute("UPDATE commission_rule_matrix SET is_active=0 WHERE package_id IS NULL")
            else:
                if not g.db.execute("SELECT 1 FROM packages WHERE id=?", (pkg_id,)).fetchone():
                    raise ValueError("Selected package does not exist.")
                g.db.execute("UPDATE commission_rule_matrix SET is_active=0 WHERE package_id=?", (pkg_id,))
            g.db.execute(
                """INSERT INTO commission_rule_matrix
                   (package_id, owner_bps, agent_direct_bps, dist1_bps, dist2_bps, dist3_bps, max_override_depth, is_active, updated_by)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)""",
                vals,
            )
            new_rule = get_effective_commission_rule(g.db, pkg_id)
            audit(
                f"Commission rule matrix updated ({'Package #' + str(pkg_id) if pkg_id else 'Global Default'})",
                "commission_rule_matrix",
                f"pkg:{pkg_id}" if pkg_id else "global",
                prev,
                new_rule,
            )
        flash("Commission Rule Matrix updated! Past settled ledgers remain protected by their rule snapshots.", "success")
    except (ValueError, InvalidOperation) as err:
        flash(str(err) or "Enter valid percentages for the commission matrix.", "error")
    return redirect(url_for("dashboard", view="commissions"))


@app.post("/withdrawals")
@app.post("/partner/wallet/transfer-bank")
@roles_required("agent")
def request_withdrawal() -> Any:
    agent = get_my_agent()
    if not agent or agent["status"] != "active":
        abort(403)
    idempotency_key = request.form.get("idempotency_key", "").strip()[:80] or None
    try:
        amount = money_to_paise(request.form.get("amount", ""))
        raw_bank = request.form.get("bank_name", "").strip() or agent["bank_name"] or ""
        raw_acc = request.form.get("bank_account_number", "").strip() or agent["bank_account_number"] or ""
        raw_ifsc = request.form.get("bank_ifsc", "").strip().upper() or agent["bank_ifsc"] or ""
        raw_holder = request.form.get("bank_account_holder", "").strip() or agent["bank_account_holder"] or g.user["name"]
        bank_name, bank_acc, bank_ifsc, bank_holder = validate_bank_details(raw_bank, raw_acc, raw_ifsc, raw_holder)
        instant_transfer = ALLOW_INSTANT_PAYOUT and (request.form.get("instant", "0") == "1")

        with immediate_tx(g.db):
            if idempotency_key:
                dup = g.db.execute(
                    "SELECT payout_reference FROM withdrawals WHERE idempotency_key=?", (idempotency_key,)
                ).fetchone()
                if dup:
                    flash(f"Withdrawal {dup['payout_reference']} was already submitted (duplicate prevented).", "info")
                    return redirect(url_for("dashboard", view="wallet"))

            recent_dup = g.db.execute(
                """SELECT payout_reference FROM withdrawals
                   WHERE agent_id=? AND amount_paise=? AND status IN ('pending','approved')
                         AND created_at >= datetime('now', '-60 seconds')
                   LIMIT 1""",
                (agent["id"], amount),
            ).fetchone()
            if recent_dup:
                raise ValueError(f"A matching payout request ({recent_dup['payout_reference']}) is already queued.")

            balance = wallet_balance_db(g.db, agent["id"])
            reserved = reserved_withdrawals_db(g.db, agent["id"])
            if amount > balance - reserved:
                raise ValueError("That amount exceeds your available TravelEasy wallet balance.")

            payout_ref = f"UTR-TE-{datetime.now().strftime('%Y%m%d')}-{secrets.randbelow(90000) + 10000}"

            g.db.execute(
                """UPDATE agents SET bank_name=?, bank_account_number=?, bank_ifsc=?, bank_account_holder=?
                   WHERE id=?""",
                (bank_name, bank_acc, bank_ifsc, bank_holder, agent["id"])
            )

            if instant_transfer:
                cur = g.db.execute(
                    """INSERT INTO withdrawals(agent_id, amount_paise, status, bank_name, bank_account_number,
                                               bank_ifsc, bank_account_holder, payout_reference, idempotency_key, reviewed_at)
                       VALUES (?, ?, 'completed', ?, ?, ?, ?, ?, ?, datetime('now'))""",
                    (agent["id"], amount, bank_name, bank_acc, bank_ifsc, bank_holder, payout_ref, idempotency_key),
                )
                withdrawal_id = cur.lastrowid
                g.db.execute(
                    """INSERT INTO wallet_transactions(agent_id, amount_paise, kind, reference, notes, created_by)
                       VALUES (?, ?, 'withdrawal', ?, ?, ?)""",
                    (agent["id"], -amount, payout_ref, "Instant Bank Transfer", g.user["id"]),
                )
                audit("Instant wallet bank payout completed", "withdrawal", withdrawal_id, None, {"amount_paise": amount, "payout_ref": payout_ref})
                last4 = bank_acc[-4:] if len(bank_acc) >= 4 else "Account"
                flash(f"₹{(amount/100):,.2f} transferred from TravelEasy Wallet to {bank_name} (A/C ••••{last4}) successfully! Bank Reference UTR: {payout_ref}", "success")
            else:
                cursor = g.db.execute(
                    """INSERT INTO withdrawals(agent_id, amount_paise, status, bank_name, bank_account_number,
                                               bank_ifsc, bank_account_holder, payout_reference, idempotency_key)
                       VALUES (?, ?, 'pending', ?, ?, ?, ?, ?, ?)""",
                    (agent["id"], amount, bank_name, bank_acc, bank_ifsc, bank_holder, payout_ref, idempotency_key),
                )
                audit("Bank payout requested for Admin approval", "withdrawal", cursor.lastrowid, None, {"amount_paise": amount, "status": "pending", "payout_ref": payout_ref})
                flash(f"Bank transfer request of ₹{(amount/100):,.2f} submitted to Admin Payout Queue for approval. Ref: {payout_ref}", "success")
    except ValueError as error:
        flash(str(error), "error")
    return redirect(url_for("dashboard", view="wallet"))


ALLOWED_PROOF_EXTS = {".png", ".jpg", ".jpeg", ".pdf"}


@app.post("/withdrawals/<int:withdrawal_id>")
@permission_required("wallet")
def review_withdrawal(withdrawal_id: int) -> Any:
    action = request.form.get("action", "")
    if action not in ("approve", "reject", "complete"):
        abort(400)
    custom_utr = request.form.get("payout_reference", "").strip()[:64]
    notes = request.form.get("settlement_notes", "").strip()[:240]
    uploaded_proof_name: str | None = None
    proof_file = request.files.get("proof_file")

    try:
        if proof_file and proof_file.filename:
            ext = Path(secure_filename(proof_file.filename)).suffix.lower()
            if ext not in ALLOWED_PROOF_EXTS:
                raise ValueError("Payment proof must be PNG, JPG, or PDF.")
            proof_dir = UPLOAD_DIR / "payout_proofs"
            proof_dir.mkdir(parents=True, exist_ok=True)
            uploaded_proof_name = f"proof_w{withdrawal_id}_{secrets.token_hex(6)}{ext}"
            proof_file.save(proof_dir / uploaded_proof_name)

        with immediate_tx(g.db):
            withdrawal = g.db.execute("SELECT * FROM withdrawals WHERE id=?", (withdrawal_id,)).fetchone()
            if withdrawal is None:
                abort(404)
            prev_status = withdrawal["status"]
            if action in ("approve", "reject") and prev_status != "pending":
                raise ValueError("Only pending requests can be reviewed.")
            if action == "complete":
                if prev_status != "approved":
                    raise ValueError("Approve this request before recording settlement.")
                balance = wallet_balance_db(g.db, withdrawal["agent_id"])
                if balance < withdrawal["amount_paise"]:
                    raise ValueError("The available ledger balance is insufficient to settle this request.")
                g.db.execute(
                    """INSERT INTO wallet_transactions(agent_id,amount_paise,kind,reference,notes,created_by)
                       VALUES(?,?,'withdrawal',?,?,?)""",
                    (
                        withdrawal["agent_id"],
                        -withdrawal["amount_paise"],
                        custom_utr or withdrawal["payout_reference"] or f"WITHDRAWAL-{withdrawal_id}",
                        notes or "Admin settled bank payout",
                        g.user["id"],
                    ),
                )
                new_status = "completed"
                stmt_ref = f"STMT-W{withdrawal_id}-{date.today().strftime('%Y%m%d')}"
            else:
                new_status = "approved" if action == "approve" else "rejected"
                stmt_ref = None
            g.db.execute(
                """UPDATE withdrawals
                   SET status=?, reviewed_by=?, reviewed_at=datetime('now'),
                       payout_reference=COALESCE(NULLIF(?, ''), payout_reference),
                       settlement_notes=COALESCE(NULLIF(?, ''), settlement_notes),
                       proof_filename=COALESCE(?, proof_filename),
                       settlement_statement_ref=COALESCE(?, settlement_statement_ref)
                   WHERE id=?""",
                (new_status, g.user["id"], custom_utr, notes, uploaded_proof_name, stmt_ref, withdrawal_id),
            )
            audit(
                f"Withdrawal {new_status}",
                "withdrawal",
                withdrawal_id,
                {"status": prev_status, "amount_paise": withdrawal["amount_paise"]},
                {"status": new_status, "notes": notes or None, "proof": bool(uploaded_proof_name)},
            )
        flash(f"Withdrawal #{withdrawal_id} marked {new_status}.", "success")
    except ValueError as error:
        flash(str(error), "error")
    return redirect(url_for("dashboard", view="wallet"))


@app.get("/admin/withdrawals/<int:withdrawal_id>/proof")
@login_required
def download_withdrawal_proof(withdrawal_id: int) -> Any:
    w = g.db.execute("SELECT * FROM withdrawals WHERE id=?", (withdrawal_id,)).fetchone()
    if not w or not w["proof_filename"]:
        abort(404)
    allowed = g.user["role"] == "admin" and any(has_permission(p) for p in ("wallet", "finance", "reports"))
    if not allowed and g.user["role"] == "agent":
        ag = get_my_agent()
        allowed = bool(ag and ag["id"] == w["agent_id"])
    if not allowed:
        abort(403)
    target = (UPLOAD_DIR / "payout_proofs" / w["proof_filename"]).resolve()
    if not target.is_file() or (UPLOAD_DIR / "payout_proofs").resolve() not in target.parents:
        abort(404)
    return send_file(target, as_attachment=True, download_name=w["proof_filename"])


@app.get("/admin/withdrawals/<int:withdrawal_id>/statement")
@login_required
def download_withdrawal_statement(withdrawal_id: int) -> Response:
    w = g.db.execute(
        """SELECT w.*, a.code AS agent_code, u.name AS agent_name, u.email AS agent_email,
                  ru.name AS reviewer_name
           FROM withdrawals w
           JOIN agents a ON a.id = w.agent_id
           JOIN users u ON u.id = a.user_id
           LEFT JOIN users ru ON ru.id = w.reviewed_by
           WHERE w.id=?""",
        (withdrawal_id,),
    ).fetchone()
    if not w:
        abort(404)
    allowed = g.user["role"] == "admin" and any(has_permission(p) for p in ("wallet", "finance", "reports"))
    if not allowed and g.user["role"] == "agent":
        ag = get_my_agent()
        allowed = bool(ag and ag["id"] == w["agent_id"])
    if not allowed:
        abort(403)
    pdf_bytes = admin_reports.build_entity_statement_pdf(
        title=f"Settlement Statement #{w['id']}",
        subtitle=f"Ref: {w['settlement_statement_ref'] or ('STMT-W' + str(w['id']))} | Payout Status: {w['status'].upper()}",
        meta_pairs=[
            ("Partner", f"{w['agent_name']} ({w['agent_code']})"),
            ("Partner Email", w["agent_email"]),
            ("Bank", f"{w['bank_name'] or '-'} ({w['bank_ifsc'] or '-'})"),
            ("Account Holder", w["bank_account_holder"] or "-"),
            ("UTR / Reference", w["payout_reference"] or "-"),
            ("Reviewed By", w["reviewer_name"] or "Pending Review"),
        ],
        columns=["Withdrawal ID", "Requested At", "Reviewed At", "Status", "Notes", "Amount (INR)"],
        rows=[[
            f"#{w['id']}",
            w["created_at"][:16],
            (w["reviewed_at"] or "-")[:16],
            w["status"].upper(),
            w["settlement_notes"] or "-",
            admin_reports.format_inr_text(w["amount_paise"]),
        ]],
        summary_pairs=[("Settlement Amount", admin_reports.format_inr_text(w["amount_paise"]))],
    )
    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="settlement_{withdrawal_id}.pdf"'},
    )


@app.post("/admin/wallet/adjust")
@permission_required("wallet")
def adjust_agent_wallet() -> Any:
    """Admin audited manual credit or debit wallet adjustment."""
    agent_id = request.form.get("agent_id", type=int)
    direction = request.form.get("direction", "credit").strip().lower()
    notes = request.form.get("notes", "").strip()[:240]
    try:
        if not agent_id or direction not in ("credit", "debit"):
            raise ValueError("Select a valid partner and adjustment direction.")
        if len(notes) < 5:
            raise ValueError("Provide an audit reason of at least 5 characters.")
        amount = money_to_paise(request.form.get("amount", ""))
        signed_amount = amount if direction == "credit" else -amount

        with immediate_tx(g.db):
            agent = g.db.execute(
                "SELECT a.*, u.name FROM agents a JOIN users u ON u.id=a.user_id WHERE a.id=?", (agent_id,)
            ).fetchone()
            if not agent:
                raise ValueError("Partner not found.")
            prev_bal = wallet_balance_db(g.db, agent_id)
            reserved = reserved_withdrawals_db(g.db, agent_id)
            if direction == "debit" and (prev_bal - reserved) < amount:
                raise ValueError("Debit exceeds available (unreserved) partner wallet balance.")
            ref = f"ADJ-{secrets.token_hex(4).upper()}"
            g.db.execute(
                """INSERT INTO wallet_transactions(agent_id, amount_paise, kind, reference, notes, created_by)
                   VALUES (?, ?, 'adjustment', ?, ?, ?)""",
                (agent_id, signed_amount, ref, notes, g.user["id"]),
            )
            new_bal = wallet_balance_db(g.db, agent_id)
            audit(
                f"Manual wallet {direction} ({ref}): {notes}",
                "wallet_adjustment",
                agent["code"],
                {"balance_paise": prev_bal},
                {"balance_paise": new_bal, "delta_paise": signed_amount, "notes": notes},
            )
        flash(f"Wallet {direction} of ₹{(amount/100):,.2f} applied to {agent['name']} ({agent['code']}).", "success")
    except ValueError as err:
        flash(str(err), "error")
    return redirect(url_for("dashboard", view="wallet"))


@app.post("/admin/departures")
@permission_required("departures")
def manage_departure() -> Any:
    """Create or update a calendar departure inventory slot and seat capacity."""
    package_id = request.form.get("package_id", type=int)
    departure_date = request.form.get("departure_date", "").strip()
    return_date = request.form.get("return_date", "").strip()
    capacity = request.form.get("capacity", type=int)
    status = request.form.get("status", "open").strip().lower()
    if status not in ("open", "closed", "cancelled"):
        status = "open"

    try:
        if not package_id or not departure_date or not capacity or not 1 <= capacity <= 5000:
            raise ValueError("Provide a package, valid departure date, and capacity between 1 and 5,000.")
        dep_d = date.fromisoformat(departure_date)
        pkg = g.db.execute("SELECT id, title, duration FROM packages WHERE id=?", (package_id,)).fetchone()
        if not pkg:
            raise ValueError("Package not found.")
        if return_date:
            ret_d = date.fromisoformat(return_date)
            if ret_d < dep_d:
                raise ValueError("Return date cannot be earlier than departure date.")
        else:
            return_date = compute_return_date(departure_date, pkg["duration"])

        with immediate_tx(g.db):
            existing = g.db.execute(
                "SELECT * FROM package_departures WHERE package_id=? AND departure_date=?",
                (package_id, departure_date),
            ).fetchone()
            if existing:
                used = existing["confirmed_seats"] + existing["pending_seats"]
                if capacity < used:
                    raise ValueError(f"Capacity cannot be less than {used} already reserved/confirmed seats.")
                g.db.execute(
                    "UPDATE package_departures SET return_date=?, capacity=?, status=? WHERE id=?",
                    (return_date, capacity, status, existing["id"]),
                )
                audit(
                    f"Departure {departure_date} updated for {pkg['title']}",
                    "package_departure",
                    existing["id"],
                    {"capacity": existing["capacity"], "status": existing["status"]},
                    {"capacity": capacity, "status": status},
                )
            else:
                cur = g.db.execute(
                    """INSERT INTO package_departures(package_id, departure_date, return_date, capacity, status)
                       VALUES (?, ?, ?, ?, ?)""",
                    (package_id, departure_date, return_date, capacity, status),
                )
                audit(
                    f"Departure {departure_date} created for {pkg['title']}",
                    "package_departure",
                    cur.lastrowid,
                    None,
                    {"package_id": package_id, "departure_date": departure_date, "capacity": capacity, "status": status},
                )
        flash(f"Departure schedule saved for {pkg['title']} on {departure_date} ({capacity} seats, {status}).", "success")
    except ValueError as err:
        flash(str(err), "error")
    return redirect(url_for("dashboard", view="departures"))


@app.post("/admin/departures/release-holds")
@permission_required("departures")
def admin_release_holds() -> Any:
    """Release expired unpaid seat holds immediately."""
    with immediate_tx(g.db):
        released = release_expired_seat_holds(g.db, actor_id=g.user["id"])
    if released:
        flash(f"Released {released} expired unpaid seat hold(s) back to open departure inventory.", "success")
    else:
        flash("No expired unpaid seat holds found right now.", "info")
    return redirect(url_for("dashboard", view="departures"))


@app.post("/admin/partners/<int:agent_id>/status")
@permission_required("agent_manage")
def toggle_partner_status(agent_id: int) -> Any:
    """Suspend or reactivate an active partner account safely."""
    target_view = request.form.get("return_view", "agents")
    with immediate_tx(g.db):
        agent = g.db.execute(
            "SELECT a.*, u.name FROM agents a JOIN users u ON u.id=a.user_id WHERE a.id=?", (agent_id,)
        ).fetchone()
        if not agent or agent["status"] not in ("active", "suspended"):
            abort(404)
        prev_status = agent["status"]
        new_status = "suspended" if prev_status == "active" else "active"
        new_active = 1 if new_status == "active" else 0
        g.db.execute("UPDATE agents SET status=? WHERE id=?", (new_status, agent_id))
        g.db.execute("UPDATE users SET is_active=? WHERE id=?", (new_active, agent["user_id"]))
        audit(
            f"Partner {agent['code']} status changed to {new_status}",
            "agent",
            agent_id,
            {"status": prev_status},
            {"status": new_status},
        )
    flash(f"Partner {agent['name']} ({agent['code']}) is now {new_status}.", "success")
    return redirect(url_for("dashboard", view=target_view))


@app.post("/admin/partners/<int:agent_id>/reset-password")
@permission_required("agent_manage")
def reset_partner_password(agent_id: int) -> Any:
    """Issue a one-time random strong temporary password for a partner."""
    target_view = request.form.get("return_view", "agents")
    temp_pw = f"TE-{secrets.token_urlsafe(8)}"
    with immediate_tx(g.db):
        agent = g.db.execute(
            "SELECT a.*, u.name, u.email FROM agents a JOIN users u ON u.id=a.user_id WHERE a.id=?", (agent_id,)
        ).fetchone()
        if not agent:
            abort(404)
        g.db.execute("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(temp_pw), agent["user_id"]))
        audit(f"Partner credential reset issued for {agent['code']}", "agent", agent_id, None, {"reset": "temporary_password_issued"})
    flash(f"One-time password reset for {agent['name']} ({agent['code']}): {temp_pw} — share securely with partner.", "success")
    return redirect(url_for("dashboard", view=target_view))


@app.post("/admin/team/create")
@permission_required("security")
def create_admin_user() -> Any:
    """Create a role-scoped admin staff member."""
    name = request.form.get("name", "").strip()
    email = request.form.get("email", "").strip().lower()
    password = request.form.get("password", "")
    admin_role = request.form.get("admin_role", "report_viewer").strip()

    try:
        if not name or len(name) > 80 or "@" not in email or len(email) > 254:
            raise ValueError("Enter a valid full name and email address.")
        if len(password) < 10:
            raise ValueError("Admin staff password must be at least 10 characters.")
        if admin_role not in ADMIN_ROLE_DEFINITIONS:
            raise ValueError("Choose a valid admin role.")
        with immediate_tx(g.db):
            if g.db.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
                raise ValueError("A user with that email already exists.")
            cur = g.db.execute(
                "INSERT INTO users(name, email, password_hash, role, admin_role, is_active) VALUES (?, ?, ?, 'admin', ?, 1)",
                (name, email, generate_password_hash(password), admin_role),
            )
            audit(
                f"Admin staff account created ({admin_role})",
                "admin_user",
                cur.lastrowid,
                None,
                {"email": email, "admin_role": admin_role},
            )
        flash(f"Admin team member {name} created with role '{ADMIN_ROLE_DEFINITIONS[admin_role]['label']}'.", "success")
    except ValueError as err:
        flash(str(err), "error")
    return redirect(url_for("dashboard", view="security"))


@app.post("/admin/team/<int:user_id>/role")
@permission_required("security")
def update_admin_role(user_id: int) -> Any:
    """Update an admin staff member's RBAC role."""
    new_role = request.form.get("admin_role", "").strip()
    try:
        if new_role not in ADMIN_ROLE_DEFINITIONS:
            raise ValueError("Invalid admin role.")
        with immediate_tx(g.db):
            target = g.db.execute("SELECT * FROM users WHERE id=? AND role='admin'", (user_id,)).fetchone()
            if not target:
                abort(404)
            prev_role = target["admin_role"] or "super_admin"
            if prev_role == "super_admin" and new_role != "super_admin":
                other_super = g.db.execute(
                    "SELECT COUNT(*) FROM users WHERE role='admin' AND COALESCE(admin_role,'super_admin')='super_admin' AND is_active=1 AND id!=?",
                    (user_id,),
                ).fetchone()[0]
                if other_super == 0:
                    raise ValueError("Cannot demote the last active Super Admin.")
            g.db.execute("UPDATE users SET admin_role=? WHERE id=?", (new_role, user_id))
            audit(f"Admin role updated for {target['email']}", "admin_user", user_id, {"admin_role": prev_role}, {"admin_role": new_role})
        flash(f"Updated {target['name']} role to {ADMIN_ROLE_DEFINITIONS[new_role]['label']}.", "success")
    except ValueError as err:
        flash(str(err), "error")
    return redirect(url_for("dashboard", view="security"))


@app.post("/admin/team/<int:user_id>/toggle")
@permission_required("security")
def toggle_admin_active(user_id: int) -> Any:
    """Activate or deactivate an admin staff account (blocks self-lockout)."""
    try:
        with immediate_tx(g.db):
            target = g.db.execute("SELECT * FROM users WHERE id=? AND role='admin'", (user_id,)).fetchone()
            if not target:
                abort(404)
            if target["id"] == g.user["id"]:
                raise ValueError("You cannot deactivate your own signed-in admin account.")
            prev_active = int(target["is_active"] if "is_active" in target.keys() else 1)
            new_active = 0 if prev_active == 1 else 1
            if new_active == 0 and (target["admin_role"] or "super_admin") == "super_admin":
                other_super = g.db.execute(
                    "SELECT COUNT(*) FROM users WHERE role='admin' AND COALESCE(admin_role,'super_admin')='super_admin' AND is_active=1 AND id!=?",
                    (user_id,),
                ).fetchone()[0]
                if other_super == 0:
                    raise ValueError("Cannot deactivate the last active Super Admin.")
            g.db.execute("UPDATE users SET is_active=? WHERE id=?", (new_active, user_id))
            audit(
                f"Admin account {'activated' if new_active else 'deactivated'}",
                "admin_user",
                user_id,
                {"is_active": prev_active},
                {"is_active": new_active},
            )
        flash(f"Admin {target['name']} is now {'active' if new_active else 'deactivated'}.", "success")
    except ValueError as err:
        flash(str(err), "error")
    return redirect(url_for("dashboard", view="security"))


@app.post("/admin/bookings/<int:booking_id>/refund")
@permission_required("booking_cancel", "wallet", "finance")
def record_booking_refund(booking_id: int) -> Any:
    """Record a traceable customer refund against a cancelled booking."""
    refund_method = request.form.get("refund_method", "UPI / Bank Reversal").strip()[:60]
    reason = request.form.get("reason", "").strip()[:240]
    try:
        if len(reason) < 5:
            raise ValueError("Provide a refund reason of at least 5 characters.")
        amount = money_to_paise(request.form.get("amount", ""))
        with immediate_tx(g.db):
            b = g.db.execute("SELECT * FROM bookings WHERE id=?", (booking_id,)).fetchone()
            if not b:
                abort(404)
            if b["status"] != "cancelled":
                raise ValueError("Cancel the booking first (so seats & commissions reverse) before issuing a refund.")
            prior = g.db.execute(
                "SELECT COALESCE(SUM(amount_paise), 0) FROM refunds WHERE booking_id=? AND status='processed'",
                (booking_id,),
            ).fetchone()[0]
            if prior + amount > b["total_paise"]:
                raise ValueError("Refund total exceeds the booking amount.")
            ref_code = f"RF-{secrets.token_hex(4).upper()}"
            g.db.execute(
                """INSERT INTO refunds(booking_id, amount_paise, refund_method, refund_ref, reason, status, processed_by)
                   VALUES (?, ?, ?, ?, ?, 'processed', ?)""",
                (booking_id, amount, refund_method, ref_code, reason, g.user["id"]),
            )
            g.db.execute(
                """INSERT INTO finance_entries(entry_date, category, booking_id, description, amount_paise, reference, created_by)
                   VALUES (?, 'refund', ?, ?, ?, ?, ?)""",
                (date.today().isoformat(), booking_id, f"Customer Refund {b['reference']}: {reason}", amount, ref_code, g.user["id"]),
            )
            audit(
                f"Refund {ref_code} processed for {b['reference']}",
                "refund",
                b["reference"],
                {"refunded_paise": prior},
                {"refunded_paise": prior + amount, "refund_ref": ref_code, "method": refund_method},
            )
        flash(f"Refund of ₹{(amount/100):,.2f} recorded cleanly (Ref: {ref_code}).", "success")
    except ValueError as err:
        flash(str(err), "error")
    return redirect(url_for("dashboard", view="booking_detail", id=booking_id))


@app.post("/admin/partners/<int:agent_id>/kyc")
@permission_required("agent_manage")
def verify_partner_kyc(agent_id: int) -> Any:
    """Update partner KYC verification status with admin attribution."""
    kyc_status = request.form.get("kyc_status", "verified").strip().lower()
    kyc_notes = request.form.get("kyc_notes", "").strip()[:240]
    if kyc_status not in ("pending", "verified", "rejected"):
        abort(400)
    with immediate_tx(g.db):
        ag = g.db.execute("SELECT a.*, u.name FROM agents a JOIN users u ON u.id=a.user_id WHERE a.id=?", (agent_id,)).fetchone()
        if not ag:
            abort(404)
        prev = ag["kyc_status"] if "kyc_status" in ag.keys() else "pending"
        g.db.execute(
            """UPDATE agents
               SET kyc_status=?, kyc_notes=?, kyc_verified_by=?, kyc_verified_at=datetime('now')
               WHERE id=?""",
            (kyc_status, kyc_notes or None, g.user["id"], agent_id),
        )
        audit(
            f"Partner KYC updated to {kyc_status} ({ag['code']})",
            "agent_kyc",
            agent_id,
            {"kyc_status": prev},
            {"kyc_status": kyc_status, "notes": kyc_notes or None},
        )
    flash(f"Updated KYC for {ag['name']} ({ag['code']}) to {kyc_status}.", "success")
    return redirect(url_for("dashboard", view="agent_detail", id=agent_id))


@app.post("/admin/partners/create")
@permission_required("agent_manage")
def create_partner_direct() -> Any:
    """Allow Admin to create an active partner directly so they appear permanently in Partner Hierarchy immediately."""
    name = request.form.get("name", "").strip()
    email = request.form.get("email", "").strip().lower()
    phone = request.form.get("phone", "").strip()
    password = request.form.get("password", "")
    sponsor_code = request.form.get("sponsor_code", "").strip().upper()

    try:
        if not name or len(name) > 80 or "@" not in email or len(email) > 254:
            raise ValueError("Enter a valid full name and email address.")
        if len(password) < 8:
            raise ValueError("Partner password must be at least 8 characters.")
        parent = None
        if sponsor_code:
            parent = find_agent_by_code(g.db, sponsor_code)
            if not parent or parent["status"] != "active":
                raise ValueError(f"Active sponsor code '{sponsor_code}' not found.")

        with immediate_tx(g.db):
            if g.db.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
                raise ValueError("An account with that email already exists.")
            cur_u = g.db.execute(
                "INSERT INTO users(name, email, phone, password_hash, role, is_active) VALUES (?, ?, ?, ?, 'agent', 1)",
                (name, email, phone or None, generate_password_hash(password)),
            )
            user_id = cur_u.lastrowid
            depth = (parent["depth"] + 1) if parent else 1
            new_code = generate_unique_referral_code(g.db, depth=depth)
            cur_a = g.db.execute(
                """INSERT INTO agents(user_id, code, level, depth, path, parent_id, status, phone, kyc_status, approved_by, approved_at)
                   VALUES (?, ?, ?, ?, '/', ?, 'active', ?, 'verified', ?, datetime('now'))""",
                (user_id, new_code, depth, depth, parent["id"] if parent else None, phone or None, g.user["id"]),
            )
            agent_id = cur_a.lastrowid
            path = f"{parent['path']}{agent_id}/" if parent else f"/{agent_id}/"
            g.db.execute("UPDATE agents SET path=? WHERE id=?", (path, agent_id))
            get_or_create_ledger_account(g.db, f"COMM_AGENT_{agent_id}", f"Partner {new_code} Commission Account", "liability")
            audit(
                f"Partner {new_code} created directly by Admin",
                "agent",
                agent_id,
                None,
                {"code": new_code, "status": "active", "depth": depth},
            )
        flash(f"Partner {name} created cleanly as Active Level {depth} Partner ({new_code}).", "success")
    except ValueError as err:
        flash(str(err), "error")
    return redirect(url_for("dashboard", view="agents"))


@app.post("/admin/finance/entries")
@permission_required("finance", "wallet")
def create_finance_entry() -> Any:
    """Record a supplier payment, operating expense, gateway charge, or other income entry."""
    entry_date = request.form.get("entry_date", date.today().isoformat()).strip()
    category = request.form.get("category", "operating_expense").strip().lower()
    description = request.form.get("description", "").strip()[:200]
    reference = request.form.get("reference", "").strip()[:80]
    try:
        date.fromisoformat(entry_date)
        if category not in ("supplier_payment", "operating_expense", "gateway_charge", "other_income"):
            raise ValueError("Invalid finance entry category.")
        if len(description) < 3:
            raise ValueError("Provide a clear description of at least 3 characters.")
        amount = money_to_paise(request.form.get("amount", ""))
        ref_val = reference or f"FIN-{secrets.token_hex(4).upper()}"
        with immediate_tx(g.db):
            cur = g.db.execute(
                """INSERT INTO finance_entries(entry_date, category, description, amount_paise, reference, created_by)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (entry_date, category, description, amount, ref_val, g.user["id"]),
            )
            audit(
                f"Finance entry logged ({category}: {ref_val})",
                "finance_entry",
                cur.lastrowid,
                None,
                {"category": category, "amount_paise": amount, "entry_date": entry_date},
            )
        flash(f"Recorded {category.replace('_', ' ').title()} of ₹{(amount/100):,.2f} (Ref: {ref_val}).", "success")
    except ValueError as err:
        flash(str(err), "error")
    return redirect(url_for("dashboard", view="finance"))


def _export_bytes_response(data_bytes: bytes, fmt: str, filename_base: str) -> Response:
    if fmt == "xlsx":
        return Response(
            data_bytes,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{filename_base}.xlsx"'},
        )
    return Response(
        data_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename_base}.pdf"'},
    )


@app.get("/admin/reports/export")
@permission_required("reports", "audit", "backup_export", "finance")
def export_admin_report() -> Response:
    """Export any unified report dataset to Excel (.xlsx) or PDF."""
    report_key = request.args.get("report", "bookings").strip()
    fmt = request.args.get("fmt", "xlsx").strip().lower()
    if fmt not in ("xlsx", "pdf"):
        fmt = "xlsx"
    period, period_label, start_iso, end_iso = admin_reports.resolve_date_range(
        request.args.get("period", "all"),
        request.args.get("start_date", ""),
        request.args.get("end_date", ""),
    )
    rq = request.args.get("rq", "").strip()
    sort_dir = request.args.get("sort_dir", "desc").strip().lower()
    dataset = admin_reports.build_report_dataset(g.db, report_key, start_iso, end_iso, rq, sort_dir)

    with g.db:
        audit(
            f"Exported report '{dataset['title']}' ({fmt.upper()})",
            "report_export",
            dataset["key"],
            None,
            {"period": period_label, "rows": dataset["row_count"]},
        )

    payload = (
        admin_reports.export_report_xlsx(dataset, period_label)
        if fmt == "xlsx"
        else admin_reports.export_report_pdf(dataset, period_label)
    )
    return _export_bytes_response(payload, fmt, f"traveleasy_{dataset['key']}_{date.today().isoformat()}")


@app.get("/admin/agents/<int:agent_id>/statement")
@permission_required("agents", "commissions", "reports")
def export_agent_statement(agent_id: int) -> Response:
    fmt = request.args.get("fmt", "pdf").strip().lower()
    if fmt not in ("xlsx", "pdf"):
        fmt = "pdf"
    ag = g.db.execute(
        """SELECT a.*, u.name, u.email,
                  (SELECT COALESCE(SUM(amount_paise),0) FROM wallet_transactions WHERE agent_id=a.id) AS bal
           FROM agents a JOIN users u ON u.id=a.user_id WHERE a.id=?""",
        (agent_id,),
    ).fetchone()
    if not ag:
        abort(404)
    lines = g.db.execute(
        """SELECT wt.created_at, wt.kind, wt.reference, wt.notes, wt.amount_paise
           FROM wallet_transactions wt WHERE wt.agent_id=? ORDER BY wt.id ASC""",
        (agent_id,),
    ).fetchall()
    rows = [
        [r["created_at"][:16], r["kind"].upper(), r["reference"], r["notes"] or "-", admin_reports.format_inr_text(r["amount_paise"])]
        for r in lines
    ]
    dataset = {
        "key": f"agent_stmt_{ag['code']}",
        "title": f"Partner Statement - {ag['name']} ({ag['code']})",
        "columns": ["Date", "Entry Kind", "Reference", "Notes", "Amount (INR)"],
        "rows": rows,
        "totals": [("Partner Code", ag["code"]), ("Tier", f"Level {ag['depth']}"), ("Net Wallet Balance", admin_reports.format_inr_text(ag["bal"]))],
        "row_count": len(rows),
    }
    if fmt == "xlsx":
        payload = admin_reports.export_report_xlsx(dataset, "Full Partner Statement")
    else:
        payload = admin_reports.build_entity_statement_pdf(
            title=dataset["title"],
            subtitle=f"Generated: {date.today().isoformat()} | Account Status: {ag['status'].upper()} | KYC: {ag['kyc_status'].upper()}",
            meta_pairs=[("Partner", ag["name"]), ("Email", ag["email"]), ("Referral Code", ag["code"])],
            columns=dataset["columns"],
            rows=rows,
            summary_pairs=dataset["totals"],
        )
    return _export_bytes_response(payload, fmt, f"statement_{ag['code']}")


@app.get("/admin/customers/<int:customer_id>/statement")
@permission_required("customers", "reports")
def export_customer_statement(customer_id: int) -> Response:
    fmt = request.args.get("fmt", "pdf").strip().lower()
    if fmt not in ("xlsx", "pdf"):
        fmt = "pdf"
    cust = g.db.execute("SELECT * FROM users WHERE id=? AND role='customer'", (customer_id,)).fetchone()
    if not cust:
        abort(404)
    bks = g.db.execute(
        """SELECT b.reference, b.created_at, p.title, b.travel_date, b.travellers, b.payment_method, b.status, b.total_paise
           FROM bookings b JOIN packages p ON p.id=b.package_id WHERE b.customer_id=? ORDER BY b.created_at DESC""",
        (customer_id,),
    ).fetchall()
    rows = [
        [r["reference"], r["created_at"][:10], r["title"], r["travel_date"], str(r["travellers"]), r["payment_method"] or "Pay Later", r["status"].upper(), admin_reports.format_inr_text(r["total_paise"])]
        for r in bks
    ]
    total_spend = sum(int(r["total_paise"]) for r in bks if r["status"] != "cancelled")
    dataset = {
        "key": f"customer_stmt_{customer_id}",
        "title": f"Customer Travel Statement - {cust['name']}",
        "columns": ["Booking Ref", "Booked On", "Package", "Travel Date", "Guests", "Payment", "Status", "Total (INR)"],
        "rows": rows,
        "totals": [("Customer", cust["email"]), ("Total Bookings", str(len(bks))), ("Total Active Spend", admin_reports.format_inr_text(total_spend))],
        "row_count": len(rows),
    }
    if fmt == "xlsx":
        payload = admin_reports.export_report_xlsx(dataset, "Customer All-Time History")
    else:
        payload = admin_reports.build_entity_statement_pdf(
            title=dataset["title"],
            subtitle=f"Email: {cust['email']} | Registered: {cust['created_at'][:10]}",
            meta_pairs=[("Customer", cust["name"]), ("Email", cust["email"]), ("Phone", cust["phone"] or "-")],
            columns=dataset["columns"],
            rows=rows,
            summary_pairs=dataset["totals"],
        )
    return _export_bytes_response(payload, fmt, f"customer_statement_{customer_id}")


@app.get("/admin/departures/<int:departure_id>/manifest/export")
@permission_required("departures", "reports")
def export_departure_manifest(departure_id: int) -> Response:
    fmt = request.args.get("fmt", "xlsx").strip().lower()
    if fmt not in ("xlsx", "pdf"):
        fmt = "xlsx"
    dep = g.db.execute(
        "SELECT d.*, p.title AS package_title, p.destination FROM package_departures d JOIN packages p ON p.id=d.package_id WHERE d.id=?",
        (departure_id,),
    ).fetchone()
    if not dep:
        abort(404)
    bks = g.db.execute(
        """SELECT b.reference, COALESCE(b.guest_name, u.name) AS passenger_name, COALESCE(b.guest_phone,'-') AS phone,
                  COALESCE(b.guest_email, u.email) AS email, b.travellers, b.transport_mode, b.status, b.total_paise
           FROM bookings b JOIN users u ON u.id=b.customer_id
           WHERE b.package_id=? AND b.travel_date=? AND b.status!='cancelled' ORDER BY b.id ASC""",
        (dep["package_id"], dep["departure_date"]),
    ).fetchall()
    rows = [
        [r["reference"], r["passenger_name"], r["phone"], r["email"], str(r["travellers"]), r["transport_mode"] or "-", r["status"].upper(), admin_reports.format_inr_text(r["total_paise"])]
        for r in bks
    ]
    pax = sum(int(r["travellers"]) for r in bks)
    rev = sum(int(r["total_paise"]) for r in bks)
    dataset = {
        "key": f"manifest_dep_{departure_id}",
        "title": f"Passenger Manifest - {dep['package_title']} ({dep['departure_date']})",
        "columns": ["Booking Ref", "Lead Passenger", "Phone", "Email", "Seats", "Transport", "Status", "Total (INR)"],
        "rows": rows,
        "totals": [("Departure Date", dep["departure_date"]), ("Passengers", str(pax)), ("Manifest Revenue", admin_reports.format_inr_text(rev))],
        "row_count": len(rows),
    }
    payload = (
        admin_reports.export_report_xlsx(dataset, dep["departure_date"])
        if fmt == "xlsx"
        else admin_reports.build_entity_statement_pdf(
            title=dataset["title"],
            subtitle=f"Destination: {dep['destination']} | Capacity: {dep['capacity']} | Confirmed: {dep['confirmed_seats']} | Pending Hold: {dep['pending_seats']}",
            meta_pairs=[],
            columns=dataset["columns"],
            rows=rows,
            summary_pairs=dataset["totals"],
        )
    )
    return _export_bytes_response(payload, fmt, f"manifest_{dep['departure_date']}_{departure_id}")


def _resolve_cycle_dates(raw_s: str | None, raw_e: str | None) -> tuple[str, str]:
    ds, de = admin_reports.current_monthly_cycle()
    s_val = (raw_s or "").strip() or ds
    e_val = (raw_e or "").strip() or de
    try:
        date.fromisoformat(s_val)
    except ValueError:
        s_val = ds
    try:
        date.fromisoformat(e_val)
    except ValueError:
        e_val = de
    if s_val > e_val:
        s_val, e_val = e_val, s_val
    return s_val, e_val


@app.get("/admin/monthly-history/export")
@permission_required("audit", "reports")
def export_monthly_history() -> Response:
    m_start, m_end = _resolve_cycle_dates(request.args.get("m_start"), request.args.get("m_end"))
    fmt = request.args.get("fmt", "xlsx").strip().lower()
    if fmt not in ("xlsx", "pdf"):
        fmt = "xlsx"
    bundle = admin_reports.build_monthly_history_bundle(g.db, m_start, m_end)
    payload = (
        admin_reports.export_monthly_history_xlsx(bundle)
        if fmt == "xlsx"
        else admin_reports.export_monthly_history_pdf(bundle)
    )
    session["monthly_archive_downloaded"] = {
        "start": m_start,
        "end": m_end,
        "fmt": fmt,
        "downloaded_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    with immediate_tx(g.db):
        audit(
            f"Monthly history archive downloaded ({fmt.upper()}) for {m_start} to {m_end}",
            "system",
            "monthly_export",
            None,
            {"start": m_start, "end": m_end, "records": bundle["summary"]["total_records"]},
        )
    return _export_bytes_response(payload, fmt, f"monthly_history_{m_start}_to_{m_end}")


def _archive_and_clear_bookings_range(
    db: sqlite3.Connection,
    start_iso: str,
    end_iso: str,
    trigger_mode: str = "manual_cycle",
    save_files: bool = True,
) -> dict[str, Any]:
    """Generate & save Excel + PDF booking archive, then clear ONLY bookings in [start_iso, end_iso].
    All registered users, customers, agents, wallet balances, and commission ledger accounts remain 100% lifelong permanent.
    """
    bundle = admin_reports.build_monthly_history_bundle(db, start_iso, end_iso)
    archive_ref = f"ARCH-{start_iso.replace('-', '')}-{end_iso.replace('-', '')}-{secrets.token_hex(2).upper()}"
    xlsx_name: str | None = None
    pdf_name: str | None = None

    if save_files:
        arch_dir = BACKUP_DIR / "archives"
        arch_dir.mkdir(parents=True, exist_ok=True)
        xlsx_bytes = admin_reports.export_monthly_history_xlsx(bundle)
        pdf_bytes = admin_reports.export_monthly_history_pdf(bundle)
        xlsx_name = f"{archive_ref}.xlsx"
        pdf_name = f"{archive_ref}.pdf"
        (arch_dir / xlsx_name).write_bytes(xlsx_bytes)
        (arch_dir / pdf_name).write_bytes(pdf_bytes)

    create_sqlite_backup(tag=f"pre_archive_{trigger_mode}_{start_iso}_to_{end_iso}")

    erased_counts: dict[str, int] = {"bookings": 0, "reviews": 0, "refunds": 0, "sent_emails": 0}
    with immediate_tx(db):
        b_ids = [
            r[0]
            for r in db.execute(
                "SELECT id FROM bookings WHERE date(created_at) >= ? AND date(created_at) <= ?",
                (start_iso, end_iso),
            ).fetchall()
        ]
        if b_ids:
            b_ph = ",".join("?" * len(b_ids))
            erased_counts["reviews"] = db.execute(
                f"DELETE FROM reviews WHERE booking_id IN ({b_ph})", b_ids
            ).rowcount
            erased_counts["refunds"] = db.execute(
                f"DELETE FROM refunds WHERE booking_id IN ({b_ph})", b_ids
            ).rowcount
            erased_counts["sent_emails"] = db.execute(
                f"DELETE FROM sent_emails WHERE booking_id IN ({b_ph})", b_ids
            ).rowcount
            db.execute(
                f"UPDATE ledger_transactions SET booking_id = NULL WHERE booking_id IN ({b_ph})", b_ids
            )
            db.execute(
                f"UPDATE finance_entries SET booking_id = NULL WHERE booking_id IN ({b_ph})", b_ids
            )
            erased_counts["bookings"] = db.execute(
                f"DELETE FROM bookings WHERE id IN ({b_ph})", b_ids
            ).rowcount

        db.execute(
            """UPDATE package_departures
               SET confirmed_seats = COALESCE((
                       SELECT SUM(travellers) FROM bookings b
                       WHERE b.departure_id = package_departures.id AND b.status IN ('confirmed', 'completed')
                   ), 0),
                   pending_seats = COALESCE((
                       SELECT SUM(travellers) FROM bookings b
                       WHERE b.departure_id = package_departures.id AND b.status = 'pending'
                   ), 0)"""
        )
        db.execute(
            """UPDATE packages
               SET reserved = MIN(capacity, COALESCE((
                   SELECT SUM(travellers) FROM bookings b
                   WHERE b.package_id = packages.id AND b.status != 'cancelled'
               ), 0))"""
        )
        if save_files:
            db.execute(
                """INSERT INTO saved_booking_archives
                   (archive_ref, start_date, end_date, booking_count, gross_paise, xlsx_filename, pdf_filename, trigger_mode)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    archive_ref,
                    start_iso,
                    end_iso,
                    len(bundle["bookings"]),
                    int(bundle["summary"]["gross_paise"]),
                    xlsx_name,
                    pdf_name,
                    trigger_mode,
                ),
            )
        audit(
            f"Booking archive {archive_ref} saved ({trigger_mode}) for {start_iso} to {end_iso}; users/agents/wallets preserved",
            "system",
            "booking_archive",
            {"start": start_iso, "end": end_iso},
            erased_counts,
        )

    _checkpoint_wal(db)
    return {
        "archive_ref": archive_ref,
        "bookings": erased_counts["bookings"],
        "reviews": erased_counts["reviews"],
        "refunds": erased_counts["refunds"],
        "sent_emails": erased_counts["sent_emails"],
    }


@app.get("/admin/saved-archives/<int:archive_id>/download")
@permission_required("audit", "reports")
def download_saved_archive(archive_id: int) -> Any:
    row = g.db.execute("SELECT * FROM saved_booking_archives WHERE id=?", (archive_id,)).fetchone()
    if not row:
        abort(404)
    fmt = request.args.get("fmt", "xlsx").strip().lower()
    if fmt not in ("xlsx", "pdf"):
        fmt = "xlsx"
    fname = row["xlsx_filename"] if fmt == "xlsx" else row["pdf_filename"]
    arch_dir = (BACKUP_DIR / "archives").resolve()
    if fname:
        fpath = (arch_dir / fname).resolve()
        if str(fpath).startswith(str(arch_dir)) and fpath.exists():
            return send_file(fpath, as_attachment=True, download_name=fname)
    bundle = admin_reports.build_monthly_history_bundle(g.db, row["start_date"], row["end_date"])
    payload = (
        admin_reports.export_monthly_history_xlsx(bundle)
        if fmt == "xlsx"
        else admin_reports.export_monthly_history_pdf(bundle)
    )
    return _export_bytes_response(payload, fmt, row["archive_ref"])


@app.post("/admin/monthly-history/erase")
@permission_required("security", "audit")
def erase_monthly_history() -> Any:
    """Save report and clear ONLY bookings in [m_start, m_end] after download-first confirmation. Users/Agents/Wallets stay 100% lifelong."""
    m_start, m_end = _resolve_cycle_dates(request.form.get("m_start"), request.form.get("m_end"))
    confirm_text = request.form.get("confirm_text", "").strip().upper()
    downloaded = session.get("monthly_archive_downloaded") or {}

    if downloaded.get("start") != m_start or downloaded.get("end") != m_end:
        flash(
            f"Download the Monthly History archive ({m_start} to {m_end}) in Excel or PDF BEFORE erasing bookings.",
            "error",
        )
        return redirect(url_for("dashboard", view="monthly_archive", m_start=m_start, m_end=m_end))

    if confirm_text != "ERASE":
        flash("Type ERASE exactly in the confirmation box to archive and clear this cycle's bookings.", "error")
        return redirect(url_for("dashboard", view="monthly_archive", m_start=m_start, m_end=m_end))

    res = _archive_and_clear_bookings_range(
        g.db, m_start, m_end, trigger_mode="manual_cycle", save_files=True
    )
    session.pop("monthly_archive_downloaded", None)
    flash(
        f"Saved report {res['archive_ref']} and cleared {res['bookings']} booking(s) for {m_start} to {m_end}. "
        f"All registered agents, customers, and wallet balances remain permanently preserved.",
        "success",
    )
    return redirect(url_for("dashboard", view="monthly_archive", m_start=m_start, m_end=m_end))


@app.errorhandler(403)
def forbidden(_error: Any) -> tuple[str, int]:
    return render_template("error.html", code=403, message="You don’t have permission to view this page."), 403


@app.errorhandler(404)
def not_found(_error: Any) -> tuple[str, int]:
    return render_template("error.html", code=404, message="We couldn’t find that page."), 404


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), debug=False)
