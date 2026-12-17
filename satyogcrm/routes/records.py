from contextlib import closing
from datetime import date
from decimal import Decimal
from flask import abort
from flask import redirect
from flask import request
from flask import session
from flask import url_for
from hashlib import sha256
import re
import secrets

from satyogcrm.core.application import app
from satyogcrm.core.common import (
    display_date, form_token, format_money, payment_form_modes, private_page, read_amount,
    read_form_date, verify_form_token,
)
from satyogcrm.db.database import connect_db
from satyogcrm.core.layout import render_crm_page
from satyogcrm.routes.auth import check_owner_password
from satyogcrm.services.batch_catalog import OFFICIAL_BATCHES, canonical_batch
from satyogcrm.routes.memberships import frozen_plan_ids
from satyogcrm.services.billing import add_payment_parts, payment_parts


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

    return render_crm_page("records/edit.html", title=f"Edit {kind.title()}", fields=fields,
                                  values=values, back=back, today=today.isoformat(),
                                  modes=payment_form_modes, error=error, split_values=request.form,
                                  batch_choices=OFFICIAL_BATCHES)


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

    return private_page(render_crm_page("records/delete.html", title=f"Delete {kind.title()} Entry", label=label, impact=impact, back=back,
        token=form_token(), error=error, locked=not session.get("owner_unlocked")))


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
    return private_page(render_crm_page("records/bulk_delete.html", title="Review Student Deletion", students=students, back=back, error=error,
        token=form_token(), locked=not session.get("owner_unlocked"),
        plan_count=sum(len(item[1]) for item in work),
        payment_count=sum(len(item[3]) for item in work),
        attendance_count=sum(item[4] for item in work)))
