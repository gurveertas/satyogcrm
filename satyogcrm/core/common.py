from datetime import date, datetime, timedelta
from decimal import Decimal
from flask import Response
from flask import abort
from flask import request
from flask import session
import re
import secrets

from satyogcrm.core.application import app


payment_modes = ("Cash", "UPI", "Card", "Bank transfer", "Unspecified")
payment_form_modes = (*payment_modes, "Cash + Online")


@app.template_filter("money")
def format_money(paise):
    return f"{Decimal(paise) / 100:,.2f}"


@app.template_filter("date_in")
def display_date(value):
    if not value:
        return ""
    try:
        parsed = date.fromisoformat(str(value))
    except ValueError:
        return value
    return parsed.strftime("%d/%m/%Y")


def read_form_date(value):
    return import_date(value.strip(), "the date")


def import_date(value, label):
    for pattern in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(value, pattern).date()
        except ValueError:
            continue
    raise ValueError(f"Enter {label} as YYYY-MM-DD or DD/MM/YYYY.")


def read_amount(value):
    value = value.strip()
    if not re.fullmatch(r"[0-9]{1,7}(?:\.[0-9]{1,2})?", value):
        raise ValueError("Enter an amount in rupees with up to two decimal places.")
    amount = int(Decimal(value) * 100)
    if amount > 100_000_000:
        raise ValueError("Enter an amount of ₹10,00,000 or less.")
    return amount


@app.template_filter("expiry_timing")
def expiry_timing(end_date, status, start_date=None, today=None):
    today = today or date.today()
    if status == "Frozen":
        return "Expiry paused"
    if status == "Upcoming" and start_date:
        days = (date.fromisoformat(start_date) - today).days
        return f"Starts in {days} {'day' if days == 1 else 'days'}"
    days = (date.fromisoformat(end_date) - today).days
    if days < 0:
        elapsed = -days
        return f"Expired {elapsed} {'day' if elapsed == 1 else 'days'} ago"
    if days == 0:
        return "Expires today"
    return f"Expires in {days} {'day' if days == 1 else 'days'}"


def membership_status(start_date, end_date, today):
    if end_date < today:
        return "Expired"
    if start_date > today:
        return "Upcoming"
    if end_date <= today + timedelta(days=7):
        return "Expiring Soon"
    return "Active"


def form_token():
    if "admin_form_token" not in session:
        session["admin_form_token"] = secrets.token_urlsafe(32)
    return session["admin_form_token"]


def verify_form_token():
    expected = session.get("admin_form_token")
    supplied = request.form.get("token", "")
    if not expected or not secrets.compare_digest(supplied.encode(), expected.encode()):
        abort(400, "This form expired. Open the page again and retry.")


def private_page(html):
    response = Response(html, mimetype="text/html")
    response.headers["Cache-Control"] = "no-store"
    return response
