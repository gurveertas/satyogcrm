from contextlib import closing
from datetime import date
from datetime import timedelta
from decimal import Decimal
from flask import abort
from flask import redirect
from flask import request
from flask import url_for
import sqlite3

from satyogcrm.core.application import app
from satyogcrm.core.common import display_date, membership_status, payment_form_modes, read_amount, read_form_date
from satyogcrm.db.database import connect_db
from satyogcrm.core.layout import render_crm_page
from satyogcrm.services.batch_catalog import OFFICIAL_BATCHES, canonical_batch
from satyogcrm.services.billing import read_admission_fees, save_admission_fees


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

    return render_crm_page("memberships/renew.html", member=member, history=history, earliest=earliest.isoformat(),
        form=form, error=error, saved=request.args.get("saved") == "1", presets=presets,
        details=details, freeze_rows=freeze_rows, today=today.isoformat(), modes=payment_form_modes,
        batch_choices=OFFICIAL_BATCHES, renewal_batch=renewal_batch,
        has_upcoming=any(plan["start_date"] > today.isoformat() for plan in plans))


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

    return render_crm_page("memberships/plans.html", title="Membership Plans", presets=presets, form=form, error=error)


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
