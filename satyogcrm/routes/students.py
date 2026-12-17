from contextlib import closing
from datetime import date
from flask import abort
from flask import jsonify
from flask import redirect
from flask import request
from flask import url_for
import re

from satyogcrm.core.application import app
from satyogcrm.core.common import form_token, membership_status, payment_form_modes, read_amount, read_form_date
from satyogcrm.db.database import connect_db
from satyogcrm.core.layout import render_crm_page
from satyogcrm.services.batch_catalog import OFFICIAL_BATCHES, batch_names, canonical_batch
from satyogcrm.routes.dashboard import followup_queue
from satyogcrm.routes.memberships import assign_plan, frozen_plan_ids, member_overview, plan_dates, plan_details, plan_presets
from satyogcrm.services.billing import add_payment_parts, payment_parts, read_admission_fees, save_admission_fees
from satyogcrm.routes.student_import import import_phone, student_name_key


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
        "students/directory.html", members=members, today=today.isoformat(), form=form, enquiry_id=enquiry_id, batch_options=batch_options,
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
        "students/fees.html", member=member, fee=fee, paid=paid, payments=payments,
        modes=payment_form_modes, error=error, message=message,
        payment_date=payment_date, today=today.isoformat(),
        split_values=request.form if request.form.get("action") == "payment" else {},
    )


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
    return render_crm_page("students/profile.html", title=student["name"], student=student, current=current, current_status=status(current),
        due=due, total_paid=sum(row["paid"] for row in rows), missing_fees=sum(row["fee"] is None for row in rows),
        attendance_summary=attendance_summary, recent=recent_attendance, payments=payments,
        plans=[(row, status(row)) for row in rows], details=details, profile_tabs=profile_tabs,
        selected_tab=selected_tab, contact_history=contact_history, open_followup=open_followup,
        latest_payment=latest_payment, latest_received=latest_received)
