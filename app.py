from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import smtplib
import socket
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from email.message import EmailMessage
from functools import wraps
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urlsplit

from flask import Flask, Response, abort, flash, g, has_request_context, jsonify, redirect, render_template, render_template_string, request, send_file, session, url_for
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from markupsafe import escape
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

import admin_reports

try:
    from dotenv import dotenv_values, load_dotenv
except ImportError:
    dotenv_values = None
    load_dotenv = None

try:
    import razorpay
except ImportError:
    razorpay = None  # type: ignore[assignment]

ROOT = Path(__file__).resolve().parent
if load_dotenv is not None:
    load_dotenv(ROOT / ".env", override=False)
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
SEAT_HOLD_HOURS = max(1, int(os.environ.get("TRAVEL_ERP_SEAT_HOLD_HOURS", "72")))
PASSWORD_RESET_MAX_AGE = 1800  # 30 minutes
BOOKING_ACTIVE_WINDOW_DAYS = 90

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
        "permissions": ["overview", "bookings", "booking_cancel", "commissions", "wallet", "wallet_review", "wallet_adjust", "finance", "suppliers", "customers", "reports", "analytics", "audit", "backup_export"],
    },
    "booking_manager": {
        "label": "Booking Manager",
        "description": "Manage bookings, payment recording, cancellations, departures, CRM leads, customers, and inquiries.",
        "permissions": ["overview", "bookings", "booking_cancel", "departures", "customers", "crm", "inquiries", "emails", "reports"],
    },
    "operations_manager": {
        "label": "Operations Manager",
        "description": "Manage tour packages, calendar departures, suppliers, passenger lists, and operational bookings.",
        "permissions": ["overview", "packages", "departures", "suppliers", "bookings", "inquiries", "reports"],
    },
    "agent_manager": {
        "label": "Agent Manager",
        "description": "Partner applications, KYC verification, approvals, suspension/activation, credential resets, and hierarchy.",
        "permissions": ["overview", "agents", "agent_manage", "bookings", "reports"],
    },
    "customer_support": {
        "label": "Customer Support",
        "description": "Customer profiles, CRM leads, contact inbox, traveler reviews, dispatched emails, and read-only booking assistance.",
        "permissions": ["overview", "bookings", "customers", "crm", "inquiries", "emails", "reviews"],
    },
    "report_viewer": {
        "label": "Report Viewer",
        "description": "Read-only access to overview metrics, analytics forecasting, finance summaries, customers, reports, and data exports.",
        "permissions": ["overview", "analytics", "bookings", "agents", "customers", "commissions", "finance", "reports", "audit", "backup_export"],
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


APP_BOOT_ID = secrets.token_hex(12)

app = Flask(__name__)
app.config.update(
    SECRET_KEY=load_or_create_secret_key(),
    SESSION_COOKIE_NAME="traveleasy_sid",
    SESSION_REFRESH_EACH_REQUEST=False,
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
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
    email TEXT NOT NULL COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('admin', 'agent', 'customer')),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(email, role)
);
CREATE TABLE IF NOT EXISTS password_reset_tokens (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash TEXT NOT NULL UNIQUE,
    expires_at TEXT NOT NULL,
    used_at TEXT,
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
    attachment_name TEXT,
    attachment_size INTEGER DEFAULT 0,
    delivery_channel TEXT NOT NULL DEFAULT 'local_outbox',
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
    level INTEGER PRIMARY KEY CHECK (level BETWEEN 1 AND 5),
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
    dist1_bps INTEGER NOT NULL DEFAULT 500 CHECK (dist1_bps BETWEEN 0 AND 10000),
    dist2_bps INTEGER NOT NULL DEFAULT 300 CHECK (dist2_bps BETWEEN 0 AND 10000),
    dist3_bps INTEGER NOT NULL DEFAULT 200 CHECK (dist3_bps BETWEEN 0 AND 10000),
    dist4_bps INTEGER NOT NULL DEFAULT 0 CHECK (dist4_bps BETWEEN 0 AND 10000),
    max_override_depth INTEGER NOT NULL DEFAULT 5 CHECK (max_override_depth BETWEEN 0 AND 5),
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


def _get_smtp_config(db: sqlite3.Connection | None = None) -> dict[str, Any]:
    """Resolve SMTP settings, prioritizing complete Admin app_settings (when saved with password) over env/.env."""
    cfg_db: dict[str, str] = {}
    if db is not None:
        try:
            for r in db.execute(
                "SELECT setting_key, setting_value FROM app_settings WHERE setting_key LIKE 'smtp_%'"
            ).fetchall():
                cfg_db[str(r[0])] = str(r[1] or "")
        except Exception:
            pass
    env_map: dict[str, Any] = {}
    if dotenv_values is not None and (ROOT / ".env").exists():
        try:
            env_map = dict(dotenv_values(ROOT / ".env") or {})
        except Exception:
            env_map = {}

    def _pick_env(primary: str, secondary: str, default_val: str = "") -> str:
        val = os.environ.get(primary) or os.environ.get(secondary) or env_map.get(primary) or env_map.get(secondary) or default_val
        return str(val or "").strip()

    db_complete = bool((cfg_db.get("smtp_host") or "").strip() and (cfg_db.get("smtp_password") or "").strip())
    if db_complete:
        host = (cfg_db.get("smtp_host") or _pick_env("TRAVEL_ERP_SMTP_HOST", "SMTP_HOST")).strip()
        port_raw = (cfg_db.get("smtp_port") or _pick_env("TRAVEL_ERP_SMTP_PORT", "SMTP_PORT") or "587").strip()
        user = (cfg_db.get("smtp_user") or _pick_env("TRAVEL_ERP_SMTP_USER", "SMTP_USER")).strip()
        password = (cfg_db.get("smtp_password") or _pick_env("TRAVEL_ERP_SMTP_PASSWORD", "SMTP_PASSWORD")).strip()
        sender = (cfg_db.get("smtp_from") or _pick_env("TRAVEL_ERP_SMTP_FROM", "SMTP_FROM") or user or "no-reply@traveleasy.local").strip()
        tls_raw = (cfg_db.get("smtp_use_tls") or _pick_env("TRAVEL_ERP_SMTP_TLS", "SMTP_USE_TLS") or "true").strip().lower()
        source = "database"
    else:
        host = (_pick_env("TRAVEL_ERP_SMTP_HOST", "SMTP_HOST") or cfg_db.get("smtp_host") or "").strip()
        port_raw = (_pick_env("TRAVEL_ERP_SMTP_PORT", "SMTP_PORT") or cfg_db.get("smtp_port") or "587").strip()
        user = (_pick_env("TRAVEL_ERP_SMTP_USER", "SMTP_USER") or cfg_db.get("smtp_user") or "").strip()
        password = (_pick_env("TRAVEL_ERP_SMTP_PASSWORD", "SMTP_PASSWORD") or cfg_db.get("smtp_password") or "").strip()
        sender = (_pick_env("TRAVEL_ERP_SMTP_FROM", "SMTP_FROM") or cfg_db.get("smtp_from") or user or "no-reply@traveleasy.local").strip()
        tls_raw = (_pick_env("TRAVEL_ERP_SMTP_TLS", "SMTP_USE_TLS") or cfg_db.get("smtp_use_tls") or "true").strip().lower()
        source = "environment" if _pick_env("TRAVEL_ERP_SMTP_HOST", "SMTP_HOST") else ("database" if host else "unconfigured")

    try:
        port = int(port_raw)
    except ValueError:
        port = 587
    if "gmail" in host.lower() and password:
        password = password.replace(" ", "")
    use_tls = tls_raw in ("1", "true", "yes", "on")
    return {
        "host": host,
        "port": port,
        "user": user,
        "password": password,
        "from_addr": sender,
        "use_tls": use_tls,
        "configured": bool(host and (not user or password)),
        "source": source,
    }


def _connect_ipv4_socket(host: str, port: int, timeout: float) -> socket.socket:
    last_err: OSError | None = None
    for af, st, pr, _, sa in socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM):
        sock = None
        try:
            sock = socket.socket(af, st, pr)
            sock.settimeout(timeout)
            sock.connect(sa)
            return sock
        except OSError as err:
            last_err = err
            if sock is not None:
                sock.close()
    if last_err is not None:
        raise last_err
    raise OSError(f"No reachable IPv4 route for {host}:{port}")


class _IPv4SMTP(smtplib.SMTP):
    def _get_socket(self, host, port, timeout):
        return _connect_ipv4_socket(host, port, timeout)


class _IPv4SMTP_SSL(smtplib.SMTP_SSL):
    def _get_socket(self, host, port, timeout):
        sock = _connect_ipv4_socket(host, port, timeout)
        return self.context.wrap_socket(sock, server_hostname=self._host or host)


@contextmanager
def _open_smtp_and_login(cfg: dict[str, Any]):
    """Open an authenticated SMTP or SMTP_SSL connection using IPv4 with Gmail 587->465 fallback."""
    host = cfg["host"]
    port = int(cfg["port"])
    ports_to_try = [port]
    if "gmail" in host.lower() and port == 587:
        ports_to_try.append(465)

    server = None
    last_err: Exception | None = None
    for idx, p in enumerate(ports_to_try):
        cand = None
        try:
            cand = _IPv4SMTP_SSL(host, p, timeout=12) if p == 465 else _IPv4SMTP(host, p, timeout=12)
            if p != 465 and cfg["use_tls"]:
                cand.starttls()
            if cfg["user"]:
                cand.login(cfg["user"], cfg["password"])
            server = cand
            break
        except OSError as net_err:
            if cand is not None:
                try:
                    cand.close()
                except Exception:
                    pass
            last_err = net_err
            if idx + 1 < len(ports_to_try):
                continue
            raise
    if server is None:
        if last_err is not None:
            raise last_err
        raise OSError("Unable to connect to SMTP server.")
    try:
        yield server
    finally:
        try:
            server.quit()
        except Exception:
            try:
                server.close()
            except Exception:
                pass


def _smtp_send(
    recipient_email: str,
    subject: str,
    html_body: str,
    attachment_bytes: bytes | None = None,
    attachment_name: str | None = None,
    db: sqlite3.Connection | None = None,
) -> tuple[str, str | None]:
    """Deliver email via SMTP when configured; return (delivery_channel, error_detail)."""
    cfg = _get_smtp_config(db)
    if not cfg["host"]:
        return "local_outbox", "SMTP host not configured (saved to Admin Dispatched Emails outbox)."
    if cfg["user"] and not cfg["password"]:
        return "local_outbox", "SMTP_PASSWORD app key not set yet in .env / Render Environment Variables / Admin → Emails (saved to Outbox only)."

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = cfg["from_addr"]
    msg["To"] = recipient_email
    plain_text = re.sub(r"<[^>]+>", " ", html_body)
    plain_text = re.sub(r"\s+", " ", plain_text).strip()
    msg.set_content(plain_text)
    msg.add_alternative(html_body, subtype="html")
    if attachment_bytes and attachment_name:
        msg.add_attachment(
            attachment_bytes,
            maintype="application",
            subtype="pdf",
            filename=attachment_name,
        )
    try:
        with _open_smtp_and_login(cfg) as server:
            server.send_message(msg)
        return "smtp", None
    except Exception as err:
        print("SMTP delivery warning:", err)
        return "smtp_failed", str(err)[:240]


def dispatch_email(
    db: sqlite3.Connection,
    recipient_email: str,
    recipient_name: str,
    subject: str,
    email_type: str,
    body_html: str,
    booking_id: int | None = None,
    booking_ref: str | None = None,
    attachment_bytes: bytes | None = None,
    attachment_name: str | None = None,
) -> tuple[str, str | None]:
    """Persist outbound transactional email to sent_emails and attempt SMTP dispatch."""
    channel, err_detail = _smtp_send(recipient_email, subject, body_html, attachment_bytes, attachment_name, db=db)
    att_size = len(attachment_bytes) if attachment_bytes else 0
    try:
        se_cols_now = {r[1] for r in db.execute("PRAGMA table_info(sent_emails)").fetchall()}
        if "delivery_error" in se_cols_now:
            db.execute(
                """INSERT INTO sent_emails
                   (booking_id, booking_ref, recipient_email, recipient_name, subject, email_type, body_html, status, attachment_name, attachment_size, delivery_channel, delivery_error)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'delivered', ?, ?, ?, ?)""",
                (
                    booking_id,
                    booking_ref,
                    recipient_email,
                    recipient_name,
                    subject,
                    email_type,
                    body_html,
                    attachment_name,
                    att_size,
                    channel,
                    err_detail,
                ),
            )
        else:
            db.execute(
                """INSERT INTO sent_emails
                   (booking_id, booking_ref, recipient_email, recipient_name, subject, email_type, body_html, status, attachment_name, attachment_size, delivery_channel)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'delivered', ?, ?, ?)""",
                (
                    booking_id,
                    booking_ref,
                    recipient_email,
                    recipient_name,
                    subject,
                    email_type,
                    body_html,
                    attachment_name,
                    att_size,
                    channel,
                ),
            )
    except Exception as e:
        print("Email logging error:", e)
    return channel, err_detail


def _attach_booking_doc_fields(db: sqlite3.Connection, booking_dict: dict[str, Any]) -> dict[str, Any]:
    pax_info = get_booking_pax_map(db).get(booking_dict.get("reference") or "", {})
    booking_dict["adults"] = int(pax_info.get("adults") or booking_dict.get("travellers") or 1)
    booking_dict["children_2_12"] = int(pax_info.get("children_2_12") or 0)
    booking_dict["infants_0_2"] = int(pax_info.get("infants_0_2") or 0)
    ref = str(booking_dict.get("reference") or "").strip()
    if ref:
        cards = get_generated_coupon_cards(db)
        matched_card = next((c for c in cards if c.get("booking_ref") == ref and c.get("code")), None)
        if matched_card:
            booking_dict["issued_coupon_code"] = matched_card.get("code")
    booking_dict["inv_calc"] = admin_reports.compute_invoice_breakdown(booking_dict)
    return booking_dict


def _fetch_full_booking_for_doc(db: sqlite3.Connection, booking_id: int) -> dict[str, Any] | None:
    row = db.execute(
        """SELECT b.*, p.title, p.destination, p.duration, p.category, p.image_file, p.price_paise,
                  d.stay_type, d.meal_plan, d.transport, d.inclusions, d.itinerary,
                  u.name AS customer_name, u.email AS customer_email, u.phone AS customer_phone,
                  a.code AS agent_code, au.name AS agent_name
           FROM bookings b
           JOIN packages p ON p.id=b.package_id
           LEFT JOIN package_details d ON d.package_id=p.id
           JOIN users u ON u.id=b.customer_id
           LEFT JOIN agents a ON a.id=b.agent_id
           LEFT JOIN users au ON au.id=a.user_id
           WHERE b.id=?""",
        (booking_id,),
    ).fetchone()
    row_dict = dict(row) if row else None
    if row_dict:
        _attach_booking_doc_fields(db, row_dict)
    return row_dict


def _notify_query_and_activity_emails(
    db: sqlite3.Connection,
    *,
    customer_email: str | None,
    customer_name: str,
    email_type: str,
    title: str,
    summary_lines: list[str],
    booking_id: int | None = None,
    booking_ref: str | None = None,
) -> None:
    """Send customer confirmation and TravelEasy desk alert emails via configured SMTP."""
    desk_email = _get_smtp_config(db).get("user") or "Booking.traveleasy@gmail.com"
    if "@" not in desk_email:
        desk_email = "Booking.traveleasy@gmail.com"
    targets: list[tuple[str, str, bool]] = []
    if customer_email and "@" in customer_email:
        targets.append((customer_email.strip().lower(), customer_name or "Valued Guest", False))
    if not any(t[0].lower() == desk_email.lower() for t in targets):
        targets.append((desk_email, "TravelEasy Desk", True))
    rows_html = "".join(
        f"<tr><td style='padding:6px 0;border-bottom:1px solid #eef2f7;font-size:13px;color:#1e293b;'>{escape(ln)}</td></tr>"
        for ln in summary_lines
    )
    for rec_email, rec_name, is_desk in targets:
        subj = f"{'[ADMIN DESK] ' if is_desk else ''}{title} - TravelEasy"
        intro = (
            f"Admin Desk Alert — {escape(title)}."
            if is_desk
            else f"Dear {escape(rec_name)}, thank you for contacting TravelEasy. Here are your details:"
        )
        body_html = f"""
        <div style="font-family:'Segoe UI',Arial,sans-serif;max-width:620px;margin:0 auto;border:1px solid #dbe4dc;border-radius:12px;overflow:hidden;background:#fff;color:#1e2822;">
          <div style="background:#193826;color:#fff;padding:18px 24px;">
            <strong style="font-size:18px;">TravelEasy Travel ERP</strong>
            <div style="font-size:11px;opacity:0.85;margin-top:2px;">Travel Desk &amp; Automated Notification Service</div>
          </div>
          <div style="padding:22px 24px;">
            <h2 style="margin:0 0 8px;color:#193826;font-size:18px;">{escape(title)}</h2>
            <p style="font-size:13px;color:#475569;margin:0 0 14px;">{intro}</p>
            <table style="width:100%;border-collapse:collapse;background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;padding:10px 14px;">
              {rows_html}
            </table>
          </div>
          <div style="background:#f8faf8;border-top:1px solid #e1e9e2;padding:12px 24px;font-size:11px;color:#6a7c6f;text-align:center;">
            Travel Easy · Ground, Buddha Marg road, Vidhyanagar, Hassan 573202 · WhatsApp: +91 95910 27265 · Booking.traveleasy@gmail.com
          </div>
        </div>
        """
        dispatch_email(
            db,
            recipient_email=rec_email,
            recipient_name=rec_name,
            subject=subj,
            email_type=email_type,
            body_html=body_html,
            booking_id=booking_id,
            booking_ref=booking_ref,
        )


def send_booking_email(booking: dict, email_type: str, db: sqlite3.Connection | None = None) -> tuple[int, str | None]:
    conn = db or g.db
    full_booking = _fetch_full_booking_for_doc(conn, int(booking["id"])) if booking.get("id") else None
    merged_booking = {**booking, **(full_booking or {})}

    recipients = []
    seen_emails: set[str] = set()

    def _add_recipient(raw_email: str | None, display_name: str, is_copy: bool, allow_synth: bool = False) -> None:
        cleaned = (raw_email or "").strip().lower()
        if not cleaned or "@" not in cleaned or cleaned in seen_emails:
            return
        if not allow_synth and cleaned.startswith("client-") and cleaned.endswith("@traveleasy.local"):
            return
        seen_emails.add(cleaned)
        recipients.append((cleaned, display_name, is_copy))

    # 1. Guest / Traveller Email typed on the booking form (always send invoice to typed email)
    guest_email = merged_booking.get("guest_email") or merged_booking.get("customer_email")
    guest_name = merged_booking.get("guest_name") or merged_booking.get("customer_name") or "Valued Traveller"
    _add_recipient(guest_email, guest_name, False, allow_synth=True)

    # 2. Booking account email too, whenever different from typed guest_email
    acct_email = merged_booking.get("customer_email")
    if acct_email:
        _add_recipient(acct_email, merged_booking.get("customer_name") or guest_name, False, allow_synth=False)

    # 3. Agent / Partner Email (if booked with referral code or by partner)
    if merged_booking.get("agent_id"):
        agent_user = conn.execute(
            "SELECT u.name, u.email FROM agents a JOIN users u ON u.id=a.user_id WHERE a.id=?",
            (merged_booking["agent_id"],),
        ).fetchone()
        if agent_user:
            _add_recipient(agent_user["email"], f"Partner {agent_user['name']}", True)

    # 4. Official TravelEasy Desk copy so confirming, partial, cancelled, & completed updates are always logged
    desk_email = _get_smtp_config(conn).get("user") or "Booking.traveleasy@gmail.com"
    if "@" not in desk_email:
        desk_email = "Booking.traveleasy@gmail.com"
    _add_recipient(desk_email, "TravelEasy Desk", True)

    if merged_booking.get("id"):
        pay_sum = get_booking_payment_summary(conn, merged_booking)
        merged_booking["paid_paise"] = pay_sum["paid_paise"]
        merged_booking["balance_paise"] = pay_sum["balance_paise"]
    calc = admin_reports.compute_invoice_breakdown(merged_booking)

    if not recipients:
        return 0, "No valid recipient email address provided."

    safe_title = escape(merged_booking["title"])
    safe_dest = escape(merged_booking["destination"])
    safe_ref = escape(merged_booking["reference"])
    safe_inv_no = escape(merged_booking.get("invoice_number") or f"INV-{merged_booking['reference']}")
    safe_issue_date = escape(str(merged_booking.get("created_at") or date.today().isoformat())[:10])
    safe_travel_date = escape(merged_booking["travel_date"])
    safe_return_date = escape(merged_booking.get("return_date") or merged_booking["travel_date"])
    safe_duration = escape(merged_booking.get("duration", "Tour Duration"))
    safe_transport = escape(calc["transport_mode"])
    safe_pay_method = escape(merged_booking.get("payment_method", "Online Checkout"))
    safe_pay_ref = escape(merged_booking["payment_ref"]) if merged_booking.get("payment_ref") else "Online Verified"
    safe_guest_name = escape(guest_name)
    safe_guest_email = escape(guest_email or acct_email or "-")
    safe_guest_phone = escape(merged_booking.get("guest_phone") or merged_booking.get("customer_phone") or "-")
    voucher_token = generate_voucher_token(merged_booking["reference"])
    if has_request_context():
        voucher_link = url_for("booking_voucher", reference=merged_booking["reference"], token=voucher_token, _external=True)
        invoice_view_link = url_for("booking_invoice_view", reference=merged_booking["reference"], token=voucher_token, _external=True)
        invoice_link = url_for("booking_invoice_pdf", reference=merged_booking["reference"], token=voucher_token, _external=True)
    else:
        voucher_link = f"/bookings/{merged_booking['reference']}/voucher?token={voucher_token}"
        invoice_view_link = f"/bookings/{merged_booking['reference']}/invoice/view?token={voucher_token}"
        invoice_link = f"/bookings/{merged_booking['reference']}/invoice?token={voucher_token}"

    invoice_pdf_bytes: bytes | None = None
    invoice_filename = f"TravelEasy_Invoice_{merged_booking['reference']}.pdf"
    try:
        invoice_pdf_bytes = admin_reports.build_booking_invoice_pdf(merged_booking)
    except Exception as err:
        print("Invoice PDF generation warning:", err)

    def _fmt_inr(paise_val: int) -> str:
        return f"₹{int(paise_val or 0) / 100:,.0f}"

    invoice_rows_html = f"""
      <tr>
        <td style="padding: 9px 10px; border-bottom: 1px solid #e2e8f0;">
          <strong>01. Tour Package — Adults (12+ yrs)</strong><br>
          <span style="font-size: 11px; color: #64748b;">{safe_title} ({safe_dest}) · SAC 998552</span>
        </td>
        <td style="padding: 9px 10px; border-bottom: 1px solid #e2e8f0; text-align: right;">{_fmt_inr(calc['unit_fare_paise'])}</td>
        <td style="padding: 9px 10px; border-bottom: 1px solid #e2e8f0; text-align: right;">{calc['adults_cnt']}</td>
        <td style="padding: 9px 10px; border-bottom: 1px solid #e2e8f0; text-align: right; font-weight: 700;">{_fmt_inr(calc['adults_total_paise'])}</td>
      </tr>"""
    item_no = 2
    if calc["children_cnt"] > 0:
        invoice_rows_html += f"""
      <tr>
        <td style="padding: 9px 10px; border-bottom: 1px solid #e2e8f0;">
          <strong>0{item_no}. Tour Package — Children (2–12 yrs)</strong><br>
          <span style="font-size: 11px; color: #64748b;">Normal per-person charges applied · SAC 998552</span>
        </td>
        <td style="padding: 9px 10px; border-bottom: 1px solid #e2e8f0; text-align: right;">{_fmt_inr(calc['unit_fare_paise'])}</td>
        <td style="padding: 9px 10px; border-bottom: 1px solid #e2e8f0; text-align: right;">{calc['children_cnt']}</td>
        <td style="padding: 9px 10px; border-bottom: 1px solid #e2e8f0; text-align: right; font-weight: 700;">{_fmt_inr(calc['children_total_paise'])}</td>
      </tr>"""
        item_no += 1
    if calc["infants_cnt"] > 0:
        invoice_rows_html += f"""
      <tr>
        <td style="padding: 9px 10px; border-bottom: 1px solid #e2e8f0;">
          <strong>0{item_no}. Infant Traveller (0–2 yrs)</strong><br>
          <span style="font-size: 11px; color: #059669;">Complimentary travel (₹0)</span>
        </td>
        <td style="padding: 9px 10px; border-bottom: 1px solid #e2e8f0; text-align: right;">₹0</td>
        <td style="padding: 9px 10px; border-bottom: 1px solid #e2e8f0; text-align: right;">{calc['infants_cnt']}</td>
        <td style="padding: 9px 10px; border-bottom: 1px solid #e2e8f0; text-align: right; font-weight: 700; color: #059669;">FREE (₹0)</td>
      </tr>"""
        item_no += 1
    if calc["transport_paise"] > 0:
        invoice_rows_html += f"""
      <tr>
        <td style="padding: 9px 10px; border-bottom: 1px solid #e2e8f0;">
          <strong>0{item_no}. Transportation &amp; Transfers</strong><br>
          <span style="font-size: 11px; color: #64748b;">{safe_transport} · SAC 9967</span>
        </td>
        <td style="padding: 9px 10px; border-bottom: 1px solid #e2e8f0; text-align: right;">{_fmt_inr(calc['transport_paise'] // calc['paying_pax'])}</td>
        <td style="padding: 9px 10px; border-bottom: 1px solid #e2e8f0; text-align: right;">{calc['paying_pax']}</td>
        <td style="padding: 9px 10px; border-bottom: 1px solid #e2e8f0; text-align: right; font-weight: 700;">{_fmt_inr(calc['transport_paise'])}</td>
      </tr>"""
    if calc["discount_paise"] > 0:
        invoice_rows_html += f"""
      <tr>
        <td style="padding: 9px 10px; border-bottom: 1px solid #e2e8f0;">
          <strong>Coupon Discount ({escape(merged_booking.get('coupon_code') or 'PROMO')})</strong>
        </td>
        <td style="padding: 9px 10px; border-bottom: 1px solid #e2e8f0; text-align: right;">-</td>
        <td style="padding: 9px 10px; border-bottom: 1px solid #e2e8f0; text-align: right;">1</td>
        <td style="padding: 9px 10px; border-bottom: 1px solid #e2e8f0; text-align: right; font-weight: 700; color: #059669;">-{_fmt_inr(calc['discount_paise'])}</td>
      </tr>"""

    smtp_sent_count = 0
    smtp_err_note: str | None = None
    for rec_email, rec_name, is_agent_copy in recipients:
        safe_rec_name = escape(rec_name)
        paid_disp = calc["paid_paise"]
        bal_disp = calc["balance_paise"]
        if email_type == "booking_confirmed":
            subject = f"{'[DESK/PARTNER COPY] ' if is_agent_copy else ''}Booking Confirmed & Invoice {safe_inv_no}: {merged_booking['title']} (#{merged_booking['reference']}) - TravelEasy"
            badge = "BOOKING CONFIRMED"
            badge_color = "#1b5e20"
            lead_msg = f"Dear {safe_rec_name}, your tour reservation has been confirmed. Your official TravelEasy Tax Invoice ({safe_inv_no}) is shown below and attached as PDF."
        elif email_type == "booking_partial":
            subject = f"{'[DESK/PARTNER COPY] ' if is_agent_copy else ''}Partial Payment Invoice {safe_inv_no} (Balance ₹{bal_disp/100:,.0f}): {merged_booking['title']} (#{merged_booking['reference']}) - TravelEasy"
            badge = "ADVANCE PAID · BALANCE DUE"
            badge_color = "#b45309"
            lead_msg = f"Dear {safe_rec_name}, we received ₹{paid_disp/100:,.0f} towards reservation #{safe_ref}. Remaining balance due: ₹{bal_disp/100:,.0f}. Ticket confirmation will complete once full payment is received."
        elif email_type == "trip_completed":
            subject = f"{'[DESK/PARTNER COPY] ' if is_agent_copy else ''}Journey Completed & Final Invoice {safe_inv_no}: {merged_booking['title']} (#{merged_booking['reference']}) - TravelEasy"
            badge = "JOURNEY COMPLETED"
            badge_color = "#0369a1"
            lead_msg = f"Dear {safe_rec_name}, congratulations on completing your journey to {safe_dest}! Your official Tax Invoice is included below and attached."
        elif email_type == "booking_cancelled":
            subject = f"{'[DESK/PARTNER COPY] ' if is_agent_copy else ''}Booking Cancelled & Invoice {safe_inv_no}: {merged_booking['title']} (#{merged_booking['reference']}) - TravelEasy"
            badge = "BOOKING CANCELLED"
            badge_color = "#b91c1c"
            reason_note = f" Reason: {escape(merged_booking.get('cancel_reason'))}." if merged_booking.get("cancel_reason") else ""
            lead_msg = f"Dear {safe_rec_name}, reservation #{safe_ref} has been cancelled and reserved seats have been released.{reason_note}"
        else:
            subject = f"{'[DESK/PARTNER COPY] ' if is_agent_copy else ''}Reservation Invoice {safe_inv_no}: {merged_booking['title']} (#{merged_booking['reference']}) - TravelEasy"
            badge = "RESERVATION PENDING PAYMENT"
            badge_color = "#92400e"
            lead_msg = f"Dear {safe_rec_name}, your tour seats have been reserved. Complete remaining payment to issue final ticket confirmation."

        coupon_box = (
            f"<div style='margin: 14px 0; padding: 10px 14px; background: #ecfdf5; border: 1px dashed #10b981; border-radius: 8px; font-size: 12px; color: #065f46;'>"
            f"🎁 <strong>Issued Reward Coupon Card:</strong> <span style='font-family: monospace; font-weight: 800;'>{escape(merged_booking['issued_coupon_code'])}</span></div>"
            if (merged_booking.get("issued_coupon_code") and not is_agent_copy)
            else ""
        )
        balance_summary_row = (
            f"<tr><td style='padding: 6px 0; color: #b45309; font-weight: 700;'>Remaining Balance Due:</td><td style='padding: 6px 0; text-align: right; color: #b45309; font-weight: 800;'>{_fmt_inr(bal_disp)}</td></tr>"
            if bal_disp > 0
            else "<tr><td style='padding: 6px 0; color: #166534; font-weight: 700;'>Balance Status:</td><td style='padding: 6px 0; text-align: right; color: #166534; font-weight: 800;'>PAID IN FULL (₹0)</td></tr>"
        )

        html = f"""
        <div style="font-family: 'Segoe UI', Arial, sans-serif; max-width: 680px; margin: 0 auto; background: #ffffff; border: 1px solid #cbd5e1; border-radius: 14px; overflow: hidden; color: #0f172a;">
          <div style="background: #193826; color: #ffffff; padding: 24px 28px; border-bottom: 4px solid #f26522;">
            <table style="width: 100%; border-collapse: collapse;">
              <tr>
                <td>
                  <div style="display: inline-block; background: #ffffff; padding: 6px 14px; border-radius: 10px; margin-bottom: 8px;">
                    <span style="font-size: 20px; font-weight: 800; color: #0073e6;">Travel</span><span style="font-size: 20px; font-weight: 800; color: #f26522;">Easy</span>
                    <span style="display: block; font-size: 10px; color: #1e2822; font-style: italic;">Travel around the world</span>
                  </div>
                  <div style="font-size: 11px; color: #dce8dd;">SAC 998552 · Tour Package Tax Invoice</div>
                </td>
                <td style="text-align: right; vertical-align: top; color: #ffffff;">
                  <div style="font-size: 17px; font-weight: 800; letter-spacing: 1px;">TAX INVOICE</div>
                  <div style="font-size: 11.5px; color: #e2e8f0;">Invoice: <strong style="font-family: monospace;">{safe_inv_no}</strong></div>
                  <div style="font-size: 11.5px; color: #e2e8f0;">Ref: <strong style="font-family: monospace;">#{safe_ref}</strong></div>
                  <div style="font-size: 11.5px; color: #e2e8f0;">Date: {safe_issue_date}</div>
                </td>
              </tr>
            </table>
          </div>
          <div style="padding: 24px 28px;">
            <div style="display: inline-block; background: {badge_color}18; color: {badge_color}; border: 1px solid {badge_color}40; border-radius: 20px; font-size: 11px; font-weight: 800; padding: 4px 12px; text-transform: uppercase;">{badge}</div>
            <h2 style="font-size: 20px; color: #193826; margin: 12px 0 6px;">{safe_title}</h2>
            <p style="font-size: 13px; color: #475569; margin: 0 0 18px;">{lead_msg}</p>

            <table style="width: 100%; border-collapse: collapse; background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 10px; margin-bottom: 16px; font-size: 12.5px;">
              <tr>
                <td style="width: 50%; padding: 12px 14px; vertical-align: top; border-right: 1px solid #e2e8f0;">
                  <div style="font-size: 10px; font-weight: 800; color: #193826; text-transform: uppercase; letter-spacing: 0.8px; margin-bottom: 4px;">Billed To</div>
                  <strong>{safe_guest_name}</strong><br>
                  Email: {safe_guest_email}<br>
                  Phone: {safe_guest_phone}<br>
                  Pay Ref: <span style="font-family: monospace;">{safe_pay_ref}</span>
                </td>
                <td style="width: 50%; padding: 12px 14px; vertical-align: top;">
                  <div style="font-size: 10px; font-weight: 800; color: #193826; text-transform: uppercase; letter-spacing: 0.8px; margin-bottom: 4px;">Trip Summary</div>
                  <strong>{safe_dest}</strong> ({safe_duration})<br>
                  Departure: {safe_travel_date}<br>
                  Return: {safe_return_date}<br>
                  Guests: {calc['adults_cnt']} Adult(s), {calc['children_cnt']} Child (2–12), {calc['infants_cnt']} Infant (0–2 Free)
                </td>
              </tr>
            </table>

            <table style="width: 100%; border-collapse: collapse; border: 1px solid #e2e8f0; font-size: 12.5px; margin-bottom: 16px;">
              <thead>
                <tr style="background: #193826; color: #ffffff;">
                  <th style="padding: 9px 10px; text-align: left; font-size: 11px;">ITEM DESCRIPTION</th>
                  <th style="padding: 9px 10px; text-align: right; font-size: 11px;">UNIT</th>
                  <th style="padding: 9px 10px; text-align: right; font-size: 11px;">QTY</th>
                  <th style="padding: 9px 10px; text-align: right; font-size: 11px;">AMOUNT</th>
                </tr>
              </thead>
              <tbody>
                {invoice_rows_html}
              </tbody>
            </table>

            <table style="width: 100%; border-collapse: collapse; background: #f4f8f4; border: 1px solid #cce3d0; padding: 12px; font-size: 12.5px; margin-bottom: 16px;">
              <tr>
                <td style="padding: 6px 14px; color: #475569;">Taxable Value (Excl. 5% GST)</td>
                <td style="padding: 6px 14px; text-align: right; font-family: monospace;">{_fmt_inr(calc['taxable_paise'])}</td>
              </tr>
              <tr>
                <td style="padding: 6px 14px; color: #475569;">Included GST (CGST 2.5% + SGST 2.5%)</td>
                <td style="padding: 6px 14px; text-align: right; font-family: monospace;">{_fmt_inr(calc['gst_paise'])} ({_fmt_inr(calc['cgst_paise'])} + {_fmt_inr(calc['sgst_paise'])})</td>
              </tr>
              <tr>
                <td style="padding: 8px 14px; font-weight: 800; color: #193826; border-top: 1px solid #cbd5e1; font-size: 14px;">Total Package Amount</td>
                <td style="padding: 8px 14px; text-align: right; font-weight: 800; color: #193826; border-top: 1px solid #cbd5e1; font-size: 14px; font-family: monospace;">{_fmt_inr(calc['total_paise'])}</td>
              </tr>
              <tr>
                <td style="padding: 5px 14px; color: #059669; font-weight: 700;">Amount Paid So Far ({safe_pay_method})</td>
                <td style="padding: 5px 14px; text-align: right; color: #059669; font-weight: 700; font-family: monospace;">{_fmt_inr(paid_disp)}</td>
              </tr>
              {balance_summary_row}
            </table>
            {coupon_box}

            <div style="text-align: center; margin: 22px 0 14px;">
              <a href="{escape(invoice_view_link)}" style="background: #193826; color: #ffffff; text-decoration: none; padding: 11px 20px; border-radius: 8px; font-weight: 700; font-size: 13px; display: inline-block; margin: 4px;">
                🧾 View Web Tax Invoice
              </a>
              <a href="{escape(invoice_link)}" style="background: #095ec2; color: #ffffff; text-decoration: none; padding: 11px 20px; border-radius: 8px; font-weight: 700; font-size: 13px; display: inline-block; margin: 4px;">
                ⬇ Download PDF Invoice
              </a>
              <a href="{escape(voucher_link)}" style="background: #0f172a; color: #ffffff; text-decoration: none; padding: 11px 20px; border-radius: 8px; font-weight: 700; font-size: 13px; display: inline-block; margin: 4px;">
                📄 Travel Voucher
              </a>
            </div>
            <p style="text-align: center; font-size: 11px; color: #64748b;">Attached: <strong>{escape(invoice_filename)}</strong> · Present your voucher or PDF invoice at check-in.</p>
          </div>
          <div style="background: #f8faf8; border-top: 1px solid #e1e9e2; padding: 16px 28px; font-size: 11px; color: #64748b; text-align: center;">
            Travel Easy · Ground, Buddha Marg road, Vidhyanagar, opp. Canara Bank, Hassan, Karnataka 573202 · WhatsApp: +91 95910 27265 · Booking.traveleasy@gmail.com
          </div>
        </div>
        """
        ch, err_d = dispatch_email(
            conn,
            recipient_email=rec_email,
            recipient_name=rec_name,
            subject=subject,
            email_type=email_type,
            body_html=html,
            booking_id=merged_booking.get("id"),
            booking_ref=merged_booking["reference"],
            attachment_bytes=invoice_pdf_bytes,
            attachment_name=invoice_filename if invoice_pdf_bytes else None,
        )
        if ch == "smtp":
            smtp_sent_count += 1
        elif err_d and not smtp_err_note:
            smtp_err_note = err_d
    return smtp_sent_count, smtp_err_note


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


def _seed_crm_demo_if_empty(db: sqlite3.Connection) -> None:
    """Populate CRM demo records ONLY when DEMO_MODE is explicitly enabled and CRM/Supplier tables are empty."""
    if not DEMO_MODE:
        return
    try:
        if db.execute("SELECT COUNT(*) FROM suppliers").fetchone()[0] == 0:
            sup_rows = [
                ("Himalayan Crest Resorts", "Hotel / Resort", "Rohan Verma", "reservations@himalayancrest.example", "+91 98160 11220", "Manali / Shimla", "02AABCH1234F1Z2", "Preferred 4-star mountain property contract"),
                ("SkyLine Air Consolidator", "Flight Consolidator", "Neha Kulkarni", "desk@skylineair.example", "+91 98200 44550", "Mumbai / Delhi", "27AABCS8821K1Z8", "Group & FIT airfare net rates"),
                ("Deccan Royal Chauffeurs", "Fleet / Transport", "Suresh Gowda", "dispatch@deccanfleet.example", "+91 98450 33110", "Bengaluru / Mysuru", "29AABCD9012M1Z4", "Innova Crysta & Tempo Traveller fleet"),
                ("Malabar Lagoon Retreats", "DMC / Local Guide", "Anjali Menon", "ops@malabarlagoon.example", "+91 98470 77889", "Kochi / Alappuzha", "32AABCM5541N1Z1", "Houseboat & Munnar circuit DMC"),
            ]
            db.executemany(
                """INSERT INTO suppliers(name, category, contact_person, email, phone, city, gstin, notes)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                sup_rows,
            )

        if db.execute("SELECT COUNT(*) FROM crm_leads").fetchone()[0] == 0:
            admin_row = db.execute("SELECT id FROM users WHERE role='admin' ORDER BY id ASC LIMIT 1").fetchone()
            adm_id = admin_row["id"] if admin_row else None
            pkg_rows = db.execute("SELECT id FROM packages ORDER BY id ASC LIMIT 4").fetchall()
            p1 = pkg_rows[0]["id"] if len(pkg_rows) > 0 else None
            p2 = pkg_rows[1]["id"] if len(pkg_rows) > 1 else p1
            p3 = pkg_rows[2]["id"] if len(pkg_rows) > 2 else p1
            p4 = pkg_rows[3]["id"] if len(pkg_rows) > 3 else p1

            demo_leads = [
                ("Aarav Deshmukh", "aarav.deshmukh@example.com", "+91 98220 12345", "Website", p1, adm_id, "new", 14500000, "Family enquiry for 4 adults in December"),
                ("Sneha Iyer", "sneha.iyer@example.com", "+91 98451 67890", "Online Leads", p2, adm_id, "contacted", 8500000, "Honeymoon package with mountain resort & private cab"),
                ("Karanbir Gill Corp Group", "karan.gill@corpexample.com", "+91 98111 90876", "Referral Partner", p3, adm_id, "quoted", 48000000, "Corporate offsite group for 18 delegates in Dubai"),
                ("Pooja Chatterjee", "pooja.c@example.com", "+91 98300 54321", "WhatsApp", p4, adm_id, "qualified", 13200000, "Needs international flights + Bali villa stays"),
            ]
            db.executemany(
                """INSERT INTO crm_leads(name, email, phone, source, interested_package_id, assigned_to, stage, budget_paise, notes)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                demo_leads,
            )

            lead_ids = [r[0] for r in db.execute("SELECT id FROM crm_leads ORDER BY id ASC").fetchall()]
            sup_ids = [r[0] for r in db.execute("SELECT id FROM suppliers ORDER BY id ASC").fetchall()]
            if lead_ids:
                db.execute(
                    """INSERT INTO crm_followups(lead_id, actor_id, followup_type, summary, next_followup_date)
                       VALUES (?, ?, 'call', 'Shared preliminary itinerary and checked passport validity', ?)""",
                    (lead_ids[0], adm_id, (date.today() + timedelta(days=2)).isoformat()),
                )
            if len(lead_ids) >= 4 and len(sup_ids) >= 4:
                cq_rows = [
                    (lead_ids[0], "QT-PKG-1001", p1, 4, 14200000, (date.today() + timedelta(days=10)).isoformat(), "Complete tour package quote with breakfasts", "sent", adm_id, "package_quotation", None, json.dumps({"summary": "Includes hotel, transfers & sightseeing"})),
                    (lead_ids[2], "QT-GRP-1002", p3, 18, 46500000, (date.today() + timedelta(days=14)).isoformat(), "18 pax corporate group quote (twin sharing)", "sent", adm_id, "group_quotation", None, json.dumps({"group_size": 18, "rooming": "9 Twin Rooms + Gala Dinner"})),
                    (lead_ids[1], "QT-HTL-1003", p2, 2, 4400000, (date.today() + timedelta(days=7)).isoformat(), "5 Nights Deluxe Mountain Suite (MAP)", "sent", adm_id, "hotel_quotation", sup_ids[0], json.dumps({"hotel": "Himalayan Crest Resorts", "nights": 5, "meal_plan": "MAP (Breakfast + Dinner)"})),
                    (lead_ids[3], "QT-FLT-1004", p4, 2, 6800000, (date.today() + timedelta(days=5)).isoformat(), "BLR -> DPS Round-Trip Economy Airfare", "sent", adm_id, "flight_quotation", sup_ids[1], json.dumps({"sector": "BLR <-> DPS", "airline": "Air India / IndiGo", "cabin": "Economy 20kg"})),
                    (lead_ids[1], "QT-CAR-1005", p2, 4, 1850000, (date.today() + timedelta(days=7)).isoformat(), "Innova Crysta 6 Days Himachal Circuit", "sent", adm_id, "car_rental_quotation", sup_ids[2], json.dumps({"vehicle": "Innova Crysta AC", "days": 6, "route": "Chandigarh-Shimla-Manali"})),
                    (lead_ids[0], "QT-SUP-1006", p1, 4, 9600000, (date.today() + timedelta(days=12)).isoformat(), "Net DMC Land Cost from Malabar/Partner Supplier", "accepted", adm_id, "supplier_quotation", sup_ids[3], json.dumps({"supplier": "Malabar Lagoon Retreats", "net_cost": "Rs 96,000"})),
                ]
                db.executemany(
                    """INSERT OR IGNORE INTO crm_quotations
                       (lead_id, quote_ref, package_id, travellers, quoted_paise, valid_until, notes, status, created_by, quote_category, supplier_id, details_json)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    cq_rows,
                )

        if db.execute("SELECT COUNT(*) FROM crm_id_proofs").fetchone()[0] == 0:
            admin_row = db.execute("SELECT id FROM users WHERE role='admin' ORDER BY id ASC LIMIT 1").fetchone()
            adm_id = admin_row["id"] if admin_row else None
            lead_row = db.execute("SELECT id FROM crm_leads ORDER BY id ASC LIMIT 1").fetchone()
            lid = lead_row["id"] if lead_row else None
            db.executemany(
                """INSERT INTO crm_id_proofs(traveller_name, contact_info, lead_id, doc_type, doc_number, expiry_date, verification_status, verified_by, notes)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    ("Aarav Deshmukh", "aarav.deshmukh@example.com", lid, "Passport", "P9823411", "2031-08-15", "verified", adm_id, "Front & back passport scan verified"),
                    ("Sneha Iyer", "sneha.iyer@example.com", lid, "Aadhaar Card", "4412-8890-1204", None, "pending", None, "Awaiting address page check"),
                    ("Karanbir Gill", "karan.gill@corpexample.com", lid, "PAN & Passport", "AAACG8821K", "2030-03-20", "verified", adm_id, "Corporate GST & ID checked"),
                ],
            )

        if db.execute("SELECT COUNT(*) FROM crm_inventory_blocks").fetchone()[0] == 0:
            sup_ids = [r[0] for r in db.execute("SELECT id FROM suppliers ORDER BY id ASC LIMIT 3").fetchall()]
            pkg_row = db.execute("SELECT id FROM packages ORDER BY id ASC LIMIT 1").fetchone()
            pid = pkg_row["id"] if pkg_row else None
            db.executemany(
                """INSERT INTO crm_inventory_blocks(item_name, category, supplier_id, package_id, total_units, used_units, unit_cost_paise, valid_until, status, notes)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)""",
                [
                    ("Manali Valley Wing — 20 Deluxe Rooms", "Hotel Rooms", sup_ids[0] if sup_ids else None, pid, 20, 6, 450000, "2027-03-31", "Pre-blocked winter peak season rooms"),
                    ("DEL-DXB Winter Charter Seat Block", "Flight Seats", sup_ids[1] if len(sup_ids) > 1 else None, pid, 30, 10, 2250000, "2027-02-28", "Group fare fixed allotment"),
                    ("Innova Crysta Fleet — South & North", "Car / Transport", sup_ids[2] if len(sup_ids) > 2 else None, pid, 12, 3, 350000, "2027-04-30", "Dedicated chauffeur vehicles"),
                ],
            )
    except Exception as err:
        print("CRM demo seed warning:", err)


def _format_departure_row(row: sqlite3.Row) -> dict[str, Any]:
    """Normalize a package_departures + packages row for UI cards, dropdowns, and JSON APIs."""
    item = dict(row)
    dep_iso = str(item.get("departure_date") or "")[:10]
    try:
        dep_d = date.fromisoformat(dep_iso)
        item["chip"] = dep_d.strftime("%d %b")
        item["display"] = dep_d.strftime("%d %b %Y")
    except Exception:
        item["chip"] = dep_iso
        item["display"] = dep_iso
    cap = int(item.get("capacity") or 0)
    conf = int(item.get("confirmed_seats") or 0)
    pend = int(item.get("pending_seats") or 0)
    item["available_seats"] = max(0, cap - conf - pend)
    if not item.get("return_date") and item.get("duration") and dep_iso:
        item["return_date"] = compute_return_date(dep_iso, str(item["duration"]))
    return item


def _get_bookable_departures(
    db: sqlite3.Connection,
    package_id: int | None = None,
    include_unavailable: bool = False,
) -> list[dict[str, Any]]:
    """Query Admin-configured departures directly from package_departures (Single Source of Truth)."""
    today_iso = date.today().isoformat()
    clauses = ["p.status = 'active'", "d.departure_date >= ?"]
    params: list[Any] = [today_iso]
    if package_id is not None:
        clauses.append("d.package_id = ?")
        params.append(int(package_id))
    if not include_unavailable:
        clauses.append("d.status = 'open'")
        clauses.append("(d.capacity - d.confirmed_seats - d.pending_seats) > 0")
    rows = db.execute(
        f"""SELECT d.id, d.package_id, d.departure_date, d.return_date, d.capacity,
                   d.confirmed_seats, d.pending_seats, d.status,
                   p.title AS package_title, p.destination, p.duration, p.price_paise
            FROM package_departures d
            JOIN packages p ON p.id = d.package_id
            WHERE {' AND '.join(clauses)}
            ORDER BY d.departure_date ASC, d.id ASC""",
        params,
    ).fetchall()
    return [_format_departure_row(r) for r in rows]


def _sync_package_upcoming_dates_summary(db: sqlite3.Connection, package_id: int) -> None:
    """Keep packages.upcoming_dates synchronized with open future rows in package_departures."""
    deps = _get_bookable_departures(db, package_id=package_id, include_unavailable=False)
    labels = [d["display"] for d in deps[:8]]
    db.execute(
        "UPDATE packages SET upcoming_dates = ? WHERE id = ?",
        (", ".join(labels), int(package_id)),
    )


def sync_package_departures(db: sqlite3.Connection) -> None:
    """Reconcile seat counts & departure_id links without recreating Admin-deleted or arbitrary departures."""
    pkgs = db.execute("SELECT id, duration, capacity, upcoming_dates FROM packages").fetchall()
    for pkg in pkgs:
        # Only seed legacy packages that have zero package_departures records yet (never resurrect deleted Admin dates)
        existing_cnt = db.execute(
            "SELECT COUNT(*) FROM package_departures WHERE package_id=?", (pkg["id"],)
        ).fetchone()[0]
        if existing_cnt == 0 and (pkg["upcoming_dates"] or "").strip():
            for dt_item in parse_upcoming_dates(pkg["upcoming_dates"] or ""):
                iso = dt_item.get("iso")
                if iso:
                    ret_iso = compute_return_date(iso, pkg["duration"])
                    db.execute(
                        """INSERT OR IGNORE INTO package_departures(package_id, departure_date, return_date, capacity, status)
                           VALUES (?, ?, ?, ?, 'open')""",
                        (pkg["id"], iso, ret_iso, pkg["capacity"]),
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


def generate_password_reset_token(user: sqlite3.Row) -> str:
    pwh_sig = hashlib.sha256(str(user["password_hash"]).encode("utf-8")).hexdigest()[:16]
    return _serializer().dumps({"kind": "pw_reset", "uid": int(user["id"]), "pwh": pwh_sig})


def verify_password_reset_token(token: str) -> dict[str, Any] | None:
    if not token:
        return None
    try:
        data = _serializer().loads(token, max_age=PASSWORD_RESET_MAX_AGE)
        if data.get("kind") != "pw_reset" or not data.get("uid"):
            return None
        return data
    except (BadSignature, SignatureExpired):
        return None


def calculate_refund_policy(booking: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    """Compute exact dynamic cancellation refund policy based on payment state & days before departure."""
    status = str(booking["status"]).lower()
    total_paise = int(booking["total_paise"] or 0)
    try:
        dep_date = date.fromisoformat(str(booking["travel_date"])[:10])
        days_until = (dep_date - date.today()).days
    except Exception:
        days_until = 0

    tiers = [
        {"window": "15+ days before departure", "refund_pct": 100, "fee_pct": 0},
        {"window": "7 to 14 days before departure", "refund_pct": 75, "fee_pct": 25},
        {"window": "2 to 6 days before departure", "refund_pct": 50, "fee_pct": 50},
        {"window": "Less than 2 days (<48 hours)", "refund_pct": 0, "fee_pct": 100},
    ]

    if status == "pending":
        return {
            "cancellable": True,
            "is_paid": False,
            "days_until_departure": days_until,
            "tier_label": "Unpaid Pay-Later Hold (Free Cancellation)",
            "refund_pct": 0,
            "fee_pct": 0,
            "paid_paise": 0,
            "refund_paise": 0,
            "fee_paise": 0,
            "policy_summary": "No payment was collected yet. Cancelling releases your reserved seats immediately at zero charge.",
            "tiers": tiers,
        }

    if days_until >= 15:
        refund_pct = 100
        tier_label = "Full Refund Tier (15+ Days Before Departure)"
    elif days_until >= 7:
        refund_pct = 75
        tier_label = "Standard Refund Tier (7–14 Days Before Departure)"
    elif days_until >= 2:
        refund_pct = 50
        tier_label = "Partial Refund Tier (2–6 Days Before Departure)"
    else:
        refund_pct = 0
        tier_label = "Last-Minute Cutoff (<48 Hours Before Departure)"

    fee_pct = 100 - refund_pct
    refund_paise = (total_paise * refund_pct) // 100
    fee_paise = total_paise - refund_paise
    return {
        "cancellable": status in ("pending", "confirmed"),
        "is_paid": True,
        "days_until_departure": days_until,
        "tier_label": tier_label,
        "refund_pct": refund_pct,
        "fee_pct": fee_pct,
        "paid_paise": total_paise,
            "refund_paise": refund_paise,
        "fee_paise": fee_paise,
        "policy_summary": (
            f"Departure is in {days_until} day(s): {refund_pct}% refundable "
            f"(₹{refund_paise / 100:,.0f} refund, {fee_pct}% cancellation fee ₹{fee_paise / 100:,.0f})."
            if days_until >= 0
            else "Departure date has passed: 0% refundable (₹0 refund)."
        ),
        "tiers": tiers,
    }


COMPULSORY_BOOKING_MIN_PAISE = 1199900  # ₹11,999 compulsory minimum booking payment
BOOKING_COUPON_REWARD_PAISE = 50000  # ₹500 single-use unique coupon card reward


def get_generated_coupon_cards(db: sqlite3.Connection) -> list[dict[str, Any]]:
    """Read user-generated single-use booking coupon cards from app_settings (no DB alter)."""
    try:
        row = db.execute(
            "SELECT setting_value FROM app_settings WHERE setting_key='generated_coupon_cards'"
        ).fetchone()
        if row and row["setting_value"]:
            parsed = json.loads(row["setting_value"])
            if isinstance(parsed, list):
                return [c for c in parsed if isinstance(c, dict)]
    except Exception:
        pass
    return []


def save_generated_coupon_cards(db: sqlite3.Connection, cards: list[dict[str, Any]]) -> None:
    db.execute(
        """INSERT INTO app_settings(setting_key, setting_value, updated_at)
           VALUES('generated_coupon_cards', ?, datetime('now'))
           ON CONFLICT(setting_key) DO UPDATE SET
             setting_value = excluded.setting_value,
             updated_at = datetime('now')""",
        (json.dumps(cards, ensure_ascii=False),),
    )


def get_booking_pax_map(db: sqlite3.Connection) -> dict[str, dict[str, int]]:
    """Read passenger age breakdown (adults, children 2-12, infants 0-2 free) without DB schema changes."""
    try:
        row = db.execute(
            "SELECT setting_value FROM app_settings WHERE setting_key='booking_pax_breakdown'"
        ).fetchone()
        if row and row["setting_value"]:
            parsed = json.loads(row["setting_value"])
            if isinstance(parsed, dict):
                return parsed
    except Exception:
        pass
    return {}


def save_booking_pax_breakdown(
    db: sqlite3.Connection,
    booking_ref: str,
    adults: int,
    children_2_12: int,
    infants_0_2: int,
) -> None:
    pax_map = get_booking_pax_map(db)
    pax_map[booking_ref] = {
        "adults": max(1, int(adults)),
        "children_2_12": max(0, int(children_2_12)),
        "infants_0_2": max(0, int(infants_0_2)),
    }
    db.execute(
        """INSERT INTO app_settings(setting_key, setting_value, updated_at)
           VALUES('booking_pax_breakdown', ?, datetime('now'))
           ON CONFLICT(setting_key) DO UPDATE SET
             setting_value = excluded.setting_value,
             updated_at = datetime('now')""",
        (json.dumps(pax_map, ensure_ascii=False),),
    )


def _issue_booking_coupon_card(
    db: sqlite3.Connection,
    booking_ref: str,
    owner_user_id: int,
    owner_name: str,
    owner_email: str,
    package_title: str,
    paid_paise: int,
    generator_user_id: int | None = None,
) -> dict[str, Any]:
    """Create a guaranteed-unique single-use coupon card visible ONLY to Admin and the generating user."""
    code = ""
    for _ in range(50):
        candidate = f"TE-CC-{secrets.token_hex(3).upper()}"
        if not db.execute("SELECT 1 FROM coupons WHERE UPPER(code)=?", (candidate,)).fetchone():
            code = candidate
            break
    if not code:
        code = f"TE-CC-{secrets.token_hex(4).upper()}"

    cur = db.execute(
        """INSERT INTO coupons(code, discount_type, discount_value, max_discount_paise, min_booking_paise, usage_limit, used_count, is_active)
           VALUES (?, 'flat', ?, ?, 0, 1, 0, 1)""",
        (code, BOOKING_COUPON_REWARD_PAISE, BOOKING_COUPON_REWARD_PAISE),
    )
    card_entry = {
        "code": code,
        "coupon_id": int(cur.lastrowid),
        "owner_user_id": int(owner_user_id),
        "generator_user_id": int(generator_user_id or owner_user_id),
        "owner_name": owner_name,
        "owner_email": owner_email,
        "booking_ref": booking_ref,
        "package_title": package_title,
        "paid_paise": int(paid_paise),
        "discount_paise": BOOKING_COUPON_REWARD_PAISE,
        "created_at": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
        "redeemed": False,
        "redeemed_by_booking": None,
        "redeemed_at": None,
    }
    cards = get_generated_coupon_cards(db)
    cards.append(card_entry)
    save_generated_coupon_cards(db, cards)
    return card_entry


def _mark_generated_coupon_card_redeemed(db: sqlite3.Connection, code: str, booking_ref: str) -> None:
    clean_code = (code or "").strip().upper()
    if not clean_code:
        return
    cards = get_generated_coupon_cards(db)
    changed = False
    for c in cards:
        if (c.get("code") or "").strip().upper() == clean_code:
            c["redeemed"] = True
            c["redeemed_by_booking"] = booking_ref
            c["redeemed_at"] = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
            changed = True
    if changed:
        db.execute("UPDATE coupons SET used_count=1, is_active=0 WHERE UPPER(code)=?", (clean_code,))
        save_generated_coupon_cards(db, cards)


def _validate_and_compute_coupon(
    db: sqlite3.Connection,
    code: str,
    subtotal_paise: int,
    allowed_user_ids: set[int] | None = None,
    is_admin: bool = False,
) -> tuple[sqlite3.Row | None, int, str | None]:
    """Validate an active promo coupon or private single-use booking coupon card."""
    clean_code = (code or "").strip().upper()
    if not clean_code:
        return None, 0, None

    private_cards = {
        (c.get("code") or "").strip().upper(): c
        for c in get_generated_coupon_cards(db)
    }
    private_card = private_cards.get(clean_code)
    if private_card is not None:
        if private_card.get("redeemed"):
            return None, 0, f"Coupon card '{clean_code}' has already been used once and cannot be used again."
        if not is_admin:
            card_owners = {
                int(x) for x in (private_card.get("owner_user_id"), private_card.get("generator_user_id")) if x
            }
            if not allowed_user_ids or not (allowed_user_ids & card_owners):
                return None, 0, f"Coupon card '{clean_code}' belongs to another user and is not accessible on your account."

    coupon = db.execute(
        "SELECT * FROM coupons WHERE UPPER(code)=?",
        (clean_code,),
    ).fetchone()
    if not coupon:
        return None, 0, f"Coupon '{clean_code}' is invalid or does not exist."
    if coupon["used_count"] >= coupon["usage_limit"] or not coupon["is_active"]:
        return None, 0, f"Coupon '{clean_code}' has already been used or is inactive."
    today_iso = date.today().isoformat()
    if coupon["valid_from"] and today_iso < coupon["valid_from"]:
        return None, 0, f"Coupon '{clean_code}' is not active until {coupon['valid_from']}."
    if coupon["valid_to"] and today_iso > coupon["valid_to"]:
        return None, 0, f"Coupon '{clean_code}' expired on {coupon['valid_to']}."
    if subtotal_paise < coupon["min_booking_paise"]:
        return (
            None,
            0,
            f"Coupon '{clean_code}' requires a minimum booking of ₹{coupon['min_booking_paise'] / 100:,.0f}.",
        )
    if coupon["discount_type"] == "percent":
        raw = (subtotal_paise * int(coupon["discount_value"])) // 100
        if coupon["max_discount_paise"] > 0:
            raw = min(raw, int(coupon["max_discount_paise"]))
    else:
        raw = int(coupon["discount_value"])
    max_allowed = max(0, subtotal_paise - 50000)
    return coupon, max(0, min(raw, max_allowed)), None


def release_expired_seat_holds(db: sqlite3.Connection, actor_id: int | None = None) -> int:
    """Expire unpaid pending Pay-Later bookings after 3 days (72h), release seats, claw back any ledger, and notify."""
    expired = db.execute(
        """SELECT b.*, p.title, p.destination, p.duration
           FROM bookings b
           JOIN packages p ON p.id = b.package_id
           WHERE b.status = 'pending'
             AND b.hold_expires_at IS NOT NULL
             AND b.hold_expires_at < datetime('now')"""
    ).fetchall()
    if not expired:
        return 0
    for b in expired:
        reason = "Automatic cancellation: 3-day (72h) Pay Later payment window expired"
        db.execute(
            """UPDATE bookings
               SET status = 'cancelled',
                   payment_status = 'cancelled',
                   cancelled_at = COALESCE(cancelled_at, datetime('now')),
                   cancel_reason = COALESCE(cancel_reason, ?)
               WHERE id = ? AND status = 'pending'""",
            (reason, b["id"]),
        )
        reverse_booking_ledger(db, int(b["id"]), actor_id=actor_id, check_agent_balance=False)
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
               VALUES (?, 'Pay Later 3-day reservation expired automatically', 'booking', ?, 'pending', 'cancelled')""",
            (actor_id, b["reference"]),
        )
        create_notification(
            db,
            f"Booking {b['reference']} expired",
            "3-day Pay Later window elapsed without payment; booking auto-cancelled and seats released.",
            user_id=b["customer_id"],
            role_scope="admin",
            link_url="/dashboard?view=bookings",
            kind="warning",
        )
        b_dict = dict(b)
        b_dict["status"] = "cancelled"
        b_dict["cancel_reason"] = reason
        send_booking_email(b_dict, "booking_cancelled", db=db)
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
            attachment_name TEXT,
            attachment_size INTEGER DEFAULT 0,
            delivery_channel TEXT NOT NULL DEFAULT 'local_outbox',
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        )""")
        se_cols = [r[1] for r in db.execute("PRAGMA table_info(sent_emails)").fetchall()]
        for col, col_def in [
            ("attachment_name", "TEXT"),
            ("attachment_size", "INTEGER DEFAULT 0"),
            ("delivery_channel", "TEXT NOT NULL DEFAULT 'local_outbox'"),
        ]:
            if col not in se_cols:
                db.execute(f"ALTER TABLE sent_emails ADD COLUMN {col} {col_def}")

        db.execute("""CREATE TABLE IF NOT EXISTS password_reset_tokens (
            id INTEGER PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            token_hash TEXT NOT NULL UNIQUE,
            expires_at TEXT NOT NULL,
            used_at TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        )""")

        # Phase 1 & Phase 5 Controlled Additive Migrations (Zero data loss on existing records)
        existing_tbls = {
            r[0]
            for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if DATABASE.exists() and ("crm_leads" not in existing_tbls or "booking_passengers" not in existing_tbls):
            create_sqlite_backup(tag="pre_phase5_migration")

        u_cols = [r[1] for r in db.execute("PRAGMA table_info(users)").fetchall()]
        for col, col_def in [
            ("admin_role", "TEXT DEFAULT 'super_admin'"),
            ("is_active", "INTEGER NOT NULL DEFAULT 1"),
            ("phone", "TEXT"),
            ("reset_token", "TEXT"),
            ("reset_expires_at", "TEXT"),
        ]:
            if col not in u_cols:
                db.execute(f"ALTER TABLE users ADD COLUMN {col} {col_def}")
        db.execute("UPDATE users SET admin_role='super_admin' WHERE role='admin' AND (admin_role IS NULL OR admin_role='')")

        # Phase 2 Migration: Decouple email uniqueness per role -> UNIQUE(email, role)
        users_ddl_row = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='users'").fetchone()
        users_ddl = (users_ddl_row["sql"] or "") if users_ddl_row else ""
        if "UNIQUE(email, role)" not in users_ddl.replace("UNIQUE (email, role)", "UNIQUE(email, role)"):
            db.commit()
            db.execute("PRAGMA foreign_keys = OFF")
            db.execute("BEGIN")
            db.execute("""
                CREATE TABLE users_p2_migrated (
                    id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    email TEXT NOT NULL COLLATE NOCASE,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL CHECK (role IN ('admin', 'agent', 'customer')),
                    created_at TEXT NOT NULL DEFAULT (datetime('now')),
                    admin_role TEXT DEFAULT 'super_admin',
                    is_active INTEGER NOT NULL DEFAULT 1,
                    phone TEXT,
                    UNIQUE(email, role)
                )
            """)
            db.execute("""
                INSERT INTO users_p2_migrated (id, name, email, password_hash, role, created_at, admin_role, is_active, phone)
                SELECT id, name, email, password_hash, role, created_at,
                       COALESCE(admin_role, 'super_admin'),
                       COALESCE(is_active, 1),
                       phone
                FROM users
            """)
            db.execute("DROP TABLE users")
            db.execute("ALTER TABLE users_p2_migrated RENAME TO users")
            db.execute("CREATE INDEX IF NOT EXISTS users_email_idx ON users(email)")
            db.commit()
            db.execute("PRAGMA foreign_keys = ON")
        else:
            db.execute("CREATE INDEX IF NOT EXISTS users_email_idx ON users(email)")

        b_cols_p1 = [r[1] for r in db.execute("PRAGMA table_info(bookings)").fetchall()]
        for col, col_def in [
            ("departure_id", "INTEGER"),
            ("hold_expires_at", "TEXT"),
            ("cancel_reason", "TEXT"),
            ("idempotency_key", "TEXT"),
            ("payment_status", "TEXT"),
            ("invoice_number", "TEXT"),
            ("cancelled_at", "TEXT"),
            ("coupon_code", "TEXT"),
            ("discount_paise", "INTEGER NOT NULL DEFAULT 0"),
        ]:
            if col not in b_cols_p1:
                db.execute(f"ALTER TABLE bookings ADD COLUMN {col} {col_def}")
        db.execute(
            f"""UPDATE bookings
               SET hold_expires_at = datetime(created_at, '+{SEAT_HOLD_HOURS} hours')
               WHERE status='pending' AND payment_ref IS NULL AND hold_expires_at IS NULL"""
        )
        db.execute(
            """UPDATE bookings
               SET invoice_number = COALESCE(invoice_number, 'INV-' || reference),
                   payment_status = COALESCE(
                       payment_status,
                       CASE
                           WHEN status IN ('confirmed','completed') THEN 'paid'
                           WHEN status = 'cancelled' THEN 'cancelled'
                           ELSE 'pending'
                       END
                   )"""
        )

        w_cols_p1 = [r[1] for r in db.execute("PRAGMA table_info(withdrawals)").fetchall()]
        for col, col_def in [
            ("idempotency_key", "TEXT"),
            ("settlement_notes", "TEXT"),
            ("proof_filename", "TEXT"),
            ("proof_file", "TEXT"),
            ("settlement_statement_ref", "TEXT"),
        ]:
            if col not in w_cols_p1:
                db.execute(f"ALTER TABLE withdrawals ADD COLUMN {col} {col_def}")
        db.execute("UPDATE withdrawals SET proof_file = proof_filename WHERE proof_file IS NULL AND proof_filename IS NOT NULL")

        ag_cols_p2 = [r[1] for r in db.execute("PRAGMA table_info(agents)").fetchall()]
        for col, col_def in [
            ("kyc_status", "TEXT NOT NULL DEFAULT 'verified'"),
            ("kyc_notes", "TEXT"),
            ("kyc_verified_by", "INTEGER"),
            ("kyc_verified_at", "TEXT"),
            ("kyc_doc_type", "TEXT"),
            ("kyc_doc_number", "TEXT"),
            ("kyc_doc_file", "TEXT"),
            ("notes", "TEXT"),
        ]:
            if col not in ag_cols_p2:
                db.execute(f"ALTER TABLE agents ADD COLUMN {col} {col_def}")

        al_cols = [r[1] for r in db.execute("PRAGMA table_info(audit_logs)").fetchall()]
        for col, col_def in [
            ("previous_value", "TEXT"),
            ("new_value", "TEXT"),
            ("ip_address", "TEXT"),
            ("user_agent", "TEXT"),
        ]:
            if col not in al_cols:
                db.execute(f"ALTER TABLE audit_logs ADD COLUMN {col} {col_def}")

        p_cols_p5 = [r[1] for r in db.execute("PRAGMA table_info(packages)").fetchall()]
        for col, col_def in [
            ("is_featured", "INTEGER NOT NULL DEFAULT 0"),
            ("seo_title", "TEXT"),
            ("seo_description", "TEXT"),
        ]:
            if col not in p_cols_p5:
                db.execute(f"ALTER TABLE packages ADD COLUMN {col} {col_def}")

        # Phase 5 Additive Relational Tables (Zero Data Loss)
        db.executescript("""
            CREATE TABLE IF NOT EXISTS booking_passengers (
                id INTEGER PRIMARY KEY,
                booking_id INTEGER NOT NULL REFERENCES bookings(id) ON DELETE CASCADE,
                full_name TEXT NOT NULL,
                age INTEGER,
                gender TEXT,
                id_type TEXT,
                id_number TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE INDEX IF NOT EXISTS booking_passengers_bkg_idx ON booking_passengers(booking_id);

            CREATE TABLE IF NOT EXISTS payment_transactions (
                id INTEGER PRIMARY KEY,
                booking_id INTEGER NOT NULL REFERENCES bookings(id) ON DELETE CASCADE,
                tx_ref TEXT NOT NULL UNIQUE,
                gateway TEXT NOT NULL DEFAULT 'TravelEasyPay',
                payment_method TEXT,
                amount_paise INTEGER NOT NULL,
                gateway_fee_paise INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL CHECK (status IN ('pending', 'captured', 'failed', 'refunded')),
                failure_reason TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE INDEX IF NOT EXISTS payment_tx_booking_idx ON payment_transactions(booking_id);

            CREATE TABLE IF NOT EXISTS wallet_adjustments (
                id INTEGER PRIMARY KEY,
                agent_id INTEGER NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
                wallet_tx_id INTEGER REFERENCES wallet_transactions(id),
                direction TEXT NOT NULL CHECK (direction IN ('credit', 'debit')),
                amount_paise INTEGER NOT NULL CHECK (amount_paise > 0),
                reason TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'approved' CHECK (status IN ('pending', 'approved', 'rejected')),
                approved_by INTEGER REFERENCES users(id),
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE INDEX IF NOT EXISTS wallet_adj_agent_idx ON wallet_adjustments(agent_id);

            CREATE TABLE IF NOT EXISTS suppliers (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                category TEXT NOT NULL,
                contact_person TEXT,
                email TEXT,
                phone TEXT,
                city TEXT,
                gstin TEXT,
                status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'inactive')),
                notes TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS supplier_agreements (
                id INTEGER PRIMARY KEY,
                supplier_id INTEGER NOT NULL REFERENCES suppliers(id) ON DELETE CASCADE,
                package_id INTEGER REFERENCES packages(id) ON DELETE SET NULL,
                title TEXT NOT NULL,
                rate_paise INTEGER NOT NULL DEFAULT 0,
                valid_from TEXT,
                valid_to TEXT,
                terms TEXT,
                status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'expired', 'terminated')),
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS supplier_payments (
                id INTEGER PRIMARY KEY,
                supplier_id INTEGER NOT NULL REFERENCES suppliers(id) ON DELETE CASCADE,
                booking_id INTEGER REFERENCES bookings(id) ON DELETE SET NULL,
                amount_paise INTEGER NOT NULL CHECK (amount_paise > 0),
                payment_date TEXT NOT NULL,
                reference TEXT NOT NULL,
                payment_method TEXT NOT NULL DEFAULT 'NEFT / Bank',
                notes TEXT,
                created_by INTEGER REFERENCES users(id),
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS crm_leads (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                email TEXT,
                phone TEXT,
                source TEXT NOT NULL DEFAULT 'Website',
                interested_package_id INTEGER REFERENCES packages(id) ON DELETE SET NULL,
                assigned_to INTEGER REFERENCES users(id) ON DELETE SET NULL,
                stage TEXT NOT NULL DEFAULT 'new' CHECK (stage IN ('new', 'contacted', 'qualified', 'quoted', 'won', 'lost')),
                budget_paise INTEGER NOT NULL DEFAULT 0,
                notes TEXT,
                converted_booking_id INTEGER REFERENCES bookings(id) ON DELETE SET NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS crm_followups (
                id INTEGER PRIMARY KEY,
                lead_id INTEGER NOT NULL REFERENCES crm_leads(id) ON DELETE CASCADE,
                actor_id INTEGER REFERENCES users(id),
                followup_type TEXT NOT NULL DEFAULT 'call',
                summary TEXT NOT NULL,
                next_followup_date TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS crm_quotations (
                id INTEGER PRIMARY KEY,
                lead_id INTEGER NOT NULL REFERENCES crm_leads(id) ON DELETE CASCADE,
                quote_ref TEXT NOT NULL UNIQUE,
                package_id INTEGER REFERENCES packages(id) ON DELETE SET NULL,
                travellers INTEGER NOT NULL DEFAULT 2,
                quoted_paise INTEGER NOT NULL CHECK (quoted_paise > 0),
                valid_until TEXT,
                notes TEXT,
                status TEXT NOT NULL DEFAULT 'sent' CHECK (status IN ('draft', 'sent', 'accepted', 'expired')),
                created_by INTEGER REFERENCES users(id),
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS marketing_banners (
                id INTEGER PRIMARY KEY,
                title TEXT NOT NULL,
                subtitle TEXT,
                cta_label TEXT DEFAULT 'Explore Trips',
                cta_url TEXT DEFAULT '#trips',
                badge_text TEXT DEFAULT 'LIMITED OFFER',
                is_active INTEGER NOT NULL DEFAULT 1,
                sort_order INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS coupons (
                id INTEGER PRIMARY KEY,
                code TEXT NOT NULL COLLATE NOCASE UNIQUE,
                discount_type TEXT NOT NULL CHECK (discount_type IN ('percent', 'flat')),
                discount_value INTEGER NOT NULL CHECK (discount_value > 0),
                max_discount_paise INTEGER NOT NULL DEFAULT 0,
                min_booking_paise INTEGER NOT NULL DEFAULT 0,
                usage_limit INTEGER NOT NULL DEFAULT 100,
                used_count INTEGER NOT NULL DEFAULT 0,
                valid_from TEXT,
                valid_to TEXT,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS announcements (
                id INTEGER PRIMARY KEY,
                title TEXT NOT NULL,
                message TEXT NOT NULL,
                audience TEXT NOT NULL DEFAULT 'all' CHECK (audience IN ('all', 'customer', 'agent', 'admin')),
                is_active INTEGER NOT NULL DEFAULT 1,
                created_by INTEGER REFERENCES users(id),
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS notifications (
                id INTEGER PRIMARY KEY,
                user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
                role_scope TEXT,
                title TEXT NOT NULL,
                message TEXT NOT NULL,
                link_url TEXT,
                kind TEXT NOT NULL DEFAULT 'info',
                is_read INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE INDEX IF NOT EXISTS notifications_user_idx ON notifications(user_id, is_read, created_at);

            CREATE TABLE IF NOT EXISTS operating_expenses (
                id INTEGER PRIMARY KEY,
                expense_date TEXT NOT NULL,
                category TEXT NOT NULL,
                vendor TEXT,
                description TEXT NOT NULL,
                amount_paise INTEGER NOT NULL CHECK (amount_paise > 0),
                reference TEXT,
                created_by INTEGER REFERENCES users(id),
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS crm_id_proofs (
                id INTEGER PRIMARY KEY,
                traveller_name TEXT NOT NULL,
                contact_info TEXT,
                lead_id INTEGER REFERENCES crm_leads(id) ON DELETE SET NULL,
                booking_ref TEXT,
                doc_type TEXT NOT NULL,
                doc_number TEXT NOT NULL,
                expiry_date TEXT,
                doc_file TEXT,
                verification_status TEXT NOT NULL DEFAULT 'pending' CHECK (verification_status IN ('pending', 'verified', 'rejected')),
                verified_by INTEGER REFERENCES users(id),
                notes TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS crm_inventory_blocks (
                id INTEGER PRIMARY KEY,
                item_name TEXT NOT NULL,
                category TEXT NOT NULL CHECK (category IN ('Hotel Rooms', 'Flight Seats', 'Car / Transport', 'Package Block')),
                supplier_id INTEGER REFERENCES suppliers(id) ON DELETE SET NULL,
                package_id INTEGER REFERENCES packages(id) ON DELETE SET NULL,
                total_units INTEGER NOT NULL CHECK (total_units >= 0),
                used_units INTEGER NOT NULL DEFAULT 0 CHECK (used_units >= 0),
                unit_cost_paise INTEGER NOT NULL DEFAULT 0,
                valid_until TEXT,
                status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'depleted', 'closed')),
                notes TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS app_settings (
                setting_key TEXT PRIMARY KEY,
                setting_value TEXT,
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
        """)

        # Phase 6 Additive Extensions (Pre-backup + Zero Data Loss)
        se_cols_p6 = [r[1] for r in db.execute("PRAGMA table_info(sent_emails)").fetchall()]
        if "delivery_error" not in se_cols_p6:
            db.execute("ALTER TABLE sent_emails ADD COLUMN delivery_error TEXT")

        cq_cols_p6 = [r[1] for r in db.execute("PRAGMA table_info(crm_quotations)").fetchall()]
        for col, col_def in [
            ("quote_category", "TEXT NOT NULL DEFAULT 'package_quotation'"),
            ("supplier_id", "INTEGER"),
            ("details_json", "TEXT"),
        ]:
            if col not in cq_cols_p6:
                db.execute(f"ALTER TABLE crm_quotations ADD COLUMN {col} {col_def}")

        crm_matrix_cols = [r[1] for r in db.execute("PRAGMA table_info(commission_rule_matrix)").fetchall()]
        crm_ddl_row = db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='commission_rule_matrix'"
        ).fetchone()
        crm_ddl = (crm_ddl_row["sql"] or "") if crm_ddl_row else ""
        if "dist4_bps" not in crm_matrix_cols or "BETWEEN 0 AND 4" in crm_ddl:
            if DATABASE.exists():
                create_sqlite_backup(tag="pre_phase6_crm_comm_smtp")
            db.commit()
            db.execute("PRAGMA foreign_keys = OFF")
            db.execute("BEGIN")
            db.execute("""
                CREATE TABLE commission_rule_matrix_v6 (
                    id INTEGER PRIMARY KEY,
                    package_id INTEGER REFERENCES packages(id) ON DELETE CASCADE,
                    owner_bps INTEGER NOT NULL DEFAULT 1000 CHECK (owner_bps BETWEEN 0 AND 10000),
                    agent_direct_bps INTEGER NOT NULL DEFAULT 1000 CHECK (agent_direct_bps BETWEEN 0 AND 10000),
                    dist1_bps INTEGER NOT NULL DEFAULT 500 CHECK (dist1_bps BETWEEN 0 AND 10000),
                    dist2_bps INTEGER NOT NULL DEFAULT 300 CHECK (dist2_bps BETWEEN 0 AND 10000),
                    dist3_bps INTEGER NOT NULL DEFAULT 200 CHECK (dist3_bps BETWEEN 0 AND 10000),
                    dist4_bps INTEGER NOT NULL DEFAULT 0 CHECK (dist4_bps BETWEEN 0 AND 10000),
                    max_override_depth INTEGER NOT NULL DEFAULT 5 CHECK (max_override_depth BETWEEN 0 AND 5),
                    is_active INTEGER NOT NULL DEFAULT 1,
                    updated_by INTEGER REFERENCES users(id),
                    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
                )
            """)
            dist4_expr = "COALESCE(dist4_bps, 0)" if "dist4_bps" in crm_matrix_cols else "0"
            db.execute(
                f"""INSERT INTO commission_rule_matrix_v6
                    (id, package_id, owner_bps, agent_direct_bps, dist1_bps, dist2_bps, dist3_bps, dist4_bps, max_override_depth, is_active, updated_by, updated_at)
                    SELECT id, package_id, owner_bps, agent_direct_bps, dist1_bps, dist2_bps, dist3_bps, {dist4_expr}, max_override_depth, is_active, updated_by, updated_at
                    FROM commission_rule_matrix"""
            )
            db.execute("DROP TABLE commission_rule_matrix")
            db.execute("ALTER TABLE commission_rule_matrix_v6 RENAME TO commission_rule_matrix")
            db.commit()
            db.execute("PRAGMA foreign_keys = ON")

        cr_ddl_row = db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='commission_rules'"
        ).fetchone()
        cr_ddl = (cr_ddl_row["sql"] or "") if cr_ddl_row else ""
        if "BETWEEN 1 AND 4" in cr_ddl:
            db.commit()
            db.execute("PRAGMA foreign_keys = OFF")
            db.execute("BEGIN")
            db.execute("""
                CREATE TABLE commission_rules_v6 (
                    level INTEGER PRIMARY KEY CHECK (level BETWEEN 1 AND 5),
                    rate_bps INTEGER NOT NULL CHECK (rate_bps BETWEEN 0 AND 10000)
                )
            """)
            db.execute("INSERT INTO commission_rules_v6 (level, rate_bps) SELECT level, rate_bps FROM commission_rules")
            db.execute("DROP TABLE commission_rules")
            db.execute("ALTER TABLE commission_rules_v6 RENAME TO commission_rules")
            db.commit()
            db.execute("PRAGMA foreign_keys = ON")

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

        # Ensure Commission Hierarchy defaults match L1-10%, L2-5%, L3-3%, L4-2% (+ L5 extra option 0% & Owner 10%)
        db.executemany(
            "INSERT OR IGNORE INTO commission_rules(level, rate_bps) VALUES (?, ?)",
            [(1, 1000), (2, 500), (3, 300), (4, 200), (5, 0)],
        )
        old_cr = {
            r["level"]: r["rate_bps"]
            for r in db.execute("SELECT level, rate_bps FROM commission_rules").fetchall()
        }
        if (old_cr.get(1), old_cr.get(2), old_cr.get(3), old_cr.get(4)) == (500, 200, 100, 50):
            db.executemany(
                "UPDATE commission_rules SET rate_bps=? WHERE level=?",
                [(1000, 1), (500, 2), (300, 3), (200, 4)],
            )

        # Upgrade untouched legacy global matrix row (2%/3%/4%) to L1=10%, L2=5%, L3=3%, L4=2%, L5=0%
        db.execute(
            """UPDATE commission_rule_matrix
               SET dist1_bps = 500, dist2_bps = 300, dist3_bps = 200, dist4_bps = 0, max_override_depth = 5
               WHERE package_id IS NULL AND is_active = 1
                 AND owner_bps = 1000 AND agent_direct_bps = 1000
                 AND dist1_bps = 200 AND dist2_bps = 300 AND dist3_bps = 400"""
        )

        if db.execute("SELECT COUNT(*) FROM commission_rule_matrix WHERE package_id IS NULL AND is_active=1").fetchone()[0] == 0:
            db.execute(
                """INSERT INTO commission_rule_matrix
                   (package_id, owner_bps, agent_direct_bps, dist1_bps, dist2_bps, dist3_bps, dist4_bps, max_override_depth, is_active)
                   VALUES (NULL, 1000, 1000, 500, 300, 200, 0, 5, 1)"""
            )

    try:
        from seed_data import run_seed
        run_seed()
    except Exception as err:
        print("Seed warning:", err)

    with connect_db() as db:
        sync_package_departures(db)
        if DEMO_MODE:
            _seed_crm_demo_if_empty(db)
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
        if not app.testing and session.get("boot_id") != APP_BOOT_ID:
            session.clear()
            session["csrf_token"] = secrets.token_urlsafe(32)
            return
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

    key_id, _ = _get_razorpay_credentials(getattr(g, "db", None))
    return {
        "csrf_token": session.get("csrf_token", ""),
        "today": date.today().isoformat(),
        "has_permission": has_permission,
        "demo_mode": DEMO_MODE,
        "allow_instant_payout": ALLOW_INSTANT_PAYOUT,
        "is_render_ephemeral": IS_RENDER_EPHEMERAL,
        "admin_roles_map": ADMIN_ROLE_DEFINITIONS,
        "new_idempotency_key": lambda: secrets.token_urlsafe(16),
        "razorpay_key_id": key_id,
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
def protect_state_changes() -> Any:
    if request.method == "POST":
        if request.path in ("/api/create-order", "/api/verify-payment"):
            hdr_token = request.headers.get("X-CSRF-Token", "")
            expected = session.get("csrf_token", "")
            if hdr_token and (not expected or not secrets.compare_digest(hdr_token, expected)):
                return jsonify({"error": "Your session token expired. Please refresh the page and try again."}), 400
            return None
        supplied = request.form.get("csrf_token", "")
        expected = session.get("csrf_token", "")
        if not expected or not secrets.compare_digest(supplied, expected):
            if request.path.startswith("/api/") or request.is_json:
                return jsonify({"error": "Your session token expired. Please refresh the page and try again."}), 400
            abort(400, description="Your session token expired. Refresh the page and try again.")
    return None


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
    ua_str = (request.headers.get("User-Agent", "")[:240] or None) if request else None
    g.db.execute(
        """INSERT INTO audit_logs(actor_id, action, record_type, record_id, previous_value, new_value, ip_address, user_agent)
           VALUES(?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            g.user["id"] if g.user else None,
            action,
            record_type,
            str(record_id),
            _serialize_audit_val(previous_value),
            _serialize_audit_val(new_value),
            ip_addr,
            ua_str,
        ),
    )


def create_notification(
    db: sqlite3.Connection,
    title: str,
    message: str,
    user_id: int | None = None,
    role_scope: str | None = None,
    link_url: str | None = None,
    kind: str = "info",
) -> None:
    """Persist an in-app notification for a specific user or role scope."""
    try:
        db.execute(
            """INSERT INTO notifications(user_id, role_scope, title, message, link_url, kind)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (user_id, role_scope, title[:120], message[:300], link_url, kind[:20]),
        )
    except Exception as err:
        print("Notification warning:", err)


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
            """SELECT id, package_id, owner_bps, agent_direct_bps, dist1_bps, dist2_bps, dist3_bps, COALESCE(dist4_bps, 0) AS dist4_bps, max_override_depth
               FROM commission_rule_matrix
               WHERE package_id=? AND is_active=1
               ORDER BY id DESC LIMIT 1""",
            (package_id,),
        ).fetchone()
    if not row:
        row = db.execute(
            """SELECT id, package_id, owner_bps, agent_direct_bps, dist1_bps, dist2_bps, dist3_bps, COALESCE(dist4_bps, 0) AS dist4_bps, max_override_depth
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
            "dist4_bps": int(row["dist4_bps"] if "dist4_bps" in row.keys() else 0),
            "max_override_depth": int(row["max_override_depth"]),
        }
    return {
        "rule_id": 0,
        "package_id": 0,
        "owner_bps": 1000,
        "agent_direct_bps": 1000,
        "dist1_bps": 500,
        "dist2_bps": 300,
        "dist3_bps": 200,
        "dist4_bps": 0,
        "max_override_depth": 5,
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

    # C. Cascading overrides for intermediate levels up to max_override_depth (default 5: L2=5%, L3=3%, L4=2%, L5/Extra=dist4)
    overrides_total = 0
    max_depth = rule["max_override_depth"]
    if agent and agent["depth"] <= max_depth and max_depth > 0:
        path_parts = [int(p) for p in agent["path"].strip("/").split("/") if p and int(p) != agent["id"]]
        ancestor_ids = list(reversed(path_parts))
        override_schedule = {
            1: rule["dist1_bps"],
            2: rule["dist2_bps"],
            3: rule["dist3_bps"],
            4: rule.get("dist4_bps", 0),
        }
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


def _find_user_by_phone(
    db: sqlite3.Connection,
    identifier: str,
    role_filter: str | None = None,
) -> list[sqlite3.Row]:
    digits = _normalize_phone_digits(identifier)
    if len(digits) < 7:
        return []
    tail10 = digits[-10:] if len(digits) >= 10 else digits
    sql = """SELECT u.*, a.phone AS agent_phone
             FROM users u
             LEFT JOIN agents a ON a.user_id = u.id
             WHERE (u.phone IS NOT NULL OR a.phone IS NOT NULL)"""
    params: list[Any] = []
    if role_filter in ("admin", "agent", "customer"):
        sql += " AND u.role = ?"
        params.append(role_filter)
    rows = db.execute(sql, params).fetchall()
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
    return exact_matches if exact_matches else tail_matches


def _handle_portal_login(forced_portal: str | None = None) -> Any:
    portal = _normalize_portal_name(forced_portal or request.form.get("portal") or request.args.get("portal"))
    if g.user and request.method == "GET":
        if forced_portal is None or g.user["role"] == forced_portal:
            return redirect(safe_local_next(request.args.get("next")) or url_for("dashboard"))
    if request.method == "POST":
        if not _check_rate_limit("login", limit=15, window_sec=60):
            flash("Too many sign-in attempts. Please wait a minute and try again.", "error")
            return render_template("login.html", register=False, portal=portal), 429
        identifier = request.form.get("email", "").strip()
        password = request.form.get("password", "")
        # Allow login via Email, Mobile Phone Number, OR Partner Referral ID (isolated per portal role)
        candidates: list[sqlite3.Row] = []
        if portal in ("admin", "agent", "customer"):
            candidates = g.db.execute(
                "SELECT * FROM users WHERE LOWER(email) = LOWER(?) AND role = ?",
                (identifier, portal),
            ).fetchall()
            if not candidates:
                candidates = _find_user_by_phone(g.db, identifier, role_filter=portal)
        else:
            candidates = g.db.execute(
                "SELECT * FROM users WHERE LOWER(email) = LOWER(?) ORDER BY CASE role WHEN 'customer' THEN 0 WHEN 'agent' THEN 1 ELSE 2 END",
                (identifier,),
            ).fetchall()
            if not candidates:
                candidates = _find_user_by_phone(g.db, identifier)

        agent_row = None
        user = None
        for cand in candidates:
            if check_password_hash(cand["password_hash"], password):
                user = cand
                break

        if not user and portal in ("all", "agent"):
            agent_row = find_agent_by_code(g.db, identifier)
            if not agent_row:
                agent_row = g.db.execute("SELECT * FROM agents WHERE UPPER(code)=?", (identifier.upper(),)).fetchone()
            if agent_row:
                cand_u = g.db.execute("SELECT * FROM users WHERE id=?", (agent_row["user_id"],)).fetchone()
                if cand_u and check_password_hash(cand_u["password_hash"], password):
                    user = cand_u

        if user and not agent_row and user["role"] == "agent":
            agent_row = g.db.execute("SELECT * FROM agents WHERE user_id=?", (user["id"],)).fetchone()

        if not user and portal in ("admin", "agent", "customer") and not candidates:
            # Helpful portal-mismatch guidance when the email exists in a different portal role
            other = g.db.execute(
                "SELECT * FROM users WHERE LOWER(email) = LOWER(?) LIMIT 1",
                (identifier,),
            ).fetchone()
            if other and check_password_hash(other["password_hash"], password):
                actual_names = {"admin": "Admin Portal", "agent": "Associate TravelEasy Partner Login", "customer": "Traveler Portal"}
                flash(
                    f"This account belongs to the {actual_names.get(other['role'], 'appropriate')} — please switch to that tab above to sign in.",
                    "error",
                )
                return render_template("login.html", register=False, portal=portal)

        if user:
            if "is_active" in user.keys() and int(user["is_active"] or 0) != 1:
                flash("This account has been deactivated. Please contact the administrator.", "error")
                return render_template("login.html", register=False, portal=portal)
            if portal in ("admin", "agent", "customer") and user["role"] != portal:
                actual_names = {"admin": "Admin Portal", "agent": "Associate TravelEasy Partner Login", "customer": "Traveler Portal"}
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
            session.permanent = False
            session["user_id"] = user["id"]
            session["boot_id"] = APP_BOOT_ID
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


def _build_password_reset_email_html(recipient_name: str, email: str, role_label: str, reset_url: str) -> str:
    return f"""
                    <div style="font-family: 'Segoe UI', Arial, sans-serif; max-width: 600px; margin: 0 auto; background: #ffffff; border: 1px solid #dbe4dc; border-radius: 12px; overflow: hidden; color: #1e2822;">
                      <div style="background: #193826; color: #ffffff; padding: 22px 28px; border-bottom: 4px solid #f26522;">
                        <strong style="font-size: 18px;">TravelEasy Security Desk</strong>
                        <div style="font-size: 11px; opacity: 0.85; margin-top: 3px;">Automated Password Recovery · {escape(role_label)}</div>
                      </div>
                      <div style="padding: 26px 28px;">
                        <p style="font-size: 14px; margin: 0 0 12px;">Hello <strong>{escape(recipient_name)}</strong>,</p>
                        <p style="font-size: 13.5px; color: #475569; margin: 0 0 18px;">
                          We received a password reset request for <strong>{escape(role_label)}</strong> ({escape(email)}).
                          Click the button below within <strong>30 minutes</strong> to set a new password:
                        </p>
                        <div style="text-align: center; margin: 24px 0;">
                          <a href="{escape(reset_url)}" style="background: #095ec2; color: #ffffff; text-decoration: none; padding: 12px 26px; border-radius: 8px; font-weight: 700; font-size: 14px; display: inline-block;">
                            Reset Password Securely ↗
                          </a>
                        </div>
                        <p style="font-size: 11.5px; color: #64748b; word-break: break-all;">Or copy this link: {escape(reset_url)}</p>
                        <p style="font-size: 11.5px; color: #94a3b8; margin-top: 16px;">If you did not request this reset, you can safely ignore this email — your password will remain unchanged.</p>
                      </div>
                    </div>
                    """


@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password() -> Any:
    portal = _normalize_portal_name(request.form.get("portal") or request.args.get("portal"))
    if portal == "admin":
        flash("Password reset is disabled for Admin accounts. Only Associate TravelEasy Partner and Traveler accounts support password reset.", "error")
        return redirect(url_for("admin_login"))
    if request.method == "POST":
        if not _check_rate_limit("forgot_pw", limit=10, window_sec=60):
            flash("Too many reset requests. Please wait a minute and try again.", "error")
            return render_template("forgot_password.html", portal=portal), 429
        email = request.form.get("email", "").strip().lower()
        local, sep, dom = email.partition("@")
        if not email or not (sep and local and "." in dom and not dom.startswith(".") and not dom.endswith(".")) or len(email) > 254 or any(c.isspace() for c in email):
            flash("Enter a valid email address.", "error")
            return render_template("forgot_password.html", portal=portal)

        if portal in ("agent", "customer"):
            matched_users = g.db.execute(
                "SELECT * FROM users WHERE LOWER(email)=LOWER(?) AND role=? AND COALESCE(is_active,1)=1",
                (email, portal),
            ).fetchall()
        else:
            matched_users = g.db.execute(
                "SELECT * FROM users WHERE LOWER(email)=LOWER(?) AND role IN ('agent', 'customer') AND COALESCE(is_active,1)=1",
                (email,),
            ).fetchall()

        send_channels: list[tuple[str, str | None]] = []
        if matched_users:
            with immediate_tx(g.db):
                for u in matched_users:
                    token = generate_password_reset_token(u)
                    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
                    g.db.execute(
                        """INSERT INTO password_reset_tokens(user_id, token_hash, expires_at)
                           VALUES (?, ?, datetime('now', '+30 minutes'))""",
                        (u["id"], token_hash),
                    )
                    g.db.execute(
                        "UPDATE users SET reset_token=?, reset_expires_at=datetime('now', '+30 minutes') WHERE id=?",
                        (token_hash, u["id"]),
                    )
                    reset_url = url_for("reset_password", token=token, _external=True)
                    role_label = {"admin": "Admin Portal", "agent": "Associate TravelEasy Partner Login", "customer": "Traveler Portal"}.get(u["role"], "TravelEasy")
                    subject = f"Reset Your TravelEasy Password ({role_label})"
                    html = _build_password_reset_email_html(u["name"], u["email"], role_label, reset_url)
                    send_channels.append(
                        dispatch_email(
                            g.db,
                            recipient_email=u["email"],
                            recipient_name=u["name"],
                            subject=subject,
                            email_type="password_reset",
                            body_html=html,
                        )
                    )
                    audit(f"Password reset email sent ({u['role']})", "user", u["id"], None, {"email": u["email"], "role": u["role"]})
        else:
            # Always send password reset email directly to whichever email address was typed (no prior registration gate)
            target_portal = portal if portal in ("agent", "customer") else "customer"
            direct_token = _serializer().dumps({"kind": "direct_pw_reset", "email": email, "portal": target_portal})
            reset_url = url_for("reset_password", token=direct_token, _external=True)
            role_label = {"agent": "Associate TravelEasy Partner Login", "customer": "Traveler Portal"}.get(target_portal, "Traveler Portal")
            friendly_name = local.replace(".", " ").replace("_", " ").title() or "TravelEasy User"
            subject = f"Reset Your TravelEasy Password ({role_label})"
            html = _build_password_reset_email_html(friendly_name, email, role_label, reset_url)
            with immediate_tx(g.db):
                send_channels.append(
                    dispatch_email(
                        g.db,
                        recipient_email=email,
                        recipient_name=friendly_name,
                        subject=subject,
                        email_type="password_reset",
                        body_html=html,
                    )
                )
                audit("Direct password reset email sent", "user", email, None, {"email": email, "portal": target_portal})

        if any(ch == "smtp" for ch, _ in send_channels):
            flash(f"Password reset email sent to {email}. Check your inbox (and spam folder).", "success")
        else:
            err_reason = next((err for _, err in send_channels if err), "SMTP password is not configured on this server.")
            flash(f"Password reset link generated, but email could NOT be sent to {email}: {err_reason}", "error")
        return redirect(url_for("forgot_password", portal=portal))

    return render_template("forgot_password.html", portal=portal)


_USED_DIRECT_RESET_TOKENS: set[str] = set()


@app.route("/reset-password/<path:token>", methods=["GET", "POST"])
def reset_password(token: str) -> Any:
    payload = verify_password_reset_token(token)
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    user_row = None
    token_row = None
    direct_payload = None
    if payload:
        user_row = g.db.execute("SELECT * FROM users WHERE id=?", (payload["uid"],)).fetchone()
        token_row = g.db.execute(
            "SELECT * FROM password_reset_tokens WHERE token_hash=? AND used_at IS NULL AND expires_at >= datetime('now')",
            (token_hash,),
        ).fetchone()
    else:
        try:
            cand = _serializer().loads(token, max_age=PASSWORD_RESET_MAX_AGE)
            if isinstance(cand, dict) and cand.get("kind") == "direct_pw_reset" and cand.get("email") and cand.get("portal") != "admin":
                if token_hash not in _USED_DIRECT_RESET_TOKENS:
                    direct_payload = cand
        except (BadSignature, SignatureExpired):
            direct_payload = None

    valid = False
    if user_row and token_row and payload and user_row["role"] in ("agent", "customer"):
        pwh_sig = hashlib.sha256(str(user_row["password_hash"]).encode("utf-8")).hexdigest()[:16]
        valid = secrets.compare_digest(pwh_sig, str(payload.get("pwh", "")))
    elif direct_payload:
        valid = True
        d_email = str(direct_payload["email"]).strip().lower()
        d_portal = str(direct_payload.get("portal") or "customer")
        if d_portal in ("agent", "customer"):
            existing_row = g.db.execute(
                "SELECT * FROM users WHERE LOWER(email)=LOWER(?) AND role=? AND COALESCE(is_active,1)=1",
                (d_email, d_portal),
            ).fetchone()
        else:
            existing_row = g.db.execute(
                "SELECT * FROM users WHERE LOWER(email)=LOWER(?) AND role IN ('agent','customer') AND COALESCE(is_active,1)=1",
                (d_email,),
            ).fetchone()
        target_ctx = existing_row if existing_row else {
            "id": None,
            "email": d_email,
            "name": d_email.split("@")[0].replace(".", " ").title(),
            "role": d_portal if d_portal in ("agent", "customer") else "customer",
        }
    else:
        target_ctx = user_row

    if payload and user_row:
        target_ctx = user_row

    if not valid:
        flash("That password reset link is invalid, expired, or has already been used. Please request a new one.", "error")
        return redirect(url_for("forgot_password"))

    if request.method == "POST":
        password = request.form.get("password", "")
        confirm = request.form.get("password_confirm", "")
        if len(password) < 8:
            flash("Choose a new password with at least 8 characters.", "error")
            return render_template("reset_password.html", token=token, target_user=target_ctx)
        if password != confirm:
            flash("Passwords do not match.", "error")
            return render_template("reset_password.html", token=token, target_user=target_ctx)
        pw_hash = generate_password_hash(password)
        with immediate_tx(g.db):
            if user_row and token_row:
                g.db.execute(
                    "UPDATE users SET password_hash=?, reset_token=NULL, reset_expires_at=NULL WHERE id=?",
                    (pw_hash, user_row["id"]),
                )
                g.db.execute(
                    "UPDATE password_reset_tokens SET used_at=datetime('now') WHERE id=?",
                    (token_row["id"],),
                )
                target_role = user_row["role"]
                audit(f"Password reset completed ({target_role})", "user", user_row["id"], None, {"role": target_role})
            else:
                d_email = str(direct_payload["email"]).strip().lower()
                d_portal = str(direct_payload.get("portal") or "customer")
                target_role = d_portal if d_portal in ("agent", "customer") else "customer"
                upd_rows = g.db.execute(
                    "SELECT id, role FROM users WHERE LOWER(email)=LOWER(?) AND role IN ('agent','customer') AND COALESCE(is_active,1)=1",
                    (d_email,),
                ).fetchall()
                if upd_rows:
                    for r in upd_rows:
                        g.db.execute(
                            "UPDATE users SET password_hash=?, reset_token=NULL, reset_expires_at=NULL WHERE id=?",
                            (pw_hash, r["id"]),
                        )
                        target_role = r["role"]
                else:
                    friendly = d_email.split("@")[0].replace(".", " ").title() or "TravelEasy Traveller"
                    g.db.execute(
                        "INSERT INTO users(name, email, password_hash, role) VALUES (?, ?, ?, 'customer')",
                        (friendly[:80], d_email, pw_hash),
                    )
                    target_role = "customer"
                _USED_DIRECT_RESET_TOKENS.add(token_hash)
                audit(f"Direct password reset completed ({target_role})", "user", d_email, None, {"role": target_role})
        flash("Your password has been reset successfully. You can now sign in with your new password.", "success")
        target_endpoint = {"admin": "admin_login", "agent": "partner_login", "customer": "customer_login"}.get(target_role, "login")
        return redirect(url_for(target_endpoint))

    return render_template("reset_password.html", token=token, target_user=target_ctx)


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
        elif g.db.execute("SELECT 1 FROM users WHERE LOWER(email)=LOWER(?) AND role=?", (email, role)).fetchone():
            flash(f"A {role} account with that email already exists.", "error")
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
    referral_packages = get_referral_program_packages(g.db, active_only=True)
    return render_template(
        "partner_register.html",
        sponsor_code_val=sponsor_code,
        referral_packages=referral_packages,
    )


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
    referral_packages = get_referral_program_packages(g.db, active_only=True)
    if not _check_rate_limit("partner_apply", limit=10, window_sec=60):
        flash("Too many partner applications submitted recently. Please wait a minute and try again.", "error")
        return render_template(
            "partner_register.html",
            sponsor_code_val=sponsor_code,
            referral_packages=referral_packages,
        ), 429

    name = request.form.get("name", "").strip()
    email = request.form.get("email", "").strip().lower()
    phone = request.form.get("phone", "").strip()
    password = request.form.get("password", "")
    password_confirm = request.form.get("password_confirm", "")
    sponsor_choice = request.form.get("sponsor_choice", "").strip().lower()
    sponsor_code = request.form.get("sponsor_code", "").strip().upper()
    completed_compulsory_trip = request.form.get("completed_compulsory_trip", "").strip()[:160]
    compulsory_payment_method = request.form.get("compulsory_payment_method", "").strip()[:40]
    compulsory_payment_ref = request.form.get("compulsory_payment_ref", "").strip()[:60]
    compulsory_payment_confirmed = request.form.get("compulsory_payment_confirmed", "").strip()
    rzp_payment_id = request.form.get("razorpay_payment_id", "").strip()
    rzp_order_id = request.form.get("razorpay_order_id", "").strip()
    rzp_signature = request.form.get("razorpay_signature", "").strip()
    bank_name = request.form.get("bank_name", "").strip()
    bank_account_number = request.form.get("bank_account_number", "").strip()
    bank_ifsc = request.form.get("bank_ifsc", "").strip().upper()
    bank_account_holder = request.form.get("bank_account_holder", "").strip()

    if not sponsor_code:
        flash("Please enter an active Partner Sponsor Referral Code to join the TravelEasy Referral Program.", "error")
        return redirect(url_for("partner_register_page"))
    parent = find_agent_by_code(g.db, sponsor_code)
    if parent is None or parent["status"] != "active":
        flash(f"Sponsor referral code '{sponsor_code}' was not found or is not currently active.", "error")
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
    elif referral_packages and not completed_compulsory_trip:
        flash("Please select a compulsory TravelEasy Referral Program package and complete payment.", "error")
        return redirect(url_for("partner_register_page", ref=sponsor_code))
    elif referral_packages and compulsory_payment_confirmed != "1":
        flash("Please complete the compulsory package payment to submit your agent application for approval.", "error")
        return redirect(url_for("partner_register_page", ref=sponsor_code))
    elif g.db.execute("SELECT 1 FROM users WHERE LOWER(email)=LOWER(?) AND role='agent'", (email,)).fetchone():
        flash("A partner/agent account with that email already exists. Sign in or use another email.", "error")
        return redirect(url_for("partner_register_page", ref=sponsor_code))

    matched_rp = next(
        (
            rp for rp in referral_packages
            if rp["id"] == completed_compulsory_trip
            or rp["title"] == completed_compulsory_trip
            or completed_compulsory_trip.startswith(f"{rp['title']} —")
        ),
        None,
    ) if completed_compulsory_trip else None

    rzp_partner_order_to_mark: tuple[str, str] | None = None
    if completed_compulsory_trip or referral_packages:
        if not matched_rp and referral_packages:
            flash("Select a valid compulsory TravelEasy Referral Program package and complete Razorpay payment.", "error")
            return redirect(url_for("partner_register_page", ref=sponsor_code))
        expected_rp_paise = max(
            COMPULSORY_BOOKING_MIN_PAISE,
            int(matched_rp["price_paise"]) if matched_rp else COMPULSORY_BOOKING_MIN_PAISE,
        )
        rzp_passed, rzp_msg = _evaluate_razorpay_conditions(
            g.db,
            order_id=rzp_order_id,
            payment_id=rzp_payment_id,
            signature=rzp_signature,
            expected_paise=expected_rp_paise,
            payment_ok=True,
        )
        if not rzp_passed:
            flash(rzp_msg, "error")
            return redirect(url_for("partner_register_page", ref=sponsor_code))
        rzp_partner_order_to_mark = (rzp_order_id, rzp_payment_id)
        pay_mode_label = "Razorpay Checkout"
        pay_txn_ref = rzp_payment_id
        if matched_rp:
            trip_label = f"{matched_rp['title']} — {matched_rp['destination']} (₹{matched_rp['price_paise'] / 100:,.0f})"
        else:
            trip_label = completed_compulsory_trip
        compulsory_note = f"Compulsory Package Paid: {trip_label} | Paid via {pay_mode_label} · Ref: {pay_txn_ref}"
    else:
        pay_txn_ref = ""
        compulsory_note = None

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
                                      bank_name, bank_account_number, bank_ifsc, bank_account_holder, notes)
                   VALUES (?, ?, ?, ?, ?, ?, 'pending_approval', ?, 'pending', ?, ?, ?, ?, ?)""",
                (user_id, temp_code, depth, depth, parent_path, parent["id"] if parent else None, phone,
                 bank_name or None, bank_account_number or None, bank_ifsc or None, bank_account_holder or None, compulsory_note)
            )
            agent_id = cur_a.lastrowid
            if rzp_partner_order_to_mark:
                _mark_razorpay_order_consumed(
                    g.db,
                    rzp_partner_order_to_mark[0],
                    rzp_partner_order_to_mark[1],
                    f"PARTNER-{agent_id}",
                )
            audit(
                "Partner recruit application initiated",
                "agent",
                agent_id,
                None,
                {"completed_compulsory_trip": completed_compulsory_trip} if completed_compulsory_trip else None,
            )
            _notify_query_and_activity_emails(
                g.db,
                customer_email=email,
                customer_name=name,
                email_type="partner_application",
                title=f"Partner Application Received: {name}",
                summary_lines=[
                    f"Applicant Name: {name}",
                    f"Email: {email}",
                    f"Phone: {phone}",
                    f"Sponsor Referral Code: {sponsor_code}",
                    f"Compulsory Package: {completed_compulsory_trip or 'N/A'}",
                    f"Payment Reference: {pay_txn_ref or 'N/A'}",
                ],
            )

        # Redirect to login page with clear flash instructions
        bank_info = f" Bank Payout: {bank_name}." if bank_name else ""
        pay_msg = f" Payment confirmed (Ref: {pay_txn_ref})." if pay_txn_ref else ""
        flash(f"Application Submitted Successfully!{pay_msg} Partner application for {name} (Class: L{depth} Agent) is now in the Owner Review Queue (Pending Owner Approval).{bank_info} Once approved by the Platform Owner, your unique Referral Code (TE-L{depth}-XXXX) will be generated.", "success")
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
        _notify_query_and_activity_emails(
            g.db,
            customer_email=agent["email"],
            customer_name=agent["name"],
            email_type="partner_approved",
            title=f"Partner Approved: {agent['name']} ({new_code})",
            summary_lines=[
                f"Partner Name: {agent['name']}",
                f"Email: {agent['email']}",
                f"Status: APPROVED & ACTIVE",
                f"Assigned Referral Code: {new_code} (Level L{depth})",
            ],
        )

    flash(f"Partner {agent['name']} approved! Unique Level {depth} Referral Code {new_code} (Class: L{depth} Agent) generated. Partner can now log in using either their Referral Code ({new_code}) or Email.", "success")
    return redirect(url_for("dashboard", view=target_view))


@app.post("/admin/partners/<int:agent_id>/reject")
@permission_required("agent_manage")
def reject_partner(agent_id: int) -> Any:
    """Owner rejection of pending partner recruit."""
    agent = g.db.execute(
        """SELECT a.*, u.name, u.email FROM agents a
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
        _notify_query_and_activity_emails(
            g.db,
            customer_email=agent["email"],
            customer_name=agent["name"],
            email_type="partner_rejected",
            title=f"Partner Application Update: {agent['name']}",
            summary_lines=[
                f"Partner Name: {agent['name']}",
                f"Email: {agent['email']}",
                "Status: Not Approved",
            ],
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
    tour_type = request.args.get("tour_type", "").strip().lower()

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
    if tour_type == "treks":
        package_query += (
            " AND (LOWER(category) LIKE '%adventure%' OR LOWER(category) LIKE '%mountain%' "
            "OR LOWER(title) LIKE '%trek%' OR LOWER(title) LIKE '%himalaya%' "
            "OR LOWER(COALESCE(description,'')) LIKE '%trek%' OR LOWER(COALESCE(activities,'')) LIKE '%trek%')"
        )
    elif tour_type == "group":
        package_query += (
            " AND (id IN (SELECT DISTINCT package_id FROM package_departures WHERE status='open') "
            "OR LOWER(category) LIKE '%heritage%' OR LOWER(category) LIKE '%pilgrimage%' "
            "OR LOWER(category) LIKE '%international%')"
        )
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

    packages = g.db.execute(package_query + " ORDER BY COALESCE(is_featured, 0) DESC, id", package_args).fetchall()
    marquee_packages = g.db.execute(
        """SELECT *, capacity-reserved AS available FROM packages
           WHERE status='active' ORDER BY COALESCE(is_featured, 0) DESC, id"""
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
    active_banners = g.db.execute(
        "SELECT * FROM marketing_banners WHERE is_active=1 ORDER BY sort_order ASC, id DESC LIMIT 4"
    ).fetchall()
    active_announcements = g.db.execute(
        "SELECT * FROM announcements WHERE is_active=1 AND audience IN ('all', 'customer') ORDER BY id DESC LIMIT 3"
    ).fetchall()
    today_iso = date.today().isoformat()
    private_codes = {(c.get("code") or "").strip().upper() for c in get_generated_coupon_cards(g.db)}
    active_coupons = [
        c for c in g.db.execute(
            """SELECT * FROM coupons
               WHERE is_active=1 AND used_count < usage_limit
                 AND (valid_from IS NULL OR valid_from <= ?)
                 AND (valid_to IS NULL OR valid_to >= ?)
               ORDER BY id DESC LIMIT 12""",
            (today_iso, today_iso),
        ).fetchall()
        if (c["code"] or "").strip().upper() not in private_codes
    ][:4]
    package_departures_map: dict[int, list[dict[str, Any]]] = {}
    for dep_item in _get_bookable_departures(g.db):
        package_departures_map.setdefault(int(dep_item["package_id"]), []).append(dep_item)

    public_feedbacks: list[dict[str, Any]] = []
    try:
        fb_row = g.db.execute(
            "SELECT setting_value FROM app_settings WHERE setting_key='public_feedbacks'"
        ).fetchone()
        if fb_row and fb_row["setting_value"]:
            parsed_fb = json.loads(fb_row["setting_value"])
            if isinstance(parsed_fb, list):
                public_feedbacks = [item for item in parsed_fb if isinstance(item, dict)]
    except Exception:
        public_feedbacks = []

    return render_template(
        "public_home.html", packages=packages, reviews=reviews, review_count=review_count,
        public_feedbacks=public_feedbacks,
        destinations=destinations, origins=origins, categories=categories,
        selected_destination=destination, selected_origin=origin, selected_category=category,
        selected_region=region, selected_tour_type=tour_type, query_text=query_text,
        marquee_packages=marquee_packages, tourist_landmarks=tourist_landmarks,
        active_banners=active_banners, active_announcements=active_announcements,
        active_coupons=active_coupons,
        package_departures_map=package_departures_map,
    )


@app.post("/feedback")
def submit_public_feedback() -> Any:
    """Allow visitors to post Full Name and Feedback displayed live on the website (no DB alteration)."""
    if not _check_rate_limit("public_feedback", limit=15, window_sec=60):
        flash("Too many feedback submissions in a short time. Please try again in a minute.", "error")
        return redirect(url_for("public_home") + "#reviews")
    full_name = request.form.get("full_name", "").strip()[:80]
    feedback_text = request.form.get("feedback", "").strip()[:1000]
    if not full_name or len(feedback_text) < 3:
        flash("Please enter your Full Name and feedback before submitting.", "error")
        return redirect(url_for("public_home") + "#reviews")
    with immediate_tx(g.db):
        existing: list[dict[str, Any]] = []
        row = g.db.execute(
            "SELECT setting_value FROM app_settings WHERE setting_key='public_feedbacks'"
        ).fetchone()
        if row and row["setting_value"]:
            try:
                parsed = json.loads(row["setting_value"])
                if isinstance(parsed, list):
                    existing = [x for x in parsed if isinstance(x, dict)]
            except Exception:
                existing = []
        entry = {
            "id": secrets.token_hex(4),
            "name": full_name,
            "body": feedback_text,
            "created_at": date.today().isoformat(),
        }
        updated = [entry, *existing][:50]
        g.db.execute(
            """INSERT INTO app_settings(setting_key, setting_value, updated_at)
               VALUES('public_feedbacks', ?, datetime('now'))
               ON CONFLICT(setting_key) DO UPDATE SET
                 setting_value = excluded.setting_value,
                 updated_at = datetime('now')""",
            (json.dumps(updated, ensure_ascii=False),),
        )
        audit(f"Public visitor feedback posted by {full_name}", "feedback", entry["id"])
        _notify_query_and_activity_emails(
            g.db,
            customer_email=None,
            customer_name=full_name,
            email_type="website_feedback",
            title=f"New Website Feedback from {full_name}",
            summary_lines=[f"Full Name: {full_name}", f"Feedback: {feedback_text}"],
        )
    flash("Thank you! Your feedback has been posted on the website.", "success")
    return redirect(url_for("public_home") + "#reviews")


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
        _notify_query_and_activity_emails(
            g.db,
            customer_email=email,
            customer_name=name,
            email_type="contact_query",
            title=f"Query Received: {subject}",
            summary_lines=[
                f"Name: {name}",
                f"Email: {email}",
                f"Topic: {subject}",
                f"Message: {message}",
            ],
        )
    flash("Thanks for reaching out. Your query and email confirmation have been sent to our travel desk.", "success")
    destination = "#site-chat" if request.form.get("source") == "chat" else "#contact"
    return redirect(url_for("public_home") + destination)


@app.post("/custom-tour-request")
def submit_custom_tour_request() -> Any:
    """Public Customized Tour request capturing contact & interest details directly into CRM Leads."""
    if not _check_rate_limit("custom_tour", limit=10, window_sec=60):
        return render_template("error.html", code=429, title="Too Many Requests", message="Please wait a minute before sending another request."), 429

    name = request.form.get("name", "").strip()[:80]
    email = request.form.get("email", "").strip().lower()[:120]
    phone = request.form.get("phone", "").strip()[:30]
    alt_phone = request.form.get("alt_phone", "").strip()[:30]
    package_id = request.form.get("package_id", type=int)
    interested_in = request.form.get("interested_in", "").strip()[:100]
    preferred_destination = request.form.get("preferred_destination", "").strip()[:100]
    travel_dates = request.form.get("travel_dates", "").strip()[:60]
    travellers = request.form.get("travellers", type=int) or 2
    budget_raw = request.form.get("budget", "").strip()
    requirements = request.form.get("requirements", "").strip()[:450]

    local, separator, domain = email.partition("@")
    valid_email = (
        bool(separator) and bool(local) and "." in domain and not domain.startswith(".")
        and not domain.endswith(".") and not any(ch.isspace() for ch in email)
        and email.count("@") == 1
    )
    phone_digits = "".join(ch for ch in phone if ch.isdigit())

    if len(name) < 2 or not valid_email or len(phone_digits) < 7 or len(requirements) < 8:
        flash(
            "Please enter your name, valid email, contact number (at least 7 digits), and customized tour requirements (8+ characters).",
            "error",
        )
        return redirect(url_for("public_home") + "#custom-tour")

    try:
        budget_paise = money_to_paise(budget_raw) if budget_raw else 0
    except ValueError:
        budget_paise = 0

    if package_id:
        pkg_row = g.db.execute("SELECT id, title FROM packages WHERE id=? AND status='active'", (package_id,)).fetchone()
        if not pkg_row:
            package_id = None

    note_parts = []
    if interested_in:
        note_parts.append(f"Interested In: {interested_in}")
    if preferred_destination:
        note_parts.append(f"Destination: {preferred_destination}")
    if alt_phone:
        note_parts.append(f"Alt Contact: {alt_phone}")
    if travel_dates:
        note_parts.append(f"Dates: {travel_dates}")
    note_parts.append(f"Travellers: {max(1, min(200, travellers))}")
    note_parts.append(f"Requirements: {requirements}")
    combined_notes = " | ".join(note_parts)[:500]

    with immediate_tx(g.db):
        admin_row = g.db.execute(
            "SELECT id FROM users WHERE role='admin' AND is_active=1 ORDER BY id ASC LIMIT 1"
        ).fetchone()
        assigned_id = admin_row["id"] if admin_row else None
        cur = g.db.execute(
            """INSERT INTO crm_leads(name, email, phone, source, interested_package_id, assigned_to, budget_paise, notes)
               VALUES (?, ?, ?, 'Customized Tour', ?, ?, ?, ?)""",
            (name, email, phone, package_id, assigned_id, budget_paise, combined_notes),
        )
        if assigned_id:
            create_notification(
                g.db,
                f"New Customized Tour Request: {name}",
                f"Contact: {phone} · {interested_in or preferred_destination or 'Custom Trip'}",
                user_id=assigned_id,
                link_url="/dashboard?view=crm&crm_tab=customized_tours",
                kind="info",
            )
        audit(
            f"Customized Tour CRM request from {name}",
            "crm_lead",
            cur.lastrowid,
            None,
            {"source": "Customized Tour", "email": email, "phone": phone},
        )
        _notify_query_and_activity_emails(
            g.db,
            customer_email=email,
            customer_name=name,
            email_type="custom_tour_query",
            title=f"Customized Tour Query: {preferred_destination or interested_in or 'Custom Package'}",
            summary_lines=[
                f"Name: {name}",
                f"Email: {email}",
                f"Phone: {phone}",
                f"Interested In: {interested_in or 'Custom Package'}",
                f"Preferred Destination: {preferred_destination or 'Flexible'}",
                f"Travel Dates: {travel_dates or 'Flexible'}",
                f"Travellers: {travellers}",
                f"Requirements: {requirements}",
            ],
        )

    flash(
        "Thank you! Your Customized Tour request has been submitted to our CRM travel specialists. We will reach out shortly.",
        "success",
    )
    return redirect(url_for("public_home") + "#trips")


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
    inc_text, exc_text = _split_inclusions_exclusions(trip.get("inclusions"))
    trip["inclusions"] = inc_text or "Trip support from the travel desk"
    trip["exclusions"] = exc_text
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
    if g.db.execute(
        "SELECT 1 FROM bookings WHERE status='pending' AND hold_expires_at IS NOT NULL AND hold_expires_at < datetime('now') LIMIT 1"
    ).fetchone():
        with immediate_tx(g.db):
            release_expired_seat_holds(g.db)
    bookable_departures = _get_bookable_departures(g.db, package_id=package_id, include_unavailable=False)
    req_dep_id = request.args.get("departure_id", type=int)
    req_date = request.args.get("travel_date", "").strip()
    selected_dep: dict[str, Any] | None = None
    if req_dep_id:
        selected_dep = next((d for d in bookable_departures if d["id"] == req_dep_id), None)
    if not selected_dep and req_date:
        selected_dep = next((d for d in bookable_departures if d["departure_date"] == req_date), None)
    if not selected_dep and bookable_departures:
        selected_dep = bookable_departures[0]

    initial_dep_id = selected_dep["id"] if selected_dep else ""
    initial_travel_date = selected_dep["departure_date"] if selected_dep else ""
    initial_return_date = selected_dep["return_date"] if selected_dep else ""
    today_iso = date.today().isoformat()
    private_codes = {(c.get("code") or "").strip().upper() for c in get_generated_coupon_cards(g.db)}
    active_coupons = [
        c for c in g.db.execute(
            """SELECT code, discount_type, discount_value, max_discount_paise, min_booking_paise
               FROM coupons
               WHERE is_active=1 AND used_count < usage_limit
                 AND (valid_from IS NULL OR valid_from <= ?)
                 AND (valid_to IS NULL OR valid_to >= ?)
               ORDER BY id DESC LIMIT 12""",
            (today_iso, today_iso),
        ).fetchall()
        if (c["code"] or "").strip().upper() not in private_codes
    ][:5]
    review_stats = g.db.execute(
        """SELECT COALESCE(AVG(r.rating), 0) AS avg_rating, COUNT(r.id) AS review_count
           FROM reviews r JOIN bookings b ON b.id = r.booking_id
           WHERE b.package_id = ?""",
        (package_id,),
    ).fetchone()
    pkg_traveller_count = g.db.execute(
        "SELECT COUNT(*) FROM bookings WHERE package_id=? AND status IN ('confirmed','completed')",
        (package_id,),
    ).fetchone()[0]
    my_coupon_cards = []
    if g.user:
        uid_int = int(g.user["id"])
        my_coupon_cards = [
            c for c in get_generated_coupon_cards(g.db)
            if not c.get("redeemed") and (
                c.get("owner_user_id") == uid_int or c.get("generator_user_id") == uid_int
            )
        ]
    return render_template(
        "trip_details.html",
        package=trip,
        upcoming_schedule=bookable_departures,
        selected_departure=selected_dep,
        initial_departure_id=initial_dep_id,
        initial_travel_date=initial_travel_date,
        initial_return_date=initial_return_date,
        selected_travel_date=initial_travel_date,
        active_coupons=active_coupons,
        my_coupon_cards=my_coupon_cards,
        pkg_rating=float(review_stats["avg_rating"] or 0),
        pkg_review_count=int(review_stats["review_count"] or 0),
        pkg_traveller_count=int(pkg_traveller_count or 0),
    )


@app.route("/partner-program")
@app.route("/referral-program")
def referral_program() -> Any:
    referral_packages = get_referral_program_packages(g.db, active_only=True)
    return render_template("referral_program.html", referral_packages=referral_packages)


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


def _authorize_booking_doc_access(booking: sqlite3.Row) -> bool:
    token = request.args.get("token", "").strip()
    if verify_voucher_token(token, booking["reference"]):
        return True
    if g.user is not None:
        if g.user["role"] == "admin":
            return True
        if g.user["id"] == booking["customer_id"]:
            return True
        if g.user["role"] == "agent":
            ag = get_my_agent()
            if ag and ag["id"] == booking["agent_id"]:
                return True
    return False


_DEFAULT_BOOKING_EXCLUSIONS = [
    "Personal expenses such as beverages, mineral water, telephone calls, laundry, porterage, and tips.",
    "Shopping, optional activities, and other personal purchases.",
    "Any additional meals or services not specifically mentioned in the itinerary.",
    "Any sightseeing, activities, or transportation not mentioned under package inclusions.",
    "Travel insurance, visa fees (if applicable), and any service not specified in inclusions.",
]


def get_booking_payment_summary(db: sqlite3.Connection, booking_row: Any) -> dict[str, int]:
    """Compute paid_paise and balance_paise dynamically from payment_transactions (zero DB alteration)."""
    total_paise = max(0, int(booking_row["total_paise"] or 0))
    bid = int(booking_row["id"])
    captured_sum = int(
        db.execute(
            "SELECT COALESCE(SUM(amount_paise), 0) FROM payment_transactions WHERE booking_id=? AND status='captured'",
            (bid,),
        ).fetchone()[0]
        or 0
    )
    status_val = str(booking_row["status"] or "").lower()
    pay_status = str(booking_row["payment_status"] or "").lower()
    has_ref = bool(booking_row["payment_ref"])
    if captured_sum == 0 and status_val in ("confirmed", "completed") and (pay_status == "paid" or has_ref):
        paid_paise = total_paise
    else:
        paid_paise = min(total_paise, max(0, captured_sum))
    balance_paise = max(0, total_paise - paid_paise)
    return {
        "total_paise": total_paise,
        "paid_paise": paid_paise,
        "balance_paise": balance_paise,
    }


def _prepare_booking_doc_context(booking_row: sqlite3.Row) -> dict[str, Any]:
    booking_dict = dict(booking_row)
    pay_sum = get_booking_payment_summary(g.db, booking_row)
    booking_dict["paid_paise"] = pay_sum["paid_paise"]
    booking_dict["balance_paise"] = pay_sum["balance_paise"]
    inc_text, exc_text = _split_inclusions_exclusions(booking_dict.get("inclusions"))
    booking_dict["inclusions"] = inc_text
    booking_dict["exclusions"] = exc_text

    inclusions_list = [ln.strip() for ln in inc_text.splitlines() if ln.strip()]
    if not inclusions_list:
        inclusions_list = [
            "Private AC Vehicle & Airport/Station Transfers (as per selected option)",
            "Certified Regional Heritage Guide",
            "Daily Breakfast & Selected Dinners",
            "All Sightseeing Entry Tickets & Fast-Track Passes",
        ]

    exclusions_list = [ln.strip() for ln in exc_text.splitlines() if ln.strip()]
    if not exclusions_list:
        exclusions_list = list(_DEFAULT_BOOKING_EXCLUSIONS)

    itinerary_days: list[dict[str, str]] = []
    for idx, raw_line in enumerate((booking_dict.get("itinerary") or "").splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        if "—" in line:
            day_lbl, day_detail = line.split("—", 1)
        elif ":" in line and line.lower().startswith("day"):
            day_lbl, day_detail = line.split(":", 1)
        else:
            day_lbl, day_detail = f"Day {idx}", line
        itinerary_days.append({"day": day_lbl.strip(), "detail": day_detail.strip()})

    booking_dict["inclusions_list"] = inclusions_list
    booking_dict["exclusions_list"] = exclusions_list
    booking_dict["itinerary_days"] = itinerary_days
    _attach_booking_doc_fields(g.db, booking_dict)
    return booking_dict


@app.get("/bookings/<string:reference>/voucher")
def booking_voucher(reference: str) -> Any:
    booking = g.db.execute(
        """SELECT b.*, p.title, p.destination, p.duration, p.category, p.image_file, p.price_paise,
                  d.stay_type, d.meal_plan, d.transport, d.inclusions, d.itinerary,
                  u.name AS customer_name, u.email AS customer_email, u.phone AS customer_phone,
                  a.code AS agent_code, au.name AS agent_name
           FROM bookings b
           JOIN packages p ON p.id=b.package_id
           LEFT JOIN package_details d ON d.package_id=p.id
           JOIN users u ON u.id=b.customer_id
           LEFT JOIN agents a ON a.id=b.agent_id
           LEFT JOIN users au ON au.id=a.user_id
           WHERE b.reference=?""",
        (reference,),
    ).fetchone()
    if booking is None:
        abort(404)
    if not _authorize_booking_doc_access(booking):
        abort(403)
    booking_ctx = _prepare_booking_doc_context(booking)
    return render_template(
        "booking_voucher.html",
        booking=booking_ctx,
        inclusions_list=booking_ctx["inclusions_list"],
        exclusions_list=booking_ctx["exclusions_list"],
        itinerary_days=booking_ctx["itinerary_days"],
    )


@app.get("/bookings/<string:reference>/invoice/view")
def booking_invoice_view(reference: str) -> Any:
    """Clean text-type structured printable invoice view."""
    booking = g.db.execute(
        """SELECT b.*, p.title, p.destination, p.duration, p.category, p.image_file, p.price_paise,
                  d.stay_type, d.meal_plan, d.transport, d.inclusions, d.itinerary,
                  u.name AS customer_name, u.email AS customer_email, u.phone AS customer_phone,
                  a.code AS agent_code, au.name AS agent_name
           FROM bookings b
           JOIN packages p ON p.id=b.package_id
           LEFT JOIN package_details d ON d.package_id=p.id
           JOIN users u ON u.id=b.customer_id
           LEFT JOIN agents a ON a.id=b.agent_id
           LEFT JOIN users au ON au.id=a.user_id
           WHERE b.reference=?""",
        (reference,),
    ).fetchone()
    if booking is None:
        abort(404)
    if not _authorize_booking_doc_access(booking):
        abort(403)
    booking_ctx = _prepare_booking_doc_context(booking)
    return render_template("booking_invoice.html", booking=booking_ctx)


@app.get("/bookings/<string:reference>/invoice")
def booking_invoice_pdf(reference: str) -> Response:
    """Instant official PDF invoice download (accessible permanently even for >90 day records)."""
    booking = g.db.execute(
        """SELECT b.*, p.title, p.destination, p.duration, p.category, p.image_file, p.price_paise,
                  d.stay_type, d.meal_plan, d.transport, d.inclusions, d.itinerary,
                  u.name AS customer_name, u.email AS customer_email, u.phone AS customer_phone,
                  a.code AS agent_code, au.name AS agent_name
           FROM bookings b
           JOIN packages p ON p.id=b.package_id
           LEFT JOIN package_details d ON d.package_id=p.id
           JOIN users u ON u.id=b.customer_id
           LEFT JOIN agents a ON a.id=b.agent_id
           LEFT JOIN users au ON au.id=a.user_id
           WHERE b.reference=?""",
        (reference,),
    ).fetchone()
    if booking is None:
        abort(404)
    if not _authorize_booking_doc_access(booking):
        abort(403)
    booking_dict = _prepare_booking_doc_context(booking)
    pdf_bytes = admin_reports.build_booking_invoice_pdf(booking_dict)
    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="TravelEasy_Invoice_{booking["reference"]}.pdf"'},
    )


@app.get("/admin/emails/<int:email_id>/attachment")
@permission_required("emails")
def download_email_attachment(email_id: int) -> Response:
    em = g.db.execute("SELECT * FROM sent_emails WHERE id=?", (email_id,)).fetchone()
    if not em or not em["booking_ref"]:
        abort(404)
    return redirect(url_for("booking_invoice_pdf", reference=em["booking_ref"]))


@app.get("/api/bookings/<int:booking_id>/refund-policy")
@login_required
def api_booking_refund_policy(booking_id: int) -> Any:
    booking = g.db.execute(
        """SELECT b.*, p.title, p.destination
           FROM bookings b JOIN packages p ON p.id = b.package_id
           WHERE b.id=?""",
        (booking_id,),
    ).fetchone()
    if not booking:
        abort(404)
    if g.user["role"] == "customer":
        if booking["customer_id"] != g.user["id"]:
            abort(403)
    elif g.user["role"] == "agent":
        ag = get_my_agent()
        if not ag or booking["agent_id"] != ag["id"]:
            abort(403)
    elif g.user["role"] != "admin":
        abort(403)

    policy = calculate_refund_policy(booking)
    policy["booking_id"] = booking["id"]
    policy["reference"] = booking["reference"]
    policy["title"] = booking["title"]
    policy["destination"] = booking["destination"]
    policy["travel_date"] = booking["travel_date"]
    policy["status"] = booking["status"]
    return jsonify(policy)


@app.get("/api/bookings/statuses")
@login_required
def api_booking_statuses() -> Any:
    """Real-time booking status & 3-day Pay Later hold expiration sync across traveler, agent, and admin portals."""
    if g.db.execute(
        "SELECT 1 FROM bookings WHERE status='pending' AND hold_expires_at IS NOT NULL AND hold_expires_at < datetime('now') LIMIT 1"
    ).fetchone():
        with immediate_tx(g.db):
            release_expired_seat_holds(g.db)

    role = g.user["role"]
    if role == "customer":
        rows = g.db.execute(
            """SELECT id, reference, status, payment_ref, payment_method, hold_expires_at, cancel_reason
               FROM bookings WHERE customer_id=? ORDER BY created_at DESC LIMIT 200""",
            (g.user["id"],),
        ).fetchall()
    elif role == "agent":
        ag = get_my_agent()
        rows = (
            g.db.execute(
                """SELECT id, reference, status, payment_ref, payment_method, hold_expires_at, cancel_reason
                   FROM bookings WHERE agent_id=? ORDER BY created_at DESC LIMIT 200""",
                (ag["id"],),
            ).fetchall()
            if ag
            else []
        )
    else:
        cutoff_90d = (date.today() - timedelta(days=BOOKING_ACTIVE_WINDOW_DAYS)).isoformat()
        rows = g.db.execute(
            """SELECT id, reference, status, payment_ref, payment_method, hold_expires_at, cancel_reason
               FROM bookings WHERE date(created_at) >= ? ORDER BY created_at DESC LIMIT 200""",
            (cutoff_90d,),
        ).fetchall()

    return jsonify({
        "synced_at": datetime.now().strftime("%I:%M:%S %p"),
        "server_utc": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
        "bookings": [dict(r) for r in rows],
    })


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
    "crm": "crm",
    "suppliers": "suppliers",
    "marketing": "marketing",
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

    cutoff_90d_date = (date.today() - timedelta(days=BOOKING_ACTIVE_WINDOW_DAYS)).isoformat()
    cutoff_5m_date = admin_reports.subtract_months(date.today(), 5).isoformat()
    show_archived_90d = request.args.get("show_archived", "0").strip() == "1"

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
    archived_90d_count = 0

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
        archived_90d_count = g.db.execute(
            "SELECT COUNT(*) FROM bookings WHERE date(created_at) < ?",
            (cutoff_90d_date,),
        ).fetchone()[0]
        where_parts = list(date_clauses)
        b_params: list[Any] = list(date_params)
        # Enforce 90-day visibility rule on Admin 'View Booking' active table view:
        # Records older than 90 days transition to invisible on the active table while remaining accessible for invoice downloads.
        if show_archived_90d:
            where_parts.append("date(b.created_at) < ?")
            b_params.append(cutoff_90d_date)
        else:
            where_parts.append("date(b.created_at) >= ?")
            b_params.append(cutoff_90d_date)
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

    booking_payment_map: dict[int, dict[str, int]] = {}
    for b_row in bookings:
        booking_payment_map[int(b_row["id"])] = get_booking_payment_summary(g.db, b_row)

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
        """SELECT p.*, p.capacity - p.reserved AS available,
                  d.stay_type, d.meal_plan, d.transport, d.inclusions, d.itinerary
           FROM packages p
           LEFT JOIN package_details d ON d.package_id = p.id
           ORDER BY p.id"""
    ).fetchall() if role == "admin" else packages
    package_edit_map: dict[str, dict[str, Any]] = {}
    if role == "admin":
        for ap in all_packages:
            ap_inc, ap_exc = _split_inclusions_exclusions(ap["inclusions"])
            package_edit_map[str(ap["id"])] = {
                "id": ap["id"],
                "title": ap["title"] or "",
                "destination": ap["destination"] or "",
                "category": ap["category"] or "Heritage & Wonders",
                "duration": ap["duration"] or "",
                "price": f"{(ap['price_paise'] or 0) / 100:.2f}",
                "capacity": ap["capacity"] or 1,
                "reserved": ap["reserved"] or 0,
                "image_file": ap["image_file"] or "place-tajmahal.jpg",
                "official_url": ap["official_url"] or "",
                "activities": ap["activities"] or "",
                "description": ap["description"] or "",
                "stay_type": ap["stay_type"] or "",
                "meal_plan": ap["meal_plan"] or "",
                "transport": ap["transport"] or "",
                "inclusions": ap_inc,
                "exclusions": ap_exc,
                "itinerary": ap["itinerary"] or "",
            }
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
                  a.bank_name, a.bank_account_number, a.bank_ifsc, a.bank_account_holder, a.notes,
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
                  COALESCE(a.kyc_status, 'verified') AS kyc_status, a.kyc_notes, a.notes,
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
    booking_passengers: list[sqlite3.Row] = []
    booking_payment_transactions: list[sqlite3.Row] = []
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
        booking_passengers = g.db.execute(
            "SELECT * FROM booking_passengers WHERE booking_id=? ORDER BY id ASC",
            (booking_detail["id"],),
        ).fetchall()
        booking_payment_transactions = g.db.execute(
            "SELECT * FROM payment_transactions WHERE booking_id=? ORDER BY id DESC",
            (booking_detail["id"],),
        ).fetchall()
        booking_payment_map[int(booking_detail["id"])] = get_booking_payment_summary(g.db, booking_detail)

    departure_manifest = None
    manifest_bookings: list[sqlite3.Row] = []
    manifest_passengers: dict[int, list[sqlite3.Row]] = {}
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
        for mb in manifest_bookings:
            manifest_passengers[mb["id"]] = g.db.execute(
                "SELECT * FROM booking_passengers WHERE booking_id=? ORDER BY id ASC",
                (mb["id"],),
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
    last_invoice_ref = session.pop("last_invoice_ref", None)

    commission_dashboard: dict[str, Any] = {}
    if role == "admin" and view == "commissions":
        comm_where, comm_params = admin_reports._date_where("le.created_at", start_iso, end_iso)
        comm_sql_w = f" AND {comm_where}" if comm_where else ""
        agg_comm = g.db.execute(
            f"""SELECT
                    COALESCE(SUM(CASE WHEN le.entry_type IN ('booking_agent_cut','cascade_override') THEN le.credit_paise ELSE 0 END), 0) AS gross_agent_comm_paise,
                    COALESCE(SUM(CASE WHEN le.entry_type IN ('reversal_booking_agent_cut','reversal_cascade_override') THEN le.debit_paise ELSE 0 END), 0) AS clawed_back_agent_paise,
                    COALESCE(SUM(CASE WHEN le.entry_type = 'booking_agent_cut' THEN le.credit_paise ELSE 0 END), 0) AS gross_direct_paise,
                    COALESCE(SUM(CASE WHEN le.entry_type = 'cascade_override' THEN le.credit_paise ELSE 0 END), 0) AS gross_override_paise,
                    COALESCE(SUM(CASE WHEN le.entry_type = 'owner_cut' THEN le.credit_paise ELSE 0 END), 0) AS gross_owner_paise,
                    COALESCE(SUM(CASE WHEN le.entry_type = 'reversal_owner_cut' THEN le.debit_paise ELSE 0 END), 0) AS clawed_back_owner_paise
                FROM ledger_entries le
                WHERE 1=1{comm_sql_w}""",
            comm_params,
        ).fetchone()

        b_comm_where, b_comm_params = admin_reports._date_where("b.created_at", start_iso, end_iso)
        b_comm_sql_w = f" WHERE {b_comm_where}" if b_comm_where else ""
        booking_commissions = g.db.execute(
            f"""SELECT b.id, b.reference, b.created_at, b.travel_date, b.total_paise, b.status,
                       p.title AS package_title,
                       COALESCE(a.code, 'DIRECT') AS agent_code,
                       COALESCE(au.name, 'Direct Website') AS agent_name,
                       a.depth AS agent_depth,
                       COALESCE((
                           SELECT SUM(le.credit_paise) FROM ledger_entries le
                           JOIN ledger_transactions lt ON lt.id = le.transaction_id
                           WHERE lt.booking_id = b.id AND le.entry_type = 'booking_agent_cut'
                       ), 0) AS direct_comm_paise,
                       COALESCE((
                           SELECT SUM(le.credit_paise) FROM ledger_entries le
                           JOIN ledger_transactions lt ON lt.id = le.transaction_id
                           WHERE lt.booking_id = b.id AND le.entry_type = 'cascade_override'
                       ), 0) AS override_comm_paise,
                       COALESCE((
                           SELECT SUM(le.debit_paise) FROM ledger_entries le
                           JOIN ledger_transactions lt ON lt.id = le.transaction_id
                           WHERE lt.booking_id = b.id AND le.entry_type IN ('reversal_booking_agent_cut','reversal_cascade_override')
                       ), 0) AS clawed_back_paise,
                       COALESCE((
                           SELECT SUM(le.credit_paise - le.debit_paise) FROM ledger_entries le
                           JOIN ledger_transactions lt ON lt.id = le.transaction_id
                           WHERE lt.booking_id = b.id AND le.entry_type IN ('owner_cut','reversal_owner_cut')
                       ), 0) AS net_owner_paise
                FROM bookings b
                JOIN packages p ON p.id = b.package_id
                LEFT JOIN agents a ON a.id = b.agent_id
                LEFT JOIN users au ON au.id = a.user_id
                {b_comm_sql_w}
                ORDER BY b.created_at DESC, b.id DESC
                LIMIT 100""",
            b_comm_params,
        ).fetchall()

        agent_commission_summary = g.db.execute(
            """SELECT a.id, a.code, a.depth, a.status, u.name, u.email,
                      COALESCE((SELECT SUM(wt.amount_paise) FROM wallet_transactions wt WHERE wt.agent_id=a.id AND wt.kind IN ('commission','override')), 0) AS gross_earned_paise,
                      COALESCE((SELECT ABS(SUM(wt.amount_paise)) FROM wallet_transactions wt WHERE wt.agent_id=a.id AND wt.kind='reversal'), 0) AS clawed_back_paise,
                      COALESCE((SELECT SUM(w.amount_paise) FROM withdrawals w WHERE w.agent_id=a.id AND w.status='completed'), 0) AS withdrawn_paise,
                      COALESCE((SELECT SUM(wt.amount_paise) FROM wallet_transactions wt WHERE wt.agent_id=a.id), 0) AS wallet_balance_paise
               FROM agents a
               JOIN users u ON u.id = a.user_id
               ORDER BY gross_earned_paise DESC, a.depth ASC, a.code ASC"""
        ).fetchall()

        gross_ag = int(agg_comm["gross_agent_comm_paise"])
        claw_ag = int(agg_comm["clawed_back_agent_paise"])
        gross_own = int(agg_comm["gross_owner_paise"])
        claw_own = int(agg_comm["clawed_back_owner_paise"])
        commission_dashboard = {
            "gross_agent_comm_paise": gross_ag,
            "clawed_back_agent_paise": claw_ag,
            "net_agent_comm_paise": gross_ag - claw_ag,
            "gross_direct_paise": int(agg_comm["gross_direct_paise"]),
            "gross_override_paise": int(agg_comm["gross_override_paise"]),
            "gross_owner_paise": gross_own,
            "clawed_back_owner_paise": claw_own,
            "net_owner_paise": gross_own - claw_own,
            "booking_commissions": booking_commissions,
            "agent_commission_summary": agent_commission_summary,
        }

    # Phase 5: Wallet Adjustments, Operating Expenses, CRM, Suppliers, Marketing, Analytics & Notifications
    wallet_adjustments_list: list[sqlite3.Row] = []
    if role == "admin" and view == "wallet":
        wallet_adjustments_list = g.db.execute(
            """SELECT wa.*, a.code AS agent_code, u.name AS agent_name, au.name AS approver_name
               FROM wallet_adjustments wa
               JOIN agents a ON a.id = wa.agent_id
               JOIN users u ON u.id = a.user_id
               LEFT JOIN users au ON au.id = wa.approved_by
               ORDER BY wa.id DESC LIMIT 40"""
        ).fetchall()

    operating_expenses_list: list[sqlite3.Row] = []
    if role == "admin" and view == "finance":
        operating_expenses_list = g.db.execute(
            """SELECT oe.*, u.name AS created_by_name
               FROM operating_expenses oe
               LEFT JOIN users u ON u.id = oe.created_by
               ORDER BY oe.expense_date DESC, oe.id DESC LIMIT 50"""
        ).fetchall()

    crm_tab = request.args.get("crm_tab", "enquiry").strip().lower()
    if crm_tab not in (
        "enquiry", "walk_in_queries", "customized_tours", "supplier_quotation", "package_quotation", "group_quotation",
        "hotel_quotation", "flight_quotation", "car_rental_quotation",
        "id_proof", "inventory", "online_leads",
    ):
        crm_tab = "enquiry"
    crm_leads_list: list[sqlite3.Row] = []
    crm_followups_list: list[sqlite3.Row] = []
    crm_quotations_list: list[sqlite3.Row] = []
    crm_id_proofs_list: list[sqlite3.Row] = []
    crm_inventory_list: list[sqlite3.Row] = []
    crm_suppliers_list: list[sqlite3.Row] = []
    crm_online_inquiries: list[sqlite3.Row] = []
    crm_staff: list[sqlite3.Row] = []
    crm_summary: dict[str, Any] = {
        "total": 0, "open": 0, "quoted": 0, "won": 0, "conversion_pct": 0.0,
        "pipeline_paise": 0, "id_proofs_pending": 0, "inventory_blocks": 0,
        "online_leads": 0, "walk_in_queries": 0, "customized_tours": 0,
    }
    if role == "admin" and view == "crm":
        crm_stage = request.args.get("crm_stage", "").strip().lower()
        crm_q = request.args.get("crm_q", "").strip()
        cw = ["1=1"]
        cp: list[Any] = []
        if crm_stage in ("new", "contacted", "qualified", "quoted", "won", "lost"):
            cw.append("l.stage = ?")
            cp.append(crm_stage)
        if crm_tab == "online_leads":
            cw.append("l.source IN ('Website', 'Online Leads', 'WhatsApp', 'Contact Inquiry')")
        elif crm_tab == "walk_in_queries":
            cw.append("l.source IN ('Walk-In Office', 'Office Counter', 'Phone Call', 'Customer Query')")
        elif crm_tab == "customized_tours":
            cw.append("l.source = 'Customized Tour'")
        if crm_q:
            cw.append("(l.name LIKE ? OR COALESCE(l.email,'') LIKE ? OR COALESCE(l.phone,'') LIKE ? OR l.source LIKE ?)")
            lp = f"%{crm_q}%"
            cp.extend([lp, lp, lp, lp])
        crm_leads_list = g.db.execute(
            f"""SELECT l.*, p.title AS package_title, u.name AS assigned_name,
                       (SELECT COUNT(*) FROM crm_followups f WHERE f.lead_id=l.id) AS followup_count,
                       (SELECT COUNT(*) FROM crm_quotations q WHERE q.lead_id=l.id) AS quote_count
                FROM crm_leads l
                LEFT JOIN packages p ON p.id = l.interested_package_id
                LEFT JOIN users u ON u.id = l.assigned_to
                WHERE {' AND '.join(cw)}
                ORDER BY CASE l.stage WHEN 'new' THEN 0 WHEN 'contacted' THEN 1 WHEN 'qualified' THEN 2 WHEN 'quoted' THEN 3 WHEN 'won' THEN 4 ELSE 5 END, l.id DESC
                LIMIT 100""",
            cp,
        ).fetchall()
        crm_followups_list = g.db.execute(
            """SELECT f.*, l.name AS lead_name, u.name AS actor_name
               FROM crm_followups f
               JOIN crm_leads l ON l.id = f.lead_id
               LEFT JOIN users u ON u.id = f.actor_id
               ORDER BY f.id DESC LIMIT 40"""
        ).fetchall()
        crm_quotations_list = g.db.execute(
            """SELECT q.*, l.name AS lead_name, l.email AS lead_email, p.title AS package_title,
                      s.name AS supplier_name, u.name AS creator_name
               FROM crm_quotations q
               JOIN crm_leads l ON l.id = q.lead_id
               LEFT JOIN packages p ON p.id = q.package_id
               LEFT JOIN suppliers s ON s.id = q.supplier_id
               LEFT JOIN users u ON u.id = q.created_by
               ORDER BY q.id DESC LIMIT 100"""
        ).fetchall()
        crm_id_proofs_list = g.db.execute(
            """SELECT ip.*, l.name AS lead_name, vu.name AS verified_by_name
               FROM crm_id_proofs ip
               LEFT JOIN crm_leads l ON l.id = ip.lead_id
               LEFT JOIN users vu ON vu.id = ip.verified_by
               ORDER BY CASE ip.verification_status WHEN 'pending' THEN 0 WHEN 'verified' THEN 1 ELSE 2 END, ip.id DESC"""
        ).fetchall()
        crm_inventory_list = g.db.execute(
            """SELECT ib.*, s.name AS supplier_name, p.title AS package_title,
                      MAX(0, ib.total_units - ib.used_units) AS available_units
               FROM crm_inventory_blocks ib
               LEFT JOIN suppliers s ON s.id = ib.supplier_id
               LEFT JOIN packages p ON p.id = ib.package_id
               ORDER BY ib.id DESC"""
        ).fetchall()
        crm_suppliers_list = g.db.execute(
            "SELECT id, name, category FROM suppliers WHERE status='active' ORDER BY name"
        ).fetchall()
        crm_online_inquiries = g.db.execute(
            "SELECT * FROM contact_inquiries ORDER BY CASE status WHEN 'new' THEN 0 ELSE 1 END, id DESC LIMIT 30"
        ).fetchall()
        crm_staff = g.db.execute(
            "SELECT id, name, admin_role FROM users WHERE role='admin' AND is_active=1 ORDER BY name"
        ).fetchall()
        c_agg = g.db.execute(
            """SELECT COUNT(*) AS total,
                      COALESCE(SUM(CASE WHEN stage IN ('new','contacted','qualified','quoted') THEN 1 ELSE 0 END), 0) AS open_cnt,
                      COALESCE(SUM(CASE WHEN stage='quoted' THEN 1 ELSE 0 END), 0) AS quoted_cnt,
                      COALESCE(SUM(CASE WHEN stage='won' THEN 1 ELSE 0 END), 0) AS won_cnt,
                      COALESCE(SUM(CASE WHEN stage IN ('new','contacted','qualified','quoted') THEN budget_paise ELSE 0 END), 0) AS pipeline_paise,
                      COALESCE(SUM(CASE WHEN source IN ('Website', 'Online Leads', 'WhatsApp', 'Contact Inquiry') THEN 1 ELSE 0 END), 0) AS online_cnt,
                      COALESCE(SUM(CASE WHEN source IN ('Walk-In Office', 'Office Counter', 'Phone Call', 'Customer Query') THEN 1 ELSE 0 END), 0) AS walkin_cnt,
                      COALESCE(SUM(CASE WHEN source = 'Customized Tour' THEN 1 ELSE 0 END), 0) AS custom_cnt
               FROM crm_leads"""
        ).fetchone()
        tot_l = int(c_agg["total"])
        won_l = int(c_agg["won_cnt"])
        crm_summary = {
            "total": tot_l,
            "open": int(c_agg["open_cnt"]),
            "quoted": int(c_agg["quoted_cnt"]),
            "won": won_l,
            "conversion_pct": round((won_l / tot_l) * 100, 1) if tot_l else 0.0,
            "pipeline_paise": int(c_agg["pipeline_paise"]),
            "id_proofs_pending": sum(1 for r in crm_id_proofs_list if r["verification_status"] == "pending"),
            "inventory_blocks": len(crm_inventory_list),
            "online_leads": int(c_agg["online_cnt"]),
            "walk_in_queries": int(c_agg["walkin_cnt"]),
            "customized_tours": int(c_agg["custom_cnt"]),
        }

    suppliers_list: list[sqlite3.Row] = []
    supplier_agreements_list: list[sqlite3.Row] = []
    supplier_payments_list: list[sqlite3.Row] = []
    supplier_summary: dict[str, int] = {"total": 0, "active": 0, "agreements": 0, "paid_paise": 0}
    if role == "admin" and view == "suppliers":
        suppliers_list = g.db.execute(
            """SELECT s.*,
                      (SELECT COUNT(*) FROM supplier_agreements sa WHERE sa.supplier_id=s.id AND sa.status='active') AS active_agreements,
                      (SELECT COALESCE(SUM(sp.amount_paise), 0) FROM supplier_payments sp WHERE sp.supplier_id=s.id) AS total_paid_paise
               FROM suppliers s ORDER BY CASE s.status WHEN 'active' THEN 0 ELSE 1 END, s.name ASC"""
        ).fetchall()
        supplier_agreements_list = g.db.execute(
            """SELECT sa.*, s.name AS supplier_name, s.category AS supplier_category, p.title AS package_title
               FROM supplier_agreements sa
               JOIN suppliers s ON s.id = sa.supplier_id
               LEFT JOIN packages p ON p.id = sa.package_id
               ORDER BY sa.id DESC LIMIT 60"""
        ).fetchall()
        supplier_payments_list = g.db.execute(
            """SELECT sp.*, s.name AS supplier_name, b.reference AS booking_ref, u.name AS creator_name
               FROM supplier_payments sp
               JOIN suppliers s ON s.id = sp.supplier_id
               LEFT JOIN bookings b ON b.id = sp.booking_id
               LEFT JOIN users u ON u.id = sp.created_by
               ORDER BY sp.payment_date DESC, sp.id DESC LIMIT 60"""
        ).fetchall()
        supplier_summary = {
            "total": len(suppliers_list),
            "active": sum(1 for s in suppliers_list if s["status"] == "active"),
            "agreements": len(supplier_agreements_list),
            "paid_paise": sum(int(s["total_paid_paise"]) for s in suppliers_list),
        }

    marketing_banners_list: list[sqlite3.Row] = []
    coupons_list: list[sqlite3.Row] = []
    announcements_list: list[sqlite3.Row] = []
    all_generated_cards = get_generated_coupon_cards(g.db)
    private_card_codes = {(c.get("code") or "").strip().upper() for c in all_generated_cards}
    admin_coupon_cards = list(reversed(all_generated_cards)) if role == "admin" else []
    my_coupon_cards = (
        [
            c for c in reversed(all_generated_cards)
            if int(g.user["id"]) in (int(c.get("owner_user_id") or 0), int(c.get("generator_user_id") or 0))
        ]
        if role in ("customer", "agent")
        else []
    )
    if role == "admin" and view == "marketing":
        marketing_banners_list = g.db.execute(
            "SELECT * FROM marketing_banners ORDER BY is_active DESC, sort_order ASC, id DESC"
        ).fetchall()
        coupons_list = [
            c for c in g.db.execute("SELECT * FROM coupons ORDER BY is_active DESC, id DESC").fetchall()
            if (c["code"] or "").strip().upper() not in private_card_codes
        ]
        announcements_list = g.db.execute(
            """SELECT a.*, u.name AS creator_name
               FROM announcements a LEFT JOIN users u ON u.id = a.created_by
               ORDER BY a.is_active DESC, a.id DESC"""
        ).fetchall()

    analytics_forecast: dict[str, Any] = {"projected_months": [], "avg_booking_paise": 0, "category_demand": []}
    anomaly_flags: list[dict[str, Any]] = []
    if role == "admin" and view in ("analytics", "overview"):
        avg_row = g.db.execute(
            "SELECT COALESCE(AVG(total_paise), 0) AS avg_paise, COUNT(*) AS cnt FROM bookings WHERE status != 'cancelled'"
        ).fetchone()
        avg_b_paise = int(avg_row["avg_paise"] or 0)
        m_hist = g.db.execute(
            """SELECT strftime('%Y-%m', created_at) AS ym, COALESCE(SUM(total_paise), 0) AS rev_paise, COUNT(*) AS cnt
               FROM bookings WHERE status != 'cancelled'
               GROUP BY ym ORDER BY ym DESC LIMIT 6"""
        ).fetchall()
        m_vals = [int(r["rev_paise"]) for r in reversed(m_hist)]
        if m_vals:
            base_avg = sum(m_vals) // len(m_vals)
            slope = ((m_vals[-1] - m_vals[0]) // max(1, len(m_vals) - 1)) if len(m_vals) > 1 else 0
            today_d = date.today().replace(day=1)
            proj: list[dict[str, Any]] = []
            for step_m in (1, 2, 3):
                # Advance month safely
                y_m = today_d.year + (today_d.month - 1 + step_m) // 12
                m_m = (today_d.month - 1 + step_m) % 12 + 1
                est = max(0, base_avg + (slope * step_m) // 2)
                proj.append({"ym": f"{y_m:04d}-{m_m:02d}", "projected_paise": est})
        else:
            proj = []
        cat_demand = g.db.execute(
            """SELECT p.category, COUNT(b.id) AS bookings_count, COALESCE(SUM(b.travellers), 0) AS pax,
                      COALESCE(SUM(b.total_paise), 0) AS rev_paise
               FROM packages p
               LEFT JOIN bookings b ON b.package_id = p.id AND b.status != 'cancelled'
               GROUP BY p.category ORDER BY rev_paise DESC"""
        ).fetchall()
        analytics_forecast = {
            "projected_months": proj,
            "avg_booking_paise": avg_b_paise,
            "category_demand": [dict(r) for r in cat_demand],
        }
        # Detect unusual transaction flags
        hv_threshold = max(10000000, avg_b_paise * 2) if avg_b_paise else 10000000  # >= Rs 1L or 2x avg
        for hb in g.db.execute(
            """SELECT b.id, b.reference, b.total_paise, COALESCE(b.guest_name, u.name) AS customer_name, b.created_at
               FROM bookings b JOIN users u ON u.id=b.customer_id
               WHERE b.status!='cancelled' AND b.total_paise >= ?
               ORDER BY b.total_paise DESC LIMIT 5""",
            (hv_threshold,),
        ).fetchall():
            anomaly_flags.append({
                "severity": "info",
                "title": f"High-Value Booking {hb['reference']}",
                "detail": f"{hb['customer_name']} — ₹{hb['total_paise']/100:,.0f} (>= threshold)",
                "link_url": f"/dashboard?view=booking_detail&id={hb['id']}",
            })
        for neg_ag in g.db.execute(
            """SELECT a.id, a.code, u.name,
                      COALESCE((SELECT SUM(wt.amount_paise) FROM wallet_transactions wt WHERE wt.agent_id=a.id), 0) AS bal
               FROM agents a JOIN users u ON u.id=a.user_id
               GROUP BY a.id HAVING bal < 0 LIMIT 5"""
        ).fetchall():
            anomaly_flags.append({
                "severity": "danger",
                "title": f"Negative Partner Wallet ({neg_ag['code']})",
                "detail": f"{neg_ag['name']} balance is ₹{neg_ag['bal']/100:,.2f} (clawback shortfall)",
                "link_url": f"/dashboard?view=agent_detail&id={neg_ag['id']}",
            })
        for rep_c in g.db.execute(
            """SELECT u.id, u.name, u.email, COUNT(b.id) AS cancel_cnt
               FROM bookings b JOIN users u ON u.id=b.customer_id
               WHERE b.status='cancelled'
               GROUP BY u.id HAVING cancel_cnt >= 2 ORDER BY cancel_cnt DESC LIMIT 5"""
        ).fetchall():
            anomaly_flags.append({
                "severity": "warning",
                "title": f"Repeat Cancellations ({rep_c['name']})",
                "detail": f"{rep_c['cancel_cnt']} cancelled bookings on record",
                "link_url": f"/dashboard?view=customer_detail&id={rep_c['id']}",
            })
        for fp in g.db.execute(
            """SELECT pt.tx_ref, pt.amount_paise, b.id AS booking_id, b.reference
               FROM payment_transactions pt JOIN bookings b ON b.id=pt.booking_id
               WHERE pt.status='failed' ORDER BY pt.id DESC LIMIT 5"""
        ).fetchall():
            anomaly_flags.append({
                "severity": "warning",
                "title": f"Failed Payment ({fp['reference']})",
                "detail": f"Ref {fp['tx_ref']} — ₹{fp['amount_paise']/100:,.0f}",
                "link_url": f"/dashboard?view=booking_detail&id={fp['booking_id']}",
            })

    # In-app notifications & active announcements across roles
    notif_scopes = ("'admin','all'" if role == "admin" else f"'{role}','all'")
    recent_notifications = g.db.execute(
        f"""SELECT * FROM notifications
            WHERE user_id = ? OR (user_id IS NULL AND role_scope IN ({notif_scopes}))
            ORDER BY is_read ASC, id DESC LIMIT 12""",
        (g.user["id"],),
    ).fetchall()
    unread_notifications_count = g.db.execute(
        f"""SELECT COUNT(*) FROM notifications
            WHERE is_read = 0 AND (user_id = ? OR (user_id IS NULL AND role_scope IN ({notif_scopes})))""",
        (g.user["id"],),
    ).fetchone()[0]
    active_announcements = g.db.execute(
        "SELECT * FROM announcements WHERE is_active=1 AND audience IN ('all', ?) ORDER BY id DESC LIMIT 3",
        (role,),
    ).fetchall()

    smtp_config = _get_smtp_config(g.db) if role == "admin" else {}
    bookable_departures_by_pkg: dict[int, list[dict[str, Any]]] = {}
    for dep_item in _get_bookable_departures(g.db):
        bookable_departures_by_pkg.setdefault(int(dep_item["package_id"]), []).append(dep_item)

    pkg_section = request.args.get("pkg_section", "standard").strip().lower()
    if pkg_section not in ("standard", "referral"):
        pkg_section = "standard"
    referral_packages = get_referral_program_packages(g.db) if role in ("admin", "agent") else []
    referral_package_edit_map = {str(rp["id"]): rp for rp in referral_packages}

    crm_leads_map: dict[str, dict[str, Any]] = {}
    if role == "admin" and view == "crm":
        for ld in crm_leads_list:
            crm_leads_map[str(ld["id"])] = {
                "id": ld["id"],
                "name": ld["name"] or "",
                "email": ld["email"] or "",
                "phone": ld["phone"] or "",
                "source": ld["source"] or "",
                "interested_package_id": ld["interested_package_id"] or "",
                "budget": round((ld["budget_paise"] or 0) / 100, 2) if ld["budget_paise"] else 0,
                "notes": ld["notes"] or "",
                "package_title": ld["package_title"] or "",
            }

    pax_map = get_booking_pax_map(g.db)

    return render_template(
        "dashboard.html", view=view, period=period, period_label=period_label,
        start_date=start_iso or start_date_arg, end_date=end_iso or end_date_arg,
        date_presets=admin_reports.DATE_PRESETS, report_catalog=admin_reports.REPORT_CATALOG,
        packages=packages, all_packages=all_packages, package_edit_map=package_edit_map,
        pkg_section=pkg_section, referral_packages=referral_packages, referral_package_edit_map=referral_package_edit_map,
        crm_leads_map=crm_leads_map,
        admin_coupon_cards=admin_coupon_cards, my_coupon_cards=my_coupon_cards,
        pax_map=pax_map,
        bookings=bookings, stats=stats,
        bookings_total_count=bookings_total_count, bookings_page=page, bookings_total_pages=bookings_total_pages,
        bq=bq, b_pkg=b_pkg, b_dep=b_dep, b_status=b_status, b_pay=b_pay,
        cutoff_90d_date=cutoff_90d_date, show_archived_90d=show_archived_90d, archived_90d_count=archived_90d_count,
        last_invoice_ref=last_invoice_ref,
        commission_dashboard=commission_dashboard,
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
        departures=departures, bookable_departures_by_pkg=bookable_departures_by_pkg,
        global_commission_rule=global_commission_rule,
        package_commission_rules=package_commission_rules,
        admin_users=admin_users, roles_permissions_list=roles_permissions_list,
        booking_detail=booking_detail, booking_ledger_lines=booking_ledger_lines,
        booking_refunds=booking_refunds, booking_emails=booking_emails, booking_audit_trail=booking_audit_trail,
        booking_passengers=booking_passengers, booking_payment_transactions=booking_payment_transactions,
        booking_payment_map=booking_payment_map,
        departure_manifest=departure_manifest, manifest_bookings=manifest_bookings,
        manifest_passengers=manifest_passengers,
        agent_detail=agent_detail, agent_detail_downline=agent_detail_downline,
        agent_detail_bookings=agent_detail_bookings, agent_detail_commissions=agent_detail_commissions,
        agent_detail_wallet_tx=agent_detail_wallet_tx, agent_detail_withdrawals=agent_detail_withdrawals,
        wallet_adjustments_list=wallet_adjustments_list,
        customers_list=customers_list, customers_total_count=customers_total_count,
        customers_total_pages=customers_total_pages, customers_page=page, cust_q=cust_q,
        customer_detail=customer_detail, customer_bookings=customer_bookings,
        customer_refunds=customer_refunds, customer_inquiries=customer_inquiries,
        finance_summary=finance_summary, finance_entries=finance_entries, refunds_list=refunds_list,
        operating_expenses_list=operating_expenses_list,
        finance_periodic_summaries=finance_periodic_summaries,
        crm_tab=crm_tab, crm_leads_list=crm_leads_list, crm_followups_list=crm_followups_list,
        crm_quotations_list=crm_quotations_list, crm_id_proofs_list=crm_id_proofs_list,
        crm_inventory_list=crm_inventory_list, crm_suppliers_list=crm_suppliers_list,
        crm_online_inquiries=crm_online_inquiries, crm_staff=crm_staff, crm_summary=crm_summary,
        smtp_config=smtp_config,
        suppliers_list=suppliers_list, supplier_agreements_list=supplier_agreements_list,
        supplier_payments_list=supplier_payments_list, supplier_summary=supplier_summary,
        marketing_banners_list=marketing_banners_list, coupons_list=coupons_list,
        announcements_list=announcements_list,
        analytics_forecast=analytics_forecast, anomaly_flags=anomaly_flags,
        recent_notifications=recent_notifications, unread_notifications_count=unread_notifications_count,
        active_announcements=active_announcements,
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
    """Reconcile expired seat holds and return live database operational counts in real time."""
    released_expired = 0
    if g.db.execute(
        "SELECT 1 FROM bookings WHERE status='pending' AND hold_expires_at IS NOT NULL AND hold_expires_at < datetime('now') LIMIT 1"
    ).fetchone():
        with immediate_tx(g.db):
            released_expired = release_expired_seat_holds(g.db)
    active_bookings = g.db.execute("SELECT COUNT(*) FROM bookings WHERE status IN ('confirmed','completed')").fetchone()[0]
    pending_holds = g.db.execute("SELECT COUNT(*) FROM bookings WHERE status='pending'").fetchone()[0]
    open_inquiries = g.db.execute("SELECT COUNT(*) FROM contact_inquiries WHERE status='open'").fetchone()[0]
    now_str = datetime.now().strftime("%I:%M:%S %p")
    if request.is_json or request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return jsonify({
            "status": "success",
            "message": "Database synchronized with live operational ledger.",
            "synced_at": now_str,
            "released_expired": int(released_expired),
            "active_bookings": int(active_bookings),
            "pending_holds": int(pending_holds),
            "open_inquiries": int(open_inquiries),
        })
    flash(f"Database synchronized at {now_str}. Active: {active_bookings}, Pending holds: {pending_holds}, Expired released: {released_expired}.", "success")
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
        ("booking_passengers", "SELECT * FROM booking_passengers ORDER BY id"),
        ("payment_transactions", "SELECT * FROM payment_transactions ORDER BY id"),
        ("wallet_adjustments", "SELECT * FROM wallet_adjustments ORDER BY id"),
        ("suppliers", "SELECT * FROM suppliers ORDER BY id"),
        ("supplier_agreements", "SELECT * FROM supplier_agreements ORDER BY id"),
        ("supplier_payments", "SELECT * FROM supplier_payments ORDER BY id"),
        ("crm_leads", "SELECT * FROM crm_leads ORDER BY id"),
        ("crm_followups", "SELECT * FROM crm_followups ORDER BY id"),
        ("crm_quotations", "SELECT * FROM crm_quotations ORDER BY id"),
        ("marketing_banners", "SELECT * FROM marketing_banners ORDER BY id"),
        ("coupons", "SELECT * FROM coupons ORDER BY id"),
        ("announcements", "SELECT * FROM announcements ORDER BY id"),
        ("notifications", "SELECT * FROM notifications ORDER BY id"),
        ("operating_expenses", "SELECT * FROM operating_expenses ORDER BY id"),
        ("crm_id_proofs", "SELECT * FROM crm_id_proofs ORDER BY id"),
        ("crm_inventory_blocks", "SELECT * FROM crm_inventory_blocks ORDER BY id"),
        ("app_settings", "SELECT setting_key, CASE WHEN setting_key='smtp_password' THEN '***' ELSE setting_value END AS setting_value, updated_at FROM app_settings ORDER BY setting_key"),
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
    departure_id_input = request.form.get("departure_id", type=int)
    travel_date = request.form.get("travel_date", "").strip()
    return_date = request.form.get("return_date", "").strip()
    travellers = request.form.get("travellers", type=int)
    adults_raw = request.form.get("adults", type=int)
    children_2_12 = max(0, min(19, request.form.get("children_2_12", type=int) or 0))
    infants_0_2 = max(0, min(20, request.form.get("infants_0_2", type=int) or 0))
    if adults_raw is not None:
        if adults_raw < 1:
            flash("At least 1 adult (12+ yrs) is required per booking.", "error")
            return redirect(return_to)
        adults = adults_raw
        travellers = adults + children_2_12
    else:
        adults = travellers or 1
    referral = request.form.get("agent_code", "").strip().upper()
    payment_method_input = request.form.get("payment_method", "upi").strip().lower()
    upi_id = request.form.get("upi_id", "").strip()
    card_number = request.form.get("card_number", "").strip()
    bank_name = request.form.get("bank_name", "").strip()
    guest_name = request.form.get("guest_name", "").strip()
    guest_email = request.form.get("guest_email", "").strip().lower()
    guest_phone = request.form.get("guest_phone", "").strip()
    transport_mode = request.form.get("transport_mode", "Private AC Sedan / SUV").strip()
    coupon_code_input = request.form.get("coupon_code", "").strip().upper()[:40]
    idempotency_key = request.form.get("idempotency_key", "").strip()[:80] or None

    if not package_id or not travellers or not 1 <= travellers <= 20 or (not travel_date and not departure_id_input):
        flash("Choose an Admin-published departure date and keep paying travellers (Adults + Children 2–12) between 1 and 20 (Infants 0–2 yrs travel free).", "error")
        return redirect(return_to)
    if travel_date:
        try:
            trip_date = date.fromisoformat(travel_date)
            if trip_date < date.today():
                raise ValueError
        except ValueError:
            flash("Choose a valid upcoming departure date.", "error")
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
                client_user = g.db.execute(
                    "SELECT id, role FROM users WHERE LOWER(email)=LOWER(?) AND role='customer'",
                    (client_email,),
                ).fetchone()
                if not client_user:
                    cur = g.db.execute(
                        "INSERT INTO users(name,email,password_hash,role) VALUES(?,?,?,'customer')",
                        (client_name, client_email, generate_password_hash(secrets.token_urlsafe(24))),
                    )
                    customer_id = cur.lastrowid
                else:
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

            # Single Source of Truth: validate against Admin-configured package_departures ONLY
            if departure_id_input:
                departure = g.db.execute(
                    "SELECT * FROM package_departures WHERE id=? AND package_id=?",
                    (departure_id_input, package_id),
                ).fetchone()
                if not departure:
                    raise ValueError("Selected departure slot does not belong to this package.")
                if travel_date and travel_date != departure["departure_date"]:
                    raise ValueError("Selected travel date does not match the chosen departure slot.")
                travel_date = departure["departure_date"]
            else:
                departure = g.db.execute(
                    "SELECT * FROM package_departures WHERE package_id=? AND departure_date=?",
                    (package_id, travel_date),
                ).fetchone()
                if not departure:
                    raise ValueError(
                        f"Departure date {travel_date} is not published by Admin for this tour package. Please choose an available scheduled departure."
                    )

            if date.fromisoformat(departure["departure_date"]) < date.today():
                raise ValueError(f"Departure date {departure['departure_date']} has already passed.")
            if departure["status"] != "open":
                raise ValueError(f"Departure on {departure['departure_date']} is currently {departure['status']} and unavailable.")
            avail_dep = departure["capacity"] - (departure["confirmed_seats"] + departure["pending_seats"])
            if avail_dep < travellers:
                raise ValueError(f"Only {max(0, avail_dep)} seat(s) left for departure {departure['departure_date']}.")

            return_date = departure["return_date"] or compute_return_date(departure["departure_date"], package["duration"])

            recent_dup = g.db.execute(
                """SELECT reference FROM bookings
                   WHERE customer_id=? AND package_id=? AND travel_date=? AND travellers=? AND status!='cancelled'
                         AND created_at >= datetime('now', '-20 seconds')
                   LIMIT 1""",
                (customer_id, package_id, travel_date, travellers),
            ).fetchone()
            if recent_dup:
                raise ValueError(f"Booking {recent_dup['reference']} was just created. Check your Bookings tab before trying again.")

            reference = f"TE-{secrets.token_hex(4).upper()}"
            transport_delta = 0
            transport_mode = "Package Standard"

            if payment_method_input != "razorpay":
                raise ValueError(
                    "Compulsory payment via Razorpay Standard Checkout (minimum ₹11,999, valid within 5 minutes) is required to confirm your booking."
                )

            subtotal_amount = max(COMPULSORY_BOOKING_MIN_PAISE, (package["price_paise"] + transport_delta) * travellers)
            allowed_uid_set = {int(customer_id), int(g.user["id"])} if g.user else {int(customer_id)}
            coupon_row, discount_paise, coupon_err = _validate_and_compute_coupon(
                g.db,
                coupon_code_input,
                subtotal_amount,
                allowed_user_ids=allowed_uid_set,
                is_admin=(g.user["role"] == "admin"),
            )
            if coupon_err:
                raise ValueError(coupon_err)
            applied_coupon = coupon_row["code"] if coupon_row else None
            total_amount = max(50000, subtotal_amount - discount_paise) if coupon_row else max(COMPULSORY_BOOKING_MIN_PAISE, subtotal_amount)
            invoice_number = f"INV-{reference}"

            min_initial_paise = min(total_amount, 50000 if coupon_row else COMPULSORY_BOOKING_MIN_PAISE)
            raw_initial_rupees = request.form.get("initial_pay_rupees", "").strip()
            raw_initial_paise = request.form.get("initial_pay_paise", "").strip()
            if raw_initial_paise:
                try:
                    initial_pay_paise = int(raw_initial_paise)
                except ValueError as exc:
                    raise ValueError("Invalid initial payment amount.") from exc
            elif raw_initial_rupees:
                try:
                    initial_pay_paise = int(round(float(raw_initial_rupees) * 100))
                except ValueError as exc:
                    raise ValueError("Invalid initial payment amount in INR.") from exc
            else:
                initial_pay_paise = total_amount

            if initial_pay_paise < min_initial_paise:
                raise ValueError(
                    f"Initial compulsory payment must be at least ₹{min_initial_paise / 100:,.0f} (remaining balance stays pending until completed)."
                )
            if initial_pay_paise > total_amount:
                initial_pay_paise = total_amount

            # Enforce strict signed order verification for the chosen initial payment (full OR partial deposit)
            rzp_payment_id = request.form.get("razorpay_payment_id", "").strip()
            rzp_order_id = request.form.get("razorpay_order_id", "").strip()
            rzp_signature = request.form.get("razorpay_signature", "").strip()
            rzp_passed, rzp_msg = _evaluate_razorpay_conditions(
                g.db,
                order_id=rzp_order_id,
                payment_id=rzp_payment_id,
                signature=rzp_signature,
                expected_paise=initial_pay_paise,
                payment_ok=True,
            )
            if not rzp_passed:
                raise ValueError(rzp_msg)
            rzp_order_to_mark: tuple[str, str] | None = (rzp_order_id, rzp_payment_id)
            method_name = "Online Checkout"
            payment_ref = rzp_payment_id
            is_fully_paid = initial_pay_paise >= total_amount
            status = "confirmed" if is_fully_paid else "pending"
            payment_status = "paid" if is_fully_paid else "partial"
            hold_expires_sql = None  # Partial deposits remain safely reserved without 72h unpaid auto-expiry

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
                   travellers,total_paise,status,payment_status,invoice_number,payment_method,payment_ref,
                   guest_name,guest_email,guest_phone,transport_mode,departure_id,hold_expires_at,
                   idempotency_key,coupon_code,discount_paise)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (reference, customer_id, agent["id"] if agent else None, package_id,
                 travel_date, return_date, travellers, total_amount, status, payment_status, invoice_number,
                 method_name, payment_ref, guest_name, guest_email, guest_phone, transport_mode,
                 departure["id"], hold_expires_sql, idempotency_key, applied_coupon, discount_paise),
            )
            booking_id = cursor.lastrowid
            if rzp_order_to_mark:
                _mark_razorpay_order_consumed(g.db, rzp_order_to_mark[0], rzp_order_to_mark[1], reference)
            save_booking_pax_breakdown(g.db, reference, adults, children_2_12, infants_0_2)
            if coupon_row:
                g.db.execute("UPDATE coupons SET used_count = used_count + 1 WHERE id=?", (coupon_row["id"],))
                _mark_generated_coupon_card_redeemed(g.db, coupon_row["code"], reference)

            issued_coupon_card = None
            if status == "confirmed":
                issued_coupon_card = _issue_booking_coupon_card(
                    g.db,
                    booking_ref=reference,
                    owner_user_id=customer_id,
                    owner_name=guest_name,
                    owner_email=guest_email,
                    package_title=package["title"],
                    paid_paise=total_amount,
                    generator_user_id=g.user["id"],
                )

            # Persist structured passenger manifest rows (lead + any additional submitted passengers)
            lead_age = request.form.get("lead_age", type=int)
            lead_gender = request.form.get("lead_gender", "").strip()[:20] or None
            lead_id_type = request.form.get("lead_id_type", "").strip()[:40] or None
            lead_id_number = request.form.get("lead_id_number", "").strip()[:60] or None
            g.db.execute(
                """INSERT INTO booking_passengers(booking_id, full_name, age, gender, id_type, id_number)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (booking_id, guest_name, lead_age, lead_gender, lead_id_type, lead_id_number),
            )
            extra_names = request.form.getlist("pax_name[]")
            extra_ages = request.form.getlist("pax_age[]")
            extra_genders = request.form.getlist("pax_gender[]")
            extra_id_types = request.form.getlist("pax_id_type[]")
            extra_id_numbers = request.form.getlist("pax_id_number[]")
            for idx, pname in enumerate(extra_names[:19]):
                clean_pname = pname.strip()[:80]
                if not clean_pname:
                    continue
                p_age_raw = extra_ages[idx].strip() if idx < len(extra_ages) else ""
                p_age = int(p_age_raw) if p_age_raw.isdigit() else None
                p_gen = extra_genders[idx].strip()[:20] if idx < len(extra_genders) else ""
                p_idt = extra_id_types[idx].strip()[:40] if idx < len(extra_id_types) else ""
                p_idn = extra_id_numbers[idx].strip()[:60] if idx < len(extra_id_numbers) else ""
                g.db.execute(
                    """INSERT INTO booking_passengers(booking_id, full_name, age, gender, id_type, id_number)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (booking_id, clean_pname, p_age, p_gen or None, p_idt or None, p_idn or None),
                )

            # Record payment_transaction trace (exact initial paid amount; confirmed only when balance == 0)
            tx_status = "captured"
            tx_ref = payment_ref or f"HOLD-{reference}"
            gw_fee = (initial_pay_paise * 200) // 10000
            g.db.execute(
                """INSERT INTO payment_transactions(booking_id, tx_ref, gateway, payment_method, amount_paise, gateway_fee_paise, status)
                   VALUES (?, ?, 'TravelEasyPay', ?, ?, ?, ?)""",
                (booking_id, tx_ref, method_name, initial_pay_paise, gw_fee, tx_status),
            )
            bal_after_init = max(0, total_amount - initial_pay_paise)
            create_notification(
                g.db,
                f"Booking {reference} {'Confirmed' if status == 'confirmed' else 'Advance Paid (Balance Due)'}",
                f"{guest_name} paid ₹{initial_pay_paise / 100:,.0f} of ₹{total_amount / 100:,.0f} for {package['title']} ({travellers} pax)." + (f" Balance: ₹{bal_after_init / 100:,.0f}." if bal_after_init > 0 else ""),
                user_id=customer_id,
                role_scope="admin",
                link_url=f"/dashboard?view=booking_detail&id={booking_id}",
                kind="success" if status == "confirmed" else "info",
            )

            booking_record = {
                "id": booking_id,
                "reference": reference,
                "title": package["title"],
                "destination": package["destination"],
                "duration": package["duration"],
                "travel_date": travel_date,
                "return_date": return_date,
                "travellers": travellers,
                "adults": adults,
                "children_2_12": children_2_12,
                "infants_0_2": infants_0_2,
                "total_paise": total_amount,
                "status": status,
                "payment_method": method_name,
                "payment_ref": payment_ref,
                "guest_name": guest_name,
                "guest_email": guest_email,
                "guest_phone": guest_phone,
                "transport_mode": transport_mode,
                "agent_id": agent["id"] if agent else None,
                "invoice_number": invoice_number,
                "coupon_code": applied_coupon,
                "discount_paise": discount_paise,
            }
            smtp_sent_cnt, smtp_err_note = send_booking_email(
                booking_record,
                "booking_confirmed" if status == "confirmed" else ("booking_partial" if payment_status == "partial" else "booking_reserved"),
            )

            if status == "confirmed":
                process_booking_ledger(g.db, booking_id)
                session["last_invoice_ref"] = reference
                audit(
                    f"Booking {reference} confirmed with payment ({method_name})",
                    "booking",
                    reference,
                    None,
                    {
                        "status": "confirmed",
                        "travellers": travellers,
                        "adults": adults,
                        "children_2_12": children_2_12,
                        "infants_0_2": infants_0_2,
                        "departure_date": travel_date,
                        "coupon": applied_coupon,
                        "issued_coupon_card": issued_coupon_card["code"] if issued_coupon_card else None,
                    },
                )
                card_msg = (
                    f" Your Unique Single-Use Coupon Card: {issued_coupon_card['code']} (visible only to you & Admin)."
                    if issued_coupon_card
                    else ""
                )
                infant_note = f" + {infants_0_2} Infant(s) 0–2 Free" if infants_0_2 else ""
                email_status_msg = (
                    f"Confirmation email & PDF invoice sent to {guest_email}."
                    if smtp_sent_cnt > 0
                    else f"Invoice saved (SMTP delivery not active yet: {smtp_err_note or 'configure SMTP_PASSWORD'})."
                )
                flash(
                    f"Payment of ₹{total_amount / 100:,.0f} successful via {method_name}! Booking {reference} confirmed ({adults} Adult, {children_2_12} Child 2–12{infant_note}).{card_msg} {email_status_msg}",
                    "success",
                )
            else:
                session["last_invoice_ref"] = reference
                audit(
                    f"Booking {reference} advance payment received (₹{initial_pay_paise / 100:,.0f}; balance ₹{bal_after_init / 100:,.0f})",
                    "booking",
                    reference,
                    None,
                    {
                        "status": "pending",
                        "paid_paise": initial_pay_paise,
                        "balance_paise": bal_after_init,
                        "travellers": travellers,
                        "coupon": applied_coupon,
                    },
                )
                flash(
                    f"Advance payment of ₹{initial_pay_paise / 100:,.0f} received for {reference}! Remaining Balance: ₹{bal_after_init / 100:,.0f}. No ticket confirmation will be issued until the full amount (₹{total_amount / 100:,.0f}) is completed.",
                    "info",
                )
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

            pay_method = request.form.get("pay_method", "Online / Bank Transfer").strip()[:60] or "Online / Bank Transfer"
            pay_sum = get_booking_payment_summary(g.db, booking)
            balance_paise = pay_sum["balance_paise"]
            if balance_paise <= 0:
                balance_paise = int(booking["total_paise"])
            raw_amt_rs = request.form.get("amount_rupees", "").strip()
            if raw_amt_rs:
                try:
                    pay_paise = int(round(float(raw_amt_rs) * 100))
                except ValueError as exc:
                    raise ValueError("Enter a valid payment amount in INR.") from exc
            else:
                pay_paise = balance_paise
            if pay_paise < 100:
                raise ValueError("Installment payment must be at least ₹1.")
            if pay_paise > balance_paise:
                pay_paise = balance_paise
            txn_ref = f"PAY-INST-{secrets.token_hex(4).upper()}"
            gw_fee = (pay_paise * 200) // 10000
            g.db.execute(
                """INSERT INTO payment_transactions(booking_id, tx_ref, gateway, payment_method, amount_paise, gateway_fee_paise, status)
                   VALUES (?, ?, 'TravelEasyPay', ?, ?, ?, 'captured')""",
                (booking_id, txn_ref, pay_method, pay_paise, gw_fee),
            )
            new_balance = max(0, balance_paise - pay_paise)
            if new_balance > 0:
                g.db.execute(
                    "UPDATE bookings SET payment_status='partial', payment_method=?, payment_ref=?, hold_expires_at=NULL WHERE id=? AND status='pending'",
                    (pay_method, txn_ref, booking_id),
                )
                create_notification(
                    g.db,
                    f"Installment received for {booking['reference']}",
                    f"Received ₹{pay_paise / 100:,.0f}. Remaining Balance: ₹{new_balance / 100:,.0f} (ticket pending).",
                    user_id=booking["customer_id"],
                    role_scope="admin",
                    link_url=f"/dashboard?view=booking_detail&id={booking_id}",
                    kind="info",
                )
                send_booking_email(dict(booking), "booking_partial")
                flash(
                    f"Payment of ₹{pay_paise / 100:,.0f} recorded for {booking['reference']}. Remaining Balance: ₹{new_balance / 100:,.0f} (ticket stays pending until full balance is cleared).",
                    "info",
                )
                return redirect(url_for("dashboard", view="bookings"))
            upd = g.db.execute(
                "UPDATE bookings SET status='confirmed', payment_status='paid', payment_method=?, payment_ref=?, hold_expires_at=NULL WHERE id=? AND status='pending'",
                (pay_method, txn_ref, booking_id),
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
            create_notification(
                g.db,
                f"Full payment completed for {booking['reference']}",
                f"Final payment of ₹{pay_paise / 100:,.0f} via {pay_method} confirmed.",
                user_id=booking["customer_id"],
                role_scope="admin",
                link_url=f"/dashboard?view=booking_detail&id={booking_id}",
                kind="success",
            )
            process_booking_ledger(g.db, booking_id)
            paid_b = g.db.execute(
                """SELECT b.*, p.title, p.destination, p.duration, u.name AS customer_name, u.email AS customer_email
                   FROM bookings b
                   JOIN packages p ON p.id=b.package_id
                   JOIN users u ON u.id=b.customer_id
                   WHERE b.id=?""",
                (booking_id,),
            ).fetchone()
            issued_card = _issue_booking_coupon_card(
                g.db,
                booking_ref=booking["reference"],
                owner_user_id=booking["customer_id"],
                owner_name=(booking["guest_name"] or (paid_b["customer_name"] if paid_b else "Traveller")),
                owner_email=(booking["guest_email"] or (paid_b["customer_email"] if paid_b else "")),
                package_title=(paid_b["title"] if paid_b else "Tour Package"),
                paid_paise=booking["total_paise"],
                generator_user_id=g.user["id"],
            )
            audit(
                f"Payment recorded via {pay_method} (Ref: {txn_ref})",
                "booking",
                booking["reference"],
                {"status": "pending"},
                {"status": "confirmed", "payment_ref": txn_ref, "issued_coupon_card": issued_card["code"]},
            )
            if paid_b:
                send_booking_email(dict(paid_b), "booking_confirmed")
            session["last_invoice_ref"] = booking["reference"]
            flash(
                f"Payment verified via {pay_method}! Booking {booking['reference']} confirmed. Unique Single-Use Coupon Card: {issued_card['code']} (visible only to you & Admin).",
                "success",
            )
    except ValueError as error:
        flash(str(error), "error")
    return redirect(url_for("dashboard", view="bookings"))


@app.post("/bookings/<int:booking_id>/cancel")
@app.post("/bookings/<int:booking_id>/status")
@login_required
def update_booking(booking_id: int) -> Any:
    status = request.form.get("status", "cancelled" if request.path.endswith("/cancel") else "")
    if status not in ("completed", "cancelled"):
        abort(400)
    cancel_reason = request.form.get("cancel_reason", "").strip()[:300]

    try:
        refund_info: dict[str, Any] | None = None
        with immediate_tx(g.db):
            booking = g.db.execute("SELECT * FROM bookings WHERE id=?", (booking_id,)).fetchone()
            if booking is None:
                abort(404)
            if g.user["role"] == "customer":
                if booking["customer_id"] != g.user["id"] or status != "cancelled":
                    abort(403)
            elif g.user["role"] == "agent":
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
                audit("Booking marked completed", "booking", booking["reference"], {"status": prev_status}, {"status": "completed"})
            else:
                if prev_status not in ("pending", "confirmed"):
                    raise ValueError("This booking can no longer be cancelled.")
                default_reason = {
                    "customer": "Cancelled by Traveller (Self-Service)",
                    "agent": "Cancelled by Partner Agent",
                    "admin": "Cancelled by Admin",
                }.get(g.user["role"], "Cancelled")
                refund_info = calculate_refund_policy(booking)
                reason_text = cancel_reason or default_reason

                # Commission Clawback: unconditionally revoke and cancel agent/upline commissions on ANY booking cancellation
                ok, rev_msg = reverse_booking_ledger(
                    g.db,
                    booking_id,
                    actor_id=g.user["id"],
                    check_agent_balance=False,
                )
                if not ok:
                    raise ValueError(rev_msg)

                new_pay_status = "refund_pending" if (prev_status == "confirmed" and refund_info["refund_paise"] > 0) else "cancelled"
                g.db.execute(
                    "UPDATE bookings SET status='cancelled', payment_status=?, cancelled_at=datetime('now'), cancel_reason=?, hold_expires_at=NULL WHERE id=?",
                    (new_pay_status, reason_text, booking_id),
                )
                create_notification(
                    g.db,
                    f"Booking {booking['reference']} cancelled",
                    f"{reason_text}. Seats released and commissions updated.",
                    user_id=booking["customer_id"],
                    role_scope="admin",
                    link_url=f"/dashboard?view=booking_detail&id={booking_id}",
                    kind="warning",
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

                # Record calculated refund entry automatically if paid booking qualifies for > ₹0 refund
                if prev_status == "confirmed" and refund_info["refund_paise"] > 0:
                    existing_ref = g.db.execute(
                        "SELECT 1 FROM refunds WHERE booking_id=? LIMIT 1", (booking_id,)
                    ).fetchone()
                    if not existing_ref:
                        rf_code = f"RF-{secrets.token_hex(4).upper()}"
                        g.db.execute(
                            """INSERT INTO refunds(booking_id, amount_paise, refund_method, refund_ref, reason, status, processed_by)
                               VALUES (?, ?, ?, ?, ?, 'pending', ?)""",
                            (
                                booking_id,
                                refund_info["refund_paise"],
                                booking["payment_method"] or "Original Payment Mode",
                                rf_code,
                                f"{refund_info['tier_label']} ({refund_info['refund_pct']}% refund): {reason_text}",
                                g.user["id"],
                            ),
                        )

                canc_b = g.db.execute(
                    """SELECT b.*, p.title, p.destination, p.duration
                       FROM bookings b JOIN packages p ON p.id=b.package_id WHERE b.id=?""", (booking_id,)
                ).fetchone()
                if canc_b:
                    send_booking_email(dict(canc_b), "booking_cancelled")
                audit(
                    f"Booking cancelled ({reason_text})",
                    "booking",
                    booking["reference"],
                    {"status": prev_status},
                    {
                        "status": "cancelled",
                        "cancel_reason": reason_text,
                        "refund_pct": refund_info["refund_pct"],
                        "refund_paise": refund_info["refund_paise"],
                    },
                )
        if status == "completed":
            flash(f"Booking {booking['reference']} marked completed. Eligible commissions credited and Journey Completion Certificate & PDF invoice emailed to traveller.", "success")
        else:
            ref_msg = (
                f" Eligible refund: ₹{refund_info['refund_paise'] / 100:,.0f} ({refund_info['refund_pct']}%)."
                if refund_info and refund_info["is_paid"]
                else " No payment was charged."
            )
            flash(f"Booking {booking['reference']} has been cancelled, {booking['travellers']} seat(s) released, and any agent commissions automatically revoked.{ref_msg}", "success")
    except ValueError as error:
        flash(str(error), "error")
    return redirect(url_for("dashboard", view="bookings"))


_EXCLUSIONS_DELIM = "\n---EXCLUSIONS---\n"


def _split_inclusions_exclusions(raw: str | None) -> tuple[str, str]:
    text = (raw or "").strip()
    if _EXCLUSIONS_DELIM in text:
        inc_part, exc_part = text.split(_EXCLUSIONS_DELIM, 1)
        return inc_part.strip(), exc_part.strip()
    return text, ""


def _combine_inclusions_exclusions(inclusions: str, exclusions: str) -> str:
    inc_clean = (inclusions or "").strip() or "Trip support from the travel desk"
    exc_clean = (exclusions or "").strip()
    if exc_clean:
        return f"{inc_clean}{_EXCLUSIONS_DELIM}{exc_clean}"
    return inc_clean


def _save_uploaded_package_image(file_storage: Any) -> str | None:
    if not file_storage or not getattr(file_storage, "filename", ""):
        return None
    filename = secure_filename(file_storage.filename)
    ext = Path(filename).suffix.lower()
    if ext not in (".png", ".jpg", ".jpeg", ".webp"):
        raise ValueError("Uploaded cover image must be PNG, JPG, JPEG, or WEBP.")
    file_storage.stream.seek(0, 2)
    size = file_storage.stream.tell()
    file_storage.stream.seek(0)
    if size > 8 * 1024 * 1024:
        raise ValueError("Uploaded cover image must be 8 MB or smaller.")
    pkg_img_dir = Path(app.root_path) / "static" / "uploads" / "packages"
    pkg_img_dir.mkdir(parents=True, exist_ok=True)
    stored_name = f"pkg_{secrets.token_hex(6)}{ext}"
    file_storage.save(pkg_img_dir / stored_name)
    return f"uploads/packages/{stored_name}"


def _default_referral_program_packages(db: sqlite3.Connection) -> list[dict[str, Any]]:
    """Build the default 7 compulsory Referral Program Tour Packages without altering DB schema."""
    starter = [
        {
            "id": "REF-1",
            "title": "Goa Coastal & Fort Escape (Referral Compulsory)",
            "destination": "Goa, India",
            "category": "Referral Compulsory",
            "duration": "3 Days / 2 Nights",
            "price_paise": 1199900,
            "capacity": 30,
            "status": "active",
            "image_file": "gallery-coast.jpg",
            "official_url": "https://goa-tourism.com/",
            "activities": "North Goa beaches, Aguada Fort walk, Fontainhas Latin Quarter heritage tour, Mandovi sunset cruise",
            "upcoming_dates": "15th & 30th Every Month",
            "description": "Compulsory agent orientation & coastal immersion tour across North & South Goa heritage forts and shores.",
            "stay_type": "3-Star Boutique Beach Resort (Twin Sharing)",
            "meal_plan": "Daily Buffet Breakfast & 1 Coastal Dinner",
            "transport": "AC Coach / Sedan Transfers & Local Sightseeing",
            "inclusions": "2 Nights boutique resort accommodation\nDaily breakfast\nAguada Fort & Old Goa churches guided tour\nSunset river cruise & partner orientation briefing",
            "exclusions": "Personal expenses & water sports\nLunches and alcoholic beverages\nAir/rail tickets to Goa",
            "itinerary": "Day 1 — Arrive in Goa, check-in, partner orientation briefing & Baga-Calangute coastal walk.\nDay 2 — Fort Aguada, Old Goa UNESCO heritage churches, Fontainhas walk & sunset cruise.\nDay 3 — Breakfast, Colva shoreline visit, wrap-up assessment & departure.",
        },
        {
            "id": "REF-2",
            "title": "Gokarna Beach & Temple Trail (Referral Compulsory)",
            "destination": "Gokarna, Karnataka",
            "category": "Referral Compulsory",
            "duration": "3 Days / 2 Nights",
            "price_paise": 1199900,
            "capacity": 25,
            "status": "active",
            "image_file": "gallery-udupi.jpg",
            "official_url": "https://www.karnatakatourism.org/",
            "activities": "Om Beach & Kudle Beach coastal trek, Mahabaleshwar Temple visit, Mirjan Fort exploration",
            "upcoming_dates": "10th & 25th Every Month",
            "description": "Compulsory scenic coastal & temple circuit covering Gokarna cliff beaches and historic Konkan trails.",
            "stay_type": "Boutique Eco Beach Stay / Cottages",
            "meal_plan": "Daily Breakfast & Coastal Dinner",
            "transport": "Private AC Coach / Tempo Traveller",
            "inclusions": "2 Nights coastal stay\nDaily breakfast & 1 traditional dinner\nGuided Om-Kudle-Paradise beach trek\nMirjan Fort & Mahabaleshwar temple heritage walk",
            "exclusions": "Personal shopping & boat rentals\nLunches not listed\nPersonal travel insurance",
            "itinerary": "Day 1 — Arrive in Gokarna, check-in, sunset at Kudle Beach & welcome briefing.\nDay 2 — Morning Mahabaleshwar Temple visit, Om Beach cliff trek & Mirjan Fort exploration.\nDay 3 — Sunrise beach walk, breakfast, checkout & onward return.",
        },
        {
            "id": "REF-3",
            "title": "Maharashtra Sahyadri & Heritage Retreat (Referral Compulsory)",
            "destination": "Lonavala, Mahabaleshwar & Pune, Maharashtra",
            "category": "Referral Compulsory",
            "duration": "3 Days / 2 Nights",
            "price_paise": 1199900,
            "capacity": 25,
            "status": "active",
            "image_file": "gallery-heritage.jpg",
            "official_url": "https://www.maharashtratourism.gov.in/",
            "activities": "Karla Caves, Lohagad Fort viewpoint, Panchgani Table Land & Pratapgad heritage walk",
            "upcoming_dates": "5th & 20th Every Month",
            "description": "Compulsory Sahyadri hills and Maratha heritage field tour across Lonavala, Panchgani, and Mahabaleshwar.",
            "stay_type": "3-Star Hill Retreat Resort",
            "meal_plan": "Daily Breakfast & Traditional Maharashtrian Dinner",
            "transport": "AC SUV / Mini Coach Transfers",
            "inclusions": "2 Nights hill resort accommodation\nDaily breakfast\nKarla Caves & Lohagad sightseeing\nPanchgani Table Land & Mapro Garden excursion",
            "exclusions": "Monument camera fees & personal expenses\nLunches during transit\nOptional pony/adventure rides",
            "itinerary": "Day 1 — Pune pickup to Lonavala, Karla Caves & Bhushi valley overlook.\nDay 2 — Drive to Mahabaleshwar & Panchgani Table Land, Arthur's Seat & local strawberry farms.\nDay 3 — Morning hilltop viewpoint, breakfast & drop-off at Pune.",
        },
    ]

    # Include 4 existing TravelEasy domestic tour packages from the live packages catalog
    existing_rows = db.execute(
        """SELECT p.*, d.stay_type, d.meal_plan, d.transport, d.inclusions, d.itinerary
           FROM packages p
           LEFT JOIN package_details d ON d.package_id = p.id
           WHERE p.status = 'active'
             AND (p.title LIKE '%Kerala%' OR p.title LIKE '%Taj Mahal%' OR p.title LIKE '%Jaisalmer%' OR p.title LIKE '%Manali%')
           ORDER BY p.id
           LIMIT 4"""
    ).fetchall()
    if len(existing_rows) < 4:
        existing_rows = db.execute(
            """SELECT p.*, d.stay_type, d.meal_plan, d.transport, d.inclusions, d.itinerary
               FROM packages p
               LEFT JOIN package_details d ON d.package_id = p.id
               WHERE p.status = 'active'
               ORDER BY p.id
               LIMIT 4"""
        ).fetchall()

    for idx, r in enumerate(existing_rows, start=4):
        inc_txt, exc_txt = _split_inclusions_exclusions(r["inclusions"])
        starter.append({
            "id": f"REF-{idx}",
            "source_package_id": int(r["id"]),
            "title": r["title"],
            "destination": r["destination"],
            "category": r["category"] or "Referral Compulsory",
            "duration": r["duration"],
            "price_paise": 1199900,
            "capacity": int(r["capacity"] or 20),
            "status": "active",
            "image_file": r["image_file"] or "place-tajmahal.jpg",
            "official_url": r["official_url"] or "",
            "activities": r["activities"] or "",
            "upcoming_dates": r["upcoming_dates"] or "Monthly Scheduled Batches",
            "description": r["description"] or "",
            "stay_type": r["stay_type"] or "Comfortable Star Accommodation",
            "meal_plan": r["meal_plan"] or "Daily Breakfast & Selected Meals",
            "transport": r["transport"] or "Private AC Transfers",
            "inclusions": inc_txt,
            "exclusions": exc_txt or "Personal expenses & tips\nAirfare / Rail tickets unless specified",
            "itinerary": r["itinerary"] or "",
        })

    for item in starter:
        item["price"] = f"{int(item['price_paise']) / 100:.2f}"
    return starter


def get_referral_program_packages(db: sqlite3.Connection, active_only: bool = False) -> list[dict[str, Any]]:
    """Read Compulsory Referral Program Tour Packages from existing app_settings table."""
    items: list[dict[str, Any]] = []
    try:
        row = db.execute(
            "SELECT setting_value FROM app_settings WHERE setting_key='referral_program_packages'"
        ).fetchone()
        if row and row["setting_value"]:
            parsed = json.loads(row["setting_value"])
            if isinstance(parsed, list):
                items = parsed
    except Exception:
        items = []

    if not items:
        items = _default_referral_program_packages(db)
        try:
            save_referral_program_packages(db, items)
            db.commit()
        except Exception:
            pass

    cleaned: list[dict[str, Any]] = []
    migrated = False
    for rp in items:
        if not isinstance(rp, dict):
            continue
        p_paise = int(rp.get("price_paise") or 0)
        if rp.get("id") in ("REF-4", "REF-5", "REF-6", "REF-7") and p_paise in (1850000, 1450000, 1780000, 1950000):
            p_paise = 1199900
            migrated = True
        rp_copy = dict(rp)
        rp_copy["price_paise"] = p_paise
        rp_copy["price"] = f"{p_paise / 100:.2f}"
        rp_copy["status"] = rp_copy.get("status") or "active"
        rp_copy["capacity"] = int(rp_copy.get("capacity") or 20)
        if active_only and rp_copy["status"] != "active":
            continue
        cleaned.append(rp_copy)
    if migrated:
        try:
            all_updated = []
            for rp in items:
                if isinstance(rp, dict):
                    rc = dict(rp)
                    if rc.get("id") in ("REF-4", "REF-5", "REF-6", "REF-7") and int(rc.get("price_paise") or 0) in (1850000, 1450000, 1780000, 1950000):
                        rc["price_paise"] = 1199900
                        rc["price"] = "11999.00"
                    all_updated.append(rc)
            save_referral_program_packages(db, all_updated)
            db.commit()
        except Exception:
            pass
    return cleaned


def save_referral_program_packages(db: sqlite3.Connection, items: list[dict[str, Any]]) -> None:
    db.execute(
        """INSERT INTO app_settings(setting_key, setting_value, updated_at)
           VALUES('referral_program_packages', ?, datetime('now'))
           ON CONFLICT(setting_key) DO UPDATE SET
             setting_value = excluded.setting_value,
             updated_at = datetime('now')""",
        (json.dumps(items, ensure_ascii=False),),
    )


@app.post("/admin/referral-packages")
@permission_required("packages")
def create_referral_package() -> Any:
    import_pkg_id = request.form.get("import_package_id", type=int)
    items = get_referral_program_packages(g.db)
    try:
        if import_pkg_id:
            src = g.db.execute(
                """SELECT p.*, d.stay_type, d.meal_plan, d.transport, d.inclusions, d.itinerary
                   FROM packages p LEFT JOIN package_details d ON d.package_id = p.id
                   WHERE p.id=?""",
                (import_pkg_id,),
            ).fetchone()
            if not src:
                raise ValueError("Selected existing package was not found.")
            inc_txt, exc_txt = _split_inclusions_exclusions(src["inclusions"])
            new_id = f"REF-{secrets.token_hex(3).upper()}"
            price_override = request.form.get("import_price", "").strip()
            price_paise = money_to_paise(price_override) if price_override else int(src["price_paise"] or 0)
            new_item = {
                "id": new_id,
                "source_package_id": int(src["id"]),
                "title": src["title"],
                "destination": src["destination"],
                "category": src["category"] or "Referral Compulsory",
                "duration": src["duration"],
                "price_paise": price_paise,
                "price": f"{price_paise / 100:.2f}",
                "capacity": int(src["capacity"] or 25),
                "status": "active",
                "image_file": src["image_file"] or "place-tajmahal.jpg",
                "official_url": src["official_url"] or "",
                "activities": src["activities"] or "",
                "upcoming_dates": src["upcoming_dates"] or "Monthly Scheduled Batches",
                "description": src["description"] or "",
                "stay_type": src["stay_type"] or "Comfortable Star Stay",
                "meal_plan": src["meal_plan"] or "Daily Breakfast",
                "transport": src["transport"] or "Private AC Transfers",
                "inclusions": inc_txt,
                "exclusions": exc_txt,
                "itinerary": src["itinerary"] or "",
            }
            items.append(new_item)
            with immediate_tx(g.db):
                save_referral_program_packages(g.db, items)
                audit("Added existing package to Referral Program", "referral_package", new_id, None, {"title": src["title"]})
            flash(f"Added '{src['title']}' to Compulsory Referral Program Tour Packages.", "success")
            return redirect(url_for("dashboard", view="packages", pkg_section="referral"))

        title = request.form.get("title", "").strip()
        destination = request.form.get("destination", "").strip()
        category = request.form.get("category", "Referral Compulsory").strip()[:40]
        duration = request.form.get("duration", "").strip()
        description = request.form.get("description", "").strip()
        stay_type = request.form.get("stay_type", "").strip()
        meal_plan = request.form.get("meal_plan", "").strip()
        transport = request.form.get("transport", "").strip()
        inclusions = request.form.get("inclusions", "").strip()
        exclusions = request.form.get("exclusions", "").strip()
        itinerary = request.form.get("itinerary", "").strip()
        image_file = request.form.get("image_file", "").strip() or "gallery-coast.jpg"
        official_url = request.form.get("official_url", "").strip()
        activities = request.form.get("activities", "").strip()
        upcoming_dates = request.form.get("departure_dates", "").strip()
        capacity = request.form.get("capacity", type=int) or 25
        price = money_to_paise(request.form.get("price", ""))

        if not title or not destination or not duration or not description or len(title) > 120 or not 1 <= capacity <= 10000:
            raise ValueError("Complete Title, Destination, Duration, Price, Capacity (1-10,000), and Description.")
        if official_url:
            parsed = urlsplit(official_url)
            if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
                raise ValueError("Official Tourism URL must begin with http:// or https://.")
        uploaded_img = _save_uploaded_package_image(request.files.get("image_upload"))
        if uploaded_img:
            image_file = uploaded_img

        new_id = f"REF-{secrets.token_hex(3).upper()}"
        new_item = {
            "id": new_id,
            "title": title,
            "destination": destination,
            "category": category or "Referral Compulsory",
            "duration": duration,
            "price_paise": price,
            "price": f"{price / 100:.2f}",
            "capacity": capacity,
            "status": "active",
            "image_file": image_file,
            "official_url": official_url,
            "activities": activities,
            "upcoming_dates": upcoming_dates or "Monthly Scheduled Batches",
            "description": description,
            "stay_type": stay_type or "Comfortable Star Accommodation",
            "meal_plan": meal_plan or "Daily Breakfast",
            "transport": transport or "AC Coach / Sedan Transfers",
            "inclusions": inclusions or "Partner qualification tour inclusions",
            "exclusions": exclusions,
            "itinerary": itinerary or "Day-by-day schedule provided upon booking.",
        }
        items.append(new_item)
        with immediate_tx(g.db):
            save_referral_program_packages(g.db, items)
            audit("Referral Program tour package created", "referral_package", new_id, None, {"title": title, "price_paise": price})
        flash(f"Referral Program package '{title}' added successfully.", "success")
    except ValueError as err:
        flash(str(err), "error")
    return redirect(url_for("dashboard", view="packages", pkg_section="referral"))


@app.post("/admin/referral-packages/<string:ref_id>/edit")
@permission_required("packages")
def edit_referral_package(ref_id: str) -> Any:
    items = get_referral_program_packages(g.db)
    idx = next((i for i, rp in enumerate(items) if str(rp.get("id")) == ref_id), None)
    if idx is None:
        abort(404)
    cur = items[idx]
    try:
        title = request.form.get("title", "").strip()
        destination = request.form.get("destination", "").strip()
        category = request.form.get("category", "Referral Compulsory").strip()[:40]
        duration = request.form.get("duration", "").strip()
        description = request.form.get("description", "").strip()
        stay_type = request.form.get("stay_type", "").strip()
        meal_plan = request.form.get("meal_plan", "").strip()
        transport = request.form.get("transport", "").strip()
        inclusions = request.form.get("inclusions", "").strip()
        exclusions = request.form.get("exclusions", "").strip()
        itinerary = request.form.get("itinerary", "").strip()
        image_file = request.form.get("image_file", "").strip()
        official_url = request.form.get("official_url", "").strip()
        activities = request.form.get("activities", "").strip()
        upcoming_dates = request.form.get("departure_dates", "").strip()
        capacity = request.form.get("capacity", type=int) or 25
        price = money_to_paise(request.form.get("price", ""))

        if not title or not destination or not duration or not description or len(title) > 120 or not 1 <= capacity <= 10000:
            raise ValueError("Complete Title, Destination, Duration, Price, Capacity (1-10,000), and Description.")
        if official_url:
            parsed = urlsplit(official_url)
            if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
                raise ValueError("Official Tourism URL must begin with http:// or https://.")
        uploaded_img = _save_uploaded_package_image(request.files.get("image_upload"))
        final_img = uploaded_img or image_file or cur.get("image_file") or "gallery-coast.jpg"

        updated = dict(cur)
        updated.update({
            "title": title,
            "destination": destination,
            "category": category or "Referral Compulsory",
            "duration": duration,
            "price_paise": price,
            "price": f"{price / 100:.2f}",
            "capacity": capacity,
            "image_file": final_img,
            "official_url": official_url,
            "activities": activities,
            "upcoming_dates": upcoming_dates or cur.get("upcoming_dates") or "Monthly Scheduled Batches",
            "description": description,
            "stay_type": stay_type or "Comfortable Star Accommodation",
            "meal_plan": meal_plan or "Daily Breakfast",
            "transport": transport or "AC Coach / Sedan Transfers",
            "inclusions": inclusions,
            "exclusions": exclusions,
            "itinerary": itinerary,
        })
        items[idx] = updated
        with immediate_tx(g.db):
            save_referral_program_packages(g.db, items)
            audit("Referral Program tour package updated", "referral_package", ref_id, {"title": cur.get("title")}, {"title": title, "price_paise": price})
        flash(f"Referral Program package '{title}' updated.", "success")
    except ValueError as err:
        flash(str(err), "error")
    return redirect(url_for("dashboard", view="packages", pkg_section="referral"))


@app.post("/admin/referral-packages/<string:ref_id>/toggle")
@permission_required("packages")
def toggle_referral_package(ref_id: str) -> Any:
    items = get_referral_program_packages(g.db)
    idx = next((i for i, rp in enumerate(items) if str(rp.get("id")) == ref_id), None)
    if idx is None:
        abort(404)
    old_status = items[idx].get("status", "active")
    new_status = "archived" if old_status == "active" else "active"
    items[idx]["status"] = new_status
    with immediate_tx(g.db):
        save_referral_program_packages(g.db, items)
        audit(f"Referral package toggled to {new_status}", "referral_package", ref_id)
    flash(f"Referral package '{items[idx]['title']}' is now {new_status}.", "success")
    return redirect(url_for("dashboard", view="packages", pkg_section="referral"))


@app.post("/admin/referral-packages/<string:ref_id>/delete")
@permission_required("packages")
def delete_referral_package(ref_id: str) -> Any:
    items = get_referral_program_packages(g.db)
    target = next((rp for rp in items if str(rp.get("id")) == ref_id), None)
    if target is None:
        abort(404)
    remaining = [rp for rp in items if str(rp.get("id")) != ref_id]
    with immediate_tx(g.db):
        save_referral_program_packages(g.db, remaining)
        audit("Referral package deleted", "referral_package", ref_id, {"title": target.get("title")}, None)
    flash(f"Removed '{target.get('title')}' from Referral Program Tour Packages.", "success")
    return redirect(url_for("dashboard", view="packages", pkg_section="referral"))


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
    exclusions = request.form.get("exclusions", "").strip()
    itinerary = request.form.get("itinerary", "").strip()
    image_file = request.form.get("image_file", "").strip() or "place-tajmahal.jpg"
    official_url = request.form.get("official_url", "").strip()
    activities = request.form.get("activities", "").strip()
    departure_dates_raw = request.form.get("departure_dates", "").strip()
    capacity = request.form.get("capacity", type=int)
    try:
        price = money_to_paise(request.form.get("price", ""))
        if not title or not destination or not duration or not description or len(title) > 100 or not capacity or not 1 <= capacity <= 10000:
            raise ValueError("Complete each field and enter a capacity from 1 to 10,000.")
        if official_url:
            parsed = urlsplit(official_url)
            if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
                raise ValueError("Official Tourism URL must begin with http:// or https://.")
        uploaded_img = _save_uploaded_package_image(request.files.get("image_upload"))
        if uploaded_img:
            image_file = uploaded_img
        parsed_dep_isos: list[str] = []
        if departure_dates_raw:
            for part in departure_dates_raw.split(","):
                d_str = part.strip()
                if not d_str:
                    continue
                d_obj = date.fromisoformat(d_str)
                if d_obj < date.today():
                    raise ValueError(f"Departure date {d_str} cannot be in the past.")
                if d_str not in parsed_dep_isos:
                    parsed_dep_isos.append(d_str)
        combined_inclusions = _combine_inclusions_exclusions(inclusions, exclusions)
        with immediate_tx(g.db):
            cursor = g.db.execute(
                """INSERT INTO packages(title,destination,category,description,duration,price_paise,capacity,image_file,official_url,activities)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (title, destination, category[:40], description, duration, price, capacity, image_file, official_url, activities),
            )
            pkg_id = cursor.lastrowid
            g.db.execute(
                """INSERT INTO package_details
                   (package_id,stay_type,meal_plan,transport,inclusions,itinerary)
                   VALUES(?,?,?,?,?,?)""",
                (pkg_id, stay_type or "Comfortable locally operated accommodation",
                 meal_plan or "Meals confirmed with your travel desk",
                 transport or "Transport details confirmed before booking",
                 combined_inclusions,
                 itinerary or "A day-by-day itinerary will be arranged with your travel desk."),
            )
            for dep_iso in parsed_dep_isos:
                g.db.execute(
                    """INSERT OR IGNORE INTO package_departures(package_id, departure_date, return_date, capacity, status)
                       VALUES (?, ?, ?, ?, 'open')""",
                    (pkg_id, dep_iso, compute_return_date(dep_iso, duration), capacity),
                )
            _sync_package_upcoming_dates_summary(g.db, pkg_id)
            audit("Travel package created", "package", pkg_id, None, {"title": title, "destination": destination, "capacity": capacity, "departures": parsed_dep_isos})
        flash(f"'{title}' has been added with {len(parsed_dep_isos)} departure date(s).", "success")
    except ValueError as error:
        flash(str(error), "error")
    return redirect(url_for("dashboard", view="packages"))


@app.post("/packages/<int:package_id>/edit")
@permission_required("packages")
def edit_package(package_id: int) -> Any:
    title = request.form.get("title", "").strip()
    destination = request.form.get("destination", "").strip()
    category = request.form.get("category", "Heritage & Wonders").strip()
    duration = request.form.get("duration", "").strip()
    description = request.form.get("description", "").strip()
    stay_type = request.form.get("stay_type", "").strip()
    meal_plan = request.form.get("meal_plan", "").strip()
    transport = request.form.get("transport", "").strip()
    inclusions = request.form.get("inclusions", "").strip()
    exclusions = request.form.get("exclusions", "").strip()
    itinerary = request.form.get("itinerary", "").strip()
    image_file = request.form.get("image_file", "").strip()
    official_url = request.form.get("official_url", "").strip()
    activities = request.form.get("activities", "").strip()
    departure_dates_raw = request.form.get("departure_dates", "").strip()
    capacity = request.form.get("capacity", type=int)
    try:
        price = money_to_paise(request.form.get("price", ""))
        if not title or not destination or not duration or not description or len(title) > 100 or not capacity or not 1 <= capacity <= 10000:
            raise ValueError("Complete each field and enter a capacity from 1 to 10,000.")
        if official_url:
            parsed = urlsplit(official_url)
            if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
                raise ValueError("Official Tourism URL must begin with http:// or https://.")
        uploaded_img = _save_uploaded_package_image(request.files.get("image_upload"))
        parsed_dep_isos: list[str] = []
        if departure_dates_raw:
            for part in departure_dates_raw.split(","):
                d_str = part.strip()
                if not d_str:
                    continue
                d_obj = date.fromisoformat(d_str)
                if d_obj < date.today():
                    raise ValueError(f"Departure date {d_str} cannot be in the past.")
                if d_str not in parsed_dep_isos:
                    parsed_dep_isos.append(d_str)
        combined_inclusions = _combine_inclusions_exclusions(inclusions, exclusions)
        with immediate_tx(g.db):
            pkg = g.db.execute("SELECT * FROM packages WHERE id=?", (package_id,)).fetchone()
            if not pkg:
                abort(404)
            if capacity < (pkg["reserved"] or 0):
                raise ValueError(f"Capacity cannot be less than currently reserved seats ({pkg['reserved']}).")
            final_image = uploaded_img or image_file or pkg["image_file"] or "place-tajmahal.jpg"
            g.db.execute(
                """UPDATE packages
                   SET title=?, destination=?, category=?, description=?, duration=?, price_paise=?, capacity=?, image_file=?, official_url=?, activities=?
                   WHERE id=?""",
                (title, destination, category[:40], description, duration, price, capacity, final_image, official_url, activities, package_id),
            )
            g.db.execute(
                """INSERT INTO package_details (package_id, stay_type, meal_plan, transport, inclusions, itinerary)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(package_id) DO UPDATE SET
                     stay_type = excluded.stay_type,
                     meal_plan = excluded.meal_plan,
                     transport = excluded.transport,
                     inclusions = excluded.inclusions,
                     itinerary = excluded.itinerary""",
                (
                    package_id,
                    stay_type or "Comfortable locally operated accommodation",
                    meal_plan or "Meals confirmed with your travel desk",
                    transport or "Transport details confirmed before booking",
                    combined_inclusions,
                    itinerary or "A day-by-day itinerary will be arranged with your travel desk.",
                ),
            )
            for dep_iso in parsed_dep_isos:
                g.db.execute(
                    """INSERT OR IGNORE INTO package_departures(package_id, departure_date, return_date, capacity, status)
                       VALUES (?, ?, ?, ?, 'open')""",
                    (package_id, dep_iso, compute_return_date(dep_iso, duration), capacity),
                )
            _sync_package_upcoming_dates_summary(g.db, package_id)
            audit(
                "Travel package updated",
                "package",
                package_id,
                {"title": pkg["title"], "price_paise": pkg["price_paise"], "capacity": pkg["capacity"]},
                {"title": title, "price_paise": price, "capacity": capacity, "image_file": final_image},
            )
        flash(f"Tour package '{title}' updated successfully.", "success")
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


@app.post("/packages/<int:package_id>/delete")
@permission_required("packages")
def delete_package(package_id: int) -> Any:
    """Permanently delete a tour package if no bookings reference it in the financial ledger."""
    try:
        with immediate_tx(g.db):
            pkg = g.db.execute(
                "SELECT id, title, destination, status FROM packages WHERE id=?", (package_id,)
            ).fetchone()
            if not pkg:
                abort(404)
            bkg_count = g.db.execute(
                "SELECT COUNT(*) FROM bookings WHERE package_id=?", (package_id,)
            ).fetchone()[0]
            if bkg_count > 0:
                raise ValueError(
                    f"Cannot delete '{pkg['title']}' because {bkg_count} booking(s) reference it in the ledger. Use Archive instead to hide it from travelers."
                )
            g.db.execute("DELETE FROM packages WHERE id=?", (package_id,))
            audit(
                "Tour package deleted permanently",
                "package",
                package_id,
                {"title": pkg["title"], "destination": pkg["destination"]},
                None,
            )
        flash(f"Tour plan '{pkg['title']}' has been permanently deleted.", "success")
    except ValueError as err:
        flash(str(err), "error")
    return redirect(safe_local_next(request.form.get("return_to")) or url_for("dashboard", view="packages"))


@app.post("/commissions")
@permission_required("commissions")
def update_commissions() -> Any:
    try:
        rates = []
        for level in range(1, 6):
            raw_v = request.form.get(f"level_{level}", "").strip()
            if level == 5 and not raw_v:
                value = Decimal("0")
            else:
                value = Decimal(raw_v)
            if not value.is_finite() or value < 0 or value > 100:
                raise ValueError("Commission rates must be between 0% and 100%.")
            rates.append((int(value * 100), level))
        if sum(rate for rate, _ in rates) > 10000:
            raise ValueError("The total across all commission levels cannot exceed 100%.")
        with g.db:
            for rate_bps, lvl in rates:
                g.db.execute(
                    """INSERT INTO commission_rules(level, rate_bps) VALUES (?, ?)
                       ON CONFLICT(level) DO UPDATE SET rate_bps = excluded.rate_bps""",
                    (lvl, rate_bps),
                )
            audit("Legacy commission rates updated", "commission_rules", "all-levels")
        flash("Commission level percentages saved. Existing ledger entries remain unchanged.", "success")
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
        dist1_pct = Decimal(request.form.get("dist1_pct", "5"))
        dist2_pct = Decimal(request.form.get("dist2_pct", "3"))
        dist3_pct = Decimal(request.form.get("dist3_pct", "2"))
        dist4_pct = Decimal(request.form.get("dist4_pct", "0"))
        max_depth = int(request.form.get("max_override_depth", "5"))

        for pct in (owner_pct, agent_pct, dist1_pct, dist2_pct, dist3_pct, dist4_pct):
            if not pct.is_finite() or pct < 0 or pct > 50:
                raise ValueError("Each commission share must be between 0% and 50%.")
        if not 0 <= max_depth <= 5:
            raise ValueError("Maximum override depth must be between 0 and 5.")
        total_pct = owner_pct + agent_pct + dist1_pct + dist2_pct + dist3_pct + dist4_pct
        if total_pct > 100:
            raise ValueError("Combined commission shares cannot exceed 100%.")

        vals = (
            pkg_id,
            int((owner_pct * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)),
            int((agent_pct * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)),
            int((dist1_pct * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)),
            int((dist2_pct * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)),
            int((dist3_pct * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)),
            int((dist4_pct * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)),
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
                   (package_id, owner_bps, agent_direct_bps, dist1_bps, dist2_bps, dist3_bps, dist4_bps, max_override_depth, is_active, updated_by)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)""",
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
                       proof_file=COALESCE(?, proof_file),
                       settlement_statement_ref=COALESCE(?, settlement_statement_ref)
                   WHERE id=?""",
                (new_status, g.user["id"], custom_utr, notes, uploaded_proof_name, uploaded_proof_name, stmt_ref, withdrawal_id),
            )
            ag_uid = g.db.execute("SELECT user_id FROM agents WHERE id=?", (withdrawal["agent_id"],)).fetchone()
            if ag_uid:
                create_notification(
                    g.db,
                    f"Withdrawal #{withdrawal_id} {new_status}",
                    f"Payout request for ₹{withdrawal['amount_paise'] / 100:,.0f} was marked {new_status}.",
                    user_id=ag_uid["user_id"],
                    link_url="/dashboard?view=wallet",
                    kind="success" if new_status == "completed" else "info",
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
            wt_cur = g.db.execute(
                """INSERT INTO wallet_transactions(agent_id, amount_paise, kind, reference, notes, created_by)
                   VALUES (?, ?, 'adjustment', ?, ?, ?)""",
                (agent_id, signed_amount, ref, notes, g.user["id"]),
            )
            g.db.execute(
                """INSERT INTO wallet_adjustments(agent_id, wallet_tx_id, direction, amount_paise, reason, status, approved_by)
                   VALUES (?, ?, ?, ?, ?, 'approved', ?)""",
                (agent_id, wt_cur.lastrowid, direction, amount, notes, g.user["id"]),
            )
            create_notification(
                g.db,
                f"Wallet {direction.title()} Applied ({ref})",
                f"₹{amount / 100:,.2f} {direction}ed by Finance Admin: {notes}",
                user_id=agent["user_id"],
                link_url="/dashboard?view=wallet",
                kind="info",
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


@app.get("/api/packages/<int:package_id>/departures")
@login_required
def api_package_departures(package_id: int) -> Any:
    """Return Admin-configured open future departures for a tour package."""
    pkg = g.db.execute(
        "SELECT id, title, destination, duration, price_paise, status FROM packages WHERE id=?",
        (package_id,),
    ).fetchone()
    if not pkg:
        return jsonify({"error": "Package not found"}), 404
    deps = _get_bookable_departures(g.db, package_id=package_id, include_unavailable=False) if pkg["status"] == "active" else []
    return jsonify({
        "package_id": pkg["id"],
        "title": pkg["title"],
        "destination": pkg["destination"],
        "duration": pkg["duration"],
        "price_paise": pkg["price_paise"],
        "status": pkg["status"],
        "departures": deps,
    })


@app.post("/admin/departures")
@permission_required("departures")
def manage_departure() -> Any:
    """Create or update a calendar departure inventory slot and seat capacity."""
    departure_id = request.form.get("departure_id", type=int)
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
            existing = None
            if departure_id:
                existing = g.db.execute(
                    "SELECT * FROM package_departures WHERE id=? AND package_id=?",
                    (departure_id, package_id),
                ).fetchone()
            if not existing:
                existing = g.db.execute(
                    "SELECT * FROM package_departures WHERE package_id=? AND departure_date=?",
                    (package_id, departure_date),
                ).fetchone()
            if existing:
                used = existing["confirmed_seats"] + existing["pending_seats"]
                if capacity < used:
                    raise ValueError(f"Capacity cannot be less than {used} already reserved/confirmed seats.")
                if departure_date != existing["departure_date"]:
                    if used > 0 or g.db.execute("SELECT 1 FROM bookings WHERE departure_id=? LIMIT 1", (existing["id"],)).fetchone():
                        raise ValueError("Cannot move the calendar date of a departure that already has bookings.")
                    if g.db.execute(
                        "SELECT 1 FROM package_departures WHERE package_id=? AND departure_date=? AND id!=?",
                        (package_id, departure_date, existing["id"]),
                    ).fetchone():
                        raise ValueError(f"A departure on {departure_date} already exists for {pkg['title']}.")
                g.db.execute(
                    "UPDATE package_departures SET departure_date=?, return_date=?, capacity=?, status=? WHERE id=?",
                    (departure_date, return_date, capacity, status, existing["id"]),
                )
                audit(
                    f"Departure {departure_date} updated for {pkg['title']}",
                    "package_departure",
                    existing["id"],
                    {"departure_date": existing["departure_date"], "capacity": existing["capacity"], "status": existing["status"]},
                    {"departure_date": departure_date, "capacity": capacity, "status": status},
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
            _sync_package_upcoming_dates_summary(g.db, package_id)
        flash(f"Departure schedule saved for {pkg['title']} on {departure_date} ({capacity} seats, {status}).", "success")
    except ValueError as err:
        flash(str(err), "error")
    return redirect(url_for("dashboard", view="departures"))


@app.post("/admin/departures/<int:departure_id>/delete")
@permission_required("departures")
def delete_departure(departure_id: int) -> Any:
    """Delete an unused departure slot permanently and synchronize package dates."""
    try:
        with immediate_tx(g.db):
            dep = g.db.execute(
                """SELECT d.*, p.title FROM package_departures d
                   JOIN packages p ON p.id=d.package_id WHERE d.id=?""",
                (departure_id,),
            ).fetchone()
            if not dep:
                abort(404)
            bkg_cnt = g.db.execute(
                "SELECT COUNT(*) FROM bookings WHERE departure_id=? OR (package_id=? AND travel_date=?)",
                (departure_id, dep["package_id"], dep["departure_date"]),
            ).fetchone()[0]
            if bkg_cnt > 0 or (dep["confirmed_seats"] + dep["pending_seats"]) > 0:
                raise ValueError(
                    f"Cannot delete departure {dep['departure_date']} because {max(bkg_cnt, dep['confirmed_seats'] + dep['pending_seats'])} booking(s) reference it. Set status to Closed or Cancelled instead."
                )
            g.db.execute("DELETE FROM package_departures WHERE id=?", (departure_id,))
            _sync_package_upcoming_dates_summary(g.db, dep["package_id"])
            audit(
                f"Departure {dep['departure_date']} deleted for {dep['title']}",
                "package_departure",
                departure_id,
                {"departure_date": dep["departure_date"], "capacity": dep["capacity"]},
                None,
            )
        flash(f"Removed departure {dep['departure_date']} from {dep['title']}.", "success")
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
            if g.db.execute("SELECT 1 FROM users WHERE LOWER(email)=LOWER(?) AND role='admin'", (email,)).fetchone():
                raise ValueError("An admin user with that email already exists.")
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
            g.db.execute(
                "UPDATE bookings SET payment_status='refunded' WHERE id=?",
                (booking_id,),
            )
            g.db.execute(
                """INSERT INTO payment_transactions(booking_id, tx_ref, gateway, payment_method, amount_paise, gateway_fee_paise, status)
                   VALUES (?, ?, 'TravelEasyPay', ?, ?, 0, 'refunded')""",
                (booking_id, ref_code, refund_method, amount),
            )
            create_notification(
                g.db,
                f"Refund Issued ({b['reference']})",
                f"Refund of ₹{amount / 100:,.2f} recorded via {refund_method} (Ref: {ref_code}).",
                user_id=b["customer_id"],
                link_url=f"/bookings/{b['reference']}/voucher",
                kind="success",
            )
            cust_r = g.db.execute("SELECT name, email FROM users WHERE id=?", (b["customer_id"],)).fetchone()
            _notify_query_and_activity_emails(
                g.db,
                customer_email=(b["guest_email"] or (cust_r["email"] if cust_r else None)),
                customer_name=(b["guest_name"] or (cust_r["name"] if cust_r else "Traveller")),
                email_type="booking_refund",
                title=f"Refund Processed: #{b['reference']} (₹{amount / 100:,.0f})",
                summary_lines=[
                    f"Booking Ref: #{b['reference']}",
                    f"Refund Reference: {ref_code}",
                    f"Amount Refunded: ₹{amount / 100:,.2f}",
                    f"Refund Channel: {refund_method}",
                    f"Reason: {reason}",
                ],
                booking_id=booking_id,
                booking_ref=b["reference"],
            )
        flash(f"Refund of ₹{(amount/100):,.2f} recorded cleanly (Ref: {ref_code}).", "success")
    except ValueError as err:
        flash(str(err), "error")
    return redirect(url_for("dashboard", view="booking_detail", id=booking_id))


def _save_kyc_upload(agent_id: int, file_storage: Any) -> str | None:
    """Validate and store an uploaded KYC document for a partner agent."""
    if not file_storage or not getattr(file_storage, "filename", None):
        return None
    ext = Path(secure_filename(file_storage.filename)).suffix.lower()
    if ext not in ALLOWED_PROOF_EXTS:
        raise ValueError("KYC document must be PNG, JPG, or PDF.")
    kyc_dir = UPLOAD_DIR / "kyc_docs"
    kyc_dir.mkdir(parents=True, exist_ok=True)
    fname = f"kyc_a{agent_id}_{secrets.token_hex(6)}{ext}"
    file_storage.save(kyc_dir / fname)
    return fname


@app.post("/admin/partners/<int:agent_id>/kyc")
@permission_required("agent_manage")
def verify_partner_kyc(agent_id: int) -> Any:
    """Update partner KYC verification status, document metadata, and notes with admin attribution."""
    kyc_status = request.form.get("kyc_status", "verified").strip().lower()
    kyc_notes = request.form.get("kyc_notes", "").strip()[:240]
    kyc_doc_type = request.form.get("kyc_doc_type", "").strip()[:60]
    kyc_doc_number = request.form.get("kyc_doc_number", "").strip()[:80]
    partner_notes = request.form.get("notes", "").strip()[:500]
    if kyc_status not in ("pending", "verified", "rejected"):
        abort(400)
    try:
        uploaded_kyc_name = _save_kyc_upload(agent_id, request.files.get("kyc_doc_file"))
        with immediate_tx(g.db):
            ag = g.db.execute("SELECT a.*, u.name FROM agents a JOIN users u ON u.id=a.user_id WHERE a.id=?", (agent_id,)).fetchone()
            if not ag:
                abort(404)
            prev = ag["kyc_status"] if "kyc_status" in ag.keys() else "pending"
            g.db.execute(
                """UPDATE agents
                   SET kyc_status=?,
                       kyc_notes=?,
                       kyc_doc_type=COALESCE(NULLIF(?, ''), kyc_doc_type),
                       kyc_doc_number=COALESCE(NULLIF(?, ''), kyc_doc_number),
                       kyc_doc_file=COALESCE(?, kyc_doc_file),
                       notes=COALESCE(NULLIF(?, ''), notes),
                       kyc_verified_by=?,
                       kyc_verified_at=datetime('now')
                   WHERE id=?""",
                (
                    kyc_status,
                    kyc_notes or None,
                    kyc_doc_type,
                    kyc_doc_number,
                    uploaded_kyc_name,
                    partner_notes,
                    g.user["id"],
                    agent_id,
                ),
            )
            create_notification(
                g.db,
                f"Partner KYC {kyc_status.title()} ({ag['code']})",
                f"KYC verification status set to {kyc_status}. {kyc_notes}".strip(),
                user_id=ag["user_id"],
                link_url="/dashboard?view=overview",
                kind="success" if kyc_status == "verified" else ("danger" if kyc_status == "rejected" else "info"),
            )
            audit(
                f"Partner KYC updated to {kyc_status} ({ag['code']})",
                "agent_kyc",
                agent_id,
                {"kyc_status": prev},
                {"kyc_status": kyc_status, "notes": kyc_notes or None, "doc_type": kyc_doc_type or None, "doc_file": bool(uploaded_kyc_name)},
            )
        flash(f"Updated KYC for {ag['name']} ({ag['code']}) to {kyc_status}.", "success")
    except ValueError as err:
        flash(str(err), "error")
    return redirect(url_for("dashboard", view="agent_detail", id=agent_id))


@app.post("/partner/kyc-upload")
@roles_required("agent")
def partner_self_kyc_upload() -> Any:
    """Allow a partner agent to upload or update their own KYC document."""
    ag = get_my_agent()
    if not ag:
        abort(403)
    kyc_doc_type = request.form.get("kyc_doc_type", "").strip()[:60]
    kyc_doc_number = request.form.get("kyc_doc_number", "").strip()[:80]
    try:
        if not kyc_doc_type or not kyc_doc_number:
            raise ValueError("Specify document type (PAN / Aadhaar / GST) and document number.")
        uploaded_kyc_name = _save_kyc_upload(ag["id"], request.files.get("kyc_doc_file"))
        if not uploaded_kyc_name and not ag["kyc_doc_file"]:
            raise ValueError("Upload a clear KYC document file (PNG, JPG, or PDF).")
        with immediate_tx(g.db):
            g.db.execute(
                """UPDATE agents
                   SET kyc_doc_type=?, kyc_doc_number=?, kyc_doc_file=COALESCE(?, kyc_doc_file),
                       kyc_status=CASE WHEN kyc_status='verified' THEN 'verified' ELSE 'pending' END
                   WHERE id=?""",
                (kyc_doc_type, kyc_doc_number, uploaded_kyc_name, ag["id"]),
            )
            create_notification(
                g.db,
                f"KYC Document Submitted ({ag['code']})",
                f"Partner submitted {kyc_doc_type} document for verification.",
                role_scope="admin",
                link_url=f"/dashboard?view=agent_detail&id={ag['id']}",
                kind="info",
            )
            audit(
                f"Partner uploaded KYC document ({kyc_doc_type})",
                "agent_kyc",
                ag["id"],
                None,
                {"doc_type": kyc_doc_type, "has_file": True},
            )
        flash("KYC details and document saved cleanly.", "success")
    except ValueError as err:
        flash(str(err), "error")
    return redirect(url_for("dashboard", view="overview"))


@app.get("/admin/partners/<int:agent_id>/kyc-doc")
@login_required
def download_partner_kyc_doc(agent_id: int) -> Any:
    ag = g.db.execute("SELECT * FROM agents WHERE id=?", (agent_id,)).fetchone()
    if not ag or not ag["kyc_doc_file"]:
        abort(404)
    allowed = g.user["role"] == "admin" and any(has_permission(p) for p in ("agents", "agent_manage", "security"))
    if not allowed and g.user["role"] == "agent":
        me = get_my_agent()
        allowed = bool(me and me["id"] == agent_id)
    if not allowed:
        abort(403)
    target = (UPLOAD_DIR / "kyc_docs" / ag["kyc_doc_file"]).resolve()
    if not target.is_file() or (UPLOAD_DIR / "kyc_docs").resolve() not in target.parents:
        abort(404)
    return send_file(target, as_attachment=True, download_name=ag["kyc_doc_file"])


@app.post("/bookings/<int:booking_id>/passengers")
@login_required
def add_booking_passenger(booking_id: int) -> Any:
    """Add a passenger manifest entry to an existing booking."""
    full_name = request.form.get("full_name", "").strip()[:80]
    age = request.form.get("age", type=int)
    gender = request.form.get("gender", "").strip()[:20] or None
    id_type = request.form.get("id_type", "").strip()[:40] or None
    id_number = request.form.get("id_number", "").strip()[:60] or None
    return_to = safe_local_next(request.form.get("return_to"))
    b_ref: str | None = None
    try:
        with immediate_tx(g.db):
            b = g.db.execute("SELECT * FROM bookings WHERE id=?", (booking_id,)).fetchone()
            if not b:
                abort(404)
            b_ref = b["reference"]
            if g.user["role"] == "customer" and b["customer_id"] != g.user["id"]:
                abort(403)
            elif g.user["role"] == "agent":
                ag = get_my_agent()
                if not ag or b["agent_id"] != ag["id"]:
                    abort(403)
            elif g.user["role"] == "admin" and not has_permission("bookings"):
                abort(403)
            if not full_name or len(full_name) < 2:
                raise ValueError("Enter a valid passenger full name.")
            if age is not None and not 0 <= age <= 120:
                raise ValueError("Enter a valid passenger age between 0 and 120.")
            g.db.execute(
                """INSERT INTO booking_passengers(booking_id, full_name, age, gender, id_type, id_number)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (booking_id, full_name, age, gender, id_type, id_number),
            )
            audit(
                f"Passenger {full_name} added to booking {b['reference']}",
                "booking",
                b["reference"],
                None,
                {"passenger": full_name, "id_type": id_type},
            )
        flash(f"Added passenger {full_name} to manifest.", "success")
    except ValueError as err:
        flash(str(err), "error")
    if return_to:
        return redirect(return_to)
    if g.user["role"] == "admin":
        return redirect(url_for("dashboard", view="booking_detail", id=booking_id))
    if b_ref:
        return redirect(url_for("booking_voucher", reference=b_ref))
    return redirect(url_for("dashboard", view="bookings"))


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
            if g.db.execute("SELECT 1 FROM users WHERE LOWER(email)=LOWER(?) AND role='agent'", (email,)).fetchone():
                raise ValueError("A partner account with that email already exists.")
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
            if category == "operating_expense":
                vendor = request.form.get("vendor", "").strip()[:120] or None
                exp_cat = request.form.get("expense_category", "General Operations").strip()[:60] or "General Operations"
                g.db.execute(
                    """INSERT INTO operating_expenses(expense_date, category, vendor, description, amount_paise, reference, created_by)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (entry_date, exp_cat, vendor, description, amount, ref_val, g.user["id"]),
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
    """Save report and clear ONLY bookings older than 90 days in [m_start, m_end] after download-first confirmation."""
    m_start, m_end = _resolve_cycle_dates(request.form.get("m_start"), request.form.get("m_end"))
    confirm_text = request.form.get("confirm_text", "").strip().upper()
    downloaded = session.get("monthly_archive_downloaded") or {}
    cutoff_90d = (date.today() - timedelta(days=BOOKING_ACTIVE_WINDOW_DAYS)).isoformat()

    if m_end >= cutoff_90d:
        flash(
            f"All View Booking and Analytics data must stay retained for at least {BOOKING_ACTIVE_WINDOW_DAYS} days (cutoff {cutoff_90d}). Recent records cannot be erased.",
            "error",
        )
        return redirect(url_for("dashboard", view="monthly_archive", m_start=m_start, m_end=m_end))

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


# ==============================================================================
# PHASE 5 ROUTES: CRM, SUPPLIERS, MARKETING, COUPONS, SEO & NOTIFICATIONS
# ==============================================================================

@app.post("/admin/crm/leads")
@permission_required("crm")
def create_crm_lead() -> Any:
    name = request.form.get("name", "").strip()[:80]
    email = request.form.get("email", "").strip().lower()[:120]
    phone = request.form.get("phone", "").strip()[:30]
    source = request.form.get("source", "Website").strip()[:40] or "Website"
    package_id = request.form.get("package_id", type=int)
    assigned_to = request.form.get("assigned_to", type=int) or g.user["id"]
    budget_raw = request.form.get("budget", "").strip()
    notes = request.form.get("notes", "").strip()[:500]
    return_tab = request.form.get("crm_tab", "enquiry").strip().lower() or "enquiry"
    if return_tab not in ("enquiry", "walk_in_queries", "customized_tours", "online_leads"):
        return_tab = "enquiry"
    try:
        if len(name) < 2:
            raise ValueError("Lead name must be at least 2 characters.")
        budget_paise = money_to_paise(budget_raw) if budget_raw else 0
        with immediate_tx(g.db):
            cur = g.db.execute(
                """INSERT INTO crm_leads(name, email, phone, source, interested_package_id, assigned_to, budget_paise, notes)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (name, email or None, phone or None, source, package_id, assigned_to, budget_paise, notes or None),
            )
            create_notification(
                g.db,
                f"New CRM Lead: {name}",
                f"Source: {source}. Assigned for follow-up.",
                user_id=assigned_to,
                link_url=f"/dashboard?view=crm&crm_tab={return_tab}",
                kind="info",
            )
            audit(f"CRM lead created: {name}", "crm_lead", cur.lastrowid, None, {"source": source, "assigned_to": assigned_to})
        flash(f"Added CRM query/lead '{name}' ({source}) cleanly.", "success")
    except ValueError as err:
        flash(str(err), "error")
    return redirect(url_for("dashboard", view="crm", crm_tab=return_tab))


@app.post("/admin/crm/leads/<int:lead_id>/update")
@permission_required("crm")
def update_crm_lead(lead_id: int) -> Any:
    stage = request.form.get("stage", "contacted").strip().lower()
    assigned_to = request.form.get("assigned_to", type=int)
    notes = request.form.get("notes", "").strip()[:500]
    return_tab = request.form.get("crm_tab", "enquiry").strip().lower() or "enquiry"
    if stage not in ("new", "contacted", "qualified", "quoted", "won", "lost"):
        abort(400)
    with immediate_tx(g.db):
        lead = g.db.execute("SELECT * FROM crm_leads WHERE id=?", (lead_id,)).fetchone()
        if not lead:
            abort(404)
        g.db.execute(
            """UPDATE crm_leads
               SET stage=?, assigned_to=COALESCE(?, assigned_to),
                   notes=CASE WHEN ?!='' THEN ? ELSE notes END,
                   updated_at=datetime('now')
               WHERE id=?""",
            (stage, assigned_to, notes, notes, lead_id),
        )
        audit(
            f"CRM lead #{lead_id} updated to {stage}",
            "crm_lead",
            lead_id,
            {"stage": lead["stage"]},
            {"stage": stage, "assigned_to": assigned_to or lead["assigned_to"]},
        )
    flash(f"Updated lead '{lead['name']}' stage to {stage.title()}.", "success")
    return redirect(url_for("dashboard", view="crm", crm_tab=return_tab))


@app.post("/admin/crm/leads/<int:lead_id>/followup")
@permission_required("crm")
def add_crm_followup(lead_id: int) -> Any:
    followup_type = request.form.get("followup_type", "call").strip()[:30] or "call"
    summary = request.form.get("summary", "").strip()[:400]
    next_date = request.form.get("next_followup_date", "").strip()[:20] or None
    return_tab = request.form.get("crm_tab", "enquiry").strip().lower() or "enquiry"
    try:
        if len(summary) < 4:
            raise ValueError("Provide a follow-up summary of at least 4 characters.")
        with immediate_tx(g.db):
            lead = g.db.execute("SELECT * FROM crm_leads WHERE id=?", (lead_id,)).fetchone()
            if not lead:
                abort(404)
            g.db.execute(
                """INSERT INTO crm_followups(lead_id, actor_id, followup_type, summary, next_followup_date)
                   VALUES (?, ?, ?, ?, ?)""",
                (lead_id, g.user["id"], followup_type, summary, next_date),
            )
            if lead["stage"] == "new":
                g.db.execute("UPDATE crm_leads SET stage='contacted', updated_at=datetime('now') WHERE id=?", (lead_id,))
            else:
                g.db.execute("UPDATE crm_leads SET updated_at=datetime('now') WHERE id=?", (lead_id,))
            audit(f"CRM follow-up logged on lead #{lead_id}", "crm_lead", lead_id, None, {"type": followup_type, "next_date": next_date})
        flash(f"Follow-up logged for {lead['name']}.", "success")
    except ValueError as err:
        flash(str(err), "error")
    return redirect(url_for("dashboard", view="crm", crm_tab=return_tab))


@app.post("/admin/crm/leads/<int:lead_id>/quotation")
@permission_required("crm")
def create_crm_quotation(lead_id: int) -> Any:
    package_id = request.form.get("package_id", type=int)
    supplier_id = request.form.get("supplier_id", type=int)
    quote_category = request.form.get("quote_category", "package_quotation").strip().lower()
    if quote_category not in (
        "supplier_quotation", "package_quotation", "group_quotation",
        "hotel_quotation", "flight_quotation", "car_rental_quotation",
    ):
        quote_category = "package_quotation"
    travellers = max(1, min(500, request.form.get("travellers", type=int) or 2))
    valid_until = request.form.get("valid_until", "").strip()[:20] or None
    notes = request.form.get("notes", "").strip()[:400]
    custom_requirements = request.form.get("custom_requirements", "").strip()[:500]
    details_note = request.form.get("details_summary", "").strip()[:240]
    extra_amount_raw = request.form.get("extra_amount", "").strip()
    return_tab = request.form.get("crm_tab", quote_category).strip() or quote_category
    try:
        extra_paise = money_to_paise(extra_amount_raw) if extra_amount_raw and float(extra_amount_raw) > 0 else 0
    except Exception:
        extra_paise = 0
    try:
        with immediate_tx(g.db):
            lead = g.db.execute("SELECT * FROM crm_leads WHERE id=?", (lead_id,)).fetchone()
            if not lead:
                abort(404)
            eff_pkg_id = package_id or lead["interested_package_id"]
            pkg_row = (
                g.db.execute(
                    """SELECT p.*, d.stay_type, d.meal_plan, d.transport
                       FROM packages p LEFT JOIN package_details d ON d.package_id=p.id
                       WHERE p.id=?""",
                    (eff_pkg_id,),
                ).fetchone()
                if eff_pkg_id
                else None
            )
            amt_raw = request.form.get("amount", "").strip()
            if amt_raw:
                quoted_paise = money_to_paise(amt_raw)
            elif pkg_row:
                quoted_paise = (int(pkg_row["price_paise"]) * travellers) + extra_paise
            else:
                raise ValueError("Enter a valid quote amount or select a package.")

            prefix_map = {
                "supplier_quotation": "QT-SUP",
                "package_quotation": "QT-PKG",
                "group_quotation": "QT-GRP",
                "hotel_quotation": "QT-HTL",
                "flight_quotation": "QT-FLT",
                "car_rental_quotation": "QT-CAR",
            }
            q_ref = f"{prefix_map.get(quote_category, 'QT')}-{secrets.token_hex(3).upper()}"
            eff_reqs = custom_requirements or (lead["notes"] if not details_note else "")
            pkg_specs = (
                f"{pkg_row['title']} ({pkg_row['destination']}, {pkg_row['duration']})"
                if pkg_row
                else ""
            )
            summary_txt = details_note or pkg_specs or quote_category.replace("_", " ").title()
            details_json = json.dumps({
                "summary": summary_txt,
                "package_title": pkg_row["title"] if pkg_row else None,
                "custom_requirements": eff_reqs or None,
                "extra_paise": extra_paise,
            })
            note_parts = [p for p in [summary_txt, (f"Custom Req: {eff_reqs}" if eff_reqs else ""), notes] if p]
            display_notes = " | ".join(note_parts)[:450] or None
            g.db.execute(
                """INSERT INTO crm_quotations(lead_id, quote_ref, package_id, travellers, quoted_paise, valid_until, notes, status, created_by, quote_category, supplier_id, details_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'sent', ?, ?, ?, ?)""",
                (lead_id, q_ref, eff_pkg_id, travellers, quoted_paise, valid_until, display_notes, g.user["id"], quote_category, supplier_id, details_json),
            )
            if pkg_row and not lead["interested_package_id"]:
                g.db.execute("UPDATE crm_leads SET interested_package_id=? WHERE id=?", (pkg_row["id"], lead_id))
            if lead["stage"] in ("new", "contacted", "qualified"):
                g.db.execute("UPDATE crm_leads SET stage='quoted', updated_at=datetime('now') WHERE id=?", (lead_id,))
            audit(f"CRM {quote_category} {q_ref} created for lead #{lead_id}", "crm_quotation", q_ref, None, {"quoted_paise": quoted_paise, "category": quote_category, "package_id": eff_pkg_id})
        flash(f"Quotation {q_ref} (₹{quoted_paise / 100:,.0f}) issued & synced for {lead['name']}.", "success")
    except ValueError as err:
        flash(str(err), "error")
    return redirect(url_for("dashboard", view="crm", crm_tab=return_tab))


@app.post("/inquiries/<int:inquiry_id>/to-lead")
@permission_required("inquiries", "crm")
def convert_inquiry_to_lead(inquiry_id: int) -> Any:
    with immediate_tx(g.db):
        inq = g.db.execute("SELECT * FROM contact_inquiries WHERE id=?", (inquiry_id,)).fetchone()
        if not inq:
            abort(404)
        cur = g.db.execute(
            """INSERT INTO crm_leads(name, email, source, assigned_to, notes)
               VALUES (?, ?, 'Contact Inquiry', ?, ?)""",
            (inq["name"], inq["email"], g.user["id"], f"[{inq['subject']}] {inq['message'][:300]}"),
        )
        g.db.execute("UPDATE contact_inquiries SET status='resolved' WHERE id=?", (inquiry_id,))
        audit(f"Inquiry #{inquiry_id} promoted to CRM Lead #{cur.lastrowid}", "crm_lead", cur.lastrowid)
    flash(f"Promoted inquiry from {inq['name']} to CRM Lead #{cur.lastrowid}.", "success")
    return redirect(url_for("dashboard", view="crm"))


@app.post("/admin/suppliers")
@permission_required("suppliers")
def create_supplier() -> Any:
    name = request.form.get("name", "").strip()[:100]
    category = request.form.get("category", "Hotel / Resort").strip()[:60]
    contact_person = request.form.get("contact_person", "").strip()[:80]
    email = request.form.get("email", "").strip().lower()[:120]
    phone = request.form.get("phone", "").strip()[:30]
    city = request.form.get("city", "").strip()[:60]
    gstin = request.form.get("gstin", "").strip().upper()[:20]
    notes = request.form.get("notes", "").strip()[:400]
    try:
        if len(name) < 2:
            raise ValueError("Supplier name must be at least 2 characters.")
        with immediate_tx(g.db):
            cur = g.db.execute(
                """INSERT INTO suppliers(name, category, contact_person, email, phone, city, gstin, notes)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (name, category, contact_person or None, email or None, phone or None, city or None, gstin or None, notes or None),
            )
            audit(f"Supplier added: {name} ({category})", "supplier", cur.lastrowid)
        flash(f"Supplier '{name}' added cleanly.", "success")
    except ValueError as err:
        flash(str(err), "error")
    return redirect(url_for("dashboard", view="suppliers"))


@app.post("/admin/suppliers/<int:supplier_id>/toggle")
@permission_required("suppliers")
def toggle_supplier_status(supplier_id: int) -> Any:
    with immediate_tx(g.db):
        sup = g.db.execute("SELECT * FROM suppliers WHERE id=?", (supplier_id,)).fetchone()
        if not sup:
            abort(404)
        nxt = "inactive" if sup["status"] == "active" else "active"
        g.db.execute("UPDATE suppliers SET status=? WHERE id=?", (nxt, supplier_id))
        audit(f"Supplier {sup['name']} set {nxt}", "supplier", supplier_id, sup["status"], nxt)
    flash(f"Supplier '{sup['name']}' is now {nxt}.", "success")
    return redirect(url_for("dashboard", view="suppliers"))


@app.post("/admin/suppliers/agreements")
@permission_required("suppliers")
def create_supplier_agreement() -> Any:
    supplier_id = request.form.get("supplier_id", type=int)
    package_id = request.form.get("package_id", type=int)
    title = request.form.get("title", "").strip()[:120]
    valid_from = request.form.get("valid_from", "").strip()[:20] or None
    valid_to = request.form.get("valid_to", "").strip()[:20] or None
    terms = request.form.get("terms", "").strip()[:400]
    try:
        if not supplier_id or len(title) < 3:
            raise ValueError("Select a supplier and provide an agreement title.")
        rate_paise = money_to_paise(request.form.get("rate", "0")) if request.form.get("rate", "").strip() else 0
        with immediate_tx(g.db):
            if not g.db.execute("SELECT 1 FROM suppliers WHERE id=?", (supplier_id,)).fetchone():
                raise ValueError("Supplier not found.")
            cur = g.db.execute(
                """INSERT INTO supplier_agreements(supplier_id, package_id, title, rate_paise, valid_from, valid_to, terms)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (supplier_id, package_id, title, rate_paise, valid_from, valid_to, terms or None),
            )
            audit(f"Supplier agreement added: {title}", "supplier_agreement", cur.lastrowid)
        flash(f"Agreement '{title}' saved cleanly.", "success")
    except ValueError as err:
        flash(str(err), "error")
    return redirect(url_for("dashboard", view="suppliers"))


@app.post("/admin/suppliers/payments")
@permission_required("suppliers")
def create_supplier_payment() -> Any:
    supplier_id = request.form.get("supplier_id", type=int)
    booking_id = request.form.get("booking_id", type=int)
    payment_date = request.form.get("payment_date", date.today().isoformat()).strip()
    payment_method = request.form.get("payment_method", "NEFT / Bank").strip()[:60] or "NEFT / Bank"
    reference = request.form.get("reference", "").strip()[:60]
    notes = request.form.get("notes", "").strip()[:300]
    try:
        date.fromisoformat(payment_date)
        if not supplier_id:
            raise ValueError("Select a valid supplier.")
        amount_paise = money_to_paise(request.form.get("amount", ""))
        ref_val = reference or f"SUP-{secrets.token_hex(4).upper()}"
        with immediate_tx(g.db):
            sup = g.db.execute("SELECT * FROM suppliers WHERE id=?", (supplier_id,)).fetchone()
            if not sup:
                raise ValueError("Supplier not found.")
            cur = g.db.execute(
                """INSERT INTO supplier_payments(supplier_id, booking_id, amount_paise, payment_date, reference, payment_method, notes, created_by)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (supplier_id, booking_id, amount_paise, payment_date, ref_val, payment_method, notes or None, g.user["id"]),
            )
            # Mirror into finance_entries for 4-way P&L reconciliation consistency
            g.db.execute(
                """INSERT INTO finance_entries(entry_date, category, booking_id, description, amount_paise, reference, created_by)
                   VALUES (?, 'supplier_payment', ?, ?, ?, ?, ?)""",
                (payment_date, booking_id, f"Supplier Payout to {sup['name']} ({notes or payment_method})", amount_paise, ref_val, g.user["id"]),
            )
            audit(f"Supplier payment {ref_val} logged to {sup['name']}", "supplier_payment", cur.lastrowid, None, {"amount_paise": amount_paise})
        flash(f"Supplier payment of ₹{amount_paise / 100:,.2f} to {sup['name']} recorded & synced to Finance P&L.", "success")
    except ValueError as err:
        flash(str(err), "error")
    return redirect(url_for("dashboard", view="suppliers"))


@app.post("/admin/marketing/banners")
@permission_required("marketing")
def create_marketing_banner() -> Any:
    title = request.form.get("title", "").strip()[:120]
    subtitle = request.form.get("subtitle", "").strip()[:240]
    cta_label = request.form.get("cta_label", "Explore Trips").strip()[:40] or "Explore Trips"
    cta_url = request.form.get("cta_url", "#trips").strip()[:160] or "#trips"
    badge_text = request.form.get("badge_text", "SEASONAL OFFER").strip()[:30] or "OFFER"
    sort_order = request.form.get("sort_order", type=int) or 1
    try:
        if len(title) < 3:
            raise ValueError("Banner headline must be at least 3 characters.")
        with immediate_tx(g.db):
            cur = g.db.execute(
                """INSERT INTO marketing_banners(title, subtitle, cta_label, cta_url, badge_text, is_active, sort_order)
                   VALUES (?, ?, ?, ?, ?, 1, ?)""",
                (title, subtitle or None, cta_label, cta_url, badge_text, sort_order),
            )
            audit(f"Marketing banner created: {title}", "marketing_banner", cur.lastrowid)
        flash(f"Published homepage banner '{title}'.", "success")
    except ValueError as err:
        flash(str(err), "error")
    return redirect(url_for("dashboard", view="marketing"))


@app.post("/admin/marketing/banners/<int:banner_id>/toggle")
@permission_required("marketing")
def toggle_marketing_banner(banner_id: int) -> Any:
    with immediate_tx(g.db):
        b = g.db.execute("SELECT * FROM marketing_banners WHERE id=?", (banner_id,)).fetchone()
        if not b:
            abort(404)
        nxt = 0 if b["is_active"] else 1
        g.db.execute("UPDATE marketing_banners SET is_active=? WHERE id=?", (nxt, banner_id))
        audit(f"Marketing banner #{banner_id} {'activated' if nxt else 'paused'}", "marketing_banner", banner_id)
    flash(f"Banner '{b['title']}' {'activated' if nxt else 'paused'}.", "success")
    return redirect(url_for("dashboard", view="marketing"))


@app.post("/admin/marketing/coupons")
@permission_required("marketing")
def create_coupon() -> Any:
    code = request.form.get("code", "").strip().upper()[:30]
    discount_type = request.form.get("discount_type", "percent").strip().lower()
    raw_val = request.form.get("discount_value", "").strip()
    max_disc_raw = request.form.get("max_discount", "").strip()
    min_bkg_raw = request.form.get("min_booking", "").strip()
    usage_limit = max(1, min(100000, request.form.get("usage_limit", type=int) or 100))
    valid_from = request.form.get("valid_from", "").strip()[:20] or None
    valid_to = request.form.get("valid_to", "").strip()[:20] or None
    try:
        if not re.match(r"^[A-Z0-9_-]{3,24}$", code):
            raise ValueError("Coupon code must be 3-24 alphanumeric/dash characters.")
        if discount_type not in ("percent", "flat"):
            raise ValueError("Discount type must be percent or flat.")
        if discount_type == "percent":
            if not raw_val.isdigit() or not 1 <= int(raw_val) <= 75:
                raise ValueError("Percentage coupon value must be between 1% and 75%.")
            discount_value = int(raw_val)
        else:
            discount_value = money_to_paise(raw_val)
        max_discount_paise = money_to_paise(max_disc_raw) if max_disc_raw else 0
        min_booking_paise = money_to_paise(min_bkg_raw) if min_bkg_raw else 0
        with immediate_tx(g.db):
            if g.db.execute("SELECT 1 FROM coupons WHERE UPPER(code)=?", (code,)).fetchone():
                raise ValueError(f"Coupon '{code}' already exists.")
            cur = g.db.execute(
                """INSERT INTO coupons(code, discount_type, discount_value, max_discount_paise, min_booking_paise, usage_limit, valid_from, valid_to)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (code, discount_type, discount_value, max_discount_paise, min_booking_paise, usage_limit, valid_from, valid_to),
            )
            audit(f"Promo coupon created: {code}", "coupon", cur.lastrowid, None, {"type": discount_type, "value": discount_value})
        flash(f"Coupon '{code}' created cleanly.", "success")
    except ValueError as err:
        flash(str(err), "error")
    return redirect(url_for("dashboard", view="marketing"))


@app.post("/admin/marketing/coupons/<int:coupon_id>/toggle")
@permission_required("marketing")
def toggle_coupon(coupon_id: int) -> Any:
    with immediate_tx(g.db):
        c = g.db.execute("SELECT * FROM coupons WHERE id=?", (coupon_id,)).fetchone()
        if not c:
            abort(404)
        nxt = 0 if c["is_active"] else 1
        g.db.execute("UPDATE coupons SET is_active=? WHERE id=?", (nxt, coupon_id))
        audit(f"Coupon {c['code']} {'enabled' if nxt else 'disabled'}", "coupon", coupon_id)
    flash(f"Coupon '{c['code']}' {'enabled' if nxt else 'disabled'}.", "success")
    return redirect(url_for("dashboard", view="marketing"))


@app.get("/api/coupons/validate")
def api_validate_coupon() -> Any:
    code = request.args.get("code", "").strip()
    subtotal_paise = request.args.get("subtotal_paise", type=int) or 0
    allowed_ids = {int(g.user["id"])} if g.user else None
    is_adm = bool(g.user and g.user["role"] == "admin")
    coupon, discount_paise, err = _validate_and_compute_coupon(
        g.db,
        code,
        subtotal_paise,
        allowed_user_ids=allowed_ids,
        is_admin=is_adm,
    )
    if err or not coupon:
        return jsonify({"valid": False, "error": err or "Enter a coupon code.", "discount_paise": 0}), 200
    return jsonify({
        "valid": True,
        "code": coupon["code"],
        "discount_paise": discount_paise,
        "final_paise": max(50000, subtotal_paise - discount_paise),
    })


RAZORPAY_ORDER_TTL_SECONDS = 300  # 5-minute strict payment expiry window


def _get_razorpay_credentials(db: sqlite3.Connection | None = None) -> tuple[str, str]:
    """Read Razorpay API credentials from Admin app_settings (when saved in UI), env vars, or live .env file."""
    conn = db or getattr(g, "db", None)
    if conn is not None:
        try:
            row = conn.execute(
                "SELECT setting_value FROM app_settings WHERE setting_key='razorpay_config'"
            ).fetchone()
            if row and row["setting_value"]:
                cfg = json.loads(row["setting_value"])
                if isinstance(cfg, dict):
                    db_id = str(cfg.get("key_id") or "").strip()
                    db_sec = str(cfg.get("key_secret") or "").strip()
                    if db_id and db_sec:
                        return db_id, db_sec
        except Exception:
            pass
    key_id = os.environ.get("RAZORPAY_KEY_ID", "").strip()
    key_secret = os.environ.get("RAZORPAY_KEY_SECRET", "").strip()
    if (not key_id or not key_secret) and dotenv_values is not None and (ROOT / ".env").exists():
        try:
            env_map = dotenv_values(ROOT / ".env")
            key_id = key_id or str(env_map.get("RAZORPAY_KEY_ID") or "").strip()
            key_secret = key_secret or str(env_map.get("RAZORPAY_KEY_SECRET") or "").strip()
        except Exception:
            pass
    return key_id, key_secret


def _verify_razorpay_hmac(order_id: str, payment_id: str, signature: str, key_secret: str) -> bool:
    """Verify Razorpay Standard Checkout HMAC-SHA256 signature."""
    if not order_id or not payment_id or not signature or not key_secret:
        return False
    payload = f"{order_id}|{payment_id}".encode("utf-8")
    expected = hmac.new(key_secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature.strip())


def _get_razorpay_orders(db: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """Read tracked Razorpay orders from app_settings (zero DB schema changes)."""
    try:
        row = db.execute(
            "SELECT setting_value FROM app_settings WHERE setting_key='razorpay_orders'"
        ).fetchone()
        if row and row["setting_value"]:
            parsed = json.loads(row["setting_value"])
            if isinstance(parsed, dict):
                return parsed
    except Exception:
        pass
    return {}


def _save_razorpay_orders(db: sqlite3.Connection, orders: dict[str, dict[str, Any]]) -> None:
    if len(orders) > 500:
        keys_to_keep = list(orders.keys())[-500:]
        orders = {k: orders[k] for k in keys_to_keep}
    db.execute(
        """INSERT INTO app_settings(setting_key, setting_value, updated_at)
           VALUES('razorpay_orders', ?, datetime('now'))
           ON CONFLICT(setting_key) DO UPDATE SET
             setting_value = excluded.setting_value,
             updated_at = datetime('now')""",
        (json.dumps(orders, ensure_ascii=False),),
    )


def _mark_razorpay_order_failed(db: sqlite3.Connection, order_id: str, reason: str, payment_id: str = "") -> None:
    if not order_id:
        return
    orders = _get_razorpay_orders(db)
    entry = dict(orders.get(order_id) or {})
    entry["status"] = "failed"
    entry["used"] = True
    entry["failure_reason"] = reason[:200]
    if payment_id:
        entry["payment_id"] = payment_id
    entry["failed_at"] = datetime.utcnow().isoformat()
    orders[order_id] = entry
    _save_razorpay_orders(db, orders)


def _evaluate_razorpay_conditions(
    db: sqlite3.Connection,
    order_id: str,
    payment_id: str = "",
    signature: str = "",
    expected_paise: int = 0,
    payment_ok: bool = True,
    failure_reason: str = "",
) -> tuple[bool, str]:
    """
    Two-condition Razorpay payment evaluator (5-minute payment window):
    - Fail condition: payment_ok is False, >5 minutes elapsed, missing/invalid signature,
      already used/failed order, or amount/currency mismatch -> marks order FAILED & returns (False, msg).
    - Pass condition: all conditions satisfied within 5 minutes -> returns (True, "OK").
    """
    if not payment_ok:
        msg = failure_reason or "Payment failed or cancelled by user."
        _mark_razorpay_order_failed(db, order_id, msg, payment_id)
        return False, f"Payment failed: {msg}"

    if not order_id or not payment_id or not signature:
        msg = "Missing Razorpay order ID, payment ID, or signature."
        _mark_razorpay_order_failed(db, order_id, msg, payment_id)
        return False, f"Payment failed: {msg}"

    orders = _get_razorpay_orders(db)
    for oid_k, o_meta in orders.items():
        if isinstance(o_meta, dict) and o_meta.get("used") and o_meta.get("payment_id") == payment_id:
            return False, "Payment failed: this Razorpay payment has already been used."
    ord_info = orders.get(order_id)

    key_id, key_secret = _get_razorpay_credentials(db)
    if not key_secret:
        return False, "Payment failed: Razorpay secret key is not configured."

    if not _verify_razorpay_hmac(order_id, payment_id, signature, key_secret):
        msg = "Invalid Razorpay payment signature."
        _mark_razorpay_order_failed(db, order_id, msg, payment_id)
        return False, f"Payment failed: {msg}"

    if db.execute("SELECT 1 FROM bookings WHERE payment_ref=?", (payment_id,)).fetchone() or db.execute(
        "SELECT 1 FROM payment_transactions WHERE tx_ref=? AND status='captured'", (payment_id,)
    ).fetchone():
        return False, "Payment failed: this Razorpay payment has already been used."
    if ord_info:
        if ord_info.get("status") == "failed":
            return False, f"Payment failed: {ord_info.get('failure_reason') or 'order already failed.'}"
        if ord_info.get("used"):
            return False, "Payment failed: this Razorpay order has already been settled."

        now_ts = int(time.time())
        created_ts = int(ord_info.get("created_at_ts") or now_ts)
        expires_ts = int(ord_info.get("expires_at_ts") or (created_ts + RAZORPAY_ORDER_TTL_SECONDS))
        if now_ts > expires_ts:
            msg = "5-minute Razorpay payment window expired."
            _mark_razorpay_order_failed(db, order_id, msg, payment_id)
            return False, f"Payment failed: {msg}"

    if not ord_info and razorpay is not None and key_id:
        try:
            client = razorpay.Client(auth=(key_id, key_secret))
            fetched = client.order.fetch(order_id)
            if isinstance(fetched, dict) and fetched.get("id") == order_id:
                f_created = int(fetched.get("created_at") or int(time.time()))
                if int(time.time()) > f_created + RAZORPAY_ORDER_TTL_SECONDS:
                    msg = "5-minute Razorpay payment window expired."
                    _mark_razorpay_order_failed(db, order_id, msg, payment_id)
                    return False, f"Payment failed: {msg}"
                ord_info = {
                    "amount": int(fetched.get("amount") or 0),
                    "currency": str(fetched.get("currency") or "INR"),
                    "used": False,
                }
        except Exception:
            ord_info = None

    if not ord_info:
        return False, "Payment failed: Razorpay order not found or expired."

    paid_paise = int(ord_info.get("amount") or 0)
    paid_currency = str(ord_info.get("currency") or "INR").strip().upper()
    if paid_currency != "INR" or (expected_paise > 0 and paid_paise < int(expected_paise)):
        msg = f"Paid amount (₹{paid_paise / 100:,.0f}) does not satisfy required booking total (₹{expected_paise / 100:,.0f})."
        _mark_razorpay_order_failed(db, order_id, msg, payment_id)
        return False, f"Payment failed: {msg}"

    return True, "OK"


def _mark_razorpay_order_consumed(db: sqlite3.Connection, order_id: str, payment_id: str, booking_ref: str) -> None:
    orders = _get_razorpay_orders(db)
    entry = dict(orders.get(order_id) or {})
    entry["status"] = "verified"
    entry["used"] = True
    entry["payment_id"] = payment_id
    entry["booking_ref"] = booking_ref
    entry["consumed_at"] = datetime.utcnow().isoformat()
    orders[order_id] = entry
    _save_razorpay_orders(db, orders)


@app.post("/admin/payment-gateway/razorpay")
@permission_required("finance")
def save_razorpay_gateway_config() -> Any:
    """Allow Admin to save Razorpay API keys into app_settings when hosting env vars are absent."""
    if g.user["role"] != "admin":
        abort(403)
    key_id = request.form.get("razorpay_key_id", "").strip()
    key_secret = request.form.get("razorpay_key_secret", "").strip()
    if not key_id.startswith("rzp_") or len(key_secret) < 12:
        flash("Enter valid Razorpay Key ID (starting with rzp_) and Key Secret.", "error")
        return redirect(url_for("dashboard", view="finance"))
    with immediate_tx(g.db):
        g.db.execute(
            """INSERT INTO app_settings(setting_key, setting_value, updated_at)
               VALUES('razorpay_config', ?, datetime('now'))
               ON CONFLICT(setting_key) DO UPDATE SET
                 setting_value = excluded.setting_value,
                 updated_at = datetime('now')""",
            (json.dumps({"key_id": key_id, "key_secret": key_secret}),),
        )
        audit(f"Razorpay gateway keys updated ({key_id[:12]}...)", "payment_gateway", "razorpay")
    auth_warning = ""
    if razorpay is not None:
        try:
            test_cli = razorpay.Client(auth=(key_id, key_secret))
            test_cli.order.all({"count": 1})
        except Exception as auth_err:
            auth_warning = str(auth_err)
    if auth_warning:
        flash(f"Keys saved, but Razorpay returned an error: '{auth_warning}'. Generate active keys in your Razorpay Dashboard and re-save.", "error")
    else:
        flash("Razorpay Gateway configuration saved and verified cleanly against Razorpay API.", "success")
    return redirect(url_for("dashboard", view="finance"))


@app.post("/api/create-order")
def api_create_order() -> Any:
    """Create a Razorpay order via POST https://api.razorpay.com/v1/orders with a 5-minute TTL."""
    if not _check_rate_limit("rzp_order", limit=25, window_sec=60):
        return jsonify({"error": "Too many order requests. Please wait a moment and try again."}), 429

    data = request.get_json(silent=True) if request.is_json else request.form
    raw_amount = (data or {}).get("amount")
    currency = str((data or {}).get("currency") or "INR").strip().upper()[:8] or "INR"
    receipt = str((data or {}).get("receipt") or f"TE-RCPT-{secrets.token_hex(4).upper()}").strip()[:40]

    try:
        amount_paise = int(raw_amount)
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid amount. Provide an integer amount in paise (>= 100)."}), 400

    if amount_paise < 100:
        return jsonify({"error": "Minimum order amount is 100 paise (INR 1.00)."}), 400

    key_id, key_secret = _get_razorpay_credentials(g.db)
    if not key_id or not key_secret:
        return jsonify({
            "error": "Razorpay Key ID & Secret are not configured on this server. Save active Razorpay keys in Admin Finance Settings or .env."
        }), 401
    if razorpay is None:
        return jsonify({"error": "Razorpay SDK is not installed on server."}), 500

    try:
        client = razorpay.Client(auth=(key_id, key_secret))
        if getattr(client, "session", None) is not None:
            orig_req = client.session.request
            client.session.request = lambda method, url, **kw: orig_req(method, url, timeout=kw.pop("timeout", 12), **kw)
        order = client.order.create({
            "amount": amount_paise,
            "currency": currency,
            "receipt": receipt,
        })
        now_ts = int(time.time())
        expires_ts = now_ts + RAZORPAY_ORDER_TTL_SECONDS
        with immediate_tx(g.db):
            orders = _get_razorpay_orders(g.db)
            orders[order["id"]] = {
                "amount": int(order["amount"]),
                "currency": str(order["currency"]),
                "receipt": receipt,
                "status": "created",
                "used": False,
                "payment_id": None,
                "created_at_ts": now_ts,
                "expires_at_ts": expires_ts,
                "created_at": datetime.utcnow().isoformat(),
            }
            _save_razorpay_orders(g.db, orders)
        return jsonify({
            "order_id": order["id"],
            "amount": int(order["amount"]),
            "currency": order["currency"],
            "key_id": key_id,
            "expires_in_seconds": RAZORPAY_ORDER_TTL_SECONDS,
            "expires_at_ts": expires_ts,
        }), 200
    except Exception as err:
        err_msg = str(err)
        err_lower = err_msg.lower()
        status_code = getattr(err, "status_code", None)
        if status_code == 401 or "authentication" in err_lower or "unauthorized" in err_lower or "invalid api key" in err_lower:
            return jsonify({"error": f"Razorpay key authentication failed ({err_msg}). Enter active Key ID & Secret from your Razorpay Dashboard in .env or Admin Finance Settings."}), 401
        return jsonify({"error": f"Razorpay order creation failed: {err_msg}"}), 500


@app.post("/api/verify-payment")
def api_verify_payment() -> Any:
    """Two-condition Razorpay verification: fail if >5 min or invalid, continue only if all pass."""
    if not _check_rate_limit("rzp_verify", limit=30, window_sec=60):
        return jsonify({"verified": False, "status": "failed", "error": "Too many verification attempts. Please wait a minute."}), 429

    data = request.get_json(silent=True) if request.is_json else request.form
    razorpay_payment_id = str((data or {}).get("razorpay_payment_id") or "").strip()
    razorpay_order_id = str((data or {}).get("razorpay_order_id") or "").strip()
    razorpay_signature = str((data or {}).get("razorpay_signature") or "").strip()
    payment_ok_raw = (data or {}).get("payment_ok", True)
    payment_ok = payment_ok_raw not in (False, "false", "0", 0)
    failure_reason = str((data or {}).get("reason") or (data or {}).get("error_description") or "").strip()
    booking_id_raw = (data or {}).get("booking_id")

    if not payment_ok:
        with immediate_tx(g.db):
            _, fail_msg = _evaluate_razorpay_conditions(
                g.db,
                order_id=razorpay_order_id,
                payment_id=razorpay_payment_id,
                signature=razorpay_signature,
                payment_ok=False,
                failure_reason=failure_reason,
            )
            if booking_id_raw and g.user:
                try:
                    bid = int(booking_id_raw)
                    bkg = g.db.execute("SELECT * FROM bookings WHERE id=?", (bid,)).fetchone()
                    if bkg and bkg["status"] == "pending":
                        ag = get_my_agent() if g.user["role"] == "agent" else None
                        authorized = (
                            g.user["role"] == "admin"
                            or bkg["customer_id"] == g.user["id"]
                            or (g.user["role"] == "agent" and ag is not None and ag["id"] == bkg["agent_id"])
                        )
                        if authorized:
                            tx_fail = razorpay_payment_id or f"FAIL-{razorpay_order_id or secrets.token_hex(4).upper()}"
                            g.db.execute(
                                "INSERT INTO payment_transactions(booking_id, tx_ref, gateway, payment_method, amount_paise, gateway_fee_paise, status) VALUES (?, ?, 'Razorpay', 'Razorpay Checkout', ?, 0, 'failed')",
                                (bid, tx_fail, bkg["total_paise"]),
                            )
                except Exception:
                    pass
        return jsonify({"verified": False, "status": "failed", "error": fail_msg}), 400

    if not razorpay_payment_id or not razorpay_order_id or not razorpay_signature:
        return jsonify({"verified": False, "status": "failed", "error": "Missing razorpay_payment_id, razorpay_order_id, or razorpay_signature."}), 400

    _, key_secret = _get_razorpay_credentials(g.db)
    if not key_secret:
        return jsonify({"verified": False, "status": "failed", "error": "Razorpay secret key is not configured."}), 401

    expected_paise = 0
    if booking_id_raw and g.user:
        try:
            bkg_chk = g.db.execute("SELECT * FROM bookings WHERE id=?", (int(booking_id_raw),)).fetchone()
            if bkg_chk:
                pay_sum_chk = get_booking_payment_summary(g.db, bkg_chk)
                # Allow any installment >= ₹1 (100 paise) up to remaining balance
                expected_paise = 100 if pay_sum_chk["balance_paise"] > 0 else int(bkg_chk["total_paise"])
        except Exception:
            pass

    completion_payload: dict[str, Any] = {}
    with immediate_tx(g.db):
        passed, msg = _evaluate_razorpay_conditions(
            g.db,
            order_id=razorpay_order_id,
            payment_id=razorpay_payment_id,
            signature=razorpay_signature,
            expected_paise=expected_paise,
            payment_ok=True,
        )
        if not passed:
            return jsonify({"verified": False, "status": "failed", "error": msg}), 400

        if booking_id_raw and g.user:
            try:
                bid = int(booking_id_raw)
                bkg = g.db.execute("SELECT * FROM bookings WHERE id=?", (bid,)).fetchone()
                if bkg and bkg["status"] == "pending":
                    ag = get_my_agent() if g.user["role"] == "agent" else None
                    authorized = (
                        g.user["role"] == "admin"
                        or bkg["customer_id"] == g.user["id"]
                        or (g.user["role"] == "agent" and ag is not None and ag["id"] == bkg["agent_id"])
                    )
                    if not authorized:
                        return jsonify({"verified": False, "status": "failed", "error": "Unauthorized booking reference."}), 403
                    pay_sum_cur = get_booking_payment_summary(g.db, bkg)
                    rem_balance = pay_sum_cur["balance_paise"]
                    ord_meta = _get_razorpay_orders(g.db).get(razorpay_order_id) or {}
                    paid_now_paise = int(ord_meta.get("amount") or rem_balance or bkg["total_paise"])
                    if paid_now_paise < 100:
                        return jsonify({"verified": False, "status": "failed", "error": "Installment payment must be at least ₹1."}), 400
                    applied_now = min(paid_now_paise, rem_balance) if rem_balance > 0 else paid_now_paise
                    gw_fee = (applied_now * 200) // 10000
                    g.db.execute(
                        "INSERT INTO payment_transactions(booking_id, tx_ref, gateway, payment_method, amount_paise, gateway_fee_paise, status) VALUES (?, ?, 'Razorpay', 'Online Checkout', ?, ?, 'captured')",
                        (bid, razorpay_payment_id, applied_now, gw_fee),
                    )
                    _mark_razorpay_order_consumed(g.db, razorpay_order_id, razorpay_payment_id, bkg["reference"])
                    new_paid = pay_sum_cur["paid_paise"] + applied_now
                    new_balance = max(0, pay_sum_cur["total_paise"] - new_paid)

                    if new_balance > 0:
                        g.db.execute(
                            "UPDATE bookings SET payment_status='partial', payment_method='Online Checkout', payment_ref=?, hold_expires_at=NULL WHERE id=? AND status='pending'",
                            (razorpay_payment_id, bid),
                        )
                        create_notification(
                            g.db,
                            f"Balance installment paid for {bkg['reference']}",
                            f"Paid ₹{applied_now / 100:,.0f} (Total Paid: ₹{new_paid / 100:,.0f} / ₹{pay_sum_cur['total_paise'] / 100:,.0f}). Remaining Balance: ₹{new_balance / 100:,.0f}.",
                            user_id=bkg["customer_id"],
                            role_scope="admin",
                            link_url=f"/dashboard?view=booking_detail&id={bid}",
                            kind="info",
                        )
                        send_booking_email(dict(bkg), "booking_partial")
                        completion_payload = {
                            "completed": False,
                            "paid_paise": new_paid,
                            "balance_paise": new_balance,
                            "message": f"Installment of ₹{applied_now / 100:,.0f} received! Remaining Balance: ₹{new_balance / 100:,.0f}. Ticket will confirm after completing the full amount.",
                        }
                    else:
                        upd = g.db.execute(
                            "UPDATE bookings SET status='confirmed', payment_status='paid', payment_method='Online Checkout', payment_ref=?, hold_expires_at=NULL WHERE id=? AND status='pending'",
                            (razorpay_payment_id, bid),
                        )
                        if upd.rowcount == 1:
                            if bkg["departure_id"]:
                                g.db.execute(
                                    "UPDATE package_departures SET pending_seats = MAX(0, pending_seats - ?), confirmed_seats = confirmed_seats + ? WHERE id=?",
                                    (bkg["travellers"], bkg["travellers"], bkg["departure_id"]),
                                )
                            process_booking_ledger(g.db, bid)
                            paid_b = g.db.execute(
                                "SELECT b.*, p.title, p.destination, p.duration, u.name AS customer_name, u.email AS customer_email FROM bookings b JOIN packages p ON p.id=b.package_id JOIN users u ON u.id=b.customer_id WHERE b.id=?",
                                (bid,),
                            ).fetchone()
                            card_issued = _issue_booking_coupon_card(
                                g.db,
                                booking_ref=bkg["reference"],
                                owner_user_id=bkg["customer_id"],
                                owner_name=(bkg["guest_name"] or (paid_b["customer_name"] if paid_b else "Traveller")),
                                owner_email=(bkg["guest_email"] or (paid_b["customer_email"] if paid_b else "")),
                                package_title=(paid_b["title"] if paid_b else "Tour Package"),
                                paid_paise=bkg["total_paise"],
                                generator_user_id=g.user["id"],
                            )
                            if paid_b:
                                send_booking_email(dict(paid_b), "booking_confirmed")
                            completion_payload = {
                                "completed": True,
                                "paid_paise": new_paid,
                                "balance_paise": 0,
                                "coupon_card": card_issued["code"] if card_issued else None,
                                "message": f"Full ₹{pay_sum_cur['total_paise'] / 100:,.0f} payment completed! Your ticket ({bkg['reference']}) is now CONFIRMED.",
                            }
            except Exception as finalize_err:
                return jsonify({"verified": False, "status": "failed", "error": f"Could not finalize booking: {finalize_err}"}), 400

    return jsonify({
        "verified": True,
        "status": "verified",
        "razorpay_payment_id": razorpay_payment_id,
        "razorpay_order_id": razorpay_order_id,
        "message": completion_payload.get("message") or "Payment verified within 5-minute window.",
        **completion_payload,
    }), 200


@app.post("/admin/marketing/announcements")
@permission_required("marketing")
def create_announcement() -> Any:
    title = request.form.get("title", "").strip()[:120]
    message = request.form.get("message", "").strip()[:300]
    audience = request.form.get("audience", "all").strip().lower()
    if audience not in ("all", "customer", "agent", "admin"):
        audience = "all"
    try:
        if len(title) < 3 or len(message) < 5:
            raise ValueError("Provide a title and announcement message.")
        with immediate_tx(g.db):
            cur = g.db.execute(
                """INSERT INTO announcements(title, message, audience, is_active, created_by)
                   VALUES (?, ?, ?, 1, ?)""",
                (title, message, audience, g.user["id"]),
            )
            create_notification(
                g.db,
                title,
                message,
                role_scope=audience,
                link_url="/dashboard",
                kind="info",
            )
            audit(f"Announcement published ({audience}): {title}", "announcement", cur.lastrowid)
        flash(f"Announcement '{title}' published to {audience}.", "success")
    except ValueError as err:
        flash(str(err), "error")
    return redirect(url_for("dashboard", view="marketing"))


@app.post("/admin/marketing/announcements/<int:ann_id>/toggle")
@permission_required("marketing")
def toggle_announcement(ann_id: int) -> Any:
    with immediate_tx(g.db):
        a = g.db.execute("SELECT * FROM announcements WHERE id=?", (ann_id,)).fetchone()
        if not a:
            abort(404)
        nxt = 0 if a["is_active"] else 1
        g.db.execute("UPDATE announcements SET is_active=? WHERE id=?", (nxt, ann_id))
        audit(f"Announcement #{ann_id} {'activated' if nxt else 'archived'}", "announcement", ann_id)
    flash(f"Announcement '{a['title']}' {'activated' if nxt else 'paused'}.", "success")
    return redirect(url_for("dashboard", view="marketing"))


@app.post("/admin/packages/<int:package_id>/seo")
@permission_required("marketing", "packages")
def update_package_seo(package_id: int) -> Any:
    is_featured = 1 if request.form.get("is_featured") in ("1", "on", "true") else 0
    seo_title = request.form.get("seo_title", "").strip()[:120]
    seo_description = request.form.get("seo_description", "").strip()[:260]
    with immediate_tx(g.db):
        pkg = g.db.execute("SELECT id, title FROM packages WHERE id=?", (package_id,)).fetchone()
        if not pkg:
            abort(404)
        g.db.execute(
            "UPDATE packages SET is_featured=?, seo_title=?, seo_description=? WHERE id=?",
            (is_featured, seo_title or None, seo_description or None, package_id),
        )
        audit(f"Package SEO/Featured updated for {pkg['title']}", "package", package_id, None, {"is_featured": is_featured})
    flash(f"Updated Featured & SEO settings for {pkg['title']}.", "success")
    return redirect(safe_local_next(request.form.get("return_to")) or url_for("dashboard", view="marketing"))


@app.get("/api/notifications")
@login_required
def api_notifications() -> Any:
    role = g.user["role"]
    scopes = ("'admin','all'" if role == "admin" else f"'{role}','all'")
    rows = g.db.execute(
        f"""SELECT id, title, message, link_url, kind, is_read, created_at
            FROM notifications
            WHERE user_id = ? OR (user_id IS NULL AND role_scope IN ({scopes}))
            ORDER BY is_read ASC, id DESC LIMIT 15""",
        (g.user["id"],),
    ).fetchall()
    unread = g.db.execute(
        f"""SELECT COUNT(*) FROM notifications
            WHERE is_read = 0 AND (user_id = ? OR (user_id IS NULL AND role_scope IN ({scopes})))""",
        (g.user["id"],),
    ).fetchone()[0]
    return jsonify({"unread_count": int(unread), "items": [dict(r) for r in rows]})


@app.post("/api/notifications/read")
@login_required
def api_mark_notifications_read() -> Any:
    role = g.user["role"]
    scopes = ("'admin','all'" if role == "admin" else f"'{role}','all'")
    notif_id = request.form.get("notification_id", type=int) or (request.get_json(silent=True) or {}).get("notification_id")
    with g.db:
        if notif_id:
            g.db.execute(
                f"""UPDATE notifications SET is_read = 1
                    WHERE id = ? AND (user_id = ? OR (user_id IS NULL AND role_scope IN ({scopes})))""",
                (int(notif_id), g.user["id"]),
            )
        else:
            g.db.execute(
                f"""UPDATE notifications SET is_read = 1
                    WHERE is_read = 0 AND (user_id = ? OR (user_id IS NULL AND role_scope IN ({scopes})))""",
                (g.user["id"],),
            )
    if request.is_json or request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return jsonify({"ok": True})
    return redirect(safe_local_next(request.form.get("return_to")) or url_for("dashboard"))


# ==============================================================================
# PHASE 6 ROUTES: 10-MODULE CRM HUB, SMTP LIVE EMAIL SETTINGS & PARTNER TIER EDIT
# ==============================================================================

@app.post("/admin/crm/quotations")
@permission_required("crm")
def create_standalone_crm_quotation() -> Any:
    """Create any typed CRM quotation (Supplier, Package, Group, Hotel, Flight, Car Rental)."""
    lead_id = request.form.get("lead_id", type=int)
    if not lead_id:
        flash("Select a CRM lead or enquiry for this quotation.", "error")
        return redirect(url_for("dashboard", view="crm", crm_tab=request.form.get("crm_tab", "package_quotation")))
    return create_crm_quotation(lead_id)


@app.post("/admin/crm/quotations/<int:quote_id>/status")
@permission_required("crm")
def update_crm_quotation_status(quote_id: int) -> Any:
    status = request.form.get("status", "sent").strip().lower()
    crm_tab = request.form.get("crm_tab", "package_quotation").strip()
    if status not in ("draft", "sent", "accepted", "expired"):
        abort(400)
    with immediate_tx(g.db):
        qt = g.db.execute("SELECT * FROM crm_quotations WHERE id=?", (quote_id,)).fetchone()
        if not qt:
            abort(404)
        g.db.execute("UPDATE crm_quotations SET status=? WHERE id=?", (status, quote_id))
        if status == "accepted":
            g.db.execute("UPDATE crm_leads SET stage='won', updated_at=datetime('now') WHERE id=?", (qt["lead_id"],))
        audit(f"CRM quotation {qt['quote_ref']} marked {status}", "crm_quotation", qt["quote_ref"], qt["status"], status)
    flash(f"Quotation {qt['quote_ref']} status updated to {status.title()}.", "success")
    return redirect(url_for("dashboard", view="crm", crm_tab=crm_tab))


@app.post("/admin/crm/id-proofs")
@permission_required("crm")
def create_crm_id_proof() -> Any:
    traveller_name = request.form.get("traveller_name", "").strip()[:80]
    contact_info = request.form.get("contact_info", "").strip()[:120]
    lead_id = request.form.get("lead_id", type=int)
    booking_ref = request.form.get("booking_ref", "").strip().upper()[:40]
    doc_type = request.form.get("doc_type", "Passport").strip()[:40]
    doc_number = request.form.get("doc_number", "").strip()[:60]
    expiry_date = request.form.get("expiry_date", "").strip()[:20] or None
    notes = request.form.get("notes", "").strip()[:240]
    doc_file = request.files.get("doc_file")
    try:
        if len(traveller_name) < 2 or len(doc_number) < 3:
            raise ValueError("Enter a valid traveller name and ID/Passport number.")
        stored_name = None
        if doc_file and getattr(doc_file, "filename", None):
            ext = Path(secure_filename(doc_file.filename)).suffix.lower()
            if ext not in ALLOWED_PROOF_EXTS:
                raise ValueError("ID Proof document must be PNG, JPG, or PDF.")
            id_dir = UPLOAD_DIR / "crm_id_proofs"
            id_dir.mkdir(parents=True, exist_ok=True)
            stored_name = f"idproof_{secrets.token_hex(6)}{ext}"
            doc_file.save(id_dir / stored_name)
        with immediate_tx(g.db):
            cur = g.db.execute(
                """INSERT INTO crm_id_proofs
                   (traveller_name, contact_info, lead_id, booking_ref, doc_type, doc_number, expiry_date, doc_file, verification_status, notes)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)""",
                (traveller_name, contact_info or None, lead_id, booking_ref or None, doc_type, doc_number, expiry_date, stored_name, notes or None),
            )
            audit(f"CRM ID Proof added for {traveller_name} ({doc_type})", "crm_id_proof", cur.lastrowid)
        flash(f"Saved {doc_type} ID proof for {traveller_name}.", "success")
    except ValueError as err:
        flash(str(err), "error")
    return redirect(url_for("dashboard", view="crm", crm_tab="id_proof"))


@app.get("/admin/crm/id-proofs/<int:proof_id>/download")
@permission_required("crm")
def download_crm_id_proof(proof_id: int) -> Any:
    row = g.db.execute("SELECT * FROM crm_id_proofs WHERE id=?", (proof_id,)).fetchone()
    if not row or not row["doc_file"]:
        abort(404)
    target = (UPLOAD_DIR / "crm_id_proofs" / row["doc_file"]).resolve()
    if not target.is_file() or (UPLOAD_DIR / "crm_id_proofs").resolve() not in target.parents:
        abort(404)
    return send_file(target, as_attachment=True, download_name=row["doc_file"])


@app.post("/admin/crm/id-proofs/<int:proof_id>/verify")
@permission_required("crm")
def verify_crm_id_proof(proof_id: int) -> Any:
    status = request.form.get("verification_status", "verified").strip().lower()
    if status not in ("pending", "verified", "rejected"):
        abort(400)
    with immediate_tx(g.db):
        row = g.db.execute("SELECT * FROM crm_id_proofs WHERE id=?", (proof_id,)).fetchone()
        if not row:
            abort(404)
        g.db.execute(
            "UPDATE crm_id_proofs SET verification_status=?, verified_by=? WHERE id=?",
            (status, g.user["id"], proof_id),
        )
        audit(f"CRM ID Proof #{proof_id} set to {status}", "crm_id_proof", proof_id, row["verification_status"], status)
    flash(f"ID Proof for {row['traveller_name']} marked {status}.", "success")
    return redirect(url_for("dashboard", view="crm", crm_tab="id_proof"))


@app.post("/admin/crm/inventory")
@permission_required("crm")
def create_crm_inventory() -> Any:
    item_name = request.form.get("item_name", "").strip()[:120]
    category = request.form.get("category", "Hotel Rooms").strip()
    if category not in ("Hotel Rooms", "Flight Seats", "Car / Transport", "Package Block"):
        category = "Hotel Rooms"
    supplier_id = request.form.get("supplier_id", type=int)
    package_id = request.form.get("package_id", type=int)
    total_units = request.form.get("total_units", type=int) or 0
    unit_cost_raw = request.form.get("unit_cost", "0").strip()
    valid_until = request.form.get("valid_until", "").strip()[:20] or None
    notes = request.form.get("notes", "").strip()[:240]
    try:
        if len(item_name) < 2 or total_units < 1:
            raise ValueError("Provide an inventory block name and unit capacity >= 1.")
        unit_cost_paise = money_to_paise(unit_cost_raw) if unit_cost_raw and float(unit_cost_raw) > 0 else 0
        with immediate_tx(g.db):
            cur = g.db.execute(
                """INSERT INTO crm_inventory_blocks
                   (item_name, category, supplier_id, package_id, total_units, used_units, unit_cost_paise, valid_until, status, notes)
                   VALUES (?, ?, ?, ?, ?, 0, ?, ?, 'active', ?)""",
                (item_name, category, supplier_id, package_id, total_units, unit_cost_paise, valid_until, notes or None),
            )
            audit(f"CRM inventory block created: {item_name}", "crm_inventory", cur.lastrowid)
        flash(f"Inventory block '{item_name}' ({total_units} units) saved.", "success")
    except ValueError as err:
        flash(str(err), "error")
    return redirect(url_for("dashboard", view="crm", crm_tab="inventory"))


@app.post("/admin/crm/inventory/<int:block_id>/update")
@permission_required("crm")
def update_crm_inventory(block_id: int) -> Any:
    used_units = request.form.get("used_units", type=int)
    status = request.form.get("status", "active").strip().lower()
    if status not in ("active", "depleted", "closed"):
        status = "active"
    try:
        with immediate_tx(g.db):
            row = g.db.execute("SELECT * FROM crm_inventory_blocks WHERE id=?", (block_id,)).fetchone()
            if not row:
                abort(404)
            new_used = max(0, min(row["total_units"], used_units if used_units is not None else row["used_units"]))
            eff_status = "depleted" if (new_used >= row["total_units"] and status == "active") else status
            g.db.execute(
                "UPDATE crm_inventory_blocks SET used_units=?, status=? WHERE id=?",
                (new_used, eff_status, block_id),
            )
            audit(f"CRM inventory #{block_id} updated", "crm_inventory", block_id, {"used": row["used_units"]}, {"used": new_used, "status": eff_status})
        flash(f"Updated '{row['item_name']}' ({row['total_units'] - new_used} available).", "success")
    except ValueError as err:
        flash(str(err), "error")
    return redirect(url_for("dashboard", view="crm", crm_tab="inventory"))


@app.post("/admin/emails/smtp-settings")
@permission_required("emails", "security")
def save_smtp_settings() -> Any:
    """Save Gmail / SMTP server credentials cleanly in app_settings for real inbox delivery."""
    host = request.form.get("smtp_host", "").strip()[:120]
    port_raw = request.form.get("smtp_port", "587").strip()[:10]
    user = request.form.get("smtp_user", "").strip()[:120]
    password = request.form.get("smtp_password", "").strip()
    if "gmail" in host.lower() and password:
        password = password.replace(" ", "")
    sender = request.form.get("smtp_from", "").strip()[:120] or user
    use_tls = "true" if request.form.get("smtp_use_tls") in ("1", "true", "on", None) else "false"
    try:
        port_int = int(port_raw) if port_raw.isdigit() else 587
        if not host or not user:
            raise ValueError("Enter SMTP Host (e.g. smtp.gmail.com) and SMTP Email / Username.")
        if not 1 <= port_int <= 65535:
            raise ValueError("SMTP Port must be between 1 and 65535 (e.g. 587).")
        with immediate_tx(g.db):
            pairs = [
                ("smtp_host", host),
                ("smtp_port", str(port_int)),
                ("smtp_user", user),
                ("smtp_from", sender or user),
                ("smtp_use_tls", use_tls),
            ]
            if password:
                pairs.append(("smtp_password", password))
            for k, v in pairs:
                g.db.execute(
                    """INSERT INTO app_settings(setting_key, setting_value, updated_at)
                       VALUES (?, ?, datetime('now'))
                       ON CONFLICT(setting_key) DO UPDATE SET setting_value = excluded.setting_value, updated_at = datetime('now')""",
                    (k, v),
                )
            audit(f"SMTP settings updated ({host}:{port_int}, user={user})", "system", "smtp_settings")
        active_cfg = _get_smtp_config(g.db)
        if active_cfg["host"] and (not active_cfg["user"] or active_cfg["password"]):
            try:
                with _open_smtp_and_login(active_cfg):
                    pass
                flash(f"SMTP settings saved and verified live with {host}:{port_int}! Ready to send emails.", "success")
            except Exception as smtp_err:
                flash(f"SMTP settings saved, but live connection/auth failed: {str(smtp_err)[:220]}", "error")
        else:
            flash(f"SMTP settings saved ({host}:{port_int}), but SMTP password is missing. Enter your App Password to send real emails.", "error")
    except ValueError as err:
        flash(str(err), "error")
    return redirect(url_for("dashboard", view="emails"))


@app.post("/admin/emails/test")
@permission_required("emails", "security")
def send_test_email() -> Any:
    """Send a live diagnostic test email using active SMTP configuration."""
    target = request.form.get("test_email", "").strip().lower()
    if not target or "@" not in target:
        flash("Enter a valid recipient email address for the test email.", "error")
        return redirect(url_for("dashboard", view="emails"))
    html = (
        f"<div style='font-family:Segoe UI,Arial,sans-serif;padding:20px;border:1px solid #cbd5e1;border-radius:10px;'>"
        f"<h2 style='color:#193826;margin:0 0 8px;'>TravelEasy Live Email Verification</h2>"
        f"<p>This test email confirms your TravelEasy ERP SMTP delivery (Forgot Password links, Booking Invoices, Vouchers) is active.</p>"
        f"<p style='font-size:12px;color:#64748b;'>Triggered by Admin: {escape(g.user['email'])}</p></div>"
    )
    with immediate_tx(g.db):
        channel, err_detail = dispatch_email(
            g.db,
            recipient_email=target,
            recipient_name="Test Recipient",
            subject="TravelEasy ERP — Live SMTP Delivery Verification",
            email_type="smtp_test",
            body_html=html,
        )
    if channel == "smtp":
        flash(f"Success! Real email delivered via SMTP to {target}. Check Inbox/Spam folder.", "success")
    else:
        flash(f"Email logged to Outbox ({channel}): {err_detail or 'Configure SMTP credentials above.'}", "error")
    return redirect(url_for("dashboard", view="emails"))


@app.post("/admin/partners/<int:agent_id>/tier")
@permission_required("agent_manage")
def update_partner_tier(agent_id: int) -> Any:
    """Edit a partner agent's hierarchy tier/level (L1-L5) safely with audit logging."""
    new_level = request.form.get("level", type=int)
    if not new_level or not 1 <= new_level <= 5:
        flash("Select a valid Partner Tier between Level 1 and Level 5.", "error")
        return redirect(url_for("dashboard", view="agent_detail", id=agent_id))
    with immediate_tx(g.db):
        ag = g.db.execute("SELECT * FROM agents WHERE id=?", (agent_id,)).fetchone()
        if not ag:
            abort(404)
        prev = {"level": ag["level"], "depth": ag["depth"]}
        g.db.execute("UPDATE agents SET level=?, depth=? WHERE id=?", (new_level, new_level, agent_id))
        audit(
            f"Partner {ag['code']} hierarchy tier updated to L{new_level}",
            "agent",
            agent_id,
            prev,
            {"level": new_level, "depth": new_level},
        )
    flash(f"Partner {ag['code']} updated to Level {new_level} (L{new_level}).", "success")
    return redirect(url_for("dashboard", view="agent_detail", id=agent_id))


@app.errorhandler(403)
def forbidden(_error: Any) -> tuple[str, int]:
    return render_template("error.html", code=403, message="You don’t have permission to view this page."), 403


@app.errorhandler(404)
def not_found(_error: Any) -> tuple[str, int]:
    return render_template("error.html", code=404, message="We couldn’t find that page."), 404


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), debug=False)
