import csv
import os
import secrets
import re
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from io import StringIO
from hashlib import sha256
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic
from urllib.parse import quote

import click
from flask import Flask, Response, abort, jsonify, redirect, render_template_string, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash


app = Flask(__name__)
on_vercel = os.environ.get("VERCEL") == "1"
app.secret_key = os.environ.get("SATYOG_SESSION_SECRET") or secrets.token_bytes(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Strict",
    SESSION_COOKIE_SECURE=on_vercel or os.environ.get("SATYOG_HTTPS") == "1",
    STAFF_DATABASE=Path(app.instance_path) / "staff.db",
)
database = Path(__file__).resolve().with_name("studio.db")
payment_modes = ("Cash", "UPI", "Card", "Bank transfer", "Unspecified")
payment_form_modes = (*payment_modes, "Cash + Online")
staff_usernames = ("user1", "user2", "user3")


def connect_staff_db():
    path = Path(app.config["STAFF_DATABASE"])
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.execute("""
        CREATE TABLE IF NOT EXISTS staff_accounts (
            username TEXT PRIMARY KEY NOT NULL,
            password_hash TEXT NOT NULL
        )
    """)
    return db


@app.cli.command("seed-staff")
def seed_staff():
    """Create initial staff accounts and print their generated passwords once."""
    created = []
    with closing(connect_staff_db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        for username in staff_usernames:
            if db.execute("SELECT 1 FROM staff_accounts WHERE username = ?", (username,)).fetchone():
                continue
            password = secrets.token_urlsafe(24)
            db.execute("INSERT INTO staff_accounts VALUES (?, ?)", (username, generate_password_hash(password)))
            created.append((username, password))
    for username, password in created:
        click.echo(f"{username}\t{password}")
    if not created:
        click.echo("All initial staff accounts already exist.")


@app.cli.command("staff-password-hash")
@click.password_option()
def staff_password_hash(password):
    """Generate a staff password hash for a hosted deployment."""
    if not 16 <= len(password) <= 256:
        raise click.ClickException("Use a password between 16 and 256 characters.")
    click.echo(generate_password_hash(password))


def get_staff_password_hash(username):
    if on_vercel:
        if username not in staff_usernames:
            return None
        return os.environ.get(f"SATYOG_STAFF_{username.upper()}_HASH")
    with closing(connect_staff_db()) as db:
        account = db.execute("SELECT password_hash FROM staff_accounts WHERE username = ?", (username,)).fetchone()
    return account[0] if account else None


@app.before_request
def require_staff_login():
    if request.endpoint in (None, "login") or session.get("staff_username"):
        return None
    if request.method in ("GET", "HEAD"):
        return redirect(url_for("login"))
    abort(401, "Sign in to SATYOG CRM before submitting this request.")


@app.after_request
def prevent_staff_page_caching(response):
    response.headers["Cache-Control"] = "no-store"
    return response


LOGIN_PAGE = """<!doctype html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Sign in | SATYOG CRM</title>
    <style>
        body { margin: 0; min-height: 100vh; display: grid; place-items: center;
               background: #f4f7f5; color: #192e26; font: 1rem system-ui, sans-serif; }
        main { box-sizing: border-box; width: min(26rem, calc(100% - 2rem)); padding: 2rem;
               background: white; border: 1px solid #d4e0d9; border-radius: .75rem; }
        h1 { margin: 0 0 1.25rem; font-size: 1.5rem; }
        form { display: grid; gap: .75rem; }
        input, button { box-sizing: border-box; width: 100%; border-radius: .375rem;
                        padding: .65rem; font: inherit; }
        input { border: 1px solid #748c80; }
        button { border: 0; background: #235940; color: white; cursor: pointer; }
        [role=alert] { color: #a12a25; }
    </style>
</head>
<body>
<main>
    <h1>Sign in to SATYOG CRM</h1>
    {% if error %}<p role="alert">{{ error }}</p>{% endif %}
    <form method="post">
        <input type="hidden" name="token" value="{{ token }}">
        <label for="username">Username</label>
        <input id="username" name="username" value="{{ username }}" autocomplete="username" maxlength="64" required>
        <label for="password">Password</label>
        <input id="password" name="password" type="password" autocomplete="current-password" maxlength="256" required>
        <button type="submit">Sign in</button>
    </form>
</main>
</body>
</html>"""


@app.route("/login", methods=["GET", "POST"])
def login():
    if on_vercel and (
        not os.environ.get("SATYOG_SESSION_SECRET")
        or not any(get_staff_password_hash(name) for name in staff_usernames)
    ):
        abort(503, "Staff sign-in is awaiting deployment configuration.")
    if session.get("staff_username"):
        return redirect(url_for("home"))
    username = ""
    error = ""
    if request.method == "POST":
        verify_form_token()
        username = request.form.get("username", "").strip().lower()[:64]
        password = request.form.get("password", "")
        password_hash = get_staff_password_hash(username)
        if password_hash and 0 < len(password) <= 256 and check_password_hash(password_hash, password):
            session.clear()
            session["staff_username"] = username
            return redirect(url_for("home"), code=303)
        error = "Incorrect username or password."
    return render_template_string(LOGIN_PAGE, token=form_token(), username=username, error=error), 401 if error else 200


@app.post("/logout")
def logout():
    verify_form_token()
    session.clear()
    return redirect(url_for("login"), code=303)


def connect_db():
    db = sqlite3.connect(database)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


def init_db():
    with closing(connect_db()) as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS admissions (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                phone TEXT NOT NULL,
                batch TEXT NOT NULL,
                joined_on TEXT NOT NULL,
                start_date TEXT NOT NULL,
                end_date TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS plan_fees (
                admission_id INTEGER PRIMARY KEY REFERENCES admissions(id),
                amount INTEGER NOT NULL CHECK (amount >= 0)
            );

            CREATE TABLE IF NOT EXISTS payments (
                id INTEGER PRIMARY KEY,
                admission_id INTEGER NOT NULL REFERENCES admissions(id),
                amount INTEGER NOT NULL CHECK (amount > 0),
                mode TEXT NOT NULL,
                paid_on TEXT NOT NULL
            );
        """)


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


PAGE = """
<!doctype html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>SATYOG CRM</title>
    <style>
        * { box-sizing: border-box; }
        body { font: 16px system-ui; color: #1b3026; background: #f3f6f3;
               max-width: 1040px; margin: 32px auto; padding: 0 16px; }
        section { background: white; border-radius: 12px; padding: 20px;
                  margin-bottom: 16px; overflow-x: auto; }
        form { display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr));
               gap: 14px; align-items: end; }
        label { display: grid; gap: 5px; }
        input, select, button { font: inherit; padding: 9px; border-radius: 6px;
                                border: 1px solid #bac8bf; }
        button { background: #245d46; color: white; cursor: pointer; }
        a { color: #245d46; }
        table { width: 100%; border-collapse: collapse; text-align: left; }
        th, td { border-bottom: 1px solid #e1e8e2; padding: 9px; }
        .error, .Expired { color: #a32424; }
        .lookup-result { grid-column: 1 / -1; padding: 12px; background: #fff4dc; border-radius: 8px; }
        .lookup-result a { display: block; margin-top: 5px; }
        .directory-head { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 12px; }
        .student-name { font-weight: 700; }
        .student-actions summary {
            display: inline-grid; place-items: center; width: 38px; height: 36px;
            background: #f1f5f1; color: #174331; border: 1px solid #d6e1d7;
            border-radius: 8px; cursor: pointer; font-size: 20px; list-style: none;
        }
        .student-actions summary::-webkit-details-marker { display: none; }
        .student-actions summary:hover { background: #e1eee5; }
        .student-action-list { display: grid; gap: 2px; margin-top: 6px; min-width: 148px; }
        .student-action-list a { padding: 5px 7px; border-radius: 5px; text-decoration: none; }
        .student-action-list a:hover { background: #eaf1ec; text-decoration: underline; }
        .student-action-list .delete-action { color: #9c2525; }
        form label, form input, form select { min-width: 0; }
        .bulk-students-form { display: block; }
        .bulk-students-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 12px; margin: 14px 0; }
        .bulk-students-actions button { background: #9c2525; }
        .bulk-students-form th label { display: flex; align-items: center; white-space: nowrap; }
        .bulk-students-form input[type="checkbox"] { width: 16px; height: 16px; }
        .directory-head p { margin: 4px 0 12px; }
        button:disabled { opacity: .55; cursor: default; }
        .Expiring { color: #805300; }
    </style>
</head>
<body>
    {% if member is not defined %}<h1>Students</h1>{% endif %}
    <nav><a href="{{ url_for('dashboard') }}">Dashboard</a> ·
         <a href="{{ url_for('attendance') }}">Attendance</a> ·
         <a href="{{ url_for('enquiries') }}">Enquiries</a> ·
         <a href="{{ url_for('batches') }}">Batches</a></nav>
    {% if error %}<p class="error" role="alert">{{ error }}</p>{% endif %}
    {% if message %}<p role="status">{{ message }}</p>{% endif %}

    {% if member is defined %}
        <p><a href="{{ url_for('home') }}">Back to Members</a></p>
        <h2>Fees &amp; Payments</h2>
        <p><a href="{{ url_for('fees_reconciliation') }}">Fees Reconciliation</a></p>
        <p>{{ member.name }} · {{ member.batch }}</p>

        <section>
            <h3>Plan Fee</h3>
            <form method="post">
                <label>Total fee (₹)
                    <input name="amount" type="number" min="0" max="1000000"
                           step="0.01" required
                           value="{{ '%.2f'|format(fee / 100) if fee is not none else '' }}">
                </label>
                <button name="action" value="fee">Save Plan Fee</button>
            </form>
            <p><strong>Paid</strong> ₹{{ paid|money }}</p>
            {% if fee is not none %}
                <p><strong>Pending</strong> ₹{{ (fee - paid)|money }}</p>
            {% endif %}
        </section>

        {% if fee is not none and fee > paid %}
            <section>
                <h3 id="record-payment">Record a Payment</h3>
                <form method="post">
                    <label>Amount received (₹)
                        <input name="amount" type="number" min="0.01" step="0.01"
                               max="{{ '%.2f'|format((fee - paid) / 100) }}" value="{{ split_values.get('amount', '') }}" required>
                    </label>
                    <label>Payment mode
                        <select name="mode">
                            {% for mode in modes %}
                                <option {% if mode == split_values.get('mode') %}selected{% endif %}>{{ mode }}</option>
                            {% endfor %}
                        </select>
                    </label>
                    <label>Payment date
                        <input name="paid_on" type="text" placeholder="DD/MM/YYYY" pattern="[0-9]{1,2}/[0-9]{1,2}/[0-9]{4}" value="{{ payment_date|date_in }}" required>
                    </label>
                    {% include "split_payment_fields" %}
                    <button name="action" value="payment">Save Payment</button>
                </form>
            </section>
        {% endif %}

        <section>
            <h3>Payment History</h3>
            {% if payments %}
                <table>
                    <thead><tr><th>Date</th><th>Mode</th><th>Amount</th><th>Action</th></tr></thead>
                    <tbody>
                    {% for payment in payments %}
                        <tr>
                            <td>{{ payment.paid_on|date_in }}</td>
                            <td>{{ payment.mode }}</td>
                            <td>₹{{ payment.amount|money }}</td>
                            <td><a href="{{ url_for('receipt', payment_id=payment.id) }}">Receipt</a> ·
                            <a href="{{ url_for('edit_record', kind='payment', item_id=payment.id) }}">Edit Payment</a> ·
                            <a href="{{ url_for('delete_record', kind='payment', item_id=payment.id) }}">Delete</a></td>
                        </tr>
                    {% endfor %}
                    </tbody>
                </table>
            {% else %}
                <p>No payments recorded yet.</p>
            {% endif %}
        </section>

    {% else %}
        <section>
            <h2 id="new-admission">New Admission</h2>
            {% if enquiry_id %}<p>Converting an enquiry to admission.
                <a href="{{ url_for('enquiries') }}">Back to Enquiries</a></p>{% endif %}
            <form method="post" action="{{ url_for('home') }}">
                {% if enquiry_id %}<input type="hidden" name="enquiry_id" value="{{ enquiry_id }}">{% endif %}
                <label>Member name
                    <input name="name" maxlength="100" required
                           value="{{ form.get('name', '') }}">
                </label>
                <label>WhatsApp number
                    <input id="admission-phone" type="tel" name="phone" maxlength="25" autocomplete="tel" required
                           value="{{ form.get('phone', '') }}">
                </label>
                <div id="phone-lookup" class="lookup-result" role="status" {% if not duplicates %}hidden{% endif %}>
                    {% if duplicates %}
                        <strong>Student already added.</strong>
                        {% for match in duplicates %}
                            <a href="{{ url_for('student_profile', member_id=match.id) }}">{{ match.name }} · {{ match.batch }}</a>
                        {% endfor %}
                    {% endif %}
                </div>
                <script>
                document.addEventListener('DOMContentLoaded', () => {
                    const phone = document.getElementById('admission-phone');
                    const result = document.getElementById('phone-lookup');
                    let timer;
                    let sequence = 0;
                    phone.addEventListener('input', lookup);
                    function lookup() {
                        clearTimeout(timer);
                        const current = ++sequence;
                        result.replaceChildren();
                        result.hidden = true;
                        if (phone.value.replace(/\\D/g, '').length < 7) return;
                        timer = setTimeout(async () => {
                            try {
                                const response = await fetch({{ url_for('student_lookup')|tojson }}, {
                                    method: 'POST',
                                    body: new URLSearchParams({phone: phone.value})
                                });
                                if (!response.ok) return;
                                const matches = await response.json();
                                if (current !== sequence || !matches.length) return;
                                const title = document.createElement('strong');
                                title.textContent = 'This number is already on file. Open the matching profile to renew, or enter a different student name for a shared number.';
                                result.append(title);
                                for (const match of matches) {
                                    const link = document.createElement('a');
                                    link.href = match.url;
                                    link.textContent = match.name + ' · ' + match.batch;
                                    result.append(link);
                                }
                                result.hidden = false;
                            } catch {
                                // The server still checks for duplicates when the form is saved.
                            }
                        }, 240);
                    }
                    if (phone.value && result.hidden) lookup();
                });
                </script>
                <label>Batch
                    <select name="batch" required>
                        <option value="">Select batch</option>
                        {% for name in batch_options %}<option {% if name == form_batch %}selected{% endif %}>{{ name }}</option>{% endfor %}
                    </select>
                </label>
                {% include "plan_picker" %}
                <label>Plan start date
                    <input type="text" placeholder="DD/MM/YYYY" pattern="[0-9]{1,2}/[0-9]{1,2}/[0-9]{4}" name="start_date" required
                           value="{{ form.get('start_date', today)|date_in }}">
                </label>
                <label>Last valid date
                    <input type="text" placeholder="DD/MM/YYYY" pattern="[0-9]{1,2}/[0-9]{1,2}/[0-9]{4}" name="end_date" required
                           value="{{ form.get('end_date', '')|date_in }}">
                </label>
                {% include "admission_fees_fields" %}
                <button type="submit">Save Admission</button>
            </form>
        </section>

        <section>
            <div class="directory-head">
                <div><h2 id="student-list">All Students</h2><p>{{ members|length }} of {{ student_count }} students</p></div>
                <p><a href="{{ url_for('home', _anchor='new-admission') }}">New Admission</a> ·
                   <a href="{{ url_for('student_import') }}">Import Students</a></p>
            </div>
            <form method="get" action="{{ url_for('home', _anchor='student-list') }}">
                <label>Search students <input name="q" value="{{ search }}" placeholder="Name or WhatsApp"></label>
                <label>Batch <select name="batch"><option value="">All batches</option>
                    {% for name in batch_options %}<option {% if name == batch_filter %}selected{% endif %}>{{ name }}</option>{% endfor %}
                </select></label>
                <label>Status <select name="status"><option value="">All statuses</option>
                    {% for name in statuses %}<option {% if name == status_filter %}selected{% endif %}>{{ name }}</option>{% endfor %}
                </select></label>
                <label><span><input type="checkbox" name="dues" value="1" {% if dues_only %}checked{% endif %}> Pending fees only</span></label>
                <button>Filter</button><a href="{{ url_for('home', _anchor='student-list') }}">Clear filters</a>
            </form>
            {% if members %}
                <form id="bulk-students" class="bulk-students-form" method="post" action="{{ url_for('bulk_delete_students') }}">
                    <input type="hidden" name="token" value="{{ bulk_token }}">
                    <div class="bulk-students-actions">
                        <button id="bulk-delete-button" name="action" value="preview">Delete Selected</button>
                        <span id="selection-count" aria-live="polite">0 selected</span>
                    </div>
                <table>
                    <thead>
                        <tr><th><label><input id="select-all-students" type="checkbox"> Select All</label></th>
                            <th>Name</th><th>WhatsApp</th><th>Batch</th><th>Plan Start Date</th>
                            <th>Last valid date</th><th>Status</th><th>Balance</th><th>Actions</th></tr>
                    </thead>
                    <tbody>
                    {% for entry in members %}
                        <tr>
                            <td><input type="checkbox" name="student_ids" value="{{ entry.member_id }}"
                                       aria-label="Select {{ entry.name }}"></td>
                            <td><a class="student-name" href="{{ url_for('student_profile', member_id=entry.member_id) }}">{{ entry.name }}</a>
                                <br><small>{{ entry.renewal_count }} renewal{{ 's' if entry.renewal_count != 1 else '' }}</small></td>
                            <td>{{ entry.phone }}</td>
                            <td>{{ entry.batch }}</td>
                            <td>{{ entry.start_date|date_in }}</td>
                            <td>{{ entry.end_date|date_in }}</td>
                            <td>
                                <span class="status-pill status-{{ entry.status|lower|replace(' ', '-') }}">{{ entry.status }}</span>
                                <small class="status-caption">{{ entry.end_date|expiry_timing(entry.status, entry.start_date) }}</small>
                            </td>
                            <td>{% if entry.due %}₹{{ entry.due|money }}
                                {% elif entry.fee_not_set %}<small>Fee not set</small>
                                {% else %}₹0.00{% endif %}</td>
                            <td>
                                <details class="student-actions">
                                    <summary aria-label="Actions for {{ entry.name }}">⋯</summary>
                                    <div class="student-action-list">
                                        <a href="{{ url_for('fees', member_id=entry.id) }}">Fees &amp; Payments</a>
                                        <a href="{{ url_for('renew', member_id=entry.member_id) }}">Renew Plan &amp; History</a>
                                        <a href="{{ url_for('edit_record', kind='student', item_id=entry.member_id) }}">Edit Student</a>
                                        <a href="{{ url_for('edit_record', kind='plan', item_id=entry.id) }}">Edit Plan</a>
                                        <a class="delete-action" href="{{ url_for('delete_record', kind='student', item_id=entry.member_id) }}">Delete Student</a>
                                    </div>
                                </details>
                            </td>
                        </tr>
                    {% endfor %}
                    </tbody>
                </table>
                </form>
                <script>
                document.addEventListener('DOMContentLoaded', () => {
                    const tableForm = document.getElementById('bulk-students');
                    const selectAll = document.getElementById('select-all-students');
                    const boxes = Array.from(tableForm.querySelectorAll('input[name="student_ids"]'));
                    const count = document.getElementById('selection-count');
                    const button = document.getElementById('bulk-delete-button');
                    function refresh() {
                        const selected = boxes.filter(box => box.checked).length;
                        count.textContent = selected + ' selected';
                        button.disabled = selected === 0;
                        selectAll.checked = selected === boxes.length;
                        selectAll.indeterminate = selected > 0 && selected < boxes.length;
                    }
                    selectAll.addEventListener('change', () => {
                        boxes.forEach(box => { box.checked = selectAll.checked; });
                        refresh();
                    });
                    tableForm.addEventListener('change', refresh);
                    refresh();
                });
                </script>
            {% else %}
                <p>{{ 'No students match these filters.' if search or batch_filter or status_filter or dues_only else 'Admissions will appear here after you save them.' }}</p>
            {% endif %}
        </section>
    {% endif %}
</body>
</html>
"""


@app.route("/", methods=["GET", "POST"])
def home():
    today = date.today()
    form = request.form
    error = ""

    duplicates = []
    enquiry_id = request.values.get("enquiry_id", type=int)
    search = request.args.get("q", "").strip()
    batch_filter = canonical_batch(request.args.get("batch", ""))
    status_filter = request.args.get("status", "")
    dues_only = request.args.get("dues") == "1"
    statuses = ("Active", "Expiring Soon", "Expired", "Upcoming", "Frozen")
    with closing(connect_db()) as db, db:
        if request.method == "POST":
            db.execute("BEGIN IMMEDIATE")
        if enquiry_id is not None:
            lead = db.execute("""
                SELECT name, phone, batch FROM enquiries
                WHERE id=? AND admission_id IS NULL AND stage <> 'Closed'
            """, (enquiry_id,)).fetchone()
            if lead is None:
                abort(409, "This enquiry has already joined, was closed, or could not be found.")
            if request.method == "GET":
                form = dict(lead)

        if request.method == "POST":
            name = form.get("name", "").strip()
            phone = form.get("phone", "").strip()
            batch = canonical_batch(form.get("batch", ""))

            try:
                start, end, preset = plan_dates(db, form)
                if end < start:
                    error = "Last valid date must be on or after the plan start date."
            except (ValueError, OverflowError):
                error = "Choose valid plan dates and a valid membership plan."

            if not error:
                try:
                    total_fee, payment = read_admission_fees(form, preset, today)
                except ValueError as exc:
                    error = str(exc)

            if not 1 <= len(name) <= 100 or batch not in OFFICIAL_BATCHES:
                error = "Enter a member name and choose one of the four studio batches."
            elif not (7 <= sum(char.isdecimal() for char in phone) <= 15 and len(phone) <= 25):
                error = "Enter a valid WhatsApp number."

            duplicates = [row for row in matching_students(db, phone)
                          if student_name_key(row["name"]) == student_name_key(name)]
            if duplicates:
                error = "Student already added. Open the existing profile to renew their plan."
            elif not phone_match_key(phone):
                error = "Enter a valid WhatsApp number."

            if not error:
                cursor = db.execute("""
                    INSERT INTO admissions (name, phone, batch, joined_on, start_date, end_date)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, (name, phone, batch, today.isoformat(), start.isoformat(), end.isoformat()))
                assign_plan(db, cursor.lastrowid, preset)
                save_admission_fees(db, cursor.lastrowid, total_fee, payment)
                if enquiry_id is not None:
                    db.execute(
                        "UPDATE enquiries SET admission_id=? WHERE id=?",
                        (cursor.lastrowid, enquiry_id),
                    )
                return redirect(url_for("home", saved=1), code=303)

        batch_options = batch_names()
        presets = plan_presets(db)
        frozen = frozen_plan_ids(db)
        dues = {r["member_id"]: r["due"] for r in db.execute("""
            SELECT COALESCE(r.member_id, f.admission_id) AS member_id,
                   SUM(MAX(f.amount - COALESCE(p.paid, 0), 0)) AS due
            FROM plan_fees f LEFT JOIN renewals r ON r.plan_id=f.admission_id
            LEFT JOIN (SELECT admission_id,SUM(amount) AS paid FROM payments GROUP BY admission_id) p
              ON p.admission_id=f.admission_id
            GROUP BY COALESCE(r.member_id, f.admission_id)
        """)}
        digits = re.sub(r"\D", "", search)
        phone_query = digits if re.fullmatch(r"[0-9+(). -]+", search) else ""
        members = []
        rows = db.execute("""
            SELECT a.*, COALESCE(r.member_id, a.id) AS member_id
            FROM admissions AS a
            LEFT JOIN renewals AS r ON r.plan_id = a.id
            ORDER BY a.id DESC
        """).fetchall()
        fee_plan_ids = {row[0] for row in db.execute("SELECT admission_id FROM plan_fees")}
        missing_fee_members = {row["member_id"] for row in rows if row["id"] not in fee_plan_ids}
        renewal_counts = {}
        for row in rows:
            if row["id"] != row["member_id"]:
                root = row["member_id"]
                renewal_counts[root] = renewal_counts.get(root, 0) + 1
        for row in member_overview(rows, today).values():
            entry = dict(row)
            entry["status"] = membership_status(
                date.fromisoformat(row["start_date"]),
                date.fromisoformat(row["end_date"]),
                today,
            )
            if row["id"] in frozen:
                entry["status"] = "Frozen"
            entry["due"] = dues.get(row["member_id"], 0)
            entry["fee_not_set"] = row["member_id"] in missing_fee_members
            entry["renewal_count"] = renewal_counts.get(row["member_id"], 0)
            if search and search.casefold() not in row["name"].casefold() and (
                not phone_query or (phone_query not in re.sub(r"\D", "", row["phone"])
                                    and phone_match_key(search) != phone_match_key(row["phone"]))
            ):
                continue
            if batch_filter and batch_filter != row["batch"]:
                continue
            if status_filter and (status_filter != entry["status"] and not (
                    status_filter == "Active" and entry["status"] == "Expiring Soon")):
                continue
            if dues_only and not entry["due"]:
                continue
            members.append(entry)

    if status_filter == "Expired":
        members.sort(key=lambda entry: entry["end_date"], reverse=True)

    message = "Admission saved." if request.args.get("saved") == "1" and not error else ""
    deleted = request.args.get("deleted", type=int)
    if deleted and not error:
        message = f"{deleted} student(s) deleted."
    return render_crm_page(
        PAGE, members=members, today=today.isoformat(), form=form, enquiry_id=enquiry_id, batch_options=batch_options,
        form_batch=canonical_batch(form.get("batch", "")), error=error, message=message, presets=presets, search=search, batch_filter=batch_filter,
        status_filter=status_filter, statuses=statuses, dues_only=dues_only, modes=payment_form_modes, duplicates=duplicates,
        student_count=len({row["member_id"] for row in rows}), bulk_token=form_token() if members else "",
    )


@app.route("/members/<int:member_id>/fees", methods=["GET", "POST"])
def fees(member_id):
    error = ""
    today = date.today()
    payment_date = request.form.get("paid_on", today.isoformat())

    with closing(connect_db()) as db, db:
        if request.method == "POST":
            db.execute("BEGIN IMMEDIATE")

        member = db.execute(
            "SELECT * FROM admissions WHERE id = ?", (member_id,)
        ).fetchone()
        if member is None:
            abort(404)

        fee_row = db.execute(
            "SELECT amount FROM plan_fees WHERE admission_id = ?", (member_id,)
        ).fetchone()
        fee = fee_row["amount"] if fee_row is not None else None

        payments = db.execute(
            "SELECT * FROM payments WHERE admission_id = ? ORDER BY id DESC",
            (member_id,),
        ).fetchall()
        paid = sum(payment["amount"] for payment in payments)

        if request.method == "POST":
            action = request.form.get("action")
            mode = request.form.get("mode")

            try:
                amount = read_amount(request.form.get("amount", ""))

                if action == "fee":
                    if amount < paid:
                        raise ValueError("Plan fee cannot be below the amount already paid.")
                    db.execute("""
                        INSERT INTO plan_fees (admission_id, amount) VALUES (?, ?)
                        ON CONFLICT(admission_id) DO UPDATE SET amount = excluded.amount
                    """, (member_id, amount))

                elif action == "payment":
                    try:
                        paid_on = read_form_date(payment_date)
                    except ValueError:
                        raise ValueError("Enter a valid payment date.") from None
                    if paid_on > today:
                        raise ValueError("Payment date cannot be in the future.")
                    if fee is None:
                        raise ValueError("Save the plan fee first.")
                    if not 0 < amount <= fee - paid:
                        raise ValueError("Payment must be greater than zero and within the pending balance.")
                    parts = payment_parts(request.form, amount, mode, paid_on.isoformat())
                    add_payment_parts(db, member_id, parts)

                else:
                    raise ValueError("Choose a valid action.")

            except ValueError as exc:
                error = str(exc)
            else:
                return redirect(url_for("fees", member_id=member_id, saved=action), code=303)

    messages = {"fee": "Plan fee saved.", "payment": "Payment saved."}
    message = messages.get(request.args.get("saved"), "") if not error else ""
    return render_crm_page(
        PAGE, member=member, fee=fee, paid=paid, payments=payments,
        modes=payment_form_modes, error=error, message=message,
        payment_date=payment_date, today=today.isoformat(),
        split_values=request.form if request.form.get("action") == "payment" else {},
    )



def whatsapp_reminder(row, status, balance, remind_expiry):
    raw_phone = row["phone"].strip()
    if not re.fullmatch(r"\+?[0-9() .-]+", raw_phone):
        return None
    number = re.sub(r"[^0-9]", "", raw_phone)
    if not raw_phone.startswith("+") and len(number) == 10:
        number = "91" + number
    if not re.fullmatch(r"[1-9][0-9]{7,14}", number):
        return None
    # Numbers without an explicit international prefix must be Indian mobile numbers.
    if not raw_phone.startswith("+") and not re.fullmatch(r"91[6-9][0-9]{9}", number):
        return None

    end_date = date.fromisoformat(row["end_date"]).strftime("%d %b %Y")
    lines = [f"Hi {row['name']}, this is SATYOG Yoga Studio."]
    if remind_expiry:
        if status == "Expired":
            lines.append(f"Your yoga plan expired on {end_date}.")
        else:
            lines.append(f"Your yoga plan is valid through {end_date}.")
        lines.append("Reply here if you would like to renew.")
    if balance:
        lines.append(f"The pending fee for the plan ending {end_date} is ₹{format_money(balance)}.")
    lines.append("Thank you!")
    return f"https://wa.me/{number}?text={quote(chr(10).join(lines), safe='')}"


def followup_sort_key(item):
    row, status, *_ = item
    end_day = date.fromisoformat(row["end_date"]).toordinal()
    if status == "Expired":
        return (0, -end_day)
    return (1, end_day)


@app.get("/dashboard")
def dashboard():
    today = date.today()

    with closing(connect_db()) as db:
        rows = db.execute("""
            SELECT a.*, f.amount AS fee, COALESCE(p.paid, 0) AS paid,
                   COALESCE(r.member_id, a.id) AS member_id
            FROM admissions AS a
            LEFT JOIN renewals AS r ON r.plan_id = a.id
            LEFT JOIN plan_fees AS f ON f.admission_id = a.id
            LEFT JOIN (
                SELECT admission_id, SUM(amount) AS paid
                FROM payments
                GROUP BY admission_id
            ) AS p ON p.admission_id = a.id
            ORDER BY a.end_date, a.name
        """).fetchall()
        frozen = frozen_plan_ids(db)
        due_enquiries = db.execute("""
            SELECT id,name,followup_date FROM enquiries WHERE admission_id IS NULL
              AND stage <> 'Closed' AND followup_date <= ? ORDER BY followup_date,id
        """, (today.isoformat(),)).fetchall()

    counts = {
        "Aaj ke admissions": 0,
        "Active members": 0,
        "Expiring soon": 0,
        "Expired": 0,
        "Frozen": 0,
    }
    pending_total = 0
    followups = []
    selected = member_overview(rows, today)
    upcoming_members = {
        row["member_id"] for row in rows if row["start_date"] > today.isoformat()
    }

    for row in rows:
        status = membership_status(
            date.fromisoformat(row["start_date"]),
            date.fromisoformat(row["end_date"]),
            today,
        )
        if row["id"] in frozen:
            status = "Frozen"
        balance = max(0, row["fee"] - row["paid"]) if row["fee"] is not None else None

        is_selected = row["id"] == selected[row["member_id"]]["id"]
        if row["id"] == row["member_id"] and row["joined_on"] == today.isoformat():
            counts["Aaj ke admissions"] += 1
        if is_selected:
            if status == "Frozen":
                counts["Frozen"] += 1
            if status in ("Active", "Expiring Soon"):
                counts["Active members"] += 1
            if status == "Expiring Soon":
                counts["Expiring soon"] += 1
            if status == "Expired":
                counts["Expired"] += 1

        pending_total += balance or 0

        show_expiry = is_selected and status in ("Expiring Soon", "Expired")
        if show_expiry or balance:
            remind_expiry = show_expiry and row["member_id"] not in upcoming_members
            reminder = (
                whatsapp_reminder(row, status, balance, remind_expiry)
                if remind_expiry or balance else None
            )
            followups.append((row, status, balance, reminder, remind_expiry or bool(balance)))

    followups.sort(key=followup_sort_key)
    with closing(connect_db()) as db:
        due_by_plan = {row["id"]: row["next_on"] for row in followup_queue(db, today) if row["due"]}
    renewal_due = len(due_by_plan)
    visible_plan_ids = {plan["id"] for plan in selected.values()}
    followup_tabs = {
        "due": ("Due Today", sorted(
            (item for item in followups if item[0]["id"] in due_by_plan),
            key=lambda item: (due_by_plan[item[0]["id"]], followup_sort_key(item)),
        )),
        "expiring": ("Expiring Soon", [item for item in followups if item[1] == "Expiring Soon"
                                      and item[0]["id"] in visible_plan_ids]),
        "expired": ("Recently Expired", [item for item in followups if item[1] == "Expired"
                                             and item[0]["id"] in visible_plan_ids]),
        "all": ("All Follow-ups", followups),
    }
    selected_tab = request.args.get("followup", "due")
    if selected_tab not in followup_tabs:
        selected_tab = "due"
    visible_followups = followup_tabs[selected_tab][1]

    return render_crm_page("""
        <!doctype html>
        <html lang="en">
        <meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <title>Dashboard | SATYOG CRM</title>
        <style>
            body { font: 16px system-ui; background: #f3f6f3; color: #1b3026;
                   max-width: 1000px; margin: 32px auto; padding: 0 16px; }
            .cards { display: grid; gap: 12px;
                     grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); }
            article, section { background: white; padding: 16px; border-radius: 12px; }
            article strong { display: block; font-size: 26px; margin-top: 6px; }
            .cards .metric-link { display: block; height: 100%; text-decoration: none; color: inherit; }
            .cards article:has(.metric-link):hover { background: #edf5ef; }
            .metric-arrow { float: right; color: #57836b; }
            .followup-tabs { display: flex; flex-wrap: wrap; gap: 8px; margin: 0 0 12px; }
            .followup-tab {
                display: inline-flex; min-height: 42px; align-items: center; gap: 6px;
                padding: 8px 12px; border: 1px solid #d6e1d7; border-radius: 8px;
                text-decoration: none; font-weight: 650;
            }
            .followup-tab:hover { background: #edf5ef; }
            .followup-tab[aria-current="page"] { background: #245d46; color: white; border-color: #245d46; }
            section { margin-top: 20px; overflow-x: auto; }
            table { width: 100%; border-collapse: collapse; text-align: left; }
            th, td { padding: 10px; border-bottom: 1px solid #e1e8e2; }
            a { color: #245d46; }
            .dashboard-shortcuts { display: grid; gap: 10px; margin: 0 0 22px; }
            .shortcut-row { display: flex; flex-wrap: wrap; gap: 8px; }
            .dashboard-shortcuts .shortcut {
                display: inline-flex; align-items: center; gap: 8px; min-height: 44px;
                padding: 8px 14px; border: 1px solid #cddbd2; border-radius: 9px;
                background: white; color: #174331; font-size: .9rem; font-weight: 650;
                text-decoration: none; line-height: 1.35;
            }
            .dashboard-shortcuts .shortcut:hover { background: #e6f0e9; border-color: #779a84; }
            .dashboard-shortcuts .shortcut-primary { background: #245d46; color: white; border-color: #245d46; }
            .dashboard-shortcuts .shortcut-primary:hover { background: #174331; color: white; }
            .shortcut-count {
                min-width: 24px; padding: 2px 6px; border-radius: 999px; text-align: center;
                background: #e6f0e9; color: #174331; font-size: .8rem; font-variant-numeric: tabular-nums;
            }
            .shortcut-count.is-due { background: #fce9d0; color: #713a14; }
            @media (max-width: 540px) {
                .shortcut-row { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); }
                .dashboard-shortcuts .shortcut { padding: 8px 10px; justify-content: space-between; }
            }
        </style>

        <h1>SATYOG CRM Dashboard</h1>
        <nav class="dashboard-shortcuts" aria-label="Dashboard shortcuts">
            <div class="shortcut-row" role="group" aria-label="Daily actions">
                <a class="shortcut shortcut-primary" href="{{ url_for('home', _anchor='new-admission') }}">New Admission</a>
                <a class="shortcut" href="{{ url_for('attendance') }}">Mark Attendance</a>
                <a class="shortcut" href="{{ url_for('enquiries', _anchor='new-enquiry') }}">Add Enquiry</a>
            </div>
            <div class="shortcut-row" role="group" aria-label="Follow-up shortcuts">
                <a class="shortcut" href="{{ url_for('renewal_followups', view='due') }}">Renewal follow-ups due
                    <span class="shortcut-count{% if renewal_due %} is-due{% endif %}">{{ renewal_due }}</span></a>
                <a class="shortcut" href="{{ url_for('home', status='Expiring Soon', _anchor='student-list') }}">Expiring in 7 days</a>
                <a class="shortcut" href="{{ url_for('home', dues=1, _anchor='student-list') }}">Students with pending fees</a>
                <a class="shortcut" href="{{ url_for('fees_reconciliation') }}">Fees reconciliation</a>
                <a class="shortcut" href="#due-enquiries">Due enquiries
                    <span class="shortcut-count{% if due_enquiries %} is-due{% endif %}">{{ due_enquiries|length }}</span></a>
            </div>
        </nav>

        <div class="cards">
            <article>Aaj ke admissions<strong>{{ counts['Aaj ke admissions'] }}</strong></article>
            <article><a class="metric-link" href="{{ url_for('home', status='Active', _anchor='student-list') }}">
                Active today <span class="metric-arrow" aria-hidden="true">↗</span><strong>{{ counts['Active members'] }}</strong></a></article>
            <article><a class="metric-link" href="{{ url_for('dashboard', followup='expiring', _anchor='dashboard-followups') }}">
                Expiring soon <span class="metric-arrow" aria-hidden="true">↗</span><strong>{{ counts['Expiring soon'] }}</strong></a></article>
            <article><a class="metric-link" href="{{ url_for('dashboard', followup='due', _anchor='dashboard-followups') }}">
                Renewals due <span class="metric-arrow" aria-hidden="true">↗</span><strong>{{ renewal_due }}</strong></a></article>
            <article><a class="metric-link" href="{{ url_for('dashboard', followup='expired', _anchor='dashboard-followups') }}">
                Expired <span class="metric-arrow" aria-hidden="true">↗</span><strong>{{ counts['Expired'] }}</strong></a></article>
            <article><a class="metric-link" href="{{ url_for('home', status='Frozen', _anchor='student-list') }}">
                Frozen <span class="metric-arrow" aria-hidden="true">↗</span><strong>{{ counts['Frozen'] }}</strong></a></article>
            <article><a class="metric-link" href="{{ url_for('home', dues=1, _anchor='student-list') }}">
                Pending fees <span class="metric-arrow" aria-hidden="true">↗</span><strong>₹{{ pending_total|money }}</strong></a></article>
        </div>

        <section id="dashboard-followups">
            <h2>Follow-ups</h2>
            <nav class="followup-tabs" aria-label="Filter follow-ups">
                {% for key, (label, items) in followup_tabs.items() %}
                    <a class="followup-tab" href="{{ url_for('dashboard', followup=key, _anchor='dashboard-followups') }}"
                       {% if key == selected_tab %}aria-current="page"{% endif %}>{{ label }} ({{ items|length }})</a>
                {% endfor %}
            </nav>
            {% if selected_tab == 'due' %}
                <p>Scheduled renewal follow-ups due today or overdue.
                   <a href="{{ url_for('renewal_followups', view='due') }}">Open tracker</a></p>
            {% endif %}
            {% if followups %}
                <table>
                    <thead>
                        <tr><th>Member</th><th>Last valid date</th>
                            <th>Status</th><th>Pending fees</th><th>Reminder</th></tr>
                    </thead>
                    <tbody>
                        {% for row, status, balance, reminder, needs_reminder in followups %}
                            <tr>
                                <td><a href="{{ url_for('fees', member_id=row.id) }}">
                                    {{ row.name }}
                                </a></td>
                                <td>{{ row.end_date|date_in }}</td>
                                <td><span class="status-pill status-{{ status|lower|replace(' ', '-') }}">{{ status }}</span>
                                    <small class="status-caption">{{ row.end_date|expiry_timing(status, row.start_date) }}</small>
                                    {% if selected_tab == 'due' %}<small class="status-caption">Due {{ due_by_plan[row.id]|date_in }}</small>{% endif %}
                                </td>
                                <td>
                                    {% if balance is none %}Fee not set
                                    {% else %}₹{{ balance|money }}{% endif %}
                                </td>
                                <td>
                                    {% if reminder %}
                                        <a href="{{ reminder }}" target="_blank" rel="noopener noreferrer">
                                            Open WhatsApp Draft
                                        </a>
                                    {% elif needs_reminder %}
                                        Check WhatsApp number
                                    {% else %}
                                        Renewal scheduled
                                    {% endif %}
                                </td>
                            </tr>
                        {% endfor %}
                    </tbody>
                </table>
            {% else %}
                <p>No follow-ups in this view.</p>
            {% endif %}
        </section>
        <section id="due-enquiries">
            <h2>Due Enquiries</h2>
            {% for lead in due_enquiries %}
                <p><a href="{{ url_for('enquiries', edit=lead.id) }}">{{ lead.name }}</a> · {{ lead.followup_date|date_in }}</p>
            {% else %}<p>No enquiry follow-ups due today.</p>{% endfor %}
        </section>
        </html>
    """, counts=counts, pending_total=pending_total, followups=visible_followups,
        due_enquiries=due_enquiries, renewal_due=renewal_due, followup_tabs=followup_tabs,
        selected_tab=selected_tab, due_by_plan=due_by_plan)

def init_renewals():
    with closing(connect_db()) as db, db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS renewals (
                plan_id INTEGER PRIMARY KEY REFERENCES admissions(id),
                member_id INTEGER NOT NULL REFERENCES admissions(id)
            )
        """)


def member_overview(rows, today):
    """Keep one plan per member for the Members list and Dashboard."""
    groups = {}
    for row in rows:
        groups.setdefault(row["member_id"], []).append(row)

    selected = {}
    for member_id, plans in groups.items():
        started = [plan for plan in plans if plan["start_date"] <= today.isoformat()]
        if started:
            valid = [plan for plan in started if today.isoformat() <= plan["end_date"]]
            selected[member_id] = max(valid or started,
                                      key=lambda plan: (plan["start_date"], plan["id"]))
        else:
            selected[member_id] = min(plans, key=lambda plan: plan["start_date"])
    return selected


@app.route("/members/<int:member_id>/renew", methods=["GET", "POST"])
def renew(member_id):
    error = ""
    form = request.form

    with closing(connect_db()) as db, db:
        if request.method == "POST":
            db.execute("BEGIN IMMEDIATE")

        member = db.execute("""
            SELECT * FROM admissions
            WHERE id = ?
              AND NOT EXISTS (SELECT 1 FROM renewals WHERE plan_id = admissions.id)
        """, (member_id,)).fetchone()
        if member is None:
            abort(404)

        plans = db.execute("""
            SELECT a.* FROM admissions AS a
            LEFT JOIN renewals AS r ON r.plan_id = a.id
            WHERE a.id = ? OR r.member_id = ?
            ORDER BY a.end_date DESC, a.id DESC
        """, (member_id, member_id)).fetchall()

        today = date.today()
        presets = plan_presets(db)
        freeze_rows = db.execute("""
            SELECT f.* FROM plan_freezes f
            LEFT JOIN renewals r ON r.plan_id=f.admission_id
            WHERE COALESCE(r.member_id, f.admission_id)=? ORDER BY f.started_on DESC, f.id DESC
        """, (member_id,)).fetchall()
        frozen = {row["admission_id"] for row in freeze_rows if not row["resumed_on"]}
        details = plan_details(db, plans, member_id, today)
        earliest = date.fromisoformat(plans[0]["end_date"]) + timedelta(days=1)
        renewal_batch = canonical_batch(form.get("batch", plans[0]["batch"]))

        if request.method == "POST":
            try:
                start, end, preset = plan_dates(db, form)
            except (ValueError, OverflowError):
                error = "Choose valid plan dates and a valid membership plan."
            else:
                if frozen:
                    error = "Resume the frozen membership before booking a renewal."
                elif start < earliest:
                    error = f"Start date must be {display_date(earliest)} or later."
                elif end < start:
                    error = "Last valid date must be on or after the start date."
                elif renewal_batch not in OFFICIAL_BATCHES:
                    error = "Choose one of the four studio batches."
                else:
                    try:
                        total_fee, payment = read_admission_fees(form, preset, today)
                    except ValueError as exc:
                        error = str(exc)

                if not error:
                    cursor = db.execute("""
                        INSERT INTO admissions
                            (name, phone, batch, joined_on, start_date, end_date)
                        VALUES (?, ?, ?, ?, ?, ?)
                    """, (
                        member["name"], member["phone"], renewal_batch,
                        member["joined_on"], start.isoformat(), end.isoformat(),
                    ))
                    assign_plan(db, cursor.lastrowid, preset)
                    save_admission_fees(db, cursor.lastrowid, total_fee, payment)
                    db.execute(
                        "INSERT INTO renewals (plan_id, member_id) VALUES (?, ?)",
                        (cursor.lastrowid, member_id),
                    )
                    db.execute("INSERT INTO renewal_reporting VALUES (?, ?)",
                               (cursor.lastrowid, today.isoformat()))
                    return redirect(
                        url_for("renew", member_id=member_id, saved=1), code=303
                    )

    history = [
        (
            plan,
            "Frozen" if plan["id"] in frozen else membership_status(
                date.fromisoformat(plan["start_date"]),
                date.fromisoformat(plan["end_date"]),
                today,
            ),
        )
        for plan in plans
    ]

    return render_crm_page("""
        <!doctype html>
        <html lang="en">
        <meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <title>Renew Plan | SATYOG CRM</title>
        <style>
            body { font: 16px system-ui; background: #f3f6f3; color: #1b3026;
                   max-width: 720px; margin: 32px auto; padding: 0 16px; }
            section { background: white; padding: 20px; border-radius: 12px;
                      margin: 16px 0; }
            label { display: block; margin: 12px 0; }
            input, button { font: inherit; padding: 8px; }
            button { background: #245d46; color: white; border: 0; border-radius: 6px; }
        </style>
        <p><a href="{{ url_for('home') }}">Back to Members</a></p>
        <h1>Renew Plan</h1>
        <p>{{ member.name }} · {{ member.batch }}</p>

        <section>
            {% if error %}<p role="alert">{{ error }}</p>{% endif %}
            {% if saved %}<p role="status">Renewal #{{ history|length - 1 }} saved.</p>{% endif %}
            <form method="post" action="{{ url_for('renew', member_id=member.id) }}">
                {% include "plan_picker" %}
                <label>Batch <select name="batch" required>
                    <option value="">Select batch</option>
                    {% for name in batch_choices %}<option {% if name == renewal_batch %}selected{% endif %}>{{ name }}</option>{% endfor %}
                </select></label>
                <label>New plan start date
                    <input name="start_date" type="text" placeholder="DD/MM/YYYY" pattern="[0-9]{1,2}/[0-9]{1,2}/[0-9]{4}" required
                           value="{{ form.get('start_date', earliest)|date_in }}">
                </label>
                <label>New last valid date
                    <input name="end_date" type="text" placeholder="DD/MM/YYYY" pattern="[0-9]{1,2}/[0-9]{1,2}/[0-9]{4}" required
                           value="{{ form.get('end_date', '')|date_in }}">
                </label>
                {% include "admission_fees_fields" %}
                <button type="submit">Save Renewal</button>
            </form>
        </section>

        <section>
            <h2>Plan History · {{ history|length - 1 }} renewal(s)</h2>
            {% for plan, status in history %}
                <p>
                    {{ plan.start_date|date_in }} to {{ plan.end_date|date_in }} · {{ status }}
                    · {{ plan.end_date|expiry_timing(status, plan.start_date) }}
                    {% if plan.id in details %}
                        · {{ details[plan.id][0] }}
                        {% if details[plan.id][1] is not none %} · {{ details[plan.id][1] }} classes left{% endif %}
                    {% endif %}
                    · <a href="{{ url_for('edit_record', kind='plan', item_id=plan.id) }}">Edit Plan</a>
                    · <a href="{{ url_for('fees', member_id=plan.id) }}">
                        Fees &amp; Payments
                    </a>
                </p>
                {% if status == 'Frozen' or (status in ('Active', 'Expiring Soon') and not has_upcoming) %}
                    <form method="post" action="{{ url_for('freeze_plan', plan_id=plan.id) }}">
                        {% if status == 'Frozen' %}<button name="action" value="resume">Resume Plan</button>
                        {% else %}<button name="action" value="freeze">Freeze Plan</button>{% endif %}
                    </form>
                {% endif %}
            {% endfor %}
        </section>
        {% if freeze_rows %}
        <section>
            <h2>Freeze History</h2>
            {% for row in freeze_rows %}
                <p>Plan #{{ row.admission_id }} · Frozen {{ row.started_on|date_in }} ·
                   {{ 'Resumed ' ~ (row.resumed_on|date_in) if row.resumed_on else 'Still frozen' }}</p>
            {% endfor %}
        </section>
        {% endif %}
        </html>
    """, member=member, history=history, earliest=earliest.isoformat(),
        form=form, error=error, saved=request.args.get("saved") == "1", presets=presets,
        details=details, freeze_rows=freeze_rows, today=today.isoformat(), modes=payment_form_modes,
        batch_choices=OFFICIAL_BATCHES, renewal_batch=renewal_batch,
        has_upcoming=any(plan["start_date"] > today.isoformat() for plan in plans))

def init_attendance():
    with closing(connect_db()) as db, db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS attendance (
                class_date TEXT NOT NULL,
                batch TEXT NOT NULL,
                member_id INTEGER NOT NULL REFERENCES admissions(id),
                present INTEGER NOT NULL CHECK (present IN (0, 1)),
                PRIMARY KEY (class_date, batch, member_id)
            )
        """)


@app.route("/attendance", methods=["GET", "POST"])
def attendance():
    today = date.today()
    values = request.form if request.method == "POST" else request.args
    batch = canonical_batch(values.get("batch", ""))
    try:
        class_date = read_form_date(values.get("day", today.isoformat()))
        if class_date > today:
            raise ValueError
    except ValueError:
        abort(400, "Choose a valid class date on or before today.")
    day = class_date.isoformat()

    with closing(connect_db()) as db, db:
        if request.method == "POST":
            db.execute("BEGIN IMMEDIATE")

        batches = batch_names()
        if batch and batch not in batches:
            abort(400, "Choose a batch from the list.")

        roster = db.execute("""
            WITH roster_ids AS (
                SELECT COALESCE(r.member_id, a.id) AS member_id
                FROM admissions AS a
                LEFT JOIN renewals AS r ON r.plan_id = a.id
                WHERE a.batch = ? AND a.start_date <= ? AND a.end_date >= ?
                  AND NOT EXISTS (SELECT 1 FROM plan_freezes f WHERE f.admission_id=a.id
                   AND f.started_on <= ? AND (f.resumed_on IS NULL OR f.resumed_on > ?))
                UNION
                SELECT member_id FROM attendance WHERE batch = ? AND class_date = ?
            )
            SELECT a.id, a.name, att.present
            FROM roster_ids AS roster
            JOIN admissions AS a ON a.id = roster.member_id
            LEFT JOIN attendance AS att
              ON att.member_id = a.id AND att.batch = ? AND att.class_date = ?
            ORDER BY a.name COLLATE NOCASE, a.id
        """, (batch, day, day, day, day, batch, day, batch, day)).fetchall()

        if request.method == "POST":
            if not roster:
                abort(400, "There are no eligible members for this date and batch.")
            submitted_ids = set(values.getlist("roster_id"))
            present_ids = set(values.getlist("present"))
            if submitted_ids != {str(row["id"]) for row in roster} or not present_ids <= submitted_ids:
                abort(409, "The roster changed. Open Attendance again and reload this date and batch.")
            db.executemany("""
                INSERT INTO attendance (class_date, batch, member_id, present)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(class_date, batch, member_id)
                DO UPDATE SET present = excluded.present
            """, [(day, batch, row["id"], int(str(row["id"]) in present_ids))
                  for row in roster])
            return redirect(url_for("attendance", day=day, batch=batch, saved=1), code=303)

    present_count = sum(row["present"] == 1 for row in roster)
    absent_count = sum(row["present"] == 0 for row in roster)
    return render_crm_page("""
        <!doctype html>
        <html lang="en">
        <meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <title>Attendance | SATYOG CRM</title>
        <style>
            body { font: 16px system-ui; max-width: 780px; margin: 32px auto;
                   padding: 0 16px; color: #1b3026; background: #f3f6f3; }
            section { background: white; border-radius: 12px; padding: 20px; margin: 16px 0; }
            label { display: inline-block; margin: 6px 12px 6px 0; }
            input, select, button { font: inherit; padding: 8px; }
            button { background: #245d46; color: white; border: 0; border-radius: 6px; }
            a { color: #245d46; }
            table { width: 100%; text-align: left; border-collapse: collapse; margin: 12px 0; }
            td, th { padding: 8px; border-bottom: 1px solid #e1e8e2; }
        </style>
        <nav><a href="{{ url_for('home') }}">Members</a> ·
             <a href="{{ url_for('dashboard') }}">Dashboard</a></nav>
        <h1>Batch-wise Attendance</h1>
        {% if saved %}<p role="status">Attendance saved.</p>{% endif %}
        <section>
            {% if batches %}
            <form method="get">
                <label>Date <input type="text" placeholder="DD/MM/YYYY" pattern="[0-9]{1,2}/[0-9]{1,2}/[0-9]{4}" name="day" value="{{ day|date_in }}" required></label>
                <label>Batch
                    <select name="batch" required>
                        <option value="">Select batch</option>
                        {% for option in batches %}
                            <option {% if option == batch %}selected{% endif %}>{{ option }}</option>
                        {% endfor %}
                    </select>
                </label>
                <button>Load Members</button>
            </form>
            {% else %}
                <p>Add an admission to create your first batch.</p>
            {% endif %}
        </section>
        {% if batch %}
        <section>
            <h2>{{ batch }} · {{ day|date_in }}</h2>
            {% if roster %}
                <p>Present {{ present_count }} · Absent {{ absent_count }} ·
                   Unmarked {{ roster|length - present_count - absent_count }}</p>
                <p>Tick members who attended. Unticked members will be saved as absent.</p>
                <form method="post" action="{{ url_for('attendance') }}">
                    <input type="hidden" name="day" value="{{ day }}">
                    <input type="hidden" name="batch" value="{{ batch }}">
                    <table>
                        <thead><tr><th>Member</th><th>Present</th><th>Saved entry</th></tr></thead>
                        <tbody>
                        {% for row in roster %}
                            <tr>
                                <td><label for="present-{{ row.id }}">{{ row.name }} (#{{ row.id }})</label>
                                    <input type="hidden" name="roster_id" value="{{ row.id }}"></td>
                                <td><input id="present-{{ row.id }}" type="checkbox" name="present"
                                           value="{{ row.id }}" {% if row.present == 1 %}checked{% endif %}></td>
                                <td>{% if row.present is not none %}
                                    <a href="{{ url_for('delete_record', kind='attendance', item_id=row.id, day=day, batch=batch) }}">Clear Entry</a>
                                {% else %}Unmarked{% endif %}</td>
                            </tr>
                        {% endfor %}
                        </tbody>
                    </table>
                    <button>Save Attendance</button>
                </form>
            {% else %}
                <p>No members had a valid plan for this batch on this date.</p>
            {% endif %}
        </section>
        {% endif %}
        </html>
    """, roster=roster, batches=batches, batch=batch, day=day, today=today.isoformat(),
        present_count=present_count, absent_count=absent_count,
        saved=request.args.get("saved") == "1")


ENQUIRY_STAGES = ("New", "Contacted", "Trial Booked", "Closed")


def init_enquiries():
    with closing(connect_db()) as db, db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS enquiries (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                phone TEXT NOT NULL,
                batch TEXT NOT NULL,
                stage TEXT NOT NULL,
                trial_date TEXT,
                followup_date TEXT,
                created_on TEXT NOT NULL,
                admission_id INTEGER UNIQUE REFERENCES admissions(id)
            )
        """)


@app.route("/enquiries", methods=["GET", "POST"])
def enquiries():
    today = date.today().isoformat()
    error = ""
    with closing(connect_db()) as db, db:
        if request.method == "POST":
            db.execute("BEGIN IMMEDIATE")
            fields = request.form
            name = fields.get("name", "").strip()
            phone = fields.get("phone", "").strip()
            batch = canonical_batch(fields.get("batch", ""))
            stage = fields.get("stage", "New")
            trial = fields.get("trial_date", "")
            followup = fields.get("followup_date", "")
            try:
                trial = read_form_date(trial).isoformat() if trial else None
                followup = read_form_date(followup).isoformat() if followup else None
                if not 1 <= len(name) <= 100 or len(batch) > 80:
                    raise ValueError("Enter a name and a batch of up to 80 characters.")
                if not (7 <= sum(c.isdecimal() for c in phone) <= 15 and len(phone) <= 25):
                    raise ValueError("Enter a valid WhatsApp number.")
                if stage not in ENQUIRY_STAGES:
                    raise ValueError("Choose a valid status.")
                if stage == "Trial Booked" and not trial:
                    raise ValueError("Enter a trial date for a booked trial.")
            except ValueError as exc:
                error = str(exc) if str(exc).startswith(("Enter", "Choose")) else "Enter valid dates."
            else:
                lead_id = fields.get("lead_id", type=int)
                if lead_id is None:
                    db.execute("""
                        INSERT INTO enquiries
                            (name, phone, batch, stage, trial_date, followup_date, created_on)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                    """, (name, phone, batch, stage, trial, followup, today))
                else:
                    result = db.execute("""
                        UPDATE enquiries
                        SET name=?, phone=?, batch=?, stage=?, trial_date=?, followup_date=?
                        WHERE id=? AND admission_id IS NULL
                    """, (name, phone, batch, stage, trial, followup, lead_id))
                    if result.rowcount != 1:
                        abort(409, "This enquiry is unavailable or has already joined.")
                return redirect(url_for("enquiries", saved=1), code=303)

        editing = request.args.get("edit", type=int)
        entry = db.execute(
            "SELECT * FROM enquiries WHERE id=? AND admission_id IS NULL", (editing,)
        ).fetchone() if editing is not None else None
        if editing is not None and entry is None:
            abort(404)
        rows = db.execute("""
            SELECT * FROM enquiries
            ORDER BY CASE WHEN admission_id IS NULL AND stage <> 'Closed'
                               AND followup_date <= ? THEN 0 ELSE 1 END,
                     followup_date IS NULL, followup_date, id DESC
        """, (today,)).fetchall()

    form = request.form if error else (dict(entry) if entry else {})
    return render_crm_page("""
        <!doctype html>
        <html lang="en">
        <meta charset="utf-8">
        <meta name="viewport" content="width=device-width,initial-scale=1">
        <title>Enquiries | SATYOG CRM</title>
        <style>
            body { font: 16px system-ui; color: #1b3026; background: #f3f6f3;
                   max-width: 1060px; margin: 32px auto; padding: 0 16px; }
            section { background: white; padding: 20px; border-radius: 12px;
                      margin-bottom: 16px; overflow-x: auto; }
            form { display: flex; gap: 12px; flex-wrap: wrap; align-items: end; }
            label { display: grid; gap: 4px; }
            input, select, button { font: inherit; padding: 8px; }
            button { background: #245d46; color: white; border: 0; border-radius: 6px; }
            a { color: #245d46; }
            th, td { padding: 8px; border-bottom: 1px solid #e1e8e2; text-align: left; }
            table { width: 100%; border-collapse: collapse; }
            .due { color: #8b3020; font-weight: 700; }
        </style>
        <nav><a href="{{ url_for('home') }}">Members</a> ·
             <a href="{{ url_for('dashboard') }}">Dashboard</a> ·
             <a href="{{ url_for('attendance') }}">Attendance</a></nav>
        <h1>Enquiries &amp; Follow-ups</h1>
        {% if error %}<p class="due" role="alert">{{ error }}</p>{% endif %}
        {% if saved %}<p role="status">Enquiry saved.</p>{% endif %}
        <section>
            <h2 id="new-enquiry">{{ 'Edit Enquiry' if editing else 'New Enquiry' }}</h2>
            <form method="post">
                {% if editing %}<input type="hidden" name="lead_id" value="{{ editing }}">{% endif %}
                <label>Name <input name="name" maxlength="100" required value="{{ form.get('name', '') }}"></label>
                <label>WhatsApp <input name="phone" type="tel" maxlength="25" required value="{{ form.get('phone', '') }}"></label>
                <label>Preferred batch <input name="batch" maxlength="80" value="{{ form.get('batch', '') }}"></label>
                <label>Status <select name="stage">
                    {% for stage in stages %}
                        <option {% if stage == form.get('stage', 'New') %}selected{% endif %}>{{ stage }}</option>
                    {% endfor %}
                </select></label>
                <label>Trial date <input type="text" placeholder="DD/MM/YYYY" pattern="[0-9]{1,2}/[0-9]{1,2}/[0-9]{4}" name="trial_date" value="{{ (form.get('trial_date') or '')|date_in }}"></label>
                <label>Next follow-up <input type="text" placeholder="DD/MM/YYYY" pattern="[0-9]{1,2}/[0-9]{1,2}/[0-9]{4}" name="followup_date" value="{{ (form.get('followup_date') or '')|date_in }}"></label>
                <button>Save Enquiry</button>
                {% if editing %}<a href="{{ url_for('enquiries') }}">Cancel</a>{% endif %}
            </form>
        </section>
        <section>
            <h2>Enquiry List</h2>
            {% if rows %}
                <table>
                    <thead><tr><th>Name</th><th>WhatsApp</th><th>Batch</th><th>Status</th>
                        <th>Trial</th><th>Follow-up</th><th>Actions</th></tr></thead>
                    <tbody>
                    {% for row in rows %}
                        {% set due = not row.admission_id and row.stage != 'Closed'
                                     and row.followup_date and row.followup_date <= today %}
                        <tr>
                            <td>{{ row.name }}</td><td>{{ row.phone }}</td><td>{{ row.batch or '—' }}</td>
                            <td>{{ 'Joined' if row.admission_id else row.stage }}</td>
                            <td>{{ (row.trial_date|date_in) or '—' }}</td>
                            <td class="{{ 'due' if due else '' }}">{{ (row.followup_date|date_in) or '—' }}
                                {% if due %} · Due{% endif %}</td>
                            <td>
                                {% if row.admission_id %}
                                    <a href="{{ url_for('fees', member_id=row.admission_id) }}">Fees</a>
                                {% else %}
                                    <a href="{{ url_for('enquiries', edit=row.id) }}">Edit</a>
                                    {% if row.stage != 'Closed' %}
                                        · <a href="{{ url_for('home', enquiry_id=row.id) }}">Convert to Admission</a>
                                    {% endif %}
                                {% endif %}
                                · <a href="{{ url_for('delete_record', kind='enquiry', item_id=row.id) }}">Delete</a>
                            </td>
                        </tr>
                    {% endfor %}
                    </tbody>
                </table>
            {% else %}
                <p>No enquiries recorded yet.</p>
            {% endif %}
        </section>
        </html>
    """, rows=rows, editing=editing, form=form, stages=ENQUIRY_STAGES, today=today,
        error=error, saved=request.args.get("saved") == "1" and not error)


def init_batches():
    with closing(connect_db()) as db, db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS batches (
                name TEXT PRIMARY KEY,
                days TEXT NOT NULL,
                start_time TEXT NOT NULL,
                end_time TEXT NOT NULL,
                instructor TEXT NOT NULL,
                capacity INTEGER NOT NULL CHECK (capacity > 0)
            )
        """)


def batch_names():
    return list(OFFICIAL_BATCHES)


@app.route("/batches", methods=["GET", "POST"])
def batches():
    today = date.today().isoformat()
    error = ""
    form = {}
    with closing(connect_db()) as db, db:
        if request.method == "POST":
            form = {key: request.form.get(key, "").strip() for key in
                    ("name", "days", "start_time", "end_time", "instructor", "capacity")}
            form["name"] = canonical_batch(form["name"])
            if form["name"] not in OFFICIAL_BATCHES:
                error = "Choose one of the four studio batches."
            elif not (1 <= len(form["days"]) <= 100 and 1 <= len(form["instructor"]) <= 100):
                error = "Enter a batch name, days and instructor."
            elif not all(re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", form[key])
                         for key in ("start_time", "end_time")):
                error = "Enter valid start and end times."
            elif form["start_time"] >= form["end_time"]:
                error = "End time must be after start time on the same day."
            elif not re.fullmatch(r"[0-9]{1,4}", form["capacity"]) or int(form["capacity"]) < 1:
                error = "Enter a capacity between 1 and 9,999."
            else:
                db.execute("""
                    INSERT INTO batches (name, days, start_time, end_time, instructor, capacity)
                    VALUES (:name, :days, :start_time, :end_time, :instructor, :capacity)
                    ON CONFLICT(name) DO UPDATE SET days=excluded.days,
                        start_time=excluded.start_time, end_time=excluded.end_time,
                        instructor=excluded.instructor, capacity=excluded.capacity
                """, form)
                return redirect(url_for("batches", saved=1), code=303)

        rows = db.execute("""
            WITH names(name) AS (VALUES (?), (?), (?), (?)),
            occupancy AS (
                SELECT a.batch, COUNT(DISTINCT COALESCE(r.member_id, a.id)) AS enrolled
                FROM admissions AS a
                LEFT JOIN renewals AS r ON r.plan_id = a.id
                WHERE a.start_date <= ? AND a.end_date >= ?
                  AND NOT EXISTS (SELECT 1 FROM plan_freezes f
                                  WHERE f.admission_id=a.id AND f.resumed_on IS NULL)
                GROUP BY a.batch
            )
            SELECT n.name, b.days, b.start_time, b.end_time, b.instructor, b.capacity,
                   COALESCE(o.enrolled, 0) AS enrolled
            FROM names AS n
            LEFT JOIN batches AS b ON b.name = n.name
            LEFT JOIN occupancy AS o ON o.batch = n.name
            ORDER BY n.name COLLATE NOCASE, n.name
        """, (*OFFICIAL_BATCHES, today, today)).fetchall()
        edit = request.args.get("edit")
        if edit is not None and not error:
            entry = next((row for row in rows if row["name"] == edit), None)
            if entry is None:
                abort(404)
            form = dict(entry)

    return render_crm_page("""
        <!doctype html>
        <html lang="en">
        <meta charset="utf-8">
        <meta name="viewport" content="width=device-width,initial-scale=1">
        <title>Batches | SATYOG CRM</title>
        <style>
            body { font: 16px system-ui; color: #1b3026; background: #f3f6f3;
                   max-width: 1060px; margin: 32px auto; padding: 0 16px; }
            section { background: white; padding: 20px; border-radius: 12px; margin: 16px 0; overflow-x: auto; }
            form { display: flex; flex-wrap: wrap; align-items: end; gap: 12px; }
            label { display: grid; gap: 5px; }
            input, button { font: inherit; padding: 8px; }
            button { background: #245d46; color: white; border: 0; border-radius: 6px; }
            a { color: #245d46; }
            table { width: 100%; border-collapse: collapse; }
            th, td { padding: 8px; text-align: left; border-bottom: 1px solid #e1e8e2; }
        </style>
        <nav><a href="{{ url_for('home') }}">Members</a> ·
             <a href="{{ url_for('attendance') }}">Attendance</a></nav>
        <h1>Batch Management</h1>
        <p><a href="{{ url_for('batch_performance') }}">View Batch Performance</a></p>
        {% if saved %}<p role="status">Batch saved.</p>{% endif %}
        {% if error %}<p role="alert">{{ error }}</p>{% endif %}
        <section>
            <h2>{{ 'Edit Batch' if edit else 'Add Batch' }}</h2>
            <form method="post">
                <label>Batch name
                    {% if edit %}<input name="name" value="{{ form.get('name', '') }}" readonly>
                    {% else %}<select name="name" required>
                        <option value="">Select batch</option>
                        {% for name in batch_choices %}<option {% if name == form.get('name') %}selected{% endif %}>{{ name }}</option>{% endfor %}
                    </select>{% endif %}
                </label>
                <label>Days <input name="days" placeholder="Mon, Wed, Fri" maxlength="100"
                    required value="{{ form.get('days') or '' }}"></label>
                <label>Start time <input type="time" name="start_time" required value="{{ form.get('start_time') or '' }}"></label>
                <label>End time <input type="time" name="end_time" required value="{{ form.get('end_time') or '' }}"></label>
                <label>Instructor <input name="instructor" maxlength="100" required value="{{ form.get('instructor') or '' }}"></label>
                <label>Capacity <input type="number" name="capacity" min="1" max="9999" required value="{{ form.get('capacity') or '' }}"></label>
                <button>Save Batch</button>
                {% if edit %}<a href="{{ url_for('batches') }}">Cancel</a>{% endif %}
            </form>
        </section>
        <section>
            <h2>Batches</h2>
            {% if rows %}
            <table>
                <thead><tr><th>Batch</th><th>Days</th><th>Time</th><th>Instructor</th>
                    <th>Active / capacity</th><th>Action</th></tr></thead>
                <tbody>
                {% for row in rows %}
                    <tr>
                        <td>{{ row.name }}</td><td>{{ row.days or '—' }}</td>
                        <td>{{ row.start_time ~ '–' ~ row.end_time if row.start_time else '—' }}</td>
                        <td>{{ row.instructor or '—' }}</td>
                        <td>{{ row.enrolled }} / {{ row.capacity or '—' }}</td>
                        <td><a href="{{ url_for('batches', edit=row.name) }}">
                            {{ 'Edit' if row.capacity else 'Set up' }}</a></td>
                    </tr>
                {% endfor %}
                </tbody>
            </table>
            {% else %}<p>No batches yet.</p>{% endif %}
        </section>
        </html>
    """, rows=rows, form=form, edit=edit, error=error, saved=request.args.get("saved") == "1",
        batch_choices=OFFICIAL_BATCHES)


EDIT_PAGE = """
<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{{ title }} | SATYOG CRM</title>
<style>
    body { font: 16px system-ui; max-width: 640px; margin: 32px auto;
           padding: 0 16px; background: #f3f6f3; color: #1b3026; }
    form { display: grid; gap: 14px; background: white; border-radius: 12px; padding: 20px; }
    label { display: grid; gap: 5px; }
    input, select, button { font: inherit; padding: 9px; }
    button { background: #245d46; color: white; border: 0; border-radius: 6px; }
    a { color: #245d46; }
</style>
<a href="{{ back }}">Back</a>
<h1>{{ title }}</h1>
{% if error %}<p role="alert">{{ error }}</p>{% endif %}
<form method="post">
    {% for key, label, kind in fields %}
        <label>{{ label }}
            {% if key == 'batch' %}
                <select name="batch" required>
                    <option value="">Select batch</option>
                    {% for name in batch_choices %}
                        <option {% if name == values[key] %}selected{% endif %}>{{ name }}</option>
                    {% endfor %}
                </select>
            {% elif kind == 'select' %}
                <select name="{{ key }}">
                    {% for mode in modes %}
                        <option {% if mode == values[key] %}selected{% endif %}>{{ mode }}</option>
                    {% endfor %}
                </select>
            {% else %}
                <input name="{{ key }}" type="{{ 'text' if kind == 'date' else kind }}"
                       value="{{ (values.get(key, '')|date_in) if kind == 'date' else values.get(key, '') }}" required
                       {% if kind == 'date' %}inputmode="numeric" placeholder="DD/MM/YYYY"
                       pattern="[0-9]{1,2}/[0-9]{1,2}/[0-9]{4}"{% endif %}
                       {% if kind == 'number' %}step="0.01" min="0.01"{% endif %}
                       >
            {% endif %}
        </label>
    {% endfor %}
    {% if title == 'Edit Payment' %}{% include "split_payment_fields" %}{% endif %}
    <button>Save Changes</button>
</form>
</html>
"""


@app.route("/edit/<kind>/<int:item_id>", methods=["GET", "POST"])
def edit_record(kind, item_id):
    fields_by_kind = {
        "student": (("name", "Student name", "text"), ("phone", "WhatsApp number", "tel"),
                    ("joined_on", "Admission date", "date")),
        "plan": (("batch", "Batch", "text"), ("start_date", "Plan start date", "date"),
                 ("end_date", "Last valid date", "date")),
        "payment": (("amount", "Amount (₹)", "number"), ("mode", "Payment mode", "select"),
                    ("paid_on", "Payment date", "date")),
    }
    fields = fields_by_kind.get(kind)
    if fields is None:
        abort(404)
    today = date.today()
    error = ""
    with closing(connect_db()) as db, db:
        if request.method == "POST":
            db.execute("BEGIN IMMEDIATE")
        if kind == "payment":
            row = db.execute("SELECT * FROM payments WHERE id=?", (item_id,)).fetchone()
            if row is None:
                abort(404)
            back = url_for("fees", member_id=row["admission_id"])
            values = dict(row)
            values["amount"] = f'{Decimal(row["amount"]) / 100:.2f}'
        else:
            row = db.execute("""
                SELECT a.*, COALESCE(r.member_id, a.id) AS root_id
                FROM admissions a LEFT JOIN renewals r ON r.plan_id=a.id
                WHERE a.id=?
            """, (item_id,)).fetchone()
            if row is None:
                abort(404)
            back = url_for("home") if kind == "student" else url_for("renew", member_id=row["root_id"])
            values = dict(row)

        if request.method == "POST":
            values = {key: request.form.get(key, "").strip() for key, _, _ in fields}
            try:
                if kind == "student":
                    name, phone = values["name"], values["phone"]
                    joined = read_form_date(values["joined_on"])
                    if not 1 <= len(name) <= 100:
                        raise ValueError("Enter a student name of up to 100 characters.")
                    if not (7 <= sum(c.isdecimal() for c in phone) <= 15 and len(phone) <= 25):
                        raise ValueError("Enter a valid WhatsApp number.")
                    if joined > today:
                        raise ValueError("Admission date cannot be in the future.")
                    root = row["root_id"]
                    db.execute("""
                        UPDATE admissions SET name=?, phone=?, joined_on=?
                        WHERE id=? OR id IN (SELECT plan_id FROM renewals WHERE member_id=?)
                    """, (name, phone, joined.isoformat(), root, root))
                elif kind == "plan":
                    if item_id in frozen_plan_ids(db):
                        raise ValueError("Resume this membership before editing its plan.")
                    batch = canonical_batch(values["batch"])
                    start = read_form_date(values["start_date"])
                    end = read_form_date(values["end_date"])
                    if batch not in OFFICIAL_BATCHES or end < start:
                        raise ValueError("Choose a studio batch and a last valid date on or after the start.")
                    root = row["root_id"]
                    other_plans = db.execute("""
                        SELECT a.id, a.start_date, a.end_date
                        FROM admissions a LEFT JOIN renewals r ON r.plan_id=a.id
                        WHERE (a.id=? OR r.member_id=?) AND a.id<>?
                    """, (root, root, item_id)).fetchall()
                    for plan in other_plans:
                        earlier = (plan["start_date"], plan["id"]) < (row["start_date"], item_id)
                        if ((earlier and start.isoformat() <= plan["end_date"])
                                or (not earlier and end.isoformat() >= plan["start_date"])):
                            raise ValueError("Dates would overlap or change the order of existing plans.")
                    db.execute("UPDATE admissions SET batch=?, start_date=?, end_date=? WHERE id=?",
                               (batch, start.isoformat(), end.isoformat(), item_id))
                else:
                    amount = read_amount(values["amount"])
                    paid_on = read_form_date(values["paid_on"])
                    mode = values["mode"]
                    if amount <= 0 or paid_on > today:
                        raise ValueError("Enter a positive amount and payment date up to today.")
                    parts = payment_parts(request.form, amount, mode, paid_on.isoformat())
                    remaining = db.execute("""
                        SELECT f.amount - COALESCE((
                            SELECT SUM(p.amount) FROM payments p
                            WHERE p.admission_id=f.admission_id AND p.id<>?
                        ), 0)
                        FROM plan_fees f WHERE f.admission_id=?
                    """, (item_id, row["admission_id"])).fetchone()
                    if remaining is not None and amount > remaining[0]:
                        raise ValueError("This correction would make payments exceed the plan fee.")
                    db.execute("UPDATE payments SET amount=?, mode=?, paid_on=? WHERE id=?",
                               (*parts[0], item_id))
                    add_payment_parts(db, row["admission_id"], parts[1:], existing_id=item_id)
            except ValueError as exc:
                error = "Choose a valid date." if str(exc).startswith("Invalid isoformat") else str(exc)
            else:
                return redirect(back, code=303)

    return render_crm_page(EDIT_PAGE, title=f"Edit {kind.title()}", fields=fields,
                                  values=values, back=back, today=today.isoformat(),
                                  modes=payment_form_modes, error=error, split_values=request.form,
                                  batch_choices=OFFICIAL_BATCHES)


NAVIGATION = (
    ("Daily Work", (
        ("dashboard", "Dashboard"), ("home", "Students"),
        ("renewal_followups", "Renewal Follow-ups"), ("attendance", "Attendance"),
        ("enquiries", "Enquiries"), ("payments_overview", "Payments"),
    )),
    ("Management", (
        ("batches", "Batches"), ("plan_catalog", "Plans"),
        ("student_import", "Import Students"), ("fees_reconciliation", "Fees Reconciliation"),
        ("records", "Backup & History"),
    )),
    ("Reports", (
        ("owner_dashboard", "Owner Dashboard"), ("batch_performance", "Batch Performance"),
        ("reports", "Reports"),
    )),
)

LAYOUT_CSS = """
<style>
body { margin: 0; padding: 0; max-width: none; background: #f3f6f3; }
.crm-shell, .crm-shell * { box-sizing: border-box; }
.crm-shell { display: grid; grid-template-columns: 218px minmax(0, 1fr); min-height: 100vh; }
.crm-sidebar { position: sticky; top: 0; align-self: start; min-height: 100vh;
               padding: 24px 14px; background: #173d2e; color: white;
               overflow-y: auto; max-height: 100vh; }
.crm-brand { display: block; padding: 4px 10px; font-weight: 750; letter-spacing: .04em; }
.crm-sidebar-heading { display: flex; align-items: center; justify-content: space-between; margin-bottom: 14px; }
.crm-sidebar .crm-menu-toggle { display: none; }
.crm-sidebar nav { display: grid; gap: 12px; }
.crm-nav-group { display: grid; gap: 2px; }
.crm-nav-group h2 { margin: 0 10px 3px; color: #b4d0c0; font-size: .74rem; font-weight: 650; letter-spacing: .04em; }
.crm-sidebar nav a { display: block; padding: 9px 10px; border-radius: 8px;
                     color: #eef8f0; text-decoration: none; }
.crm-sidebar nav a:hover, .crm-sidebar nav a.is-active { background: #37624c; color: white; }
.crm-main { min-width: 0; width: 100%; max-width: 1440px; margin: 0 auto; padding: 22px 30px; }
.status-pill { display: inline-block; padding: 3px 9px; border-radius: 999px;
               line-height: 1.35; white-space: nowrap; font-size: .84rem; font-weight: 650;
               background: #edf2f0; color: #344d41; }
.status-active { background: #e4f3e8; color: #205b36; }
.status-expiring-soon { background: #fff0d5; color: #70400c; }
.status-expired { background: #fbe5e5; color: #862529; }
.status-frozen, .status-upcoming { background: #e6edf7; color: #344f76; }
.status-caption { display: block; margin-top: 4px; color: #52675a; }
.crm-main :focus-visible, .crm-sidebar :focus-visible { outline: 2px solid #b57620; outline-offset: 3px; }
@media (max-width: 760px) {
    .crm-shell { grid-template-columns: minmax(0, 1fr); }
    .crm-sidebar { min-height: 0; z-index: 2; padding: 8px 12px; max-height: 65vh; }
    .crm-sidebar-heading { margin-bottom: 0; }
    .crm-brand { padding: 0 6px; }
    .crm-sidebar .crm-menu-toggle:not([hidden]) {
        display: inline-block; font: inherit; font-weight: 650; color: white;
        background: #37624c; border: 1px solid #49775e; border-radius: 7px;
        padding: 7px 12px; cursor: pointer;
    }
    .crm-sidebar nav { padding-top: 10px; }
    .crm-sidebar[data-collapsed="true"] nav { display: none; }
    .crm-main { padding: 14px; }
}
</style>
"""

LAYOUT_START = """
<body>
<div class="crm-shell">
    <aside class="crm-sidebar">
        <div class="crm-sidebar-heading">
            <span class="crm-brand">SATYOG CRM</span>
            <button class="crm-menu-toggle" type="button" aria-controls="crm-navigation"
                    aria-expanded="true" hidden>Menu</button>
        </div>
        <nav id="crm-navigation" aria-label="Main navigation">
            {% for group, links in crm_navigation %}
                <div class="crm-nav-group" role="group" aria-label="{{ group }}">
                    <h2>{{ group }}</h2>
                    {% for endpoint, label in links %}
                        <a href="{{ url_for(endpoint) }}"
                           {% if endpoint == crm_section %}class="is-active"
                               {% if request.endpoint == endpoint %}aria-current="page"{% endif %}
                           {% endif %}>{{ label }}</a>
                    {% endfor %}
                </div>
            {% endfor %}
            <form method="post" action="{{ url_for('logout') }}">
                <input type="hidden" name="token" value="{{ logout_token }}">
                <button type="submit">Sign out</button>
            </form>
        </nav>
        <script>
            (() => {
                const toggle = document.querySelector('.crm-menu-toggle');
                const sidebar = toggle.closest('aside');
                const narrow = window.matchMedia('(max-width: 760px)');
                function setCollapsed(collapsed) {
                    sidebar.dataset.collapsed = String(collapsed);
                    toggle.setAttribute('aria-expanded', String(!collapsed));
                }
                toggle.hidden = false;
                setCollapsed(narrow.matches);
                narrow.addEventListener('change', () => setCollapsed(narrow.matches));
                toggle.addEventListener('click', () => setCollapsed(sidebar.dataset.collapsed !== 'true'));
                sidebar.addEventListener('keydown', event => {
                    if (event.key === 'Escape' && narrow.matches && sidebar.dataset.collapsed === 'false') {
                        setCollapsed(true);
                        toggle.focus();
                    }
                });
            })();
        </script>
    </aside>
    <main class="crm-main">
"""


def render_crm_page(template, **context):
    template = template.replace('{% include "plan_picker" %}', PLAN_PICKER)
    template = template.replace('{% include "admission_fees_fields" %}', ADMISSION_FEES_FIELDS)
    if '{% include "split_payment_fields" %}' in template:
        context.setdefault("split_values", context.get("form", {}))
        template = template.replace('{% include "split_payment_fields" %}', SPLIT_FIELDS)
    head, _, contents = template.partition("</style>")
    head = head.rstrip() + "\n</style>" + LAYOUT_CSS
    contents = re.sub(r"</?(?:head|body|html)>", "", contents, flags=re.IGNORECASE)
    contents = re.sub(r"<nav>.*?</nav>", "", contents, flags=re.DOTALL)
    if "<head>" not in head:
        head = head.replace('<html lang="en">', '<html lang="en">\n<head>', 1)
    section = request.endpoint
    if section == "fees":
        section = "payments_overview"
    elif section in ("owner_student_report", "owner_trends"):
        section = "owner_dashboard"
    elif section == "receipt":
        section = "payments_overview"
    elif section in ("renew", "student_profile", "bulk_delete_students"):
        section = "home"
    elif section == "edit_record":
        section = "payments_overview" if request.view_args.get("kind") == "payment" else "home"
    return render_template_string(
        head + "</head>" + LAYOUT_START + contents + "</main></div></body></html>",
        crm_navigation=NAVIGATION, crm_section=section, logout_token=form_token(), **context,
    )


@app.get("/payments")
def payments_overview():
    today = date.today()
    month = request.args.get("month", today.strftime("%Y-%m"))
    try:
        start = date.fromisoformat(month + "-01")
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}", month):
            raise ValueError
        end = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
    except (ValueError, OverflowError):
        abort(400, "Choose a valid month.")

    with closing(connect_db()) as db:
        rows = db.execute("""
            SELECT p.*, a.name, a.batch
            FROM payments AS p JOIN admissions AS a ON a.id=p.admission_id
            WHERE p.paid_on >= ? AND p.paid_on < ?
            ORDER BY p.paid_on DESC, p.id DESC
        """, (start.isoformat(), end.isoformat())).fetchall()

    return render_crm_page("""
        <!doctype html>
        <html lang="en">
        <meta charset="utf-8">
        <meta name="viewport" content="width=device-width,initial-scale=1">
        <title>Payments | SATYOG CRM</title>
        <style>
            body { font: 16px system-ui; color: #1b3026; }
            section { background: white; border-radius: 12px; padding: 18px; margin: 16px 0;
                      overflow-x: auto; }
            input, button { font: inherit; padding: 8px; }
            button { background: #245d46; color: white; border: 0; border-radius: 6px; }
            table { width: 100%; border-collapse: collapse; text-align: left; }
            th, td { border-bottom: 1px solid #e1e8e2; padding: 9px; }
            a { color: #245d46; }
        </style>
        <h1>Payments</h1>
        <section>
            <form method="get">
                <label>Month <input type="month" name="month" value="{{ month }}" required></label>
                <button>Show Payments</button>
            </form>
            <p><strong>Total received</strong> ₹{{ total|money }}</p>
        </section>
        <section>
            {% if rows %}
                <table>
                    <thead><tr><th>Date</th><th>Student</th><th>Batch</th><th>Mode</th>
                        <th>Amount</th><th>Action</th></tr></thead>
                    <tbody>
                    {% for row in rows %}
                        <tr>
                            <td>{{ row.paid_on|date_in }}</td>
                            <td><a href="{{ url_for('fees', member_id=row.admission_id) }}">{{ row.name }}</a></td>
                            <td>{{ row.batch }}</td><td>{{ row.mode }}</td><td>₹{{ row.amount|money }}</td>
                            <td><a href="{{ url_for('receipt', payment_id=row.id) }}">Receipt</a> ·
                            <a href="{{ url_for('edit_record', kind='payment', item_id=row.id) }}">Edit</a> ·
                            <a href="{{ url_for('delete_record', kind='payment', item_id=row.id) }}">Delete</a></td>
                        </tr>
                    {% endfor %}
                    </tbody>
                </table>
            {% else %}
                <p>No payments recorded for this month.</p>
            {% endif %}
        </section>
        </html>
    """, rows=rows, month=month, total=sum(row["amount"] for row in rows))


def init_upgrade():
    with closing(connect_db()) as db, db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS plan_presets (
                id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,
                days INTEGER NOT NULL, class_limit INTEGER, fee INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS plan_choices (
                admission_id INTEGER PRIMARY KEY REFERENCES admissions(id),
                name TEXT NOT NULL, class_limit INTEGER
            );
            CREATE TABLE IF NOT EXISTS plan_freezes (
                id INTEGER PRIMARY KEY, admission_id INTEGER NOT NULL REFERENCES admissions(id),
                started_on TEXT NOT NULL, resumed_on TEXT
            );
            CREATE UNIQUE INDEX IF NOT EXISTS one_open_freeze ON plan_freezes(admission_id)
                WHERE resumed_on IS NULL;
            CREATE TABLE IF NOT EXISTS change_log (
                id INTEGER PRIMARY KEY, event_time TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                table_name TEXT NOT NULL, record_id INTEGER NOT NULL,
                field TEXT NOT NULL, old_value TEXT, new_value TEXT
            );
        """)
        for table, id_field, fields in (
            ("admissions", "id", ("name", "phone", "batch", "joined_on", "start_date", "end_date")),
            ("plan_fees", "admission_id", ("amount",)),
            ("payments", "id", ("amount", "mode", "paid_on")),
        ):
            for field in fields:
                db.execute(f"""
                    CREATE TRIGGER IF NOT EXISTS log_{table}_{field}
                    AFTER UPDATE OF {field} ON {table} WHEN OLD.{field} IS NOT NEW.{field}
                    BEGIN
                        INSERT INTO change_log (table_name, record_id, field, old_value, new_value)
                        VALUES ('{table}', NEW.{id_field}, '{field}', OLD.{field}, NEW.{field});
                    END
                """)


EXTRA_TOP = """
<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{{ title }} | SATYOG CRM</title>
<style>
body { font: 16px system-ui; color: #1b3026; }
section { background: white; padding: 18px; margin: 16px 0; border-radius: 12px; overflow-x: auto; }
label { display: inline-grid; gap: 4px; margin: 5px; }
input, button, select { font: inherit; padding: 8px; }
button { background: #245d46; color: white; border: 0; border-radius: 6px; cursor: pointer; }
a { color: #245d46; }
table { width: 100%; border-collapse: collapse; text-align: left; }
th, td { padding: 8px; border-bottom: 1px solid #e1e8e2; }
@media print {
    .crm-sidebar, .no-print { display: none !important; }
    .crm-shell { display: block !important; }
    .crm-main { padding: 0 !important; }
}
</style>
<h1>{{ title }}</h1>
{% if error %}<p role="alert">{{ error }}</p>{% endif %}
"""


PLAN_PICKER = """
<label>Membership plan
    <select name="preset" class="plan-preset">
        <option value="">Custom plan</option>
        {% for preset in presets %}
            <option value="{{ preset.id }}" data-days="{{ preset.days }}" data-fee="{{ '%.2f'|format(preset.fee / 100) }}"
                {% if form.get('preset')|string == preset.id|string %}selected{% endif %}>
                {{ preset.name }} · {{ preset.days }} days · ₹{{ preset.fee|money }}
                {% if preset.class_limit %} · {{ preset.class_limit }} classes{% endif %}
            </option>
        {% endfor %}
    </select>
</label>
<script>
document.addEventListener('DOMContentLoaded', () => {
    const select = document.querySelector('.plan-preset');
    if (!select) return;
    const form = select.closest('form');
    const start = form.elements.start_date;
    const end = form.elements.end_date;
    function updateEnd() {
        const days = Number(select.selectedOptions[0].dataset.days);
        if (!days || !start.value) return;
        const pieces = start.value.split('/');
        if (pieces.length !== 3) return;
        const [day, month, year] = pieces;
        const iso = year + '-' + month.padStart(2, '0') + '-' + day.padStart(2, '0');
        const last = new Date(iso + 'T00:00:00Z');
        if (Number.isNaN(last.getTime()) || last.toISOString().slice(0, 10) !== iso) return;
        last.setUTCDate(last.getUTCDate() + days - 1);
        end.value = last.toISOString().slice(0, 10).split('-').reverse().join('/');
    }
    select.addEventListener('change', updateEnd);
    start.addEventListener('change', updateEnd);
});
</script>
"""


def plan_presets(db):
    return db.execute("SELECT * FROM plan_presets ORDER BY name COLLATE NOCASE").fetchall()


def plan_dates(db, fields):
    start = read_form_date(fields.get("start_date", ""))
    chosen = fields.get("preset", "")
    preset = None
    if chosen:
        preset = db.execute("SELECT * FROM plan_presets WHERE id=?", (chosen,)).fetchone()
        if preset is None:
            raise ValueError
        end = start + timedelta(days=preset["days"] - 1)
    else:
        end = read_form_date(fields.get("end_date", ""))
    return start, end, preset


def assign_plan(db, admission_id, preset):
    if preset:
        db.execute("INSERT INTO plan_choices VALUES (?, ?, ?)",
                   (admission_id, preset["name"], preset["class_limit"]))


@app.route("/plans", methods=["GET", "POST"])
def plan_catalog():
    error = ""
    form = {}
    with closing(connect_db()) as db, db:
        if request.method == "POST":
            form = request.form.to_dict()
            name = form.get("name", "").strip()
            try:
                days = int(form.get("days", ""))
                limit = int(form["class_limit"]) if form.get("class_limit") else None
                fee = read_amount(form.get("fee", ""))
                if not 1 <= len(name) <= 80 or not 1 <= days <= 3650:
                    raise ValueError("Enter a plan name and a duration between 1 and 3650 days.")
                if limit is not None and not 1 <= limit <= 1000:
                    raise ValueError("Class limit must be between 1 and 1000.")
                plan_id = request.form.get("id", type=int)
                if plan_id is None:
                    db.execute("INSERT INTO plan_presets (name, days, class_limit, fee) VALUES (?, ?, ?, ?)",
                               (name, days, limit, fee))
                elif db.execute("UPDATE plan_presets SET name=?, days=?, class_limit=?, fee=? WHERE id=?",
                                (name, days, limit, fee, plan_id)).rowcount != 1:
                    abort(404)
            except sqlite3.IntegrityError:
                error = "That plan name is already in use."
            except ValueError as exc:
                error = str(exc) if str(exc).startswith(("Enter", "Class")) else "Enter a valid duration and class limit."
            else:
                return redirect(url_for("plan_catalog"), code=303)
        presets = plan_presets(db)
        editing = request.args.get("edit", type=int)
        if editing is not None and request.method == "GET":
            row = next((row for row in presets if row["id"] == editing), None)
            if row is None:
                abort(404)
            form = dict(row)
            form["fee"] = f'{Decimal(row["fee"]) / 100:.2f}'

    return render_crm_page(EXTRA_TOP + """
        <section>
          <form method="post">
            {% if form.get('id') %}<input type="hidden" name="id" value="{{ form.id }}">{% endif %}
            <label>Plan name <input name="name" required maxlength="80" value="{{ form.get('name', '') }}"></label>
            <label>Validity (days) <input type="number" name="days" min="1" max="3650" required value="{{ form.get('days', '') }}"></label>
            <label>Classes (optional) <input type="number" name="class_limit" min="1" max="1000" value="{{ form.get('class_limit') or '' }}"></label>
            <label>Fee (₹) <input type="number" name="fee" min="0" step=".01" required value="{{ form.get('fee', '') }}"></label>
            <button>Save Plan</button>
          </form>
        </section>
        <section>
          <table><thead><tr><th>Plan</th><th>Days</th><th>Classes</th><th>Fee</th><th>Action</th></tr></thead>
          <tbody>{% for p in presets %}
            <tr><td>{{ p.name }}</td><td>{{ p.days }}</td><td>{{ p.class_limit or '—' }}</td>
                <td>₹{{ p.fee|money }}</td><td><a href="{{ url_for('plan_catalog', edit=p.id) }}">Edit</a></td></tr>
          {% else %}<tr><td colspan="5">Add your first membership plan.</td></tr>{% endfor %}</tbody></table>
        </section></html>
    """, title="Membership Plans", presets=presets, form=form, error=error)


def frozen_plan_ids(db):
    return {r[0] for r in db.execute("SELECT admission_id FROM plan_freezes WHERE resumed_on IS NULL")}


def plan_details(db, plans, member_id, today):
    details = {}
    for plan in plans:
        choice = db.execute("SELECT * FROM plan_choices WHERE admission_id=?", (plan["id"],)).fetchone()
        if choice is None:
            continue
        remaining = None
        if choice["class_limit"] is not None:
            used = db.execute("""
                SELECT COUNT(DISTINCT t.class_date) FROM attendance AS t
                WHERE t.member_id=? AND t.present=1 AND t.class_date BETWEEN ? AND ?
                  AND NOT EXISTS (
                    SELECT 1 FROM plan_freezes AS f WHERE f.admission_id=?
                    AND t.class_date >= f.started_on AND (f.resumed_on IS NULL OR t.class_date < f.resumed_on)
                  )
            """, (member_id, plan["start_date"], min(today.isoformat(), plan["end_date"]), plan["id"])).fetchone()[0]
            remaining = max(0, choice["class_limit"] - used)
        details[plan["id"]] = (choice["name"], remaining)
    return details


@app.route("/plans/<int:plan_id>/freeze", methods=["POST"])
def freeze_plan(plan_id):
    today = date.today()
    day = today.isoformat()
    with closing(connect_db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        plan = db.execute("""
            SELECT a.*, COALESCE(r.member_id, a.id) AS root_id
            FROM admissions a LEFT JOIN renewals r ON r.plan_id=a.id WHERE a.id=?
        """, (plan_id,)).fetchone()
        if plan is None:
            abort(404)
        root = plan["root_id"]
        opened = db.execute("SELECT * FROM plan_freezes WHERE admission_id=? AND resumed_on IS NULL",
                            (plan_id,)).fetchone()
        action = request.form.get("action")
        if action == "freeze" and not opened and plan["start_date"] <= day <= plan["end_date"]:
            future = db.execute("""
                SELECT 1 FROM admissions a LEFT JOIN renewals r ON r.plan_id=a.id
                WHERE COALESCE(r.member_id, a.id)=? AND a.start_date>?
            """, (root, day)).fetchone()
            if future:
                abort(409, "This member has a scheduled renewal. Adjust the plan dates before freezing.")
            if db.execute("""
                SELECT 1 FROM attendance WHERE member_id=? AND class_date=? AND present=1
            """, (root, day)).fetchone():
                abort(409, "This student has already attended today. Freeze the plan on the next day.")
            db.execute("INSERT INTO plan_freezes (admission_id, started_on) VALUES (?, ?)", (plan_id, day))
        elif action == "resume" and opened:
            days = (today - date.fromisoformat(opened["started_on"])).days
            if days < 0:
                abort(409, "Resume date precedes the freeze.")
            try:
                new_end = date.fromisoformat(plan["end_date"]) + timedelta(days=days)
            except OverflowError:
                abort(409, "The extended expiry date is outside the valid calendar range.")
            db.execute("UPDATE plan_freezes SET resumed_on=? WHERE id=?", (day, opened["id"]))
            db.execute("UPDATE admissions SET end_date=? WHERE id=?", (new_end.isoformat(), plan_id))
        else:
            abort(409, "This plan cannot be frozen or resumed in its current state.")
    return redirect(url_for("renew", member_id=root), code=303)


@app.get("/payments/<int:payment_id>/receipt")
def receipt(payment_id):
    with closing(connect_db()) as db:
        payment = db.execute("""
            SELECT p.*, a.name, a.batch, f.amount AS fee,
                   COALESCE((SELECT SUM(x.amount) FROM payments x WHERE x.admission_id=a.id), 0) AS paid
            FROM payments p JOIN admissions a ON a.id=p.admission_id
            LEFT JOIN plan_fees f ON f.admission_id=a.id WHERE p.id=?
        """, (payment_id,)).fetchone()
        if payment is None:
            abort(404)
        group = db.execute("SELECT group_key FROM payment_receipt_groups WHERE payment_id=?",
                           (payment_id,)).fetchone()
        entries = [payment]
        receipt_number = f"SAT-{payment_id:06d}"
        if group:
            entries = db.execute("""
                SELECT p.amount,p.mode,p.paid_on FROM payments p
                JOIN payment_receipt_groups g ON g.payment_id=p.id
                WHERE g.group_key=? AND p.admission_id=? ORDER BY p.id
            """, (group["group_key"], payment["admission_id"])).fetchall()
            receipt_number = f"SAT-M-{group['group_key']}"
    return render_crm_page(EXTRA_TOP + """
        <section>
            <h2>SATYOG Yoga Studio</h2>
            <p><strong>Receipt</strong> {{ receipt_number }}</p>
            <p><strong>Student</strong> {{ payment.name }} · {{ payment.batch }}</p>
            <p><strong>Total received</strong> ₹{{ receipt_total|money }}</p>
            <table><thead><tr><th>Payment date</th><th>Mode</th><th>Amount</th></tr></thead>
            <tbody>{% for entry in entries %}
                <tr><td>{{ entry.paid_on|date_in }}</td><td>{{ entry.mode }}</td><td>₹{{ entry.amount|money }}</td></tr>
            {% endfor %}</tbody></table>
            {% if payment.fee is not none %}
                <p><strong>Current plan balance</strong> ₹{{ (payment.fee - payment.paid)|money }}</p>
            {% endif %}
            <button class="no-print" onclick="window.print()">Print / Save PDF</button>
        </section></html>
    """, title="Payment Receipt", payment=payment, entries=entries,
        receipt_number=receipt_number, receipt_total=sum(entry["amount"] for entry in entries))


def report_month(month):
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}", month):
        abort(400, "Choose a valid month.")
    try:
        start = date.fromisoformat(month + "-01")
        end = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
    except (ValueError, OverflowError):
        abort(400, "Choose a valid month.")
    return start.isoformat(), end.isoformat()


@app.get("/reports")
def reports():
    month = request.args.get("month", date.today().strftime("%Y-%m"))
    start, end = report_month(month)
    with closing(connect_db()) as db:
        totals = db.execute("""
            SELECT
              (SELECT COALESCE(SUM(amount), 0) FROM payments WHERE paid_on>=? AND paid_on<?) AS collections,
              (SELECT COUNT(*) FROM attendance WHERE present=1 AND class_date>=? AND class_date<?) AS attended,
              (SELECT COUNT(*) FROM enquiries WHERE created_on>=? AND created_on<?) AS enquiries,
              (SELECT COUNT(*) FROM enquiries e JOIN admissions a ON a.id=e.admission_id
                WHERE a.joined_on>=? AND a.joined_on<?) AS joined,
              (SELECT COALESCE(SUM(f.amount-COALESCE(p.paid,0)),0) FROM plan_fees f
               LEFT JOIN (SELECT admission_id,SUM(amount) AS paid FROM payments GROUP BY admission_id) p
               ON f.admission_id=p.admission_id WHERE f.amount>COALESCE(p.paid,0)) AS dues
        """, (start, end)*4).fetchone()
    return render_crm_page(EXTRA_TOP + """
        <section>
          <form><label>Month <input type="month" name="month" required value="{{ month }}"></label>
            <button>Show Report</button></form>
          <ul>
            <li>Collections ₹{{ totals.collections|money }}</li>
            <li>Attendance check-ins {{ totals.attended }}</li>
            <li>New enquiries {{ totals.enquiries }} · Enquiries converted this month {{ totals.joined }}</li>
            <li>Current pending fees across all months ₹{{ totals.dues|money }}</li>
          </ul>
          <a href="{{ url_for('report_csv', kind='collections', month=month) }}">Collections CSV</a> ·
          <a href="{{ url_for('report_csv', kind='attendance', month=month) }}">Attendance CSV</a> ·
          <a href="{{ url_for('report_csv', kind='dues', month=month) }}">Pending Fees CSV</a> ·
          <a href="{{ url_for('report_csv', kind='enquiries', month=month) }}">Enquiries CSV</a>
        </section></html>
    """, title="Reports", month=month, totals=totals)


@app.get("/reports/<kind>.csv")
def report_csv(kind):
    month = request.args.get("month", date.today().strftime("%Y-%m"))
    start, end = report_month(month)
    statements = {
        "collections": (
            "Date,Student,Batch,Mode,Amount INR",
            """SELECT p.paid_on,a.name,a.batch,p.mode,p.amount
               FROM payments p JOIN admissions a ON a.id=p.admission_id
               WHERE p.paid_on>=? AND p.paid_on<? ORDER BY p.paid_on,p.id"""),
        "attendance": (
            "Date,Batch,Student,Attendance",
            """SELECT t.class_date,t.batch,a.name,CASE t.present WHEN 1 THEN 'Present' ELSE 'Absent' END
               FROM attendance t JOIN admissions a ON a.id=t.member_id
               WHERE t.class_date>=? AND t.class_date<? ORDER BY t.class_date,t.batch,a.name"""),
        "dues": (
            "Student,Batch,Plan expiry,Pending INR",
            """SELECT a.name,a.batch,a.end_date,f.amount-COALESCE(p.paid,0) FROM plan_fees f
               JOIN admissions a ON a.id=f.admission_id
               LEFT JOIN (SELECT admission_id,SUM(amount) AS paid FROM payments GROUP BY admission_id) p
               ON f.admission_id=p.admission_id WHERE f.amount>COALESCE(p.paid,0)
               ORDER BY a.name,a.end_date"""),
        "enquiries": (
            "Student,Preferred batch,Enquiry date,Status,Admission date",
            """SELECT e.name,e.batch,e.created_on,
               CASE WHEN e.admission_id IS NULL THEN e.stage ELSE 'Joined' END,a.joined_on
               FROM enquiries e LEFT JOIN admissions a ON a.id=e.admission_id
               WHERE (e.created_on>=? AND e.created_on<?) OR (a.joined_on>=? AND a.joined_on<?)
               ORDER BY e.created_on,e.id"""),
    }
    if kind not in statements:
        abort(404)
    header, sql = statements[kind]
    params = () if kind == "dues" else (start, end)* (2 if kind == "enquiries" else 1)
    output = StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(header.split(","))
    with closing(connect_db()) as db:
        for row in db.execute(sql, params):
            values = list(row)
            if kind in ("collections", "dues"):
                values[-1] = f"{Decimal(values[-1]) / 100:.2f}"
            writer.writerow(["'" + v if isinstance(v, str) and
                             (v[:1] in ("\t", "\r", "\n") or v.lstrip()[:1] in ("=", "+", "-", "@"))
                             else v for v in values])
    suffix = date.today().isoformat() if kind == "dues" else month
    return Response(output.getvalue().encode("utf-8-sig"), mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="SATYOG-{kind}-{suffix}.csv"'})


@app.get("/records")
def records():
    with closing(connect_db()) as db:
        changes = db.execute("SELECT * FROM change_log ORDER BY id DESC LIMIT 200").fetchall()
    return render_crm_page(EXTRA_TOP + """
        <section>
            <h2>Database Backup</h2>
            <form method="post" action="{{ url_for('download_backup') }}"><button>Download Backup</button></form>
        </section>
        <section>
            <h2>Recent Edits</h2>
            <table><thead><tr><th>Time (UTC)</th><th>Record</th><th>Field</th><th>Before</th><th>After</th></tr></thead>
                <tbody>{% for c in changes %}
                    <tr><td>{{ c.event_time[:10]|date_in }} {{ c.event_time[11:] }}</td><td>{{ c.table_name }} #{{ c.record_id }}</td><td>{{ c.field }}</td>
                        <td>{% if c.table_name in ('plan_fees', 'payments') and c.field == 'amount' %}₹{{ c.old_value|money }}{% else %}{{ c.old_value }}{% endif %}</td>
                        <td>{% if c.table_name in ('plan_fees', 'payments') and c.field == 'amount' %}₹{{ c.new_value|money }}{% else %}{{ c.new_value }}{% endif %}</td></tr>
                {% else %}<tr><td colspan="5">Edits made after this update will appear here.</td></tr>{% endfor %}</tbody>
            </table>
        </section></html>
    """, title="Backup & Change History", changes=changes)


@app.post("/records/backup")
def download_backup():
    with TemporaryDirectory() as directory:
        path = Path(directory) / "backup.db"
        with closing(connect_db()) as source, closing(sqlite3.connect(path)) as target:
            source.backup(target)
        payload = path.read_bytes()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return Response(payload, mimetype="application/octet-stream",
                    headers={"Content-Disposition": f'attachment; filename="SATYOG-backup-{stamp}.db"'})


def check_owner_password(password):
    expected = os.environ.get("SATYOG_OWNER_PASSWORD", "TAS")
    return secrets.compare_digest(password.encode("utf-8"), expected.encode("utf-8"))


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


def init_renewal_reporting():
    with closing(connect_db()) as db, db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS renewal_reporting (
                plan_id INTEGER PRIMARY KEY,
                recorded_on TEXT NOT NULL
            )
        """)


def migrate_unspecified_payments():
    with closing(connect_db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS crm_migrations (name TEXT PRIMARY KEY)")
        applied = db.execute(
            "INSERT OR IGNORE INTO crm_migrations (name) VALUES (?)",
            ("confirmed_unspecified_payments_to_upi_v1",),
        )
        if applied.rowcount:
            db.execute("UPDATE payments SET mode='UPI' WHERE LOWER(TRIM(mode))='unspecified'")


def owner_monthly_summary(db, year, today):
    return db.execute("""
        WITH RECURSIVE months(month_start) AS (
            VALUES (:first_month)
            UNION ALL
            SELECT date(month_start, '+1 month') FROM months
            WHERE month_start < :last_month
        ),
        days(month_start, day) AS (
            SELECT month_start, month_start FROM months
            UNION ALL
            SELECT month_start, date(day, '+1 day') FROM days
            WHERE date(day, '+1 day') < date(month_start, '+1 month')
              AND day < :today
        ),
        renewal_dates AS (
            SELECT r.member_id, COALESCE(e.recorded_on, a.start_date) AS renewal_date
            FROM renewals r JOIN admissions a ON a.id=r.plan_id
            LEFT JOIN renewal_reporting e ON e.plan_id=r.plan_id
        ),
        collections AS (
            SELECT substr(paid_on, 1, 7) AS month,
                   SUM(amount) AS received,
                   SUM(CASE WHEN mode='Cash' THEN amount ELSE 0 END) AS cash,
                   SUM(CASE WHEN mode IN ('UPI', 'Card', 'Bank transfer') THEN amount ELSE 0 END) AS online
            FROM payments
            WHERE paid_on >= :first_month AND paid_on < date(:last_month, '+1 month')
            GROUP BY substr(paid_on, 1, 7)
        )
        SELECT m.month_start,
            (SELECT COUNT(*) FROM admissions a
             WHERE a.joined_on>=m.month_start AND a.joined_on<date(m.month_start,'+1 month')
               AND NOT EXISTS (SELECT 1 FROM renewals r WHERE r.plan_id=a.id)) AS new_students,
            (SELECT COUNT(DISTINCT COALESCE(r.member_id,a.id))
             FROM admissions a LEFT JOIN renewals r ON r.plan_id=a.id
             WHERE a.start_date<date(m.month_start,'+1 month') AND a.end_date>=m.month_start
             AND EXISTS (
                SELECT 1 FROM days d WHERE d.month_start=m.month_start
                  AND d.day BETWEEN a.start_date AND a.end_date
                  AND NOT EXISTS (
                      SELECT 1 FROM plan_freezes f WHERE f.admission_id=a.id
                        AND f.started_on<=d.day AND (f.resumed_on IS NULL OR f.resumed_on>d.day)
                  )
             )) AS active_students,
            (SELECT COUNT(DISTINCT rd.member_id) FROM renewal_dates rd
             WHERE rd.renewal_date>=m.month_start AND rd.renewal_date<date(m.month_start,'+1 month')) AS renewed_students,
            (SELECT COUNT(*) FROM renewal_dates rd
             WHERE rd.renewal_date>=m.month_start AND rd.renewal_date<date(m.month_start,'+1 month')) AS renewal_plans,
            COALESCE(c.received,0) AS received,
            COALESCE(c.cash,0) AS cash,
            COALESCE(c.online,0) AS online
        FROM months m LEFT JOIN collections c ON c.month=substr(m.month_start,1,7)
        ORDER BY m.month_start DESC
    """, {
        "first_month": f"{year:04d}-01-01",
        "last_month": f"{year:04d}-{today.month if year == today.year else 12:02d}-01",
        "today": today.isoformat(),
    }).fetchall()


OWNER_STUDENT_REPORTS = {
    "all": "All admissions",
    "today": "Active today",
    "frozen": "Frozen students",
    "new": "New admissions",
    "active": "Active at least once this month",
    "inactive": "Active this month, inactive today",
    "expired": "Plans that expired this month",
    "renewed": "Students who renewed",
    "pending": "Expired with no next plan",
}


def owner_student_breakdown(db, month, today):
    first, end = report_month(month)
    if first > today.isoformat():
        abort(400, "Choose this month or an earlier month.")
    flags = db.execute("""
        WITH RECURSIVE days(day) AS (
            VALUES (:first) UNION ALL
            SELECT date(day, '+1 day') FROM days
            WHERE date(day, '+1 day') < :end AND day < :today
        ),
        plans AS (
            SELECT a.id, a.start_date, a.end_date, COALESCE(r.member_id,a.id) AS root_id,
                   CASE WHEN r.plan_id IS NOT NULL THEN COALESCE(e.recorded_on,a.start_date) END AS renewed_on
            FROM admissions a LEFT JOIN renewals r ON r.plan_id=a.id
            LEFT JOIN renewal_reporting e ON e.plan_id=a.id
        ),
        per_student AS (
            SELECT p.root_id,
                MAX(p.start_date<=:today AND p.end_date>=:today AND NOT EXISTS (
                    SELECT 1 FROM plan_freezes f WHERE f.admission_id=p.id AND f.resumed_on IS NULL
                )) AS active_today,
                MAX(EXISTS (
                    SELECT 1 FROM days d WHERE d.day BETWEEN p.start_date AND p.end_date
                    AND NOT EXISTS (
                        SELECT 1 FROM plan_freezes f WHERE f.admission_id=p.id
                        AND f.started_on<=d.day AND (f.resumed_on IS NULL OR f.resumed_on>d.day)
                    )
                )) AS active_month,
                MAX(EXISTS (
                    SELECT 1 FROM plan_freezes f WHERE f.admission_id=p.id AND f.resumed_on IS NULL
                )) AS frozen,
                MAX(CASE WHEN p.end_date>=:first AND p.end_date<:end AND p.end_date<:today
                    AND NOT EXISTS (
                        SELECT 1 FROM plan_freezes f WHERE f.admission_id=p.id
                        AND f.started_on<=p.end_date AND (f.resumed_on IS NULL OR f.resumed_on>p.end_date)
                    ) THEN p.end_date END) AS expiry_in_month,
                MAX(p.end_date) AS latest_end,
                MAX(p.renewed_on IS NOT NULL) AS ever_renewed,
                SUM(CASE WHEN p.renewed_on>=:first AND p.renewed_on<:end THEN 1 ELSE 0 END) AS renewals
            FROM plans p GROUP BY p.root_id
        )
        SELECT s.*, a.joined_on, a.name, a.phone
        FROM per_student s JOIN admissions a ON a.id=s.root_id
        ORDER BY a.name COLLATE NOCASE, a.id
    """, {"first": first, "end": end, "today": today.isoformat()}).fetchall()
    groups = {key: [] for key in OWNER_STUDENT_REPORTS}
    groups["renewed_all"] = []
    for row in flags:
        memberships = {
            "all": True,
            "today": row["active_today"],
            "frozen": row["frozen"],
            "new": first <= row["joined_on"] < end,
            "active": row["active_month"],
            "inactive": row["active_month"] and not row["active_today"],
            "expired": row["expiry_in_month"] is not None,
            "renewed": row["renewals"] > 0,
            "pending": first <= row["latest_end"] < end and row["latest_end"] < today.isoformat() and not row["frozen"],
            "renewed_all": row["ever_renewed"],
        }
        for key, include in memberships.items():
            if include:
                groups[key].append(row)
    return groups


@app.get("/owner-dashboard/students/<category>")
def owner_student_report(category):
    if not session.get("owner_unlocked"):
        return redirect(url_for("owner_dashboard"))
    if category not in OWNER_STUDENT_REPORTS and category != "renewed_all":
        abort(404)
    today = date.today()
    month = request.args.get("month", today.strftime("%Y-%m"))
    with closing(connect_db()) as db, db:
        db.execute("BEGIN")
        groups = owner_student_breakdown(db, month, today)
        plans = db.execute("""
            SELECT a.*, COALESCE(r.member_id,a.id) AS member_id
            FROM admissions a LEFT JOIN renewals r ON r.plan_id=a.id
        """).fetchall()
        current = member_overview(plans, today)
        frozen = frozen_plan_ids(db)
    title = OWNER_STUDENT_REPORTS.get(category, "Students who renewed · All time")
    return private_page(render_crm_page(EXTRA_TOP + """
        <p><a href="{{ url_for('owner_dashboard', month=month) }}#membership-report">Back to Owner Dashboard</a></p>
        <section>
            <p>{{ rows|length }} student(s){% if monthly_view %} · {{ month_label }}{% endif %}</p>
            <table>
                <thead><tr><th>Student</th><th>Mobile</th><th>Batch today</th><th>Status today</th>
                    <th>Plan end shown today</th>{% if category == 'renewed' %}<th>Renewals this month</th>{% elif category == 'expired' %}<th>Expiry in selected month</th>{% endif %}</tr></thead>
                <tbody>
                    {% for row in rows %}
                        {% set plan = current[row.root_id] %}
                        <tr>
                            <td><a href="{{ url_for('student_profile', member_id=row.root_id) }}">{{ row.name }}</a></td>
                            <td>{{ row.phone }}</td><td>{{ plan.batch }}</td>
                            <td>{{ statuses[row.root_id] }}</td><td>{{ plan.end_date|date_in }}</td>
                            {% if category == 'renewed' %}<td>{{ row.renewals }}</td>{% elif category == 'expired' %}<td>{{ row.expiry_in_month|date_in }}</td>{% endif %}
                        </tr>
                    {% else %}<tr><td colspan="{{ 6 if category in ('renewed', 'expired') else 5 }}">No matching students.</td></tr>{% endfor %}
                </tbody>
            </table>
        </section></html>
    """, title=title, month=month, month_label=date.fromisoformat(month + "-01").strftime("%B %Y"),
        category=category, rows=groups[category], current=current,
        monthly_view=category not in ("all", "today", "frozen", "renewed_all"),
        statuses={key: "Frozen" if plan["id"] in frozen else membership_status(
            date.fromisoformat(plan["start_date"]), date.fromisoformat(plan["end_date"]), today
        ) for key, plan in current.items()}))


@app.route("/owner-dashboard", methods=["GET", "POST"])
def owner_dashboard():
    error = ""
    if request.method == "POST":
        verify_form_token()
        if check_owner_password(request.form.get("password", "")):
            username = session["staff_username"]
            session.clear()
            session["staff_username"] = username
            session["owner_unlocked"] = True
            return redirect(url_for("owner_dashboard"), code=303)
        error = "Incorrect password."

    if not session.get("owner_unlocked"):
        return private_page(render_crm_page(EXTRA_TOP + """
            <section>
                <form method="post">
                    <input type="hidden" name="token" value="{{ token }}">
                    <label>Owner password
                        <input type="password" name="password" autocomplete="current-password" required>
                    </label>
                    <button>Unlock Dashboard</button>
                </form>
            </section></html>
        """, title="Owner Dashboard", error=error, token=form_token()))

    today = date.today()
    year = request.args.get("year", today.year, type=int)
    if not 1 <= year <= today.year:
        abort(400, "Choose a year up to the current year.")
    month_start, month_end = report_month(today.strftime("%Y-%m"))
    selected_month = request.args.get("month", today.strftime("%Y-%m"))
    with closing(connect_db()) as db, db:
        db.execute("BEGIN")
        stats = db.execute("""
            WITH collections AS (
                SELECT
                    COALESCE(SUM(amount),0) AS received,
                    COALESCE(SUM(CASE WHEN mode='Cash' THEN amount ELSE 0 END),0) AS cash,
                    COALESCE(SUM(CASE WHEN mode IN ('UPI', 'Card', 'Bank transfer') THEN amount ELSE 0 END),0) AS online,
                    COALESCE(SUM(CASE WHEN paid_on>=:month_start AND paid_on<:month_end THEN amount ELSE 0 END),0) AS month_received,
                    COALESCE(SUM(CASE WHEN paid_on>=:month_start AND paid_on<:month_end
                                      AND mode='Cash' THEN amount ELSE 0 END),0) AS month_cash,
                    COALESCE(SUM(CASE WHEN paid_on>=:month_start AND paid_on<:month_end
                                      AND mode IN ('UPI', 'Card', 'Bank transfer') THEN amount ELSE 0 END),0) AS month_online
                FROM payments
            )
            SELECT collections.*,
                (SELECT COUNT(*) FROM admissions a
                 WHERE NOT EXISTS (SELECT 1 FROM renewals r WHERE r.plan_id=a.id)) AS total_students,
                (SELECT COUNT(DISTINCT member_id) FROM renewals) AS renewed_students,
                (SELECT COUNT(*) FROM renewals) AS renewal_plans,
                (SELECT COUNT(DISTINCT COALESCE(r.member_id,a.id))
                 FROM admissions a LEFT JOIN renewals r ON r.plan_id=a.id
                 WHERE a.start_date<=:today AND a.end_date>=:today
                   AND NOT EXISTS (SELECT 1 FROM plan_freezes f
                                   WHERE f.admission_id=a.id AND f.resumed_on IS NULL)) AS active,
                (SELECT COUNT(DISTINCT COALESCE(r.member_id,a.id))
                 FROM plan_freezes f JOIN admissions a ON a.id=f.admission_id
                 LEFT JOIN renewals r ON r.plan_id=a.id WHERE f.resumed_on IS NULL) AS frozen
            FROM collections
        """, {"today": today.isoformat(), "month_start": month_start, "month_end": month_end}).fetchone()
        groups = owner_student_breakdown(db, selected_month, today)
        monthly = [
            (date.fromisoformat(row["month_start"]).strftime("%B"), row)
            for row in owner_monthly_summary(db, year, today)
        ]
    return private_page(render_crm_page(EXTRA_TOP + """
        <style>
            .owner-cards { display: grid; grid-template-columns: repeat(auto-fit,minmax(190px,1fr)); gap: 14px; }
            .owner-cards section { margin: 0; }
            .owner-cards strong { display: block; margin-top: 8px; font-size: 26px; }
        </style>
        <form method="post" action="{{ url_for('owner_logout') }}">
            <input type="hidden" name="token" value="{{ token }}">
            <button>Lock Dashboard</button>
        </form>
        <p><a href="{{ url_for('owner_trends', month=selected_month) }}">Monthly Comparison &amp; Renewal Rate</a></p>
        <h2>Overall</h2>
        <div class="owner-cards">
            <section>Total student admissions<strong><a href="{{ url_for('owner_student_report', category='all') }}">{{ stats.total_students }}</a></strong></section>
            <section>Total payments received<strong>₹{{ stats.received|money }}</strong>
                <small>Cash ₹{{ stats.cash|money }} · Online ₹{{ stats.online|money }}
                {% if stats.received != stats.cash + stats.online %} · Other ₹{{ (stats.received-stats.cash-stats.online)|money }}{% endif %}</small>
            </section>
            <section>Received this month · {{ month }}<strong>₹{{ stats.month_received|money }}</strong>
                <small>Cash ₹{{ stats.month_cash|money }} · Online ₹{{ stats.month_online|money }}
                {% if stats.month_received != stats.month_cash + stats.month_online %} · Other ₹{{ (stats.month_received-stats.month_cash-stats.month_online)|money }}{% endif %}</small>
            </section>
            <section>Students who renewed · All time<strong><a href="{{ url_for('owner_student_report', category='renewed_all') }}">{{ stats.renewed_students }}</a></strong></section>
            <section>Renewal plans recorded · All time<strong>{{ stats.renewal_plans }}</strong></section>
            <section>Active today<strong><a href="{{ url_for('owner_student_report', category='today') }}">{{ stats.active }}</a></strong></section>
            <section>Frozen memberships<strong><a href="{{ url_for('owner_student_report', category='frozen') }}">{{ stats.frozen }}</a></strong></section>
        </div>
        <p>Active students have a plan valid today. Frozen plans are counted separately.</p>
        <section id="membership-report">
            <h2>Monthly Membership Report</h2>
            <form method="get" action="{{ url_for('owner_dashboard', _anchor='membership-report') }}">
                <input type="hidden" name="year" value="{{ year }}">
                <label>Month <input type="month" name="month" value="{{ selected_month }}" max="{{ latest_month }}" required></label>
                <button>Show Month</button>
            </form>
            <h3>{{ selected_month_label }}</h3>
            <div class="owner-cards">
                {% for key in ('new', 'active', 'inactive', 'expired', 'renewed', 'pending') %}
                    <section>{{ report_labels[key] }}<strong>
                        <a href="{{ url_for('owner_student_report', category=key, month=selected_month) }}">{{ group_counts[key] }}</a>
                    </strong></section>
                {% endfor %}
            </div>
            <p>Monthly active counts students with at least one valid, unfrozen day.
               Expired with no next plan counts students whose last recorded plan expired in the selected month.</p>
        </section>
        <section>
            <h2>Month-wise Summary</h2>
            <form method="get" action="{{ url_for('owner_dashboard') }}">
                <label>Year <input name="year" type="number" min="1" max="{{ current_year }}"
                    value="{{ year }}" required></label>
                <button>Show Year</button>
            </form>
            <table>
                <thead><tr><th>Month</th><th>New admissions</th><th>Active at least once</th>
                    <th>Students renewed</th><th>Renewal plans</th><th>Cash</th><th>Online</th><th>Other</th>
                    <th>Total received</th></tr></thead>
                <tbody>
                    {% for label, row in monthly %}
                        {% set row_month = row.month_start[:7] %}
                        <tr><th scope="row"><a href="{{ url_for('owner_dashboard', year=year, month=row_month, _anchor='membership-report') }}">{{ label }}</a></th>
                            <td><a href="{{ url_for('owner_student_report', category='new', month=row_month) }}">{{ row.new_students }}</a></td>
                            <td><a href="{{ url_for('owner_student_report', category='active', month=row_month) }}">{{ row.active_students }}</a></td>
                            <td><a href="{{ url_for('owner_student_report', category='renewed', month=row_month) }}">{{ row.renewed_students }}</a></td>
                            <td>{{ row.renewal_plans }}</td><td>₹{{ row.cash|money }}</td>
                            <td>₹{{ row.online|money }}</td><td>₹{{ (row.received-row.cash-row.online)|money }}</td>
                            <td>₹{{ row.received|money }}</td></tr>
                    {% endfor %}
                </tbody>
            </table>
            <p>Active during month counts each student once if their plan was valid and unfrozen
               on at least one day. Payments are grouped by payment date.
               Online includes UPI, card and bank transfers.</p>
            <p>Renewals saved after this update use the saved date. Older renewals use the plan start date.</p>
        </section>
        </html>
    """, title="Owner Dashboard", stats=stats, month=today.strftime("%B %Y"),
        monthly=monthly, year=year, current_year=today.year, token=form_token(),
        selected_month=selected_month, latest_month=today.strftime("%Y-%m"),
        selected_month_label=date.fromisoformat(selected_month + "-01").strftime("%B %Y"),
        report_labels=OWNER_STUDENT_REPORTS, group_counts={key: len(rows) for key, rows in groups.items()}))


@app.post("/owner-dashboard/lock")
def owner_logout():
    verify_form_token()
    session.pop("owner_unlocked", None)
    return redirect(url_for("owner_dashboard"), code=303)


def student_deletion(db, member_id):
    plans = [row[0] for row in db.execute("""
        SELECT id FROM admissions WHERE id=?
        UNION SELECT plan_id FROM renewals WHERE member_id=?
    """, (member_id, member_id))]
    markers = ",".join("?" for _ in plans)
    payment_ids = [row[0] for row in db.execute(
        f"SELECT id FROM payments WHERE admission_id IN ({markers})", plans)]
    attendance_count = db.execute(
        "SELECT COUNT(*) FROM attendance WHERE member_id=?", (member_id,)).fetchone()[0]
    return plans, markers, payment_ids, attendance_count


def delete_student(db, member_id, plans, markers, payment_ids):
    db.execute(f"UPDATE enquiries SET admission_id=NULL, stage='Closed' WHERE admission_id IN ({markers})", plans)
    db.execute("DELETE FROM attendance WHERE member_id=?", (member_id,))
    for table in ("payments", "plan_fees", "plan_choices", "plan_freezes"):
        db.execute(f"DELETE FROM {table} WHERE admission_id IN ({markers})", plans)
    db.execute(f"DELETE FROM renewal_reporting WHERE plan_id IN ({markers})", plans)
    db.execute("DELETE FROM renewals WHERE member_id=?", (member_id,))
    db.execute(f"DELETE FROM admissions WHERE id IN ({markers})", plans)
    db.execute(f"""
        DELETE FROM change_log WHERE table_name IN ('admissions', 'plan_fees')
        AND record_id IN ({markers})
    """, plans)
    db.executemany("DELETE FROM change_log WHERE table_name='payments' AND record_id=?",
                   [(payment_id,) for payment_id in payment_ids])


@app.route("/delete/<kind>/<int:item_id>", methods=["GET", "POST"])
def delete_record(kind, item_id):
    error = ""
    impact = ""
    day = request.args.get("day", "")
    batch = request.args.get("batch", "")
    with closing(connect_db()) as db, db:
        if request.method == "POST":
            verify_form_token()
            db.execute("BEGIN IMMEDIATE")

        if kind == "student":
            row = db.execute("""
                SELECT name FROM admissions WHERE id=? AND id NOT IN (SELECT plan_id FROM renewals)
            """, (item_id,)).fetchone()
            if row is None:
                abort(404)
            label = row["name"]
            back = url_for("home", _anchor="student-list")
            plans, markers, payment_ids, attendance_count = student_deletion(db, item_id)
            impact = (f"This removes {len(plans)} plan(s), {len(payment_ids)} payment(s), "
                      f"and {attendance_count} attendance entry/entries. Any linked enquiry stays as Closed.")
        elif kind == "payment":
            row = db.execute("""
                SELECT p.*, a.name FROM payments p JOIN admissions a ON a.id=p.admission_id
                WHERE p.id=?
            """, (item_id,)).fetchone()
            if row is None:
                abort(404)
            label = f'{row["name"]} · ₹{format_money(row["amount"])} · {display_date(row["paid_on"])}'
            back = url_for("fees", member_id=row["admission_id"])
            impact = "The pending balance and collections will be recalculated."
        elif kind == "enquiry":
            row = db.execute("SELECT name FROM enquiries WHERE id=?", (item_id,)).fetchone()
            if row is None:
                abort(404)
            label = row["name"]
            back = url_for("enquiries")
            impact = "If this enquiry joined, the linked student record will be kept."
        elif kind == "attendance":
            row = db.execute("""
                SELECT a.name FROM attendance t JOIN admissions a ON a.id=t.member_id
                WHERE t.member_id=? AND t.class_date=? AND t.batch=?
            """, (item_id, day, batch)).fetchone()
            if row is None:
                abort(404)
            label = f'{row["name"]} · {display_date(day)} · {batch}'
            back = url_for("attendance", day=day, batch=batch)
            impact = "This removes the saved mark for this date and batch."
        else:
            abort(404)

        if request.method == "POST":
            if not session.get("owner_unlocked") and not check_owner_password(request.form.get("password", "")):
                error = "Incorrect owner password."
            else:
                if kind == "student":
                    delete_student(db, item_id, plans, markers, payment_ids)
                elif kind == "payment":
                    db.execute("DELETE FROM payments WHERE id=?", (item_id,))
                    db.execute("DELETE FROM change_log WHERE table_name='payments' AND record_id=?", (item_id,))
                elif kind == "enquiry":
                    db.execute("DELETE FROM enquiries WHERE id=?", (item_id,))
                else:
                    db.execute("DELETE FROM attendance WHERE member_id=? AND class_date=? AND batch=?",
                               (item_id, day, batch))
                return redirect(back, code=303)

    return private_page(render_crm_page(EXTRA_TOP + """
        <section>
            <p><strong>{{ label }}</strong></p>
            <p>{{ impact }}</p>
            <p>Deletion is permanent.</p>
            <form method="post">
                <input type="hidden" name="token" value="{{ token }}">
                {% if locked %}
                    <label>Owner password <input type="password" name="password" autocomplete="current-password" required></label>
                {% endif %}
                <button style="background:#9c2525">Permanently Delete</button>
                <a href="{{ back }}">Cancel</a>
            </form>
        </section></html>
    """, title=f"Delete {kind.title()} Entry", label=label, impact=impact, back=back,
        token=form_token(), error=error, locked=not session.get("owner_unlocked")))


IMPORT_COLUMNS = {
    "mobile_number": ("mobile_number", "mobile", "phone", "phone_number", "whatsapp", "whatsapp_number", "contact_number"),
    "student_name": ("student_name", "member_name", "full_name", "name", "student"),
    "batch": ("batch", "batch_name"),
    "plan_start_date": ("plan_start_date", "start_date", "membership_start_date", "joining_date", "join_date"),
    "expiry_date": ("expiry_date", "plan_end_date", "last_valid_date", "end_date", "expiration_date"),
    "admission_date": ("admission_date", "first_joining_date", "joined_on"),
    "renewal_date": ("renewal_date", "renewed_on", "renewed_date"),
    "payment_amount": ("payment_amount", "amount_paid", "paid_amount"),
    "payment_date": ("payment_date", "join_payment_date", "paid_on"),
    "payment_mode": ("payment_mode", "mode"),
    "allow_overlap": ("allow_overlap",),
    "unverified_mobile": ("unverified_mobile",),
}
IMPORT_CACHE = {}
IMPORT_LOCK = Lock()
IMPORT_LIMIT = 2_000_000


def import_phone(raw):
    raw = raw.strip()
    if not re.fullmatch(r"\+?[0-9(). -]+", raw):
        raise ValueError("Enter a valid mobile number. Use plain text in the sheet.")
    digits = re.sub(r"[^0-9]", "", raw)
    if re.fullmatch(r"0?[6-9][0-9]{9}", digits) and not raw.startswith("+"):
        return "91" + digits[-10:]
    if re.fullmatch(r"91[6-9][0-9]{9}", digits):
        return digits
    if raw.startswith("+") and re.fullmatch(r"[1-9][0-9]{7,14}", digits):
        if digits.startswith("91"):
            raise ValueError("Enter a valid Indian mobile number with 10 digits after +91.")
        return digits
    raise ValueError("Use a 10-digit Indian mobile number or an international number starting with +.")


def import_date(value, label):
    for pattern in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(value, pattern).date()
        except ValueError:
            continue
    raise ValueError(f"Enter {label} as YYYY-MM-DD or DD/MM/YYYY.")


def read_import(file):
    if file is None or not file.filename or not file.filename.lower().endswith(".csv"):
        raise ValueError("Choose a CSV file. In Google Sheets, download the tab as CSV first.")
    raw = file.stream.read(IMPORT_LIMIT + 1)
    if len(raw) > IMPORT_LIMIT:
        raise ValueError("CSV is larger than 2 MB. Split it into smaller files.")
    try:
        decoded = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("Save your file as CSV UTF-8 and try again.") from None
    reader = csv.reader(StringIO(decoded, newline=""), strict=True)
    header = next(reader, None)
    if not header:
        raise ValueError("The CSV is empty.")
    clean = [re.sub(r"[^a-z0-9]+", "_", name.lower().strip()).strip("_") for name in header]
    positions = {}
    for key, aliases in IMPORT_COLUMNS.items():
        found = [i for i, name in enumerate(clean) if name in aliases]
        if len(found) > 1:
            raise ValueError(f"Use only one column for {key.replace('_', ' ')}.")
        if found:
            positions[key] = found[0]
    required = ("mobile_number", "plan_start_date", "expiry_date")
    missing = [name for name in required if name not in positions]
    if missing:
        raise ValueError("Missing columns: " + ", ".join(missing))
    rows = []
    for row in reader:
        if not any(cell.strip() for cell in row):
            continue
        if len(rows) >= 2000:
            raise ValueError("Import up to 2,000 rows at a time.")
        values = {key: row[i].strip() if i < len(row) else "" for key, i in positions.items()}
        rows.append((reader.line_num, values))
    if not rows:
        raise ValueError("There are no entries below the header.")
    return rows


def imported_payment(db, plan_id, payment):
    if payment is None:
        return 0, ""
    amount, paid_on, mode = payment
    payments = db.execute(
        "SELECT amount, paid_on FROM payments WHERE admission_id=?", (plan_id,)
    ).fetchall()
    if any(row["amount"] == amount and row["paid_on"] == paid_on for row in payments):
        return 0, "Payment already recorded."
    if payments:
        return 0, "Payment needs review: this plan already has a different payment."
    fee = db.execute("SELECT amount FROM plan_fees WHERE admission_id=?", (plan_id,)).fetchone()
    if fee is not None and amount > fee["amount"]:
        return 0, "Payment needs review: amount exceeds the saved plan fee."
    db.execute("INSERT INTO payments (admission_id, amount, mode, paid_on) VALUES (?, ?, ?, ?)",
               (plan_id, amount, mode, paid_on))
    return amount, f"Payment ₹{format_money(amount)} on {display_date(paid_on)}."


def student_name_key(name):
    return "".join(re.findall(r"[^\W_]+", name.casefold()))


def evaluation_phone(raw, allow_unverified=False):
    try:
        return import_phone(raw)
    except ValueError:
        if allow_unverified and re.fullmatch(r"[0-9]{7,15}", raw):
            return "unverified:" + raw
        raise


def evaluate_import(db, rows, today):
    results = []
    prepared = []
    for line, values in rows:
        name = values.get("student_name", "")
        mobile = values.get("mobile_number", "")
        try:
            phone = evaluation_phone(mobile, values.get("unverified_mobile", "").casefold() == "yes")
            start = import_date(values["plan_start_date"], "the plan start date")
            end = import_date(values["expiry_date"], "the expiry date")
            if end < start:
                raise ValueError("Expiry is before the plan start date.")
            joined_raw = values.get("admission_date", "")
            renewed_raw = values.get("renewal_date", "")
            joined = import_date(joined_raw, "the admission date") if joined_raw else min(today, start)
            renewed = import_date(renewed_raw, "the renewal date") if renewed_raw else None
            if joined > today or joined > start:
                raise ValueError("Admission date must be on or before today and the plan start date.")
            if renewed and renewed > today:
                raise ValueError("Renewal date cannot be in the future.")
            payment = None
            raw_amount = values.get("payment_amount", "").strip()
            if raw_amount:
                amount = read_amount(raw_amount.removeprefix("₹").replace(",", ""))
                if amount:
                    paid_on = import_date(values.get("payment_date", ""), "the payment date")
                    mode = values.get("payment_mode", "") or "Unspecified"
                    if paid_on > today or mode not in payment_modes:
                        raise ValueError("Enter a payment date up to today and a supported payment mode.")
                    payment = (amount, paid_on.isoformat(), mode)
            allow_overlap = values.get("allow_overlap", "").casefold() == "yes"
            prepared.append((start, line, name, phone, end, joined, renewed,
                             canonical_batch(values.get("batch", "")), payment, allow_overlap))
        except ValueError as exc:
            results.append((line, name, mobile, "Skipped", str(exc), None, 0))

    members = {}
    for row in db.execute("""
        SELECT id, name, phone, batch, joined_on, start_date FROM admissions
        WHERE id NOT IN (SELECT plan_id FROM renewals)
    """):
        try:
            phone = evaluation_phone(row["phone"], allow_unverified=True)
        except ValueError:
            continue
        members.setdefault(phone, []).append(row)

    for start, line, name, phone, end, joined, renewed, batch, payment, allow_overlap in sorted(prepared):
        phone_candidates = members.get(phone, [])
        matches = ([row for row in phone_candidates
                    if student_name_key(name) == student_name_key(row["name"])]
                   if name else phone_candidates)
        display_phone = phone.removeprefix("unverified:") if phone.startswith("unverified:") else "+" + phone
        member_id = None
        action = "Skipped"
        saved_amount = 0
        try:
            if len(matches) > 1:
                raise ValueError("This mobile number matches multiple existing students. Resolve the duplicates first.")
            if not matches:
                if not name or len(name) > 100 or batch not in OFFICIAL_BATCHES:
                    raise ValueError("A new student needs a name and one of the four studio batches.")
                cursor = db.execute("""
                    INSERT INTO admissions (name,phone,batch,joined_on,start_date,end_date)
                    VALUES (?,?,?,?,?,?)
                """, (name, display_phone, batch, joined.isoformat(), start.isoformat(), end.isoformat()))
                member_id = cursor.lastrowid
                student = db.execute("SELECT * FROM admissions WHERE id=?", (member_id,)).fetchone()
                members.setdefault(phone, []).append(student)
                action, note = "New admission", f"{display_date(start)} to {display_date(end)}"
            else:
                student = matches[0]
                member_id = student["id"]
                name = student["name"]
                plans = db.execute("""
                    SELECT a.*, EXISTS (
                        SELECT 1 FROM plan_freezes f WHERE f.admission_id=a.id AND f.resumed_on IS NULL
                    ) AS frozen
                    FROM admissions a LEFT JOIN renewals r ON r.plan_id=a.id
                    WHERE a.id=? OR r.member_id=? ORDER BY a.start_date, a.id
                """, (member_id, member_id)).fetchall()
                start_text, end_text = start.isoformat(), end.isoformat()
                existing = next((p for p in plans if p["start_date"] == start_text
                                 and p["end_date"] == end_text), None)
                if existing is not None:
                    saved_amount, payment_note = imported_payment(db, existing["id"], payment)
                    action = "Payment only" if saved_amount else "Skipped"
                    note = "Existing plan matched. " + (payment_note or "No payment supplied.")
                    results.append((line, name, display_phone, action, note, member_id, saved_amount))
                    continue
                overlaps = any(p["start_date"] <= end_text and p["end_date"] >= start_text for p in plans)
                if overlaps and not allow_overlap:
                    raise ValueError("Plan dates overlap a saved membership.")
                if start_text <= student["start_date"]:
                    raise ValueError("This period predates the student's first saved plan. Review it manually.")
                if any(p["frozen"] for p in plans):
                    raise ValueError("A plan is frozen. Resume it before importing a renewal.")
                previous = max((p for p in plans if p["start_date"] < start_text),
                               key=lambda p: p["start_date"])
                if not batch or batch.casefold() == "unassigned":
                    batch = previous["batch"]
                if batch not in OFFICIAL_BATCHES:
                    raise ValueError("Choose one of the four studio batches for this renewal.")
                cursor = db.execute("""
                    INSERT INTO admissions (name,phone,batch,joined_on,start_date,end_date)
                    VALUES (?,?,?,?,?,?)
                """, (name, student["phone"], batch, student["joined_on"], start_text, end_text))
                db.execute("INSERT INTO renewals (plan_id,member_id) VALUES (?,?)",
                           (cursor.lastrowid, member_id))
                if renewed:
                    db.execute("INSERT INTO renewal_reporting (plan_id,recorded_on) VALUES (?,?)",
                               (cursor.lastrowid, renewed.isoformat()))
                action, note = "Renewal", f"{display_date(start)} to {display_date(end)}"
                if overlaps:
                    note += " · Overlapping source dates kept; review plan dates."
            saved_amount, payment_note = imported_payment(db, cursor.lastrowid, payment)
            if payment_note:
                note += " · " + payment_note
        except ValueError as exc:
            note = str(exc)
        results.append((line, name, display_phone, action, note, member_id, saved_amount))
    return sorted(results)


def stage_import(rows, results):
    now = monotonic()
    key = secrets.token_urlsafe(24)
    with IMPORT_LOCK:
        expired = [k for k, item in IMPORT_CACHE.items() if item[0] <= now]
        for k in expired:
            del IMPORT_CACHE[k]
        if len(IMPORT_CACHE) >= 8:
            del IMPORT_CACHE[next(iter(IMPORT_CACHE))]
        IMPORT_CACHE[key] = (now + 900, rows, results)
    session["student_import_key"] = key


@app.route("/students/import", methods=["GET", "POST"])
def student_import():
    error = ""
    results = []
    preview = False
    imported = False
    if request.method == "POST":
        verify_form_token()
        try:
            action = request.form.get("action")
            with closing(connect_db()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                if action == "preview":
                    rows = read_import(request.files.get("csv_file"))
                    results = evaluate_import(db, rows, date.today())
                    db.rollback()
                    stage_import(rows, results)
                    preview = True
                elif action == "confirm":
                    key = session.get("student_import_key")
                    with IMPORT_LOCK:
                        staged = IMPORT_CACHE.pop(key, None)
                    session.pop("student_import_key", None)
                    if not staged or staged[0] <= monotonic():
                        raise ValueError("The preview expired. Upload the CSV again.")
                    _, rows, before = staged
                    results = evaluate_import(db, rows, date.today())
                    if results != before:
                        db.rollback()
                        stage_import(rows, results)
                        preview = True
                        error = "Records changed since the preview. Review the updated rows before saving."
                    else:
                        imported = True
                else:
                    raise ValueError("Choose Preview or Confirm Import.")
        except csv.Error:
            error = "Could not read the CSV. Check that it has valid comma-separated columns."
        except ValueError as exc:
            error = str(exc)

    totals = {label: sum(row[3] == label for row in results)
              for label in ("New admission", "Renewal", "Skipped")}
    payment_count = sum(row[6] > 0 for row in results)
    payment_total = sum(row[6] for row in results)
    return private_page(render_crm_page(EXTRA_TOP + """
        <section>
            <p><a href="{{ url_for('student_import_template') }}">Download CSV template</a></p>
            <p>In Google Sheets, select the tab and use File → Download → Comma-separated values (.csv).</p>
            <p>Mobile number, plan start date and expiry date are required. New students also need a name and batch.
               Use YYYY-MM-DD or DD/MM/YYYY. Enter one plan per row. To import a payment,
               include the amount received and original payment date. Agreed plan fees are set separately.
               For a shared mobile number, the student's name identifies the record.</p>
            <form method="post" enctype="multipart/form-data">
                <input type="hidden" name="token" value="{{ token }}">
                <label>Student CSV <input type="file" name="csv_file" accept=".csv,text/csv" required></label>
                <button name="action" value="preview">Preview Import</button>
            </form>
        </section>
        {% if results %}
        <section>
            <h2>{{ 'Import complete' if imported else 'Import preview' }}</h2>
            <p>New admissions {{ totals['New admission'] }} · Renewals {{ totals['Renewal'] }} · Skipped {{ totals['Skipped'] }}</p>
            <p>Payments {{ payment_count }} · Total received ₹{{ payment_total|money }}</p>
            {% if preview and (totals['New admission'] or totals['Renewal'] or payment_count) %}
                <form method="post">
                    <input type="hidden" name="token" value="{{ token }}">
                    <button name="action" value="confirm">Confirm Import</button>
                </form>
            {% endif %}
            <table>
                <thead><tr><th>CSV line</th><th>Student</th><th>Mobile</th><th>Action</th><th>Details</th></tr></thead>
                <tbody>{% for line, name, mobile, action, note, member_id, amount in results %}
                    <tr><td>{{ line }}</td><td>{{ name }}</td><td>{{ mobile }}</td><td>{{ action }}</td><td>{{ note }}</td></tr>
                {% endfor %}</tbody>
            </table>
        </section>
        {% endif %}
        </html>
    """, title="Import Students", token=form_token(), error=error,
        results=results, totals=totals, preview=preview, imported=imported,
        payment_count=payment_count, payment_total=payment_total))


@app.get("/students/import/template.csv")
def student_import_template():
    header = ",".join(IMPORT_COLUMNS)
    return Response((header + "\r\n").encode("utf-8-sig"), mimetype="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="SATYOG-student-import.csv"'})


ADMISSION_FEES_FIELDS = """
<label>Total Fee (₹)
    <input name="total_fee" type="number" min="0" max="1000000" step=".01"
           value="{{ form.get('total_fee', '') }}" placeholder="Optional">
</label>
<label>Received Fee (₹)
    <input name="received_fee" type="number" min="0" max="1000000" step=".01"
           value="{{ form.get('received_fee', '') }}" placeholder="0">
</label>
<label>Payment Date
    <input name="payment_date" type="text" placeholder="DD/MM/YYYY" pattern="[0-9]{1,2}/[0-9]{1,2}/[0-9]{4}"
           value="{{ form.get('payment_date', today)|date_in }}">
</label>
<label>Payment Mode
    <select name="payment_mode">
        {% for mode in modes %}
            <option {% if mode == form.get('payment_mode', 'Unspecified') %}selected{% endif %}>{{ mode }}</option>
        {% endfor %}
    </select>
</label>
{% include "split_payment_fields" %}
<label>Pending Fee <output class="pending-fee" aria-live="polite">—</output></label>
<script>
document.addEventListener('DOMContentLoaded', () => {
    const output = document.querySelector('.pending-fee');
    if (!output) return;
    const form = output.closest('form');
    const {total_fee: total, received_fee: received, payment_date: paymentDate, preset} = form.elements;
    const currency = new Intl.NumberFormat('en-IN', {style: 'currency', currency: 'INR'});
    function refreshPending() {
        const presetFee = preset.selectedOptions[0].dataset.fee;
        const fee = total.value || presetFee || '';
        const receivedPaise = Math.round(Number(received.value || '0') * 100);
        const duePaise = Math.round(Number(fee) * 100) - receivedPaise;
        paymentDate.required = receivedPaise > 0;
        received.setCustomValidity(fee === '' && receivedPaise > 0 ? 'Enter the total fee first.'
            : duePaise < 0 ? 'Received fee cannot exceed total fee.' : '');
        output.textContent = fee === '' || duePaise < 0 ? '—' : currency.format(duePaise / 100);
    }
    preset.addEventListener('change', () => {
        total.value = preset.selectedOptions[0].dataset.fee || '';
        refreshPending();
    });
    total.addEventListener('input', refreshPending);
    received.addEventListener('input', refreshPending);
    refreshPending();
});
</script>
"""


def read_admission_fees(form, preset, today):
    raw_total = form.get("total_fee", "").strip()
    total_fee = read_amount(raw_total) if raw_total else (preset["fee"] if preset else None)
    received = read_amount(form.get("received_fee", "").strip() or "0")
    if not received:
        return total_fee, None
    if total_fee is None:
        raise ValueError("Enter the total fee before saving a payment.")
    if received > total_fee:
        raise ValueError("Received fee cannot exceed the total fee.")
    try:
        paid_on = read_form_date(form.get("payment_date", ""))
    except ValueError:
        raise ValueError("Enter a valid payment date.") from None
    if paid_on > today:
        raise ValueError("Payment date cannot be in the future.")
    mode = form.get("payment_mode", "Unspecified")
    return total_fee, payment_parts(form, received, mode, paid_on.isoformat())


def save_admission_fees(db, plan_id, total_fee, payment):
    if total_fee is not None:
        db.execute("""
            INSERT INTO plan_fees (admission_id, amount) VALUES (?, ?)
            ON CONFLICT(admission_id) DO UPDATE SET amount=excluded.amount
            WHERE plan_fees.amount<>excluded.amount
        """, (plan_id, total_fee))
    if payment:
        add_payment_parts(db, plan_id, payment)


def phone_match_key(value):
    try:
        return import_phone(value)
    except ValueError:
        if not re.fullmatch(r"\+?[0-9(). -]+", value.strip()):
            return ""
        digits = re.sub(r"\D", "", value)
        return digits if 7 <= len(digits) <= 15 else ""


def matching_students(db, phone):
    key = phone_match_key(phone)
    if not key:
        return []
    students = db.execute("""
        SELECT a.id, a.name, a.phone, a.batch
        FROM admissions a
        WHERE NOT EXISTS (SELECT 1 FROM renewals r WHERE r.plan_id=a.id)
        ORDER BY a.name COLLATE NOCASE, a.id
    """)
    return [row for row in students if phone_match_key(row["phone"]) == key]


@app.post("/students/lookup")
def student_lookup():
    phone = request.form.get("phone", "")[:25]
    with closing(connect_db()) as db:
        matches = [
            {"name": row["name"], "batch": row["batch"],
             "url": url_for("student_profile", member_id=row["id"])}
            for row in matching_students(db, phone)
        ]
    response = jsonify(matches)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/students/<int:member_id>")
def student_profile(member_id):
    today = date.today()
    profile_tabs = {"overview": "Overview", "plans": "Plans", "payments": "Payments",
                    "attendance": "Attendance", "followups": "Follow-ups"}
    selected_tab = request.args.get("tab", "overview")
    if selected_tab not in profile_tabs:
        selected_tab = "overview"
    with closing(connect_db()) as db:
        rows = db.execute("""
            SELECT a.*, COALESCE(r.member_id, a.id) AS member_id,
                   f.amount AS fee, COALESCE(p.paid, 0) AS paid,
                   choice.name AS plan_name
            FROM admissions a
            LEFT JOIN renewals r ON r.plan_id=a.id
            LEFT JOIN plan_fees f ON f.admission_id=a.id
            LEFT JOIN plan_choices choice ON choice.admission_id=a.id
            LEFT JOIN (SELECT admission_id, SUM(amount) AS paid FROM payments GROUP BY admission_id) p
              ON p.admission_id=a.id
            WHERE COALESCE(r.member_id,a.id)=?
            ORDER BY a.start_date DESC, a.id DESC
        """, (member_id,)).fetchall()
        if not rows:
            abort(404)
        student = next(row for row in rows if row["id"] == member_id)
        current = member_overview(rows, today)[member_id]
        frozen = frozen_plan_ids(db)
        details = plan_details(db, rows, member_id, today)
        payments = db.execute("""
            SELECT p.*, a.start_date AS plan_start, g.group_key FROM payments p
            JOIN admissions a ON a.id=p.admission_id
            LEFT JOIN renewals r ON r.plan_id=a.id
            LEFT JOIN payment_receipt_groups g ON g.payment_id=p.id
            WHERE COALESCE(r.member_id,a.id)=?
            ORDER BY p.paid_on DESC, p.id DESC
        """, (member_id,)).fetchall()
        attendance_summary = db.execute("""
            SELECT COALESCE(SUM(present), 0) AS present,
                   COUNT(*)-COALESCE(SUM(present), 0) AS absent
            FROM attendance WHERE member_id=?
        """, (member_id,)).fetchone()
        recent_attendance = db.execute("""
            SELECT * FROM attendance WHERE member_id=?
            ORDER BY class_date DESC, batch LIMIT 30
        """, (member_id,)).fetchall()
        contact_history = db.execute("""
            SELECT f.*, a.end_date
            FROM renewal_followups f JOIN admissions a ON a.id=f.plan_id
            LEFT JOIN renewals r ON r.plan_id=a.id
            WHERE COALESCE(r.member_id,a.id)=?
            ORDER BY a.end_date DESC, a.id DESC
        """, (member_id,)).fetchall()
        open_followup = next((row for row in followup_queue(db, today) if row["member_id"] == member_id), None)

    def status(row):
        return "Frozen" if row["id"] in frozen else membership_status(
            date.fromisoformat(row["start_date"]), date.fromisoformat(row["end_date"]), today)

    due = sum(max(row["fee"] - row["paid"], 0) for row in rows if row["fee"] is not None)
    latest_payment = payments[0] if payments else None
    latest_received = latest_payment["amount"] if latest_payment else 0
    if latest_payment and latest_payment["group_key"]:
        latest_received = sum(row["amount"] for row in payments
                              if row["group_key"] == latest_payment["group_key"])
    return render_crm_page(EXTRA_TOP + """
        <style>
            .student-actions { display: flex; flex-wrap: wrap; gap: 10px 16px; margin: 12px 0; }
            .student-cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px; }
            .student-cards section { margin: 0; }
            .student-cards strong { display: block; margin-top: 6px; font-size: 22px; }
            .student-cards small { display: block; margin-top: 6px; }
            .profile-meta { display: flex; align-items: center; flex-wrap: wrap; gap: 8px 12px; }
            .profile-action, .profile-tab { display: inline-flex; align-items: center; min-height: 42px;
                padding: 8px 12px; border: 1px solid #cddbd2; border-radius: 8px;
                background: white; text-decoration: none; font-weight: 650; }
            .profile-action:hover, .profile-tab:hover { background: #e6f0e9; }
            .profile-action.primary, .profile-tab[aria-current="page"] { background: #245d46; color: white; border-color: #245d46; }
            .profile-actions-extra { display: flex; flex-wrap: wrap; gap: 12px; }
            .profile-tabs { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 18px; margin-bottom: 14px; }
        </style>
        <p class="profile-meta">{{ student.phone }} · {{ current.batch }} · Joined {{ student.joined_on|date_in }}
            · {{ plans|length - 1 }} renewal(s)
            <span class="status-pill status-{{ current_status|lower|replace(' ', '-') }}">{{ current_status }}</span>
            <span>{{ current.end_date|expiry_timing(current_status,current.start_date) }}</span></p>
        <div class="student-actions">
            <a class="profile-action primary" href="{{ url_for('renew', member_id=student.id) }}">Renew Plan</a>
            {% set can_record = current.fee is not none and current.fee > current.paid %}
            <a class="profile-action" href="{{ url_for('fees', member_id=current.id, _anchor='record-payment' if can_record else none) }}">
                {{ 'Record Payment' if can_record else 'Fees & Payments' }}
            </a>
            <a class="profile-action" href="{{ url_for('edit_record', kind='student', item_id=student.id) }}">Edit Student</a>
        </div>
        <div class="profile-actions-extra">
            <a href="{{ url_for('home', _anchor='student-list') }}">All Students</a>
            <a href="{{ url_for('delete_record', kind='student', item_id=student.id) }}">Delete Student</a>
        </div>
        <nav class="profile-tabs" aria-label="Student profile sections">
            {% for key, label in profile_tabs.items() %}
                <a class="profile-tab" href="{{ url_for('student_profile', member_id=student.id, tab=key) }}"
                    {% if selected_tab == key %}aria-current="page"{% endif %}>{{ label }}</a>
            {% endfor %}
        </nav>
        {% if selected_tab == 'overview' %}
        <div class="student-cards">
            <section>{{ current.plan_name or 'Current plan' }}<strong>{{ current_status }}</strong><small>{{ current.end_date|expiry_timing(current_status, current.start_date) }}</small>
                <small>Last valid date {{ current.end_date|date_in }}</small></section>
            <section>Latest payment
                {% if latest_payment %}<strong>₹{{ latest_received|money }}</strong>
                    <small>{{ latest_payment.paid_on|date_in }} · <a href="{{ url_for('receipt', payment_id=latest_payment.id) }}">Receipt</a></small>
                {% else %}<strong>—</strong><small>No payments recorded</small>{% endif %}
                <small>Total received ₹{{ total_paid|money }}</small></section>
            <section>Known pending fees<strong>₹{{ due|money }}</strong>
                {% if missing_fees %}<small>{{ missing_fees }} plan(s) without a total fee</small>{% endif %}</section>
            <section>Next follow-up
                {% if open_followup and open_followup.next_on %}<strong>{{ open_followup.next_on|date_in }}</strong>
                {% else %}<strong>—</strong>{% endif %}
                <small>{{ open_followup.stage if open_followup else 'No open follow-up' }}</small></section>
        </div>
        {% elif selected_tab == 'plans' %}
        <section>
            <h2>Memberships</h2>
            <table><thead><tr><th>Plan / Batch</th><th>Dates</th><th>Status</th><th>Total Fee</th>
                <th>Received</th><th>Pending</th><th>Actions</th></tr></thead>
            <tbody>{% for plan, plan_status in plans %}
                <tr>
                    <td>{{ plan.plan_name or 'Membership' }} · {{ plan.batch }}
                        {% if plan.id in details and details[plan.id][1] is not none %}
                            <br>{{ details[plan.id][1] }} classes left
                        {% endif %}</td>
                    <td>{{ plan.start_date|date_in }} to {{ plan.end_date|date_in }}</td><td>{{ plan_status }}<br><small>{{ plan.end_date|expiry_timing(plan_status, plan.start_date) }}</small></td>
                    <td>{% if plan.fee is not none %}₹{{ plan.fee|money }}{% else %}Not set{% endif %}</td>
                    <td>₹{{ plan.paid|money }}</td>
                    <td>{% if plan.fee is not none %}₹{{ ([plan.fee-plan.paid,0]|max)|money }}{% else %}—{% endif %}</td>
                    <td><a href="{{ url_for('edit_record', kind='plan', item_id=plan.id) }}">Edit Plan</a> ·
                        <a href="{{ url_for('fees', member_id=plan.id) }}">Fees &amp; Payments</a></td>
                </tr>
            {% endfor %}</tbody></table>
        </section>
        {% elif selected_tab == 'payments' %}
        <section>
            <h2>Payments</h2>
            {% if payments %}
                <table><thead><tr><th>Date</th><th>Plan Start</th><th>Amount</th><th>Mode</th><th>Action</th></tr></thead>
                <tbody>{% for p in payments %}
                    <tr><td>{{ p.paid_on|date_in }}</td><td>{{ p.plan_start|date_in }}</td><td>₹{{ p.amount|money }}</td>
                        <td>{{ p.mode }}</td><td><a href="{{ url_for('receipt', payment_id=p.id) }}">Receipt</a> ·
                            <a href="{{ url_for('edit_record', kind='payment', item_id=p.id) }}">Edit</a></td></tr>
                {% endfor %}</tbody></table>
            {% else %}<p>No payments recorded.</p>{% endif %}
        </section>
        {% elif selected_tab == 'attendance' %}
        <section>
            <h2>Recent Attendance</h2>
            <p>{{ attendance_summary.present }} present · {{ attendance_summary.absent }} absent</p>
            {% if recent %}
                <table><thead><tr><th>Date</th><th>Batch</th><th>Mark</th></tr></thead>
                <tbody>{% for mark in recent %}
                    <tr><td><a href="{{ url_for('attendance', day=mark.class_date, batch=mark.batch) }}">{{ mark.class_date|date_in }}</a></td>
                        <td>{{ mark.batch }}</td><td>{{ 'Present' if mark.present else 'Absent' }}</td></tr>
                {% endfor %}</tbody></table>
            {% else %}<p>No attendance recorded.</p>{% endif %}
        </section>
        {% else %}
        <section>
            <h2>Renewal Follow-ups</h2>
            {% if open_followup %}
                <p><strong>{{ open_followup.stage }}</strong>
                    {% if open_followup.next_on %} · Next {{ open_followup.next_on|date_in }}{% endif %}</p>
                <p><a href="{{ url_for('renewal_followups', view='all', _anchor='followup-' ~ open_followup.id) }}">Open follow-up tracker</a></p>
            {% endif %}
            {% if contact_history %}
                <table><thead><tr><th>Plan expiry</th><th>Status</th><th>Next contact</th><th>Note</th></tr></thead>
                <tbody>{% for item in contact_history %}
                    <tr><td>{{ item.end_date|date_in }}</td><td>{{ item.stage }}</td>
                        <td>{{ (item.next_on|date_in) or '—' }}</td><td>{{ item.note or '—' }}</td></tr>
                {% endfor %}</tbody></table>
            {% else %}<p>No follow-up notes recorded.</p>{% endif %}
        </section>
        {% endif %}
        </html>
    """, title=student["name"], student=student, current=current, current_status=status(current),
        due=due, total_paid=sum(row["paid"] for row in rows), missing_fees=sum(row["fee"] is None for row in rows),
        attendance_summary=attendance_summary, recent=recent_attendance, payments=payments,
        plans=[(row, status(row)) for row in rows], details=details, profile_tabs=profile_tabs,
        selected_tab=selected_tab, contact_history=contact_history, open_followup=open_followup,
        latest_payment=latest_payment, latest_received=latest_received)


@app.post("/students/bulk-delete")
def bulk_delete_students():
    verify_form_token()
    back = url_for("home", _anchor="student-list")
    submitted = request.form.getlist("student_ids")
    if not submitted:
        abort(400, "Select at least one student.")
    if any(not re.fullmatch(r"[1-9][0-9]{0,18}", value) for value in submitted):
        abort(400, "Invalid student selection.")
    selected = sorted({int(value) for value in submitted})
    if selected[-1] > 2**63 - 1:
        abort(400, "Invalid student selection.")

    action = request.form.get("action")
    if action not in ("preview", "confirm"):
        abort(400, "Invalid delete action.")

    error = ""
    students = []
    work = []
    with closing(connect_db()) as db, db:
        db.execute("BEGIN IMMEDIATE" if action == "confirm" else "BEGIN")
        for member_id in selected:
            student = db.execute("""
                SELECT id, name, phone, joined_on FROM admissions WHERE id=?
                AND NOT EXISTS (SELECT 1 FROM renewals WHERE plan_id=admissions.id)
            """, (member_id,)).fetchone()
            if student is None:
                abort(409, "A selected student no longer exists. Open Students and select again.")
            plans, markers, payment_ids, attendance_count = student_deletion(db, member_id)
            students.append(dict(student))
            work.append((member_id, plans, markers, payment_ids, attendance_count))

        fingerprint = sha256(repr((students, work)).encode("utf-8")).hexdigest()
        if action == "confirm":
            previous = session.get("bulk_delete_selection", "")
            if not secrets.compare_digest(fingerprint, previous):
                abort(409, "The selection or linked records changed. Review the selection again.")
            if not session.get("owner_unlocked") and not check_owner_password(request.form.get("password", "")):
                error = "Incorrect owner password."
            else:
                for member_id, plans, markers, payment_ids, _ in work:
                    delete_student(db, member_id, plans, markers, payment_ids)
                session.pop("bulk_delete_selection", None)
                return redirect(url_for("home", deleted=len(students), _anchor="student-list"), code=303)

    session["bulk_delete_selection"] = fingerprint
    return private_page(render_crm_page(EXTRA_TOP + """
        <section>
            <h2>{{ students|length }} selected student(s)</h2>
            <p>Permanently removes {{ plan_count }} plan(s), {{ payment_count }} payment(s)
               and {{ attendance_count }} attendance entry/entries. Linked enquiries will be closed.</p>
            <table>
                <thead><tr><th>Student</th><th>Mobile</th><th>Joined</th></tr></thead>
                <tbody>{% for student in students %}
                    <tr><td>{{ student.name }}</td><td>{{ student.phone }}</td><td>{{ student.joined_on|date_in }}</td></tr>
                {% endfor %}</tbody>
            </table>
            <form method="post">
                <input type="hidden" name="token" value="{{ token }}">
                {% for student in students %}<input type="hidden" name="student_ids" value="{{ student.id }}">{% endfor %}
                {% if locked %}
                    <label>Owner password <input type="password" name="password" autocomplete="current-password" required></label>
                {% endif %}
                <button name="action" value="confirm" style="background:#9c2525">Permanently Delete Selected</button>
                <a href="{{ back }}">Cancel</a>
            </form>
        </section></html>
    """, title="Review Student Deletion", students=students, back=back, error=error,
        token=form_token(), locked=not session.get("owner_unlocked"),
        plan_count=sum(len(item[1]) for item in work),
        payment_count=sum(len(item[3]) for item in work),
        attendance_count=sum(item[4] for item in work)))


SPLIT_FIELDS = """
<div class="split-payment">
    <label>Online / UPI received (₹)
        <input name="online_amount" type="number" min="0" step="0.01"
               value="{{ split_values.get('online_amount', '') }}">
    </label>
    <label>Cash received (₹) <output class="cash-amount" aria-live="polite">—</output></label>
</div>
<script>
document.addEventListener('DOMContentLoaded', () => {
    const split = document.querySelector('.split-payment');
    if (!split) return;
    const fields = split.closest('form').elements;
    const mode = fields.payment_mode || fields.mode;
    const total = fields.received_fee || fields.amount;
    const online = fields.online_amount;
    const cash = split.querySelector('.cash-amount');
    const currency = new Intl.NumberFormat('en-IN', {style: 'currency', currency: 'INR'});
    function updateSplit() {
        const mixed = mode.value === 'Cash + Online';
        split.hidden = !mixed;
        online.disabled = !mixed;
        online.required = mixed && Number(total.value) > 0;
        online.max = total.value || '0';
        const totalPaise = Math.round(Number(total.value) * 100);
        const onlinePaise = Math.round(Number(online.value) * 100);
        cash.textContent = online.value === '' || onlinePaise > totalPaise
            ? '—' : currency.format((totalPaise - onlinePaise) / 100);
    }
    for (const field of [mode, total, online]) field.addEventListener('input', updateSplit);
    updateSplit();
});
</script>
"""


def payment_parts(form, amount, mode, paid_on):
    if mode == "Cash + Online":
        online = read_amount(form.get("online_amount", "").strip())
        if online > amount:
            raise ValueError("Online amount cannot exceed the total received.")
        return [(part, method, paid_on) for part, method in
                ((online, "UPI"), (amount - online, "Cash")) if part > 0]
    if mode not in payment_modes:
        raise ValueError("Choose a valid payment mode.")
    return [(amount, mode, paid_on)]


def add_payment_parts(db, plan_id, parts, existing_id=None):
    ids = [existing_id] if existing_id is not None else []
    for part in parts:
        payment = db.execute("""
            INSERT INTO payments (admission_id, amount, mode, paid_on) VALUES (?, ?, ?, ?)
        """, (plan_id, *part))
        ids.append(payment.lastrowid)
    if len(ids) < 2:
        return
    existing = db.execute("SELECT group_key FROM payment_receipt_groups WHERE payment_id=?",
                          (existing_id,)).fetchone()
    group_key = existing["group_key"] if existing else secrets.token_hex(8).upper()
    db.executemany("INSERT OR IGNORE INTO payment_receipt_groups VALUES (?, ?)",
                   [(payment_id, group_key) for payment_id in ids])


FOLLOWUP_STAGES = ("To Contact", "Contacted", "Will Renew", "Not Renewing")


def init_tracking():
    with closing(connect_db()) as db, db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS renewal_followups (
                plan_id INTEGER PRIMARY KEY REFERENCES admissions(id) ON DELETE CASCADE,
                stage TEXT NOT NULL,
                next_on TEXT,
                note TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS payment_receipt_groups (
                payment_id INTEGER PRIMARY KEY REFERENCES payments(id) ON DELETE CASCADE,
                group_key TEXT NOT NULL
            );
        """)


def followup_queue(db, today):
    day = today.isoformat()
    plans = db.execute("""
        SELECT a.*, COALESCE(r.member_id,a.id) AS member_id,
               f.stage, f.next_on, f.note
        FROM admissions a LEFT JOIN renewals r ON r.plan_id=a.id
        LEFT JOIN renewal_followups f ON f.plan_id=a.id
    """).fetchall()
    current = member_overview(plans, today)
    scheduled = {row["member_id"] for row in plans if row["start_date"] > day}
    frozen = frozen_plan_ids(db)
    queue = []
    for member_id, plan in current.items():
        if member_id in scheduled or plan["id"] in frozen:
            continue
        status = membership_status(
            date.fromisoformat(plan["start_date"]), date.fromisoformat(plan["end_date"]), today)
        if status not in ("Expired", "Expiring Soon"):
            continue
        item = dict(plan)
        item["status"] = status
        item["stage"] = item["stage"] or "To Contact"
        item["due"] = item["stage"] != "Not Renewing" and bool(item["next_on"] and item["next_on"] <= day)
        item["draft"] = whatsapp_reminder(plan, status, None, True)
        queue.append(item)
    return sorted(queue, key=lambda row: (not row["due"],
                  *followup_sort_key((row, row["status"])), row["name"].casefold()))


@app.route("/renewal-followups", methods=["GET", "POST"])
def renewal_followups():
    today = date.today()
    view = request.args.get("view", "open")
    if view not in ("open", "due", "all"):
        abort(400, "Choose a valid follow-up view.")
    error = ""
    with closing(connect_db()) as db, db:
        if request.method == "POST":
            verify_form_token()
            db.execute("BEGIN IMMEDIATE")
        queue = followup_queue(db, today)
        if request.method == "POST":
            plan_id = request.form.get("plan_id", type=int)
            item = next((row for row in queue if row["id"] == plan_id), None)
            if item is None:
                abort(409, "This plan is no longer in the follow-up list. Reload and try again.")
            stage = request.form.get("stage", "")
            note = request.form.get("note", "").strip()
            next_on = request.form.get("next_on", "").strip()
            try:
                if stage not in FOLLOWUP_STAGES or len(note) > 500:
                    raise ValueError("Choose a valid status and keep the note under 500 characters.")
                next_on = read_form_date(next_on).isoformat() if next_on and stage != "Not Renewing" else None
            except ValueError as exc:
                error = str(exc)
            else:
                db.execute("""
                    INSERT INTO renewal_followups(plan_id,stage,next_on,note) VALUES (?,?,?,?)
                    ON CONFLICT(plan_id) DO UPDATE SET stage=excluded.stage,
                        next_on=excluded.next_on,note=excluded.note
                """, (plan_id, stage, next_on, note))
                return redirect(url_for("renewal_followups", view=view, saved=1), code=303)

    due_count = sum(row["due"] for row in queue)
    if view == "due":
        queue = [row for row in queue if row["due"]]
    elif view == "open":
        queue = [row for row in queue if row["stage"] != "Not Renewing"]
    return private_page(render_crm_page(EXTRA_TOP + """
        <p><a href="{{ url_for('renewal_followups') }}">Open follow-ups</a> ·
           <a href="{{ url_for('renewal_followups', view='due') }}">Due today / overdue ({{ due_count }})</a> ·
           <a href="{{ url_for('renewal_followups', view='all') }}">All statuses</a></p>
        {% if saved %}<p role="status">Follow-up saved.</p>{% endif %}
        {% for row in queue %}
            <section id="followup-{{ row.id }}">
                <h2><a href="{{ url_for('student_profile', member_id=row.member_id) }}">{{ row.name }}</a></h2>
                <p>{{ row.batch }} · {{ row.end_date|expiry_timing(row.status,row.start_date) }}
                   · Last valid {{ row.end_date|date_in }}
                   {% if row.due %} · <strong>Follow-up due</strong>{% endif %}</p>
                {% if row.draft %}
                    <p><a href="{{ row.draft }}" target="_blank" rel="noopener noreferrer">Open WhatsApp Draft</a></p>
                {% endif %}
                <form method="post" action="{{ url_for('renewal_followups', view=view) }}">
                    <input type="hidden" name="token" value="{{ token }}">
                    <input type="hidden" name="plan_id" value="{{ row.id }}">
                    <label>Status <select name="stage">
                        {% for stage in stages %}<option {% if row.stage==stage %}selected{% endif %}>{{ stage }}</option>{% endfor %}
                    </select></label>
                    <label>Next follow-up <input name="next_on" value="{{ row.next_on|date_in }}" placeholder="DD/MM/YYYY"></label>
                    <label>Note <input name="note" value="{{ row.note or '' }}" maxlength="500"></label>
                    <button>Save Follow-up</button>
                </form>
            </section>
        {% else %}<section><p>No students in this view.</p></section>{% endfor %}
        </html>
    """, title="Renewal Follow-ups", queue=queue, stages=FOLLOWUP_STAGES,
        due_count=due_count, saved=request.args.get("saved")=="1" and not error,
        token=form_token(), view=view, error=error))


@app.get("/fees-reconciliation")
def fees_reconciliation():
    with closing(connect_db()) as db:
        rows = db.execute("""
            SELECT a.id, a.name, a.batch, a.start_date, a.end_date,
                   COALESCE(r.member_id,a.id) AS member_id,
                   COALESCE(p.paid,0) AS paid
            FROM admissions a LEFT JOIN renewals r ON r.plan_id=a.id
            LEFT JOIN plan_fees f ON f.admission_id=a.id
            LEFT JOIN (SELECT admission_id,SUM(amount) AS paid FROM payments GROUP BY admission_id) p
                ON p.admission_id=a.id
            WHERE f.admission_id IS NULL
            ORDER BY COALESCE(p.paid,0) > 0 DESC, a.end_date DESC, a.name COLLATE NOCASE
        """).fetchall()
    return render_crm_page(EXTRA_TOP + """
        <section>
            <p>{{ rows|length }} plan(s) without a verified total fee. Amount received is shown from saved payments.</p>
            <table>
                <thead><tr><th>Student</th><th>Batch</th><th>Plan dates</th><th>Received</th><th>Action</th></tr></thead>
                <tbody>{% for row in rows %}
                    <tr><td><a href="{{ url_for('student_profile', member_id=row.member_id) }}">{{ row.name }}</a></td>
                        <td>{{ row.batch }}</td><td>{{ row.start_date|date_in }} to {{ row.end_date|date_in }}</td>
                        <td>₹{{ row.paid|money }}</td><td><a href="{{ url_for('fees', member_id=row.id) }}">Set Plan Fee</a></td></tr>
                {% else %}<tr><td colspan="5">All plans have a total fee.</td></tr>{% endfor %}</tbody>
            </table>
        </section></html>
    """, title="Fees Reconciliation", rows=rows)


OFFICIAL_BATCHES = (
    "7:00–8:00 AM",
    "10:00–11:00 AM",
    "5:30–6:30 PM",
    "7:00–8:00 PM",
)
BATCH_ALIASES = (
    r"(?:morning)?(?:6(?::00)?|7(?::00|:30)?)am|(?:6(?::00)?(?:am)?-7(?::00)?am|7(?::00)?(?:am)?-8(?::00)?am)",
    r"10(?::00)?am|10(?::00)?(?:am)?-11(?::00)?am",
    r"5:30pm|5:30(?:pm)?-6:30pm",
    r"7(?::00)?pm|7(?::00)?(?:pm)?-8(?::00)?pm",
)


def canonical_batch(name):
    label = name.strip()
    normalized = re.sub(r"\s+", "", label.casefold()).replace("–", "-").replace("—", "-")
    normalized = normalized.replace("to", "-").replace(".", ":")
    for batch, aliases in zip(OFFICIAL_BATCHES, BATCH_ALIASES):
        if re.fullmatch(aliases, normalized):
            return batch
    return label


def merge_official_batches():
    with closing(connect_db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        names = db.execute("""
            SELECT name FROM batches UNION SELECT batch FROM admissions
            UNION SELECT batch FROM attendance UNION SELECT batch FROM enquiries
        """).fetchall()
        aliases = [(row[0], canonical_batch(row[0])) for row in names
                   if row[0] not in OFFICIAL_BATCHES and canonical_batch(row[0]) in OFFICIAL_BATCHES]
        # When both have settings, prefer the canonical or full-time label.
        for alias, target in sorted(aliases, key=lambda item: (-len(item[0]), item[0].casefold(), item[0])):
            db.execute("""
                INSERT OR IGNORE INTO batches (name, days, start_time, end_time, instructor, capacity)
                SELECT ?, days,start_time,end_time,instructor,capacity FROM batches WHERE name=?
            """, (target, alias))
            db.execute("UPDATE admissions SET batch=? WHERE batch=?", (target, alias))
            db.execute("UPDATE enquiries SET batch=? WHERE batch=?", (target, alias))
            db.execute("""
                INSERT INTO attendance (class_date,batch,member_id,present)
                SELECT class_date,?,member_id,present FROM attendance WHERE batch=?
                ON CONFLICT(class_date,batch,member_id) DO UPDATE
                SET present=MAX(attendance.present,excluded.present)
            """, (target, alias))
            db.execute("DELETE FROM attendance WHERE batch=?", (alias,))
            db.execute("DELETE FROM batches WHERE name=?", (alias,))


@app.get("/batch-performance")
def batch_performance():
    today = date.today()
    month = request.args.get("month", today.strftime("%Y-%m"))
    start, end = report_month(month)
    chosen = canonical_batch(request.args.get("batch", ""))
    with closing(connect_db()) as db, db:
        db.execute("BEGIN")
        names = batch_names()
        if chosen and chosen not in names:
            abort(404)
        active_plans = db.execute("""
            SELECT a.*, COALESCE(r.member_id,a.id) AS member_id
            FROM admissions a LEFT JOIN renewals r ON r.plan_id=a.id
            WHERE a.start_date<=? AND a.end_date>=?
              AND NOT EXISTS (SELECT 1 FROM plan_freezes f
                              WHERE f.admission_id=a.id AND f.resumed_on IS NULL)
            ORDER BY a.name COLLATE NOCASE, a.id
        """, (today.isoformat(), today.isoformat())).fetchall()
        roster = {name: [] for name in names}
        unmatched = []
        for plan in member_overview(active_plans, today).values():
            if plan["batch"] in roster:
                roster[plan["batch"]].append(plan)
            else:
                unmatched.append(plan)
        settings = {row["name"]: row for row in db.execute("SELECT * FROM batches")}
        marks = {row["batch"]: row for row in db.execute("""
            SELECT batch, SUM(present) AS present, COUNT(*) AS recorded,
                   COUNT(DISTINCT class_date) AS classes
            FROM attendance WHERE class_date>=? AND class_date<? GROUP BY batch
        """, (start, end))}
    rows = []
    for name in names:
        config = settings.get(name)
        mark = marks.get(name)
        capacity = config["capacity"] if config else None
        active = len(roster[name])
        rows.append({
            "name": name, "active": active, "capacity": capacity,
            "seats": max(0, capacity - active) if capacity is not None else None,
            "over": max(0, active - capacity) if capacity is not None else 0,
            "present": mark["present"] if mark else 0, "recorded": mark["recorded"] if mark else 0,
            "classes": mark["classes"] if mark else 0,
            "rate": 100 * mark["present"] / mark["recorded"] if mark else None,
        })
    return render_crm_page(EXTRA_TOP + """
        <p><a href="{{ url_for('batches') }}">Batch settings</a></p>
        <section>
            <form method="get">
                <label>Attendance month <input name="month" type="month" value="{{ month }}" required></label>
                <button>Show Month</button>
            </form>
            <p>Active students and seats reflect today. Attendance rate uses present marks divided by all recorded marks in the selected month.</p>
            <table>
                <thead><tr><th>Batch</th><th>Active today</th><th>Capacity</th><th>Seats available</th>
                    <th>Recorded class days</th><th>Attendance rate</th></tr></thead>
                <tbody>{% for row in rows %}
                    <tr><th scope="row">{{ row.name }}</th>
                        <td><a href="{{ url_for('batch_performance', month=month, batch=row.name, _anchor='batch-roster') }}">{{ row.active }}</a></td>
                        <td>{% if row.capacity is none %}<a href="{{ url_for('batches', edit=row.name) }}">Set capacity</a>{% else %}{{ row.capacity }}{% endif %}</td>
                        <td>{{ row.seats if row.seats is not none else '—' }}
                            {% if row.over %} · Over by {{ row.over }}{% endif %}</td>
                        <td>{{ row.classes }}</td>
                        <td>{% if row.rate is none %}No attendance recorded
                            {% else %}{{ '%.1f'|format(row.rate) }}% · {{ row.present }}/{{ row.recorded }} present{% endif %}</td>
                    </tr>
                {% else %}<tr><td colspan="6">No batches yet.</td></tr>{% endfor %}</tbody>
            </table>
        </section>
        {% if unmatched %}
        <section>
            <h2>Active students with an older batch label</h2>
            {% for plan in unmatched %}
                <p><a href="{{ url_for('edit_record', kind='plan', item_id=plan.id) }}">{{ plan.name }}</a> · {{ plan.batch }} · Assign batch</p>
            {% endfor %}
        </section>
        {% endif %}
        {% if chosen %}
        <section id="batch-roster">
            <h2>{{ chosen }} · Active students today</h2>
            <table><thead><tr><th>Student</th><th>WhatsApp</th><th>Last valid date</th></tr></thead>
                <tbody>{% for student in students %}
                    <tr><td><a href="{{ url_for('student_profile', member_id=student.member_id) }}">{{ student.name }}</a></td>
                        <td>{{ student.phone }}</td><td>{{ student.end_date|date_in }}</td></tr>
                {% else %}<tr><td colspan="3">No active students in this batch today.</td></tr>{% endfor %}</tbody>
            </table>
        </section>
        {% endif %}
        </html>
    """, title="Batch Performance", rows=rows, chosen=chosen, students=roster.get(chosen, []), month=month, unmatched=unmatched)


def comparison_periods(month, today):
    first, end = (date.fromisoformat(value) for value in report_month(month))
    if first > today or first == date.min:
        abort(400, "Choose this month or a past month with a previous month.")
    previous = (first - timedelta(days=1)).replace(day=1)
    if first.year == today.year and first.month == today.month:
        matched_days = min(today.day, (first - previous).days)
        return ((first, first + timedelta(days=matched_days)),
                (previous, previous + timedelta(days=matched_days)))
    return (first, end), (previous, first)


def comparison_figures(db, first, end):
    return db.execute("""
        WITH payments_in_period AS (
            SELECT amount, mode FROM payments WHERE paid_on>=:first AND paid_on<:end
        ), renewals_in_period AS (
            SELECT r.member_id FROM renewals r JOIN admissions a ON a.id=r.plan_id
            LEFT JOIN renewal_reporting e ON e.plan_id=r.plan_id
            WHERE COALESCE(e.recorded_on,a.start_date)>=:first
              AND COALESCE(e.recorded_on,a.start_date)<:end
        )
        SELECT
            COALESCE(SUM(amount),0) AS received,
            COALESCE(SUM(CASE WHEN mode='Cash' THEN amount ELSE 0 END),0) AS cash,
            COALESCE(SUM(CASE WHEN mode IN ('UPI','Card','Bank transfer') THEN amount ELSE 0 END),0) AS online,
            COALESCE(SUM(CASE WHEN mode NOT IN ('Cash','UPI','Card','Bank transfer') THEN amount ELSE 0 END),0) AS other,
            (SELECT COUNT(*) FROM admissions a WHERE a.joined_on>=:first AND a.joined_on<:end
                AND NOT EXISTS (SELECT 1 FROM renewals r WHERE r.plan_id=a.id)) AS new_students,
            (SELECT COUNT(DISTINCT member_id) FROM renewals_in_period) AS renewed_students,
            (SELECT COUNT(*) FROM renewals_in_period) AS renewal_plans
        FROM payments_in_period
    """, {"first": first.isoformat(), "end": end.isoformat()}).fetchone()


def renewal_rate_cohort(db, month, today):
    first, end = report_month(month)
    day = today.isoformat()
    expiries = db.execute("""
        WITH plans AS (
            SELECT a.id, a.start_date, a.end_date, a.batch,
                   COALESCE(r.member_id,a.id) AS root_id,
                   CASE WHEN r.plan_id IS NOT NULL THEN COALESCE(e.recorded_on,a.start_date) END AS renewed_on
            FROM admissions a LEFT JOIN renewals r ON r.plan_id=a.id
            LEFT JOIN renewal_reporting e ON e.plan_id=a.id
        ), expiring AS (
            SELECT p.*, ROW_NUMBER() OVER (
                PARTITION BY p.root_id ORDER BY p.end_date DESC,p.start_date DESC,p.id DESC
            ) AS expiry_rank
            FROM plans p
            WHERE p.end_date>=:first AND p.end_date<:end AND p.end_date<:day
              AND NOT EXISTS (
                SELECT 1 FROM plan_freezes f WHERE f.admission_id=p.id
                AND f.started_on<=p.end_date AND (f.resumed_on IS NULL OR f.resumed_on>p.end_date)
              )
        )
        SELECT e.*, a.name,
               (SELECT MIN(n.renewed_on) FROM plans n WHERE n.root_id=e.root_id
                AND (n.start_date>e.start_date OR (n.start_date=e.start_date AND n.id>e.id))
                AND n.end_date>e.end_date AND n.renewed_on<=:day) AS next_renewed_on
        FROM expiring e JOIN admissions a ON a.id=e.root_id
        WHERE e.expiry_rank=1
        ORDER BY e.end_date DESC, a.name COLLATE NOCASE, e.root_id
    """, {"first": first, "end": end, "day": day}).fetchall()
    groups = {"Renewed within 30 days": [], "Awaiting renewal": [], "No renewal within 30 days": []}
    for row in expiries:
        deadline = date.fromisoformat(row["end_date"]) + timedelta(days=30)
        if row["next_renewed_on"] and row["next_renewed_on"] <= deadline.isoformat():
            group = "Renewed within 30 days"
        elif today <= deadline:
            group = "Awaiting renewal"
        else:
            group = "No renewal within 30 days"
        groups[group].append({**dict(row), "deadline": deadline.isoformat()})
    return groups


@app.get("/owner-dashboard/trends")
def owner_trends():
    if not session.get("owner_unlocked"):
        return redirect(url_for("owner_dashboard"))
    today = date.today()
    month = request.args.get("month", today.strftime("%Y-%m"))
    periods = comparison_periods(month, today)
    with closing(connect_db()) as db, db:
        db.execute("BEGIN")
        current, previous = (comparison_figures(db, start, end) for start, end in periods)
        cohort = renewal_rate_cohort(db, month, today)
    measures = (
        ("Total received", "received", True), ("Cash", "cash", True), ("Online", "online", True),
        ("Other modes", "other", True), ("New admissions", "new_students", False),
        ("Students who renewed", "renewed_students", False), ("Renewal plans", "renewal_plans", False),
    )
    cells = [
        (label, current[key], previous[key], current[key] - previous[key], money)
        for label, key, money in measures if key != "other" or current[key] or previous[key]
    ]
    labels = [f"{display_date(first)} to {display_date(end - timedelta(days=1))}" for first, end in periods]
    total = sum(map(len, cohort.values()))
    rate = 100 * len(cohort["Renewed within 30 days"]) / total if total else None
    first, _ = periods[0]
    return private_page(render_crm_page(EXTRA_TOP + """
        <p><a href="{{ url_for('owner_dashboard', month=month) }}">Back to Owner Dashboard</a></p>
        <form method="get">
            <label>Month <input type="month" name="month" value="{{ month }}" min="0001-02" max="{{ latest_month }}" required></label>
            <button>Show Month</button>
        </form>
        <section>
            <h2>Monthly Comparison</h2>
            <table>
                <thead><tr><th>Metric</th><th>{{ period_labels[0] }}</th><th>{{ period_labels[1] }}</th><th>Change</th></tr></thead>
                <tbody>{% for label, current, previous, change, money in cells %}
                    <tr><th scope="row">{{ label }}</th>
                        <td>{{ '₹' ~ (current|money) if money else current }}</td>
                        <td>{{ '₹' ~ (previous|money) if money else previous }}</td>
                        <td>{{ '+' if change > 0 else ('−' if change < 0 else '') }}{{ '₹' ~ (change|abs|money) if money else change|abs }}</td>
                    </tr>
                {% endfor %}</tbody>
            </table>
            <p>Current month comparisons use the same number of days in both periods.
               Completed months use both full months. Online includes UPI, card and bank transfer.</p>
        </section>
        <section>
            <h2>30-day Renewal Rate · {{ month_label }}</h2>
            <p>{% if rate is none %}No students had a plan expire in this month.
               {% else %}<strong>{{ '%.1f'|format(rate) }}%</strong> · {{ cohort['Renewed within 30 days']|length }} of {{ total }} students renewed on time.{% endif %}
               {% if cohort['Awaiting renewal'] %} · Provisional{% endif %}</p>
            <p>Each student counts once, using their latest qualifying expiry in this month.
               A next plan recorded early or within 30 days of expiry counts. Older renewals without a saved date use their plan start date.</p>
            {% for heading, rows in cohort.items() %}
                <details>
                    <summary>{{ heading }} ({{ rows|length }})</summary>
                    <table><thead><tr><th>Student</th><th>Batch</th><th>Expired</th><th>30-day deadline</th><th>Next renewal recorded</th></tr></thead>
                    <tbody>{% for row in rows %}
                        <tr><td><a href="{{ url_for('student_profile', member_id=row.root_id) }}">{{ row.name }}</a></td>
                            <td>{{ row.batch }}</td><td>{{ row.end_date|date_in }}</td>
                            <td>{{ row.deadline|date_in }}</td><td>{{ (row.next_renewed_on|date_in) or '—' }}</td></tr>
                    {% else %}<tr><td colspan="5">No students in this group.</td></tr>{% endfor %}</tbody></table>
                </details>
            {% endfor %}
        </section></html>
    """, title="Owner Trends", month=month, latest_month=today.strftime("%Y-%m"),
        month_label=first.strftime("%B %Y"), period_labels=labels, cells=cells, cohort=cohort,
        total=total, rate=rate))


if __name__ == "__main__":
    init_db()
    init_renewals()
    init_attendance()
    init_enquiries()
    init_batches()
    init_upgrade()
    init_renewal_reporting()
    init_tracking()
    merge_official_batches()
    migrate_unspecified_payments()
    app.run(host="127.0.0.1", port=5000)
