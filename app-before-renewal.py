import re
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from flask import Flask, abort, redirect, render_template_string, request, url_for


app = Flask(__name__)
database = Path(__file__).resolve().with_name("studio.db")
payment_modes = ("Cash", "UPI", "Card", "Bank transfer")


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


def read_amount(value):
    value = value.strip()
    if not re.fullmatch(r"[0-9]{1,7}(?:\.[0-9]{1,2})?", value):
        raise ValueError("Enter an amount in rupees with up to two decimal places.")
    amount = int(Decimal(value) * 100)
    if amount > 100_000_000:
        raise ValueError("Enter an amount of ₹10,00,000 or less.")
    return amount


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
        .Expiring { color: #805300; }
    </style>
</head>
<body>
    <h1>SATYOG CRM</h1>
    {% if error %}<p class="error" role="alert">{{ error }}</p>{% endif %}
    {% if message %}<p role="status">{{ message }}</p>{% endif %}

    {% if member is defined %}
        <p><a href="{{ url_for('home') }}">Back to Members</a></p>
        <h2>Fees &amp; Payments</h2>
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
                <h3>Record a Payment</h3>
                <form method="post">
                    <label>Amount received (₹)
                        <input name="amount" type="number" min="0.01" step="0.01"
                               max="{{ '%.2f'|format((fee - paid) / 100) }}" required>
                    </label>
                    <label>Payment mode
                        <select name="mode">
                            {% for mode in modes %}
                                <option>{{ mode }}</option>
                            {% endfor %}
                        </select>
                    </label>
                    <button name="action" value="payment">Save Payment</button>
                </form>
            </section>
        {% endif %}

        <section>
            <h3>Payment History</h3>
            {% if payments %}
                <table>
                    <thead><tr><th>Date</th><th>Mode</th><th>Amount</th></tr></thead>
                    <tbody>
                    {% for payment in payments %}
                        <tr>
                            <td>{{ payment.paid_on }}</td>
                            <td>{{ payment.mode }}</td>
                            <td>₹{{ payment.amount|money }}</td>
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
            <h2>New Admission</h2>
            <form method="post">
                <label>Member name
                    <input name="name" maxlength="100" required
                           value="{{ form.get('name', '') }}">
                </label>
                <label>WhatsApp number
                    <input type="tel" name="phone" maxlength="25" required
                           value="{{ form.get('phone', '') }}">
                </label>
                <label>Batch
                    <input name="batch" placeholder="Morning 7 AM" maxlength="80" required
                           value="{{ form.get('batch', '') }}">
                </label>
                <label>Plan start date
                    <input type="date" name="start_date" required
                           value="{{ form.get('start_date', today) }}">
                </label>
                <label>Last valid date
                    <input type="date" name="end_date" required
                           value="{{ form.get('end_date', '') }}">
                </label>
                <button type="submit">Save Admission</button>
            </form>
        </section>

        <section>
            <h2>Members</h2>
            {% if members %}
                <table>
                    <thead>
                        <tr><th>Name</th><th>WhatsApp</th><th>Batch</th><th>Joined</th>
                            <th>Last valid date</th><th>Status</th><th>Fees</th></tr>
                    </thead>
                    <tbody>
                    {% for entry in members %}
                        <tr>
                            <td>{{ entry.name }}</td>
                            <td>{{ entry.phone }}</td>
                            <td>{{ entry.batch }}</td>
                            <td>{{ entry.joined_on }}</td>
                            <td>{{ entry.end_date }}</td>
                            <td class="{{ entry.status.split()[0] }}">{{ entry.status }}</td>
                            <td><a href="{{ url_for('fees', member_id=entry.id) }}">
                                Fees &amp; Payments
                            </a></td>
                        </tr>
                    {% endfor %}
                    </tbody>
                </table>
            {% else %}
                <p>Admissions will appear here after you save them.</p>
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

    with closing(connect_db()) as db, db:
        if request.method == "POST":
            name = form.get("name", "").strip()
            phone = form.get("phone", "").strip()
            batch = form.get("batch", "").strip()

            try:
                start = date.fromisoformat(form.get("start_date", ""))
                end = date.fromisoformat(form.get("end_date", ""))
                if end < start:
                    error = "Last valid date must be on or after the plan start date."
            except ValueError:
                error = "Enter a valid start date and last valid date."

            if not (1 <= len(name) <= 100 and 1 <= len(batch) <= 80):
                error = "Enter a member name and batch."
            elif not (7 <= sum(char.isdecimal() for char in phone) <= 15 and len(phone) <= 25):
                error = "Enter a valid WhatsApp number."

            if not error:
                db.execute("""
                    INSERT INTO admissions (name, phone, batch, joined_on, start_date, end_date)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, (name, phone, batch, today.isoformat(), start.isoformat(), end.isoformat()))
                return redirect(url_for("home", saved=1), code=303)

        members = []
        for row in db.execute("SELECT * FROM admissions ORDER BY id DESC"):
            entry = dict(row)
            entry["status"] = membership_status(
                date.fromisoformat(row["start_date"]),
                date.fromisoformat(row["end_date"]),
                today,
            )
            members.append(entry)

    message = "Admission saved." if request.args.get("saved") == "1" and not error else ""
    return render_template_string(
        PAGE, members=members, today=today.isoformat(), form=form,
        error=error, message=message,
    )


@app.route("/members/<int:member_id>/fees", methods=["GET", "POST"])
def fees(member_id):
    error = ""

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
                    if fee is None:
                        raise ValueError("Save the plan fee first.")
                    if not 0 < amount <= fee - paid:
                        raise ValueError("Payment must be greater than zero and within the pending balance.")
                    if mode not in payment_modes:
                        raise ValueError("Select a valid payment mode.")
                    db.execute("""
                        INSERT INTO payments (admission_id, amount, mode, paid_on)
                        VALUES (?, ?, ?, ?)
                    """, (member_id, amount, mode, date.today().isoformat()))

                else:
                    raise ValueError("Choose a valid action.")

            except ValueError as exc:
                error = str(exc)
            else:
                return redirect(url_for("fees", member_id=member_id, saved=action), code=303)

    messages = {"fee": "Plan fee saved.", "payment": "Payment saved."}
    message = messages.get(request.args.get("saved"), "") if not error else ""
    return render_template_string(
        PAGE, member=member, fee=fee, paid=paid, payments=payments,
        modes=payment_modes, error=error, message=message,
    )


@app.get("/dashboard")
def dashboard():
    today = date.today()

    with closing(connect_db()) as db:
        rows = db.execute("""
            SELECT a.*, f.amount AS fee, COALESCE(p.paid, 0) AS paid
            FROM admissions AS a
            LEFT JOIN plan_fees AS f ON f.admission_id = a.id
            LEFT JOIN (
                SELECT admission_id, SUM(amount) AS paid
                FROM payments
                GROUP BY admission_id
            ) AS p ON p.admission_id = a.id
            ORDER BY a.end_date, a.name
        """).fetchall()

    counts = {
        "Aaj ke admissions": 0,
        "Active members": 0,
        "Expiring soon": 0,
        "Expired": 0,
    }
    pending_total = 0
    followups = []

    for row in rows:
        status = membership_status(
            date.fromisoformat(row["start_date"]),
            date.fromisoformat(row["end_date"]),
            today,
        )
        balance = max(0, row["fee"] - row["paid"]) if row["fee"] is not None else None

        if row["joined_on"] == today.isoformat():
            counts["Aaj ke admissions"] += 1
        if status in ("Active", "Expiring Soon"):
            counts["Active members"] += 1
        if status == "Expiring Soon":
            counts["Expiring soon"] += 1
        if status == "Expired":
            counts["Expired"] += 1

        pending_total += balance or 0

        if status in ("Expiring Soon", "Expired") or balance:
            followups.append((row, status, balance))

    return render_template_string("""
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
            section { margin-top: 20px; overflow-x: auto; }
            table { width: 100%; border-collapse: collapse; text-align: left; }
            th, td { padding: 10px; border-bottom: 1px solid #e1e8e2; }
            a { color: #245d46; }
        </style>

        <h1>SATYOG CRM Dashboard</h1>
        <p><a href="{{ url_for('home') }}">Members &amp; New Admission</a></p>

        <div class="cards">
            {% for label, count in counts.items() %}
                <article>{{ label }}<strong>{{ count }}</strong></article>
            {% endfor %}
            <article>Pending fees<strong>₹{{ pending_total|money }}</strong></article>
        </div>

        <section>
            <h2>Follow-ups</h2>
            {% if followups %}
                <table>
                    <thead>
                        <tr><th>Member</th><th>Last valid date</th>
                            <th>Status</th><th>Pending fees</th></tr>
                    </thead>
                    <tbody>
                        {% for row, status, balance in followups %}
                            <tr>
                                <td><a href="{{ url_for('fees', member_id=row.id) }}">
                                    {{ row.name }}
                                </a></td>
                                <td>{{ row.end_date }}</td>
                                <td>{{ status }}</td>
                                <td>
                                    {% if balance is none %}Fee not set
                                    {% else %}₹{{ balance|money }}{% endif %}
                                </td>
                            </tr>
                        {% endfor %}
                    </tbody>
                </table>
            {% else %}
                <p>No expiry or payment follow-ups right now.</p>
            {% endif %}
        </section>
        </html>
    """, counts=counts, pending_total=pending_total, followups=followups)

if __name__ == "__main__":
    init_db()
    app.run(host="127.0.0.1", port=5000)