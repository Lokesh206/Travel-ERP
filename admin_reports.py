from __future__ import annotations

import calendar
from datetime import date, timedelta
from io import BytesIO
import sqlite3
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle


def subtract_months(ref_date: date, months: int) -> date:
    """Subtract calendar months cleanly, clamping day-of-month to month end."""
    total_m = (ref_date.year * 12 + (ref_date.month - 1)) - months
    yr = total_m // 12
    mo = (total_m % 12) + 1
    max_d = calendar.monthrange(yr, mo)[1]
    return date(yr, mo, min(ref_date.day, max_d))


def current_monthly_cycle(ref_date: date | None = None) -> tuple[str, str]:
    """Return 28th-to-28th 1-month operational cycle (e.g., 2026-11-28 to 2026-12-28)."""
    d = ref_date or date.today()
    if d.day >= 28:
        start_d = d.replace(day=28)
        ny, nm = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
        end_d = date(ny, nm, 28)
    else:
        py, pm = (d.year - 1, 12) if d.month == 1 else (d.year, d.month - 1)
        start_d = date(py, pm, 28)
        end_d = d.replace(day=28)
    return start_d.isoformat(), end_d.isoformat()


DATE_PRESETS: list[tuple[str, str]] = [
    ("all", "All Active"),
    ("today", "Today"),
    ("7d", "7 Days"),
    ("this_month", "This Month"),
    ("90d", "Last 90 Days"),
    ("custom", "Custom Range"),
]


def resolve_date_range(
    period: str | None,
    start_str: str | None = "",
    end_str: str | None = "",
) -> tuple[str, str, str | None, str | None]:
    """Resolve standardized date presets or custom ISO range cleanly."""
    today_d = date.today()
    key = (period or "all").strip().lower()
    s_raw = (start_str or "").strip()
    e_raw = (end_str or "").strip()

    if key in ("1m", "2m", "3m", "4m", "5m"):
        n_m = int(key[0])
        st = subtract_months(today_d, n_m).isoformat()
        lbl = f"Last {n_m} Month{'s' if n_m > 1 else ''}"
        return key, lbl, st, today_d.isoformat()

    if key == "monthly_cycle":
        cs, ce = current_monthly_cycle(today_d)
        return key, f"Monthly Cycle ({cs} to {ce})", cs, ce

    if key == "today":
        iso = today_d.isoformat()
        return key, f"Today ({iso})", iso, iso
    if key == "7d":
        st = (today_d - timedelta(days=6)).isoformat()
        return key, "Last 7 Days", st, today_d.isoformat()
    if key == "30d":
        st = (today_d - timedelta(days=29)).isoformat()
        return key, "Last 30 Days", st, today_d.isoformat()
    if key == "90d":
        st = (today_d - timedelta(days=89)).isoformat()
        return key, "Last 90 Days", st, today_d.isoformat()
    if key == "365d":
        st = (today_d - timedelta(days=364)).isoformat()
        return key, "Last 365 Days", st, today_d.isoformat()
    if key == "this_month":
        st = today_d.replace(day=1).isoformat()
        return key, f"This Month ({today_d.strftime('%b %Y')})", st, today_d.isoformat()
    if key == "prev_month":
        first_this = today_d.replace(day=1)
        last_prev = first_this - timedelta(days=1)
        first_prev = last_prev.replace(day=1)
        return key, f"Previous Month ({first_prev.strftime('%b %Y')})", first_prev.isoformat(), last_prev.isoformat()
    if key == "ytd":
        st = today_d.replace(month=1, day=1).isoformat()
        return key, f"Year-to-Date ({today_d.year})", st, today_d.isoformat()
    if key == "custom":
        valid_s = None
        valid_e = None
        try:
            if s_raw:
                valid_s = date.fromisoformat(s_raw).isoformat()
        except ValueError:
            valid_s = None
        try:
            if e_raw:
                valid_e = date.fromisoformat(e_raw).isoformat()
        except ValueError:
            valid_e = None
        if valid_s and valid_e and valid_s > valid_e:
            valid_s, valid_e = valid_e, valid_s
        if valid_s or valid_e:
            lbl = f"Custom ({valid_s or '...'} to {valid_e or '...'})"
            return "custom", lbl, valid_s, valid_e
    return "all", "All Time (Permanent Archive)", None, None


def _date_where(col: str, start_iso: str | None, end_iso: str | None) -> tuple[str, list[str]]:
    clauses: list[str] = []
    params: list[str] = []
    if start_iso:
        clauses.append(f"date({col}) >= ?")
        params.append(start_iso)
    if end_iso:
        clauses.append(f"date({col}) <= ?")
        params.append(end_iso)
    return (" AND ".join(clauses), params)


def format_inr_text(paise: int | float) -> str:
    val = round(float(paise or 0) / 100.0)
    return f"Rs. {val:,.0f}"


def build_finance_summary(
    db: sqlite3.Connection,
    start_iso: str | None = None,
    end_iso: str | None = None,
) -> dict[str, Any]:
    """Compute reconciled booking collections, liabilities, expenses, and ledger audit metrics."""
    b_where, b_params = _date_where("created_at", start_iso, end_iso)
    b_sql = f" WHERE {b_where}" if b_where else ""

    agg_b = db.execute(
        f"""SELECT
                COALESCE(SUM(CASE WHEN status != 'cancelled' THEN total_paise ELSE 0 END), 0) AS gross_booking_paise,
                COALESCE(SUM(CASE WHEN status IN ('confirmed','completed') THEN total_paise ELSE 0 END), 0) AS collected_cash_paise,
                COALESCE(SUM(CASE WHEN status = 'pending' THEN total_paise ELSE 0 END), 0) AS outstanding_customer_paise,
                COALESCE(SUM(CASE WHEN status = 'cancelled' THEN total_paise ELSE 0 END), 0) AS cancelled_value_paise,
                COUNT(*) AS total_bookings,
                COALESCE(SUM(CASE WHEN status IN ('confirmed','completed') THEN 1 ELSE 0 END), 0) AS confirmed_count,
                COALESCE(SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END), 0) AS pending_count,
                COALESCE(SUM(CASE WHEN status = 'cancelled' THEN 1 ELSE 0 END), 0) AS cancelled_count
            FROM bookings{b_sql}""",
        b_params,
    ).fetchone()

    le_where, le_params = _date_where("created_at", start_iso, end_iso)
    le_sql = f" WHERE {le_where}" if le_where else ""
    agg_le = db.execute(
        f"""SELECT
                COALESCE(SUM(debit_paise), 0) AS total_debits,
                COALESCE(SUM(credit_paise), 0) AS total_credits,
                COALESCE(SUM(CASE WHEN entry_type IN ('owner_cut','reversal_owner_cut') THEN credit_paise - debit_paise ELSE 0 END), 0) AS owner_share_paise,
                COALESCE(SUM(CASE WHEN entry_type IN ('booking_agent_cut','cascade_override','reversal_booking_agent_cut','reversal_cascade_override') THEN credit_paise - debit_paise ELSE 0 END), 0) AS agent_commission_generated_paise,
                COALESCE(SUM(CASE WHEN entry_type IN ('company_operations','reversal_company_operations') THEN credit_paise - debit_paise ELSE 0 END), 0) AS escrow_retained_paise
            FROM ledger_entries{le_sql}""",
        le_params,
    ).fetchone()

    # Global ledger balance invariant (always all-time double entry check)
    all_le = db.execute(
        "SELECT COALESCE(SUM(debit_paise), 0) AS d, COALESCE(SUM(credit_paise), 0) AS c, COUNT(*) AS n FROM ledger_entries"
    ).fetchone()

    w_where, w_params = _date_where("created_at", start_iso, end_iso)
    w_sql = f" WHERE {w_where}" if w_where else ""
    agg_w = db.execute(
        f"""SELECT
                COALESCE(SUM(CASE WHEN status = 'completed' THEN amount_paise ELSE 0 END), 0) AS paid_settlements_paise,
                COALESCE(SUM(CASE WHEN status IN ('pending','approved') THEN amount_paise ELSE 0 END), 0) AS pending_settlements_paise,
                COALESCE(SUM(CASE WHEN status IN ('pending','approved') THEN 1 ELSE 0 END), 0) AS pending_settlements_count
            FROM withdrawals{w_sql}""",
        w_params,
    ).fetchone()

    # Current all-time live wallet liability & all-time pending queue
    live_wallet_liability = db.execute(
        "SELECT COALESCE(SUM(amount_paise), 0) FROM wallet_transactions"
    ).fetchone()[0]
    live_pending_settlements = db.execute(
        "SELECT COALESCE(SUM(amount_paise), 0), COUNT(*) FROM withdrawals WHERE status IN ('pending','approved')"
    ).fetchone()

    r_where, r_params = _date_where("created_at", start_iso, end_iso)
    r_sql = f" WHERE {r_where}" if r_where else ""
    agg_r = db.execute(
        f"""SELECT
                COALESCE(SUM(CASE WHEN status = 'processed' THEN amount_paise ELSE 0 END), 0) AS refunds_processed_paise,
                COALESCE(SUM(CASE WHEN status = 'pending' THEN amount_paise ELSE 0 END), 0) AS refunds_pending_paise,
                COUNT(*) AS refunds_count
            FROM refunds{r_sql}""",
        r_params,
    ).fetchone()

    f_where, f_params = _date_where("entry_date", start_iso, end_iso)
    f_sql = f" WHERE {f_where}" if f_where else ""
    agg_f = db.execute(
        f"""SELECT
                COALESCE(SUM(CASE WHEN category = 'supplier_payment' THEN amount_paise ELSE 0 END), 0) AS supplier_payments_paise,
                COALESCE(SUM(CASE WHEN category = 'operating_expense' THEN amount_paise ELSE 0 END), 0) AS operating_expenses_paise,
                COALESCE(SUM(CASE WHEN category = 'gateway_charge' THEN amount_paise ELSE 0 END), 0) AS gateway_charges_paise,
                COALESCE(SUM(CASE WHEN category = 'other_income' THEN amount_paise ELSE 0 END), 0) AS other_income_paise
            FROM finance_entries{f_sql}""",
        f_params,
    ).fetchone()

    collected = int(agg_b["collected_cash_paise"])
    refunds_done = int(agg_r["refunds_processed_paise"])
    paid_comm = int(agg_w["paid_settlements_paise"])
    supplier = int(agg_f["supplier_payments_paise"])
    opex = int(agg_f["operating_expenses_paise"])
    gateway = int(agg_f["gateway_charges_paise"])
    other_inc = int(agg_f["other_income_paise"])

    net_operating_surplus = collected + other_inc - refunds_done - paid_comm - supplier - opex - gateway
    ledger_variance = int(all_le["d"]) - int(all_le["c"])

    return {
        "gross_booking_paise": int(agg_b["gross_booking_paise"]),
        "collected_cash_paise": collected,
        "outstanding_customer_paise": int(agg_b["outstanding_customer_paise"]),
        "cancelled_value_paise": int(agg_b["cancelled_value_paise"]),
        "total_bookings": int(agg_b["total_bookings"]),
        "confirmed_count": int(agg_b["confirmed_count"]),
        "pending_count": int(agg_b["pending_count"]),
        "cancelled_count": int(agg_b["cancelled_count"]),
        "owner_share_paise": int(agg_le["owner_share_paise"]),
        "agent_commission_generated_paise": int(agg_le["agent_commission_generated_paise"]),
        "escrow_retained_paise": int(agg_le["escrow_retained_paise"]),
        "paid_settlements_paise": paid_comm,
        "pending_settlements_paise": int(agg_w["pending_settlements_paise"]),
        "pending_settlements_count": int(agg_w["pending_settlements_count"]),
        "live_wallet_liability_paise": int(live_wallet_liability),
        "live_pending_settlements_paise": int(live_pending_settlements[0]),
        "live_pending_settlements_count": int(live_pending_settlements[1]),
        "refunds_processed_paise": refunds_done,
        "refunds_pending_paise": int(agg_r["refunds_pending_paise"]),
        "refunds_count": int(agg_r["refunds_count"]),
        "supplier_payments_paise": supplier,
        "operating_expenses_paise": opex,
        "gateway_charges_paise": gateway,
        "other_income_paise": other_inc,
        "net_operating_surplus_paise": net_operating_surplus,
        "ledger_balanced": ledger_variance == 0,
        "ledger_variance_paise": ledger_variance,
        "ledger_total_debits_paise": int(all_le["d"]),
        "ledger_total_credits_paise": int(all_le["c"]),
        "ledger_entries_count": int(all_le["n"]),
    }


REPORT_CATALOG: dict[str, dict[str, str]] = {
    "bookings": {"title": "Bookings Register Report", "category": "Operations"},
    "package_sales": {"title": "Package-Wise Sales & Capacity Report", "category": "Operations"},
    "agent_sales": {"title": "Agent Sales & L1-L4 Performance Report", "category": "Partners"},
    "commissions": {"title": "Commission Distribution & Ledger Report", "category": "Finance"},
    "wallet_transactions": {"title": "Wallet Credits, Debits & Reversals Report", "category": "Finance"},
    "settlements": {"title": "Withdrawal Payouts & Settlements Report", "category": "Finance"},
    "passenger_list": {"title": "Departure-Wise Passenger Manifest", "category": "Operations"},
    "customers": {"title": "Customer Registrations & Spend Report", "category": "Customers"},
    "collections_refunds": {"title": "Payment Collections & Refunds Report", "category": "Finance"},
    "finance_pnl": {"title": "Consolidated Revenue vs Expense P&L Summary", "category": "Finance"},
}


def build_report_dataset(
    db: sqlite3.Connection,
    report_key: str,
    start_iso: str | None = None,
    end_iso: str | None = None,
    search: str = "",
    sort_dir: str = "desc",
) -> dict[str, Any]:
    """Generate reconciled tabular report data shared by UI view, Print, Excel (.xlsx), and PDF exports."""
    key = report_key if report_key in REPORT_CATALOG else "bookings"
    title = REPORT_CATALOG[key]["title"]
    q = (search or "").strip().lower()
    order_dir = "ASC" if (sort_dir or "").lower() == "asc" else "DESC"

    columns: list[str] = []
    rows: list[list[str]] = []
    totals: list[tuple[str, str]] = []

    if key == "bookings":
        where, params = _date_where("b.created_at", start_iso, end_iso)
        sql_w = f"WHERE {where}" if where else ""
        recs = db.execute(
            f"""SELECT b.reference, b.created_at, b.travel_date, b.return_date, b.travellers,
                       b.total_paise, b.status, b.payment_method, b.payment_ref,
                       COALESCE(b.guest_name, u.name) AS traveller_name,
                       COALESCE(b.guest_email, u.email) AS traveller_email,
                       b.guest_phone, p.title AS package_title, COALESCE(a.code, 'DIRECT') AS agent_code
                FROM bookings b
                JOIN packages p ON p.id = b.package_id
                JOIN users u ON u.id = b.customer_id
                LEFT JOIN agents a ON a.id = b.agent_id
                {sql_w}
                ORDER BY b.created_at {order_dir}""",
            params,
        ).fetchall()
        columns = ["Reference", "Booked At", "Traveller", "Phone", "Package", "Departure", "Guests", "Agent Code", "Payment", "Status", "Total (INR)"]
        total_amt = 0
        total_pax = 0
        for r in recs:
            row = [
                r["reference"],
                r["created_at"][:16],
                f"{r['traveller_name']} ({r['traveller_email']})",
                r["guest_phone"] or "-",
                r["package_title"],
                r["travel_date"],
                str(r["travellers"]),
                r["agent_code"],
                r["payment_method"] or "Pay Later",
                r["status"].upper(),
                format_inr_text(r["total_paise"]),
            ]
            if q and not any(q in str(c).lower() for c in row):
                continue
            rows.append(row)
            if r["status"] != "cancelled":
                total_amt += int(r["total_paise"])
                total_pax += int(r["travellers"])
        totals = [("Matched Rows", str(len(rows))), ("Active Guests", str(total_pax)), ("Active Booking Value", format_inr_text(total_amt))]

    elif key == "package_sales":
        where, params = _date_where("b.created_at", start_iso, end_iso)
        b_join_filter = f" AND {where}" if where else ""
        recs = db.execute(
            f"""SELECT p.id, p.title, p.destination, p.category, p.status, p.price_paise, p.capacity, p.reserved,
                       COUNT(b.id) AS bookings_count,
                       COALESCE(SUM(CASE WHEN b.status != 'cancelled' THEN b.travellers ELSE 0 END), 0) AS pax_booked,
                       COALESCE(SUM(CASE WHEN b.status != 'cancelled' THEN b.total_paise ELSE 0 END), 0) AS revenue_paise
                FROM packages p
                LEFT JOIN bookings b ON b.package_id = p.id{b_join_filter}
                GROUP BY p.id
                ORDER BY revenue_paise {order_dir}, p.id ASC""",
            params,
        ).fetchall()
        columns = ["Package ID", "Package Title", "Destination", "Category", "Status", "Unit Price", "Bookings", "Guests Booked", "Revenue (INR)"]
        sum_rev = 0
        sum_b = 0
        for r in recs:
            row = [
                f"#{r['id']}", r["title"], r["destination"], r["category"], r["status"].upper(),
                format_inr_text(r["price_paise"]), str(r["bookings_count"]), str(r["pax_booked"]), format_inr_text(r["revenue_paise"]),
            ]
            if q and not any(q in str(c).lower() for c in row):
                continue
            rows.append(row)
            sum_rev += int(r["revenue_paise"])
            sum_b += int(r["bookings_count"])
        totals = [("Packages", str(len(rows))), ("Total Bookings", str(sum_b)), ("Package Revenue", format_inr_text(sum_rev))]

    elif key == "agent_sales":
        where, params = _date_where("b.created_at", start_iso, end_iso)
        b_filter = f" AND {where}" if where else ""
        recs = db.execute(
            f"""SELECT a.id, a.code, a.depth, a.status, COALESCE(a.kyc_status, 'verified') AS kyc_status,
                       u.name, u.email, a.created_at,
                       COUNT(b.id) AS booking_count,
                       COALESCE(SUM(CASE WHEN b.status != 'cancelled' THEN b.total_paise ELSE 0 END), 0) AS sales_paise,
                       COALESCE((SELECT SUM(wt.amount_paise) FROM wallet_transactions wt WHERE wt.agent_id = a.id AND wt.kind IN ('commission','override','reversal')), 0) AS net_commission_paise
                FROM agents a
                JOIN users u ON u.id = a.user_id
                LEFT JOIN bookings b ON b.agent_id = a.id{b_filter}
                GROUP BY a.id
                ORDER BY sales_paise {order_dir}, a.depth ASC""",
            params,
        ).fetchall()
        columns = ["Partner Code", "Partner Name", "Tier", "Status", "KYC", "Bookings", "Sales Volume (INR)", "Net Commissions (INR)"]
        tot_sales = 0
        tot_comm = 0
        for r in recs:
            row = [
                r["code"], f"{r['name']} ({r['email']})", f"L{r['depth']}", r["status"].upper(),
                str(r["kyc_status"]).upper(), str(r["booking_count"]),
                format_inr_text(r["sales_paise"]), format_inr_text(r["net_commission_paise"]),
            ]
            if q and not any(q in str(c).lower() for c in row):
                continue
            rows.append(row)
            tot_sales += int(r["sales_paise"])
            tot_comm += int(r["net_commission_paise"])
        totals = [("Partners Listed", str(len(rows))), ("Attributed Sales", format_inr_text(tot_sales)), ("Net Commissions", format_inr_text(tot_comm))]

    elif key == "commissions":
        where, params = _date_where("le.created_at", start_iso, end_iso)
        sql_w = f"WHERE {where}" if where else ""
        recs = db.execute(
            f"""SELECT le.created_at, lt.tx_ref, b.reference AS booking_ref,
                       COALESCE(a.code, 'PLATFORM') AS agent_code, COALESCE(u.name, 'Platform Account') AS recipient,
                       le.entry_type, le.debit_paise, le.credit_paise, le.description
                FROM ledger_entries le
                JOIN ledger_transactions lt ON lt.id = le.transaction_id
                LEFT JOIN bookings b ON b.id = lt.booking_id
                LEFT JOIN agents a ON a.id = le.agent_id
                LEFT JOIN users u ON u.id = a.user_id
                {sql_w}
                ORDER BY le.id {order_dir}""",
            params,
        ).fetchall()
        columns = ["Date", "Ledger Tx", "Booking Ref", "Recipient / Code", "Entry Type", "Debit (INR)", "Credit (INR)", "Description"]
        sum_dr = 0
        sum_cr = 0
        for r in recs:
            row = [
                r["created_at"][:16], r["tx_ref"], r["booking_ref"] or "-",
                f"{r['recipient']} ({r['agent_code']})", r["entry_type"],
                format_inr_text(r["debit_paise"]), format_inr_text(r["credit_paise"]), r["description"],
            ]
            if q and not any(q in str(c).lower() for c in row):
                continue
            rows.append(row)
            sum_dr += int(r["debit_paise"])
            sum_cr += int(r["credit_paise"])
        totals = [("Ledger Entries", str(len(rows))), ("Total Debits", format_inr_text(sum_dr)), ("Total Credits", format_inr_text(sum_cr))]

    elif key == "wallet_transactions":
        where, params = _date_where("wt.created_at", start_iso, end_iso)
        sql_w = f"WHERE {where}" if where else ""
        recs = db.execute(
            f"""SELECT wt.created_at, a.code, u.name, wt.kind, wt.reference, wt.amount_paise, wt.notes
                FROM wallet_transactions wt
                JOIN agents a ON a.id = wt.agent_id
                JOIN users u ON u.id = a.user_id
                {sql_w}
                ORDER BY wt.id {order_dir}""",
            params,
        ).fetchall()
        columns = ["Date", "Partner Code", "Partner Name", "Kind", "Reference", "Amount (INR)", "Notes"]
        net_paise = 0
        for r in recs:
            row = [
                r["created_at"][:16], r["code"], r["name"], r["kind"].upper(),
                r["reference"], format_inr_text(r["amount_paise"]), r["notes"] or "-",
            ]
            if q and not any(q in str(c).lower() for c in row):
                continue
            rows.append(row)
            net_paise += int(r["amount_paise"])
        totals = [("Transactions", str(len(rows))), ("Net Wallet Movement", format_inr_text(net_paise))]

    elif key == "settlements":
        where, params = _date_where("w.created_at", start_iso, end_iso)
        sql_w = f"WHERE {where}" if where else ""
        recs = db.execute(
            f"""SELECT w.id, w.created_at, w.reviewed_at, w.amount_paise, w.status, w.bank_name,
                       w.bank_account_number, w.bank_ifsc, w.payout_reference, w.settlement_notes,
                       a.code, u.name
                FROM withdrawals w
                JOIN agents a ON a.id = w.agent_id
                JOIN users u ON u.id = a.user_id
                {sql_w}
                ORDER BY w.id {order_dir}""",
            params,
        ).fetchall()
        columns = ["ID", "Requested", "Partner", "Bank / IFSC", "UTR / Ref", "Status", "Reviewed At", "Amount (INR)"]
        tot_settled = 0
        for r in recs:
            row = [
                f"#{r['id']}", r["created_at"][:16], f"{r['name']} ({r['code']})",
                f"{r['bank_name'] or '-'} / {r['bank_ifsc'] or '-'}", r["payout_reference"] or "-",
                r["status"].upper(), (r["reviewed_at"] or "-")[:16], format_inr_text(r["amount_paise"]),
            ]
            if q and not any(q in str(c).lower() for c in row):
                continue
            rows.append(row)
            if r["status"] == "completed":
                tot_settled += int(r["amount_paise"])
        totals = [("Payout Rows", str(len(rows))), ("Settled Payout Total", format_inr_text(tot_settled))]

    elif key == "passenger_list":
        where, params = _date_where("b.travel_date", start_iso, end_iso)
        sql_w = f"AND {where}" if where else ""
        recs = db.execute(
            f"""SELECT b.travel_date, b.return_date, p.title AS package_title, b.reference,
                       COALESCE(b.guest_name, u.name) AS passenger_name,
                       COALESCE(b.guest_phone, '-') AS phone,
                       COALESCE(b.guest_email, u.email) AS email,
                       b.travellers, b.transport_mode, b.status
                FROM bookings b
                JOIN packages p ON p.id = b.package_id
                JOIN users u ON u.id = b.customer_id
                WHERE b.status != 'cancelled' {sql_w}
                ORDER BY b.travel_date ASC, p.id ASC""",
            params,
        ).fetchall()
        columns = ["Departure", "Return", "Package", "Booking Ref", "Lead Passenger", "Phone", "Email", "Seats", "Transport", "Status"]
        pax_sum = 0
        for r in recs:
            row = [
                r["travel_date"], r["return_date"] or "-", r["package_title"], r["reference"],
                r["passenger_name"], r["phone"], r["email"], str(r["travellers"]),
                r["transport_mode"] or "-", r["status"].upper(),
            ]
            if q and not any(q in str(c).lower() for c in row):
                continue
            rows.append(row)
            pax_sum += int(r["travellers"])
        totals = [("Passenger Entries", str(len(rows))), ("Total Allocated Seats", str(pax_sum))]

    elif key == "customers":
        where, params = _date_where("u.created_at", start_iso, end_iso)
        sql_w = f"AND {where}" if where else ""
        recs = db.execute(
            f"""SELECT u.id, u.name, u.email, COALESCE(u.phone, '') AS phone, u.created_at,
                       COUNT(b.id) AS total_bookings,
                       COALESCE(SUM(CASE WHEN b.status != 'cancelled' THEN b.total_paise ELSE 0 END), 0) AS spend_paise
                FROM users u
                LEFT JOIN bookings b ON b.customer_id = u.id
                WHERE u.role = 'customer' {sql_w}
                GROUP BY u.id
                ORDER BY spend_paise {order_dir}, u.id DESC""",
            params,
        ).fetchall()
        columns = ["Customer ID", "Name", "Email", "Phone", "Registered On", "Bookings", "Total Spend (INR)"]
        sum_spend = 0
        for r in recs:
            row = [
                f"#{r['id']}", r["name"], r["email"], r["phone"] or "-",
                r["created_at"][:10], str(r["total_bookings"]), format_inr_text(r["spend_paise"]),
            ]
            if q and not any(q in str(c).lower() for c in row):
                continue
            rows.append(row)
            sum_spend += int(r["spend_paise"])
        totals = [("Customers", str(len(rows))), ("Total Customer Spend", format_inr_text(sum_spend))]

    elif key == "collections_refunds":
        where, params = _date_where("b.created_at", start_iso, end_iso)
        sql_w = f"WHERE {where}" if where else ""
        recs = db.execute(
            f"""SELECT b.reference, b.created_at, p.title AS package_title,
                       COALESCE(b.guest_name, u.name) AS payer,
                       b.payment_method, b.payment_ref, b.status, b.total_paise,
                       COALESCE((SELECT SUM(rf.amount_paise) FROM refunds rf WHERE rf.booking_id = b.id AND rf.status = 'processed'), 0) AS refunded_paise
                FROM bookings b
                JOIN packages p ON p.id = b.package_id
                JOIN users u ON u.id = b.customer_id
                {sql_w}
                ORDER BY b.created_at {order_dir}""",
            params,
        ).fetchall()
        columns = ["Booking Ref", "Date", "Customer", "Package", "Payment Method", "Payment Ref", "Status", "Amount (INR)", "Refunded (INR)"]
        sum_col = 0
        sum_ref = 0
        for r in recs:
            row = [
                r["reference"], r["created_at"][:16], r["payer"], r["package_title"],
                r["payment_method"] or "Pay Later", r["payment_ref"] or "-",
                r["status"].upper(), format_inr_text(r["total_paise"]), format_inr_text(r["refunded_paise"]),
            ]
            if q and not any(q in str(c).lower() for c in row):
                continue
            rows.append(row)
            if r["status"] in ("confirmed", "completed"):
                sum_col += int(r["total_paise"])
            sum_ref += int(r["refunded_paise"])
        totals = [("Records", str(len(rows))), ("Collected Cash", format_inr_text(sum_col)), ("Refunds Processed", format_inr_text(sum_ref))]

    elif key == "finance_pnl":
        fin = build_finance_summary(db, start_iso, end_iso)
        columns = ["Line Item", "Classification", "Amount (INR)", "Reconciliation Note"]
        pnl_rows = [
            ["Gross Booking Value (Non-Cancelled)", "Gross Volume", format_inr_text(fin["gross_booking_paise"]), f"{fin['confirmed_count']} confirmed + {fin['pending_count']} pending"],
            ["Collected Customer Cash", "Inflow", format_inr_text(fin["collected_cash_paise"]), "Confirmed & Completed Payments"],
            ["Outstanding Customer Receivables", "Receivable", format_inr_text(fin["outstanding_customer_paise"]), "Unpaid Pay-Later Bookings"],
            ["Other Operating Income", "Inflow", format_inr_text(fin["other_income_paise"]), "Finance Ledger Entries"],
            ["Processed Customer Refunds", "Outflow", format_inr_text(fin["refunds_processed_paise"]), f"{fin['refunds_count']} Refund Records"],
            ["Platform Owner Revenue Share (10%)", "Allocation", format_inr_text(fin["owner_share_paise"]), "Net of Cancellation Reversals"],
            ["Agent Commissions Generated (Net)", "Liability Accrued", format_inr_text(fin["agent_commission_generated_paise"]), "Direct + Tier Overrides - Reversals"],
            ["Commission Payouts Settled", "Outflow", format_inr_text(fin["paid_settlements_paise"]), "Completed Bank Withdrawals"],
            ["Pending Settlement Queue", "Liability", format_inr_text(fin["pending_settlements_paise"]), f"{fin['pending_settlements_count']} Queued Requests"],
            ["Supplier & Vendor Payments", "Outflow", format_inr_text(fin["supplier_payments_paise"]), "Hotels, Transport & Ops"],
            ["Payment Gateway Charges", "Outflow", format_inr_text(fin["gateway_charges_paise"]), "Transaction Processing Fees"],
            ["Operating Expenses", "Outflow", format_inr_text(fin["operating_expenses_paise"]), "Overhead & Administration"],
            ["Net Operating Cash Surplus", "Net Position", format_inr_text(fin["net_operating_surplus_paise"]), "Collected + Other - Refunds - Payouts - Expenses"],
        ]
        rows = [r for r in pnl_rows if not q or any(q in str(c).lower() for c in r)]
        totals = [
            ("Ledger Balance Audit", "BALANCED (0 variance)" if fin["ledger_balanced"] else f"Variance {fin['ledger_variance_paise']}"),
            ("Live Wallet Liability", format_inr_text(fin["live_wallet_liability_paise"])),
            ("Net Operating Surplus", format_inr_text(fin["net_operating_surplus_paise"])),
        ]

    return {
        "key": key,
        "title": title,
        "columns": columns,
        "rows": rows,
        "totals": totals,
        "row_count": len(rows),
    }


def export_report_xlsx(dataset: dict[str, Any], period_label: str) -> bytes:
    """Build a styled multi-row Excel (.xlsx) workbook from a reconciled report dataset."""
    wb = Workbook()
    ws = wb.active
    ws.title = "TravelEasy Report"

    dark_fill = PatternFill(start_color="0F172A", end_color="0F172A", fill_type="solid")
    orange_fill = PatternFill(start_color="EA580C", end_color="EA580C", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True, size=11)
    title_font = Font(color="0F172A", bold=True, size=14)
    bold_font = Font(bold=True, size=10)

    ws.append([f"TravelEasy Travel ERP — {dataset['title']}"])
    ws["A1"].font = title_font
    ws.append([f"Period: {period_label}", f"Generated: {date.today().isoformat()}", f"Rows: {dataset['row_count']}"])
    ws.append([])

    cols = dataset["columns"]
    ws.append(cols)
    hdr_row = ws.max_row
    for idx in range(1, len(cols) + 1):
        cell = ws.cell(row=hdr_row, column=idx)
        cell.fill = dark_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="left", vertical="center")

    for r in dataset["rows"]:
        ws.append(r)

    if dataset["totals"]:
        ws.append([])
        ws.append(["RECONCILED SUMMARY TOTALS"])
        sum_hdr = ws.max_row
        ws.cell(row=sum_hdr, column=1).fill = orange_fill
        ws.cell(row=sum_hdr, column=1).font = header_font
        for lbl, val in dataset["totals"]:
            ws.append([lbl, val])
            ws.cell(row=ws.max_row, column=1).font = bold_font
            ws.cell(row=ws.max_row, column=2).font = bold_font

    for col_idx in range(1, max(2, len(cols)) + 1):
        letter = get_column_letter(col_idx)
        max_len = 12
        for row_cells in ws.iter_rows(min_col=col_idx, max_col=col_idx):
            val = str(row_cells[0].value or "")
            if len(val) > max_len and row_cells[0].row >= hdr_row:
                max_len = len(val)
        ws.column_dimensions[letter].width = min(44, max_len + 4)

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def build_entity_statement_pdf(
    title: str,
    subtitle: str,
    meta_pairs: list[tuple[str, str]],
    columns: list[str],
    rows: list[list[str]],
    summary_pairs: list[tuple[str, str]],
) -> bytes:
    """Reusable formatted TravelEasy PDF statement/report generator via ReportLab."""
    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=landscape(A4),
        leftMargin=12 * mm,
        rightMargin=12 * mm,
        topMargin=12 * mm,
        bottomMargin=12 * mm,
    )
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle("TE_Title", parent=styles["Heading1"], fontSize=15, textColor=colors.HexColor("#0F172A"), spaceAfter=4)
    sub_style = ParagraphStyle("TE_Sub", parent=styles["Normal"], fontSize=9, textColor=colors.HexColor("#475569"), spaceAfter=10)
    cell_style = ParagraphStyle("TE_Cell", parent=styles["Normal"], fontSize=7.5, leading=9.5, textColor=colors.HexColor("#1E293B"))
    hdr_style = ParagraphStyle("TE_Hdr", parent=styles["Normal"], fontSize=8, leading=10, textColor=colors.white, fontName="Helvetica-Bold")

    elements: list[Any] = [
        Paragraph(f"TRAVELEASE ERP &bull; {title}", title_style),
        Paragraph(subtitle, sub_style),
    ]

    if meta_pairs:
        meta_rows = [[Paragraph(f"<b>{k}:</b> {v}", cell_style) for k, v in meta_pairs[i : i + 3]] for i in range(0, len(meta_pairs), 3)]
        meta_tbl = Table(meta_rows, hAlign="LEFT")
        meta_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F8FAFC")),
            ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
            ("PADDING", (0, 0), (-1, -1), 5),
        ]))
        elements.extend([meta_tbl, Spacer(1, 8)])

    table_data: list[list[Any]] = [[Paragraph(str(c), hdr_style) for c in columns]]
    for row in rows[:500]:
        table_data.append([Paragraph(str(v).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"), cell_style) for v in row])
    if len(rows) == 0:
        table_data.append([Paragraph("No records matching filter.", cell_style)] + [Paragraph("", cell_style)] * max(0, len(columns) - 1))

    avail_w = landscape(A4)[0] - 24 * mm
    col_w = avail_w / max(1, len(columns))
    tbl = Table(table_data, colWidths=[col_w] * len(columns), repeatRows=1)
    tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0F172A")),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F8FAFC")]),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#CBD5E1")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("PADDING", (0, 0), (-1, -1), 4),
    ]))
    elements.append(tbl)

    if summary_pairs:
        elements.append(Spacer(1, 8))
        sum_rows = [[Paragraph(f"<b>{k}</b>", hdr_style), Paragraph(f"<b>{v}</b>", hdr_style)] for k, v in summary_pairs]
        sum_tbl = Table(sum_rows, colWidths=[65 * mm, 65 * mm], hAlign="LEFT")
        sum_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#EA580C")),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.white),
            ("PADDING", (0, 0), (-1, -1), 5),
        ]))
        elements.append(sum_tbl)

    doc.build(elements)
    return buf.getvalue()


def export_report_pdf(dataset: dict[str, Any], period_label: str) -> bytes:
    return build_entity_statement_pdf(
        title=dataset["title"],
        subtitle=f"Period: {period_label} | Generated: {date.today().isoformat()} | Total Rows: {dataset['row_count']}",
        meta_pairs=[],
        columns=dataset["columns"],
        rows=dataset["rows"],
        summary_pairs=dataset["totals"],
    )


def build_monthly_history_bundle(
    db: sqlite3.Connection,
    start_iso: str,
    end_iso: str,
) -> dict[str, Any]:
    """Collect every operational history table cleanly for a given inclusive [start_iso, end_iso] window."""
    bookings = [
        dict(r)
        for r in db.execute(
            """SELECT b.id, b.reference, b.created_at, b.travel_date, b.return_date, b.travellers,
                      b.total_paise, b.status, b.payment_method, b.payment_ref,
                      COALESCE(b.guest_name, cu.name) AS guest_name,
                      COALESCE(b.guest_email, cu.email) AS guest_email,
                      b.guest_phone, p.title AS package_title, p.destination,
                      COALESCE(a.code, 'DIRECT') AS agent_code
               FROM bookings b
               JOIN packages p ON p.id = b.package_id
               JOIN users cu ON cu.id = b.customer_id
               LEFT JOIN agents a ON a.id = b.agent_id
               WHERE date(b.created_at) >= ? AND date(b.created_at) <= ?
               ORDER BY b.created_at DESC, b.id DESC""",
            (start_iso, end_iso),
        ).fetchall()
    ]
    agents = [
        dict(r)
        for r in db.execute(
            """SELECT a.id, a.code, a.depth, a.status, COALESCE(a.kyc_status, 'pending') AS kyc_status,
                      a.phone, a.created_at, u.name, u.email,
                      COALESCE(p.code, 'PLATFORM') AS sponsor_code,
                      COALESCE((SELECT SUM(wt.amount_paise) FROM wallet_transactions wt WHERE wt.agent_id = a.id), 0) AS wallet_balance_paise
               FROM agents a
               JOIN users u ON u.id = a.user_id
               LEFT JOIN agents p ON p.id = a.parent_id
               WHERE date(a.created_at) >= ? AND date(a.created_at) <= ?
               ORDER BY a.created_at DESC, a.id DESC""",
            (start_iso, end_iso),
        ).fetchall()
    ]
    customers = [
        dict(r)
        for r in db.execute(
            """SELECT u.id, u.name, u.email, u.created_at,
                      (SELECT COUNT(*) FROM bookings b WHERE b.customer_id = u.id) AS total_bookings
               FROM users u
               WHERE u.role = 'customer' AND date(u.created_at) >= ? AND date(u.created_at) <= ?
               ORDER BY u.created_at DESC, u.id DESC""",
            (start_iso, end_iso),
        ).fetchall()
    ]
    ledger_entries = [
        dict(r)
        for r in db.execute(
            """SELECT le.id, lt.tx_ref, b.reference AS booking_ref,
                      COALESCE(a.code, 'PLATFORM') AS agent_code,
                      le.entry_type, le.debit_paise, le.credit_paise, le.description, le.created_at
               FROM ledger_entries le
               JOIN ledger_transactions lt ON lt.id = le.transaction_id
               LEFT JOIN bookings b ON b.id = lt.booking_id
               LEFT JOIN agents a ON a.id = le.agent_id
               WHERE date(le.created_at) >= ? AND date(le.created_at) <= ?
               ORDER BY le.created_at DESC, le.id DESC""",
            (start_iso, end_iso),
        ).fetchall()
    ]
    wallet_transactions = [
        dict(r)
        for r in db.execute(
            """SELECT wt.id, a.code AS agent_code, u.name AS agent_name, wt.kind,
                      wt.amount_paise, wt.reference, wt.created_at
               FROM wallet_transactions wt
               JOIN agents a ON a.id = wt.agent_id
               JOIN users u ON u.id = a.user_id
               WHERE date(wt.created_at) >= ? AND date(wt.created_at) <= ?
               ORDER BY wt.created_at DESC, wt.id DESC""",
            (start_iso, end_iso),
        ).fetchall()
    ]
    withdrawals = [
        dict(r)
        for r in db.execute(
            """SELECT w.id, a.code AS agent_code, u.name AS agent_name, w.amount_paise,
                      w.status, w.bank_name, w.payout_reference, w.created_at
               FROM withdrawals w
               JOIN agents a ON a.id = w.agent_id
               JOIN users u ON u.id = a.user_id
               WHERE date(w.created_at) >= ? AND date(w.created_at) <= ?
               ORDER BY w.created_at DESC, w.id DESC""",
            (start_iso, end_iso),
        ).fetchall()
    ]
    refunds = [
        dict(r)
        for r in db.execute(
            """SELECT r.id, r.refund_ref, b.reference AS booking_ref, r.amount_paise,
                      r.refund_method, r.reason, r.status, r.created_at
               FROM refunds r
               JOIN bookings b ON b.id = r.booking_id
               WHERE date(r.created_at) >= ? AND date(r.created_at) <= ?
               ORDER BY r.created_at DESC, r.id DESC""",
            (start_iso, end_iso),
        ).fetchall()
    ]
    finance_entries = [
        dict(r)
        for r in db.execute(
            """SELECT fe.id, fe.entry_date, fe.category, fe.reference, fe.description,
                      fe.amount_paise, fe.created_at
               FROM finance_entries fe
               WHERE date(COALESCE(fe.entry_date, fe.created_at)) >= ? AND date(COALESCE(fe.entry_date, fe.created_at)) <= ?
               ORDER BY fe.entry_date DESC, fe.id DESC""",
            (start_iso, end_iso),
        ).fetchall()
    ]
    sent_emails = [
        dict(r)
        for r in db.execute(
            """SELECT id, booking_ref, recipient_name, recipient_email, email_type, subject, status, created_at
               FROM sent_emails
               WHERE date(created_at) >= ? AND date(created_at) <= ?
               ORDER BY created_at DESC, id DESC""",
            (start_iso, end_iso),
        ).fetchall()
    ]
    inquiries = [
        dict(r)
        for r in db.execute(
            """SELECT id, name, email, subject, message, status, created_at
               FROM contact_inquiries
               WHERE date(created_at) >= ? AND date(created_at) <= ?
               ORDER BY created_at DESC, id DESC""",
            (start_iso, end_iso),
        ).fetchall()
    ]
    reviews = [
        dict(r)
        for r in db.execute(
            """SELECT r.id, u.name AS customer_name, b.reference AS booking_ref, r.rating, r.body, r.created_at
               FROM reviews r
               JOIN users u ON u.id = r.customer_id
               JOIN bookings b ON b.id = r.booking_id
               WHERE date(r.created_at) >= ? AND date(r.created_at) <= ?
               ORDER BY r.created_at DESC, r.id DESC""",
            (start_iso, end_iso),
        ).fetchall()
    ]
    audit_logs = [
        dict(r)
        for r in db.execute(
            """SELECT l.id, l.action, COALESCE(u.name, 'System') AS actor, l.record_type,
                      l.record_id, l.previous_value, l.new_value, l.created_at
               FROM audit_logs l
               LEFT JOIN users u ON u.id = l.actor_id
               WHERE date(l.created_at) >= ? AND date(l.created_at) <= ?
               ORDER BY l.created_at DESC, l.id DESC""",
            (start_iso, end_iso),
        ).fetchall()
    ]

    gross_paise = sum(int(b["total_paise"]) for b in bookings if b["status"] != "cancelled")
    collected_paise = sum(int(b["total_paise"]) for b in bookings if b["status"] in ("confirmed", "completed"))
    payout_paise = sum(int(w["amount_paise"]) for w in withdrawals if w["status"] == "completed")
    refund_paise = sum(int(rf["amount_paise"]) for rf in refunds if rf["status"] == "processed")
    total_records = (
        len(bookings) + len(agents) + len(customers) + len(ledger_entries)
        + len(wallet_transactions) + len(withdrawals) + len(refunds)
        + len(finance_entries) + len(sent_emails) + len(inquiries)
        + len(reviews) + len(audit_logs)
    )
    return {
        "start_date": start_iso,
        "end_date": end_iso,
        "bookings": bookings,
        "agents": agents,
        "customers": customers,
        "ledger_entries": ledger_entries,
        "wallet_transactions": wallet_transactions,
        "withdrawals": withdrawals,
        "refunds": refunds,
        "finance_entries": finance_entries,
        "sent_emails": sent_emails,
        "inquiries": inquiries,
        "reviews": reviews,
        "audit_logs": audit_logs,
        "summary": {
            "total_records": total_records,
            "gross_paise": gross_paise,
            "collected_paise": collected_paise,
            "payout_paise": payout_paise,
            "refund_paise": refund_paise,
        },
    }


def export_monthly_history_xlsx(bundle: dict[str, Any]) -> bytes:
    """Export complete monthly operational history across categorized Excel worksheets."""
    wb = Workbook()
    dark_fill = PatternFill(start_color="0F172A", end_color="0F172A", fill_type="solid")
    orange_fill = PatternFill(start_color="EA580C", end_color="EA580C", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True, size=10)
    title_font = Font(color="0F172A", bold=True, size=13)
    bold_font = Font(bold=True, size=10)

    ws_sum = wb.active
    ws_sum.title = "Cycle Summary"
    ws_sum.append([f"TravelEasy ERP — Monthly History Archive ({bundle['start_date']} to {bundle['end_date']})"])
    ws_sum["A1"].font = title_font
    ws_sum.append([f"Generated on: {date.today().isoformat()}"])
    ws_sum.append([])
    ws_sum.append(["Category", "Record Count / Value"])
    for cell in ws_sum[4]:
        cell.fill = orange_fill
        cell.font = header_font
    summary_rows = [
        ("Bookings Created", len(bundle["bookings"])),
        ("Gross Booking Volume", format_inr_text(bundle["summary"]["gross_paise"])),
        ("Collected Cash", format_inr_text(bundle["summary"]["collected_paise"])),
        ("Agents / Partners Registered", len(bundle["agents"])),
        ("Customers Registered", len(bundle["customers"])),
        ("Commission Ledger Lines", len(bundle["ledger_entries"])),
        ("Wallet Transactions", len(bundle["wallet_transactions"])),
        ("Withdrawals / Payouts", len(bundle["withdrawals"])),
        ("Completed Payout Value", format_inr_text(bundle["summary"]["payout_paise"])),
        ("Refunds Recorded", len(bundle["refunds"])),
        ("Finance / Expense Entries", len(bundle["finance_entries"])),
        ("Dispatched Emails", len(bundle["sent_emails"])),
        ("Contact Inquiries", len(bundle["inquiries"])),
        ("Traveler Reviews", len(bundle["reviews"])),
        ("Security Audit Trail Events", len(bundle["audit_logs"])),
        ("Total Records in Cycle", bundle["summary"]["total_records"]),
    ]
    for lbl, val in summary_rows:
        ws_sum.append([lbl, val])
        ws_sum.cell(row=ws_sum.max_row, column=1).font = bold_font
    ws_sum.column_dimensions["A"].width = 34
    ws_sum.column_dimensions["B"].width = 24

    def _add_sheet(title: str, headers: list[str], rows_data: list[list[Any]]) -> None:
        ws = wb.create_sheet(title=title[:31])
        ws.append(headers)
        for cell in ws[1]:
            cell.fill = dark_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="left", vertical="center")
        for r in rows_data:
            ws.append(r)
        for ci in range(1, len(headers) + 1):
            col_l = get_column_letter(ci)
            max_len = max([len(str(c.value or "")) for c in ws[col_l]] + [12])
            ws.column_dimensions[col_l].width = min(44, max_len + 4)

    _add_sheet(
        "Bookings",
        ["Ref", "Created At", "Guest", "Email", "Package", "Travel Date", "Return Date", "Guests", "Agent Code", "Payment", "Status", "Total (INR)"],
        [[b["reference"], b["created_at"], b["guest_name"], b["guest_email"], b["package_title"], b["travel_date"], b["return_date"] or "", b["travellers"], b["agent_code"], b["payment_method"] or "", b["status"], format_inr_text(b["total_paise"])] for b in bundle["bookings"]],
    )
    _add_sheet(
        "Agents Created",
        ["ID", "Code", "Name", "Email", "Phone", "Level", "Sponsor", "KYC", "Status", "Wallet (INR)", "Created At"],
        [[a["id"], a["code"], a["name"], a["email"], a["phone"] or "", f"L{a['depth']}", a["sponsor_code"], a["kyc_status"], a["status"], format_inr_text(a["wallet_balance_paise"]), a["created_at"]] for a in bundle["agents"]],
    )
    _add_sheet(
        "Customers",
        ["ID", "Name", "Email", "Total Bookings", "Registered At"],
        [[c["id"], c["name"], c["email"], c["total_bookings"], c["created_at"]] for c in bundle["customers"]],
    )
    _add_sheet(
        "Commission Ledger",
        ["Tx Ref", "Booking Ref", "Agent", "Entry Type", "Debit (INR)", "Credit (INR)", "Description", "Created At"],
        [[le["tx_ref"], le["booking_ref"] or "", le["agent_code"], le["entry_type"], format_inr_text(le["debit_paise"]), format_inr_text(le["credit_paise"]), le["description"], le["created_at"]] for le in bundle["ledger_entries"]],
    )
    _add_sheet(
        "Wallet & Payouts",
        ["Type", "Ref / ID", "Agent", "Bank / Method", "Status / Kind", "Amount (INR)", "Created At"],
        [[
            "Wallet Tx", f"WT-{wt['id']}", wt["agent_code"], wt["reference"] or "", wt["kind"], format_inr_text(wt["amount_paise"]), wt["created_at"]
        ] for wt in bundle["wallet_transactions"]] + [[
            "Withdrawal", w["payout_reference"] or f"WD-{w['id']}", w["agent_code"], w["bank_name"] or "", w["status"], format_inr_text(w["amount_paise"]), w["created_at"]
        ] for w in bundle["withdrawals"]],
    )
    _add_sheet(
        "Finance & Refunds",
        ["Type", "Ref", "Category / Method", "Description / Reason", "Status", "Amount (INR)", "Date"],
        [[
            "Refund", rf["refund_ref"], rf["refund_method"], rf["reason"], rf["status"], format_inr_text(rf["amount_paise"]), rf["created_at"]
        ] for rf in bundle["refunds"]] + [[
            "Finance Entry", fe["reference"] or f"FIN-{fe['id']}", fe["category"], fe["description"], "recorded", format_inr_text(fe["amount_paise"]), fe["entry_date"]
        ] for fe in bundle["finance_entries"]],
    )
    _add_sheet(
        "Emails & Inquiries",
        ["Type", "Person", "Email", "Topic / Subject", "Status", "Created At"],
        [[
            f"Email ({em['email_type']})", em["recipient_name"] or "", em["recipient_email"], em["subject"], em["status"], em["created_at"]
        ] for em in bundle["sent_emails"]] + [[
            "Inquiry", iq["name"], iq["email"], f"{iq['subject']}: {iq['message'][:80]}", iq["status"], iq["created_at"]
        ] for iq in bundle["inquiries"]],
    )
    _add_sheet(
        "Audit Trail",
        ["ID", "Action", "Actor", "Record Type", "Record ID", "Previous", "New Value", "Timestamp"],
        [[al["id"], al["action"], al["actor"], al["record_type"], al["record_id"], al["previous_value"] or "", al["new_value"] or "", al["created_at"]] for al in bundle["audit_logs"]],
    )

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def export_monthly_history_pdf(bundle: dict[str, Any]) -> bytes:
    """Export complete monthly cycle summary + bookings, agents, payouts, and audit log as printable PDF."""
    rows: list[list[str]] = []
    for b in bundle["bookings"]:
        rows.append(["Booking", b["reference"], b["created_at"][:16], f"{b['guest_name']} · {b['package_title']} ({b['agent_code']})", format_inr_text(b["total_paise"]), b["status"].title()])
    for a in bundle["agents"]:
        rows.append(["Agent Created", a["code"], a["created_at"][:16], f"{a['name']} ({a['email']}) · Sponsor: {a['sponsor_code']}", format_inr_text(a["wallet_balance_paise"]), a["status"].title()])
    for c in bundle["customers"]:
        rows.append(["Customer", f"CU-{c['id']}", c["created_at"][:16], f"{c['name']} ({c['email']})", f"{c['total_bookings']} trips", "Registered"])
    for w in bundle["withdrawals"]:
        rows.append(["Payout", w["payout_reference"] or f"WD-{w['id']}", w["created_at"][:16], f"{w['agent_name']} ({w['agent_code']}) · {w['bank_name'] or 'Bank'}", format_inr_text(w["amount_paise"]), w["status"].title()])
    for rf in bundle["refunds"]:
        rows.append(["Refund", rf["refund_ref"], rf["created_at"][:16], f"{rf['booking_ref']} · {rf['reason']}", format_inr_text(rf["amount_paise"]), rf["status"].title()])
    for fe in bundle["finance_entries"]:
        rows.append(["Finance", fe["reference"] or f"FIN-{fe['id']}", fe["entry_date"], f"{fe['category']} · {fe['description']}", format_inr_text(fe["amount_paise"]), "Recorded"])
    for al in bundle["audit_logs"][:120]:
        rows.append(["Audit", f"LOG-{al['id']}", al["created_at"][:16], f"{al['action']} ({al['actor']} · {al['record_type']} #{al['record_id']})", "—", "Logged"])

    return build_entity_statement_pdf(
        title=f"Monthly Operational History Archive ({bundle['start_date']} to {bundle['end_date']})",
        subtitle=f"Complete Cycle Dump | Generated: {date.today().isoformat()} | Total Records: {bundle['summary']['total_records']}",
        meta_pairs=[
            ("Bookings", str(len(bundle["bookings"]))),
            ("Agents Created", str(len(bundle["agents"]))),
            ("Customers", str(len(bundle["customers"]))),
            ("Commission Lines", str(len(bundle["ledger_entries"]))),
            ("Payouts", str(len(bundle["withdrawals"]))),
            ("Audit Logs", str(len(bundle["audit_logs"]))),
        ],
        columns=["Category", "Reference", "Date / Time", "Details", "Amount / Metric", "Status"],
        rows=rows,
        summary_pairs=[
            ("Gross Booking Volume", format_inr_text(bundle["summary"]["gross_paise"])),
            ("Collected Cash", format_inr_text(bundle["summary"]["collected_paise"])),
            ("Payouts Completed", format_inr_text(bundle["summary"]["payout_paise"])),
            ("Refunds Processed", format_inr_text(bundle["summary"]["refund_paise"])),
        ],
    )


def _esc_pdf(val: Any) -> str:
    return str(val or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def build_booking_invoice_pdf(booking: dict[str, Any]) -> bytes:
    """Generate an official TravelEasy Tax Invoice & Booking Receipt PDF using ReportLab."""
    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=14 * mm,
        rightMargin=14 * mm,
        topMargin=14 * mm,
        bottomMargin=14 * mm,
    )
    styles = getSampleStyleSheet()
    hdr_title = ParagraphStyle("InvTitle", parent=styles["Heading1"], fontSize=18, textColor=colors.white, spaceAfter=2, fontName="Helvetica-Bold")
    hdr_sub = ParagraphStyle("InvSub", parent=styles["Normal"], fontSize=9, textColor=colors.HexColor("#D1FAE5"))
    sec_hdr = ParagraphStyle("InvSec", parent=styles["Normal"], fontSize=10, textColor=colors.HexColor("#193826"), fontName="Helvetica-Bold", spaceBefore=8, spaceAfter=4)
    cell_st = ParagraphStyle("InvCell", parent=styles["Normal"], fontSize=8.5, leading=11.5, textColor=colors.HexColor("#1E293B"))
    cell_bold = ParagraphStyle("InvCellB", parent=cell_st, fontName="Helvetica-Bold")
    tbl_hdr = ParagraphStyle("InvTblHdr", parent=styles["Normal"], fontSize=8.5, textColor=colors.white, fontName="Helvetica-Bold")
    muted_st = ParagraphStyle("InvMuted", parent=styles["Normal"], fontSize=7.8, leading=10.5, textColor=colors.HexColor("#475569"))

    ref = booking.get("reference", "N/A")
    inv_no = f"INV-{ref}"
    status = str(booking.get("status", "confirmed")).upper()
    issue_date = str(booking.get("created_at") or date.today().isoformat())[:10]
    travellers = max(1, int(booking.get("travellers") or 1))
    total_paise = int(booking.get("total_paise") or 0)
    unit_pkg_paise = int(booking.get("price_paise") or 0)
    base_total_paise = unit_pkg_paise * travellers if unit_pkg_paise > 0 else total_paise
    transport_paise = max(0, total_paise - base_total_paise)
    if base_total_paise > total_paise:
        base_total_paise = total_paise
        transport_paise = 0

    transport_mode_str = str(booking.get("transport_mode") or "Standard Transfers")
    is_flight = "flight" in transport_mode_str.lower()
    is_skip_transport = any(k in transport_mode_str.lower() for k in ("skip", "self", "no transport"))

    pkg_taxable_paise = round(base_total_paise / 1.05)
    pkg_gst_paise = base_total_paise - pkg_taxable_paise
    if transport_paise > 0 and is_flight:
        tr_taxable_paise = round(transport_paise / 1.18)
        tr_gst_paise = transport_paise - tr_taxable_paise
        tr_sac_label = "SAC 998551 · GST 18% (Air Ticket Booking)"
        gst_rate_summary = "Tour Package: 5% w/o ITC (SAC 998552) + Air Ticket: 18% (SAC 998551)"
    elif transport_paise > 0 and not is_skip_transport:
        tr_taxable_paise = round(transport_paise / 1.05)
        tr_gst_paise = transport_paise - tr_taxable_paise
        tr_sac_label = "SAC 9967 · GST 5% (Rent-a-Cab Service)"
        gst_rate_summary = "SAC 998552 (Tour Package 5% w/o ITC) &amp; SAC 9967 (Rent-a-Cab 5%)"
    else:
        tr_taxable_paise = 0
        tr_gst_paise = 0
        tr_sac_label = "Self-Arranged / No separate transport billed"
        gst_rate_summary = "SAC 998552 · Tour Package 5% (without ITC)"

    taxable_paise = pkg_taxable_paise + tr_taxable_paise
    gst_paise = pkg_gst_paise + tr_gst_paise
    cgst_paise = gst_paise // 2
    sgst_paise = gst_paise - cgst_paise

    guest_name = booking.get("guest_name") or booking.get("customer_name") or "Valued Traveller"
    guest_email = booking.get("guest_email") or booking.get("customer_email") or "-"
    guest_phone = booking.get("guest_phone") or booking.get("customer_phone") or "-"
    agent_label = f"{booking.get('agent_name')} ({booking.get('agent_code')})" if booking.get("agent_code") else "TravelEasy Direct Portal"

    banner = Table(
        [[
            Paragraph("TravelEasy Travel ERP<br/><font size=9>Official Tax Invoice &amp; Booking Confirmation</font>", hdr_title),
            Paragraph(
                f"<b>INVOICE #:</b> {_esc_pdf(inv_no)}<br/>"
                f"<b>BOOKING REF:</b> #{_esc_pdf(ref)}<br/>"
                f"<b>STATUS:</b> {_esc_pdf(status)}<br/>"
                f"<b>ISSUED:</b> {_esc_pdf(issue_date)}",
                ParagraphStyle("InvRightHdr", parent=hdr_sub, alignment=2, textColor=colors.white, leading=12),
            ),
        ]],
        colWidths=[112 * mm, 70 * mm],
    )
    banner.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#193826")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("PADDING", (0, 0), (-1, -1), 10),
        ("LINEBELOW", (0, 0), (-1, 0), 2.5, colors.HexColor("#D99A38")),
    ]))

    meta_tbl = Table(
        [
            [
                Paragraph(f"<b>Billed To (Lead Traveller):</b><br/>{_esc_pdf(guest_name)}<br/>Email: {_esc_pdf(guest_email)}<br/>Phone: {_esc_pdf(guest_phone)}", cell_st),
                Paragraph(f"<b>Tour Package &amp; Schedule:</b><br/>{_esc_pdf(booking.get('title'))} ({_esc_pdf(booking.get('destination'))})<br/>Departure: {_esc_pdf(booking.get('travel_date'))} &rarr; Return: {_esc_pdf(booking.get('return_date') or booking.get('travel_date'))}<br/>Duration: {_esc_pdf(booking.get('duration'))} &middot; Guests: {travellers}", cell_st),
            ],
            [
                Paragraph(f"<b>Payment Method:</b> {_esc_pdf(booking.get('payment_method') or 'Pay Later / Pending')}<br/><b>Payment Ref:</b> {_esc_pdf(booking.get('payment_ref') or 'Pending')}", cell_st),
                Paragraph(f"<b>Booking Channel / Attribution:</b><br/>{_esc_pdf(agent_label)}", cell_st),
            ],
        ],
        colWidths=[91 * mm, 91 * mm],
    )
    meta_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F8FAFC")),
        ("BOX", (0, 0), (-1, -1), 0.6, colors.HexColor("#CBD5E1")),
        ("INNERGRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#E2E8F0")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("PADDING", (0, 0), (-1, -1), 7),
    ]))

    items_rows = [
        [
            Paragraph("Description &amp; SAC Code", tbl_hdr),
            Paragraph("Rate / Guest", tbl_hdr),
            Paragraph("Qty", tbl_hdr),
            Paragraph("Amount (INR)", tbl_hdr),
        ],
        [
            Paragraph(f"<b>1. Tour Package: {_esc_pdf(booking.get('title'))}</b><br/><font size=7.5 color='#475569'>Accommodation, meals &amp; transport ({_esc_pdf(booking.get('destination'))}) &middot; <b>SAC 998552 &middot; GST 5% (without ITC)</b></font>", cell_st),
            Paragraph(format_inr_text(unit_pkg_paise if unit_pkg_paise > 0 else (base_total_paise // travellers)), cell_st),
            Paragraph(str(travellers), cell_st),
            Paragraph(format_inr_text(base_total_paise), cell_bold),
        ],
        [
            Paragraph(f"<b>2. Transportation: {_esc_pdf(transport_mode_str)}</b><br/><font size=7.5 color='#475569'>{tr_sac_label}</font>", cell_st),
            Paragraph(format_inr_text(transport_paise // travellers) if transport_paise else "Rs. 0", cell_st),
            Paragraph(str(travellers), cell_st),
            Paragraph(format_inr_text(transport_paise), cell_bold),
        ],
        [
            Paragraph("Taxable Value (Excl. GST)", muted_st),
            Paragraph("", cell_st),
            Paragraph("", cell_st),
            Paragraph(format_inr_text(taxable_paise), muted_st),
        ],
        [
            Paragraph(f"Inclusive GST ({gst_rate_summary})", muted_st),
            Paragraph("", cell_st),
            Paragraph("", cell_st),
            Paragraph(f"{format_inr_text(gst_paise)} (CGST {format_inr_text(cgst_paise)} + SGST {format_inr_text(sgst_paise)})", muted_st),
        ],
        [
            Paragraph("<b>GRAND TOTAL (INR, All Taxes Included)</b>", ParagraphStyle("GT", parent=cell_bold, fontSize=10, textColor=colors.HexColor("#193826"))),
            Paragraph("", cell_st),
            Paragraph("", cell_st),
            Paragraph(f"<b>{format_inr_text(total_paise)}</b>", ParagraphStyle("GTV", parent=cell_bold, fontSize=11, textColor=colors.HexColor("#193826"))),
        ],
    ]
    items_tbl = Table(items_rows, colWidths=[96 * mm, 30 * mm, 16 * mm, 40 * mm], repeatRows=1)
    items_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0F172A")),
        ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#FEF3C7")),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("PADDING", (0, 0), (-1, -1), 6),
    ]))

    raw_inc = str(booking.get("inclusions") or "").strip()
    if "\n---EXCLUSIONS---\n" in raw_inc:
        inc_part, exc_part = raw_inc.split("\n---EXCLUSIONS---\n", 1)
    else:
        inc_part, exc_part = raw_inc, str(booking.get("exclusions") or "").strip()

    inclusions_lines = [ln.strip() for ln in inc_part.splitlines() if ln.strip()]
    if not inclusions_lines:
        inclusions_lines = [
            "Private AC Vehicle & Airport/Station Transfers (as per selected option)",
            "Certified Regional Heritage Guide & Tour Desk Support",
            "Daily Breakfast & Selected Meals as per Package Plan",
            "All Sightseeing Entry Tickets & Monument Permits",
        ]

    exclusions_lines = [ln.strip() for ln in exc_part.splitlines() if ln.strip()]
    if not exclusions_lines:
        exclusions_lines = [
            "Personal expenses such as beverages, mineral water, telephone calls, laundry, porterage, and tips.",
            "Shopping, optional activities, and other personal purchases.",
            "Any additional meals or services not specifically mentioned in the itinerary.",
            "Any sightseeing, activities, or transportation not mentioned under package inclusions.",
            "Travel insurance, visa fees (if applicable), and any service not specified in inclusions.",
        ]

    itinerary_lines = [ln.strip() for ln in str(booking.get("itinerary") or "").splitlines() if ln.strip()]

    rooming_notice = (
        "<b>Important Rooming &amp; Booking Notice:</b> Final rooming list, hotel confirmation, and booking details "
        "will be shared 4 days prior to departure."
    )
    rooming_tbl = Table([[Paragraph(rooming_notice, ParagraphStyle("InvNotice", parent=cell_st, textColor=colors.HexColor("#1E3A8A")))]], colWidths=[182 * mm])
    rooming_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#EFF6FF")),
        ("BOX", (0, 0), (-1, -1), 0.7, colors.HexColor("#93C5FD")),
        ("PADDING", (0, 0), (-1, -1), 7),
    ]))

    inc_exc_rows = [[
        Paragraph("Included In Your Package", tbl_hdr),
        Paragraph("Excluded From Your Package (Exclusions)", tbl_hdr),
    ]]
    max_ie = max(len(inclusions_lines), len(exclusions_lines))
    for i in range(max_ie):
        inc_txt = f"<font color='#15803D'><b>&#10003;</b></font> {_esc_pdf(inclusions_lines[i])}" if i < len(inclusions_lines) else ""
        exc_txt = f"<font color='#B91C1C'><b>&#10005;</b></font> {_esc_pdf(exclusions_lines[i])}" if i < len(exclusions_lines) else ""
        inc_exc_rows.append([Paragraph(inc_txt, cell_st), Paragraph(exc_txt, cell_st)])

    inc_exc_tbl = Table(inc_exc_rows, colWidths=[91 * mm, 91 * mm], repeatRows=1)
    inc_exc_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (0, 0), colors.HexColor("#166534")),
        ("BACKGROUND", (1, 0), (1, 0), colors.HexColor("#991B1B")),
        ("GRID", (0, 0), (-1, -1), 0.45, colors.HexColor("#CBD5E1")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("PADDING", (0, 0), (-1, -1), 5.5),
    ]))

    policy_note = (
        "<b>Cancellation &amp; Refund Policy:</b> Self-service cancellation is available in the Traveler Portal. "
        "&ge;15 days before departure: 100% refund; 7&ndash;14 days: 75% refund; 2&ndash;6 days: 50% refund; "
        "&lt;48 hours: non-refundable. Pay Later reservations expire automatically after 72 hours (3 days) if unpaid."
    )
    if booking.get("cancel_reason"):
        policy_note += f"<br/><b>Cancellation Note:</b> {_esc_pdf(booking.get('cancel_reason'))}"

    elements: list[Any] = [
        banner,
        Spacer(1, 8),
        meta_tbl,
        Spacer(1, 8),
        rooming_tbl,
        Spacer(1, 10),
        Paragraph("ITEMIZED FARE &amp; TAX INVOICE BREAKDOWN", sec_hdr),
        items_tbl,
    ]

    if itinerary_lines:
        itin_rows = [[Paragraph("Day", tbl_hdr), Paragraph("Day-Wise Planned Itinerary", tbl_hdr)]]
        for idx, line in enumerate(itinerary_lines, start=1):
            if "—" in line:
                day_lbl, day_desc = line.split("—", 1)
            elif ":" in line and line.lower().startswith("day"):
                day_lbl, day_desc = line.split(":", 1)
            else:
                day_lbl, day_desc = f"Day {idx}", line
            itin_rows.append([
                Paragraph(f"<b>{_esc_pdf(day_lbl.strip())}</b>", cell_bold),
                Paragraph(_esc_pdf(day_desc.strip()), cell_st),
            ])
        itin_tbl = Table(itin_rows, colWidths=[26 * mm, 156 * mm], repeatRows=1)
        itin_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#193826")),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F8FAFC")]),
            ("GRID", (0, 0), (-1, -1), 0.45, colors.HexColor("#CBD5E1")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("PADDING", (0, 0), (-1, -1), 5.5),
        ]))
        elements.extend([
            Spacer(1, 10),
            Paragraph("DAY-WISE TOUR ITINERARY", sec_hdr),
            itin_tbl,
        ])

    elements.extend([
        Spacer(1, 10),
        Paragraph("PACKAGE INCLUSIONS &amp; EXCLUSIONS", sec_hdr),
        inc_exc_tbl,
        Spacer(1, 10),
        Paragraph(policy_note, muted_st),
        Spacer(1, 8),
        Paragraph("TravelEasy Travel ERP &middot; Official Computer-Generated Tax Invoice &middot; Helpline: +91 1800 200 4888 &middot; Email: traveldesk@traveleasy.local", muted_st),
    ])
    doc.build(elements)
    return buf.getvalue()
