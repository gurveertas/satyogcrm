from contextlib import closing
from datetime import date
from flask import abort
from flask import redirect
from flask import request
from flask import url_for
import re

from satyogcrm.core.application import app
from satyogcrm.services.batch_catalog import OFFICIAL_BATCHES, batch_names, canonical_batch
from satyogcrm.db.database import connect_db
from satyogcrm.core.layout import render_crm_page
from satyogcrm.routes.memberships import member_overview
from satyogcrm.routes.reports import report_month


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

    return render_crm_page("batches/list.html", rows=rows, form=form, edit=edit, error=error, saved=request.args.get("saved") == "1",
        batch_choices=OFFICIAL_BATCHES)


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
    return render_crm_page("batches/performance.html", title="Batch Performance", rows=rows, chosen=chosen, students=roster.get(chosen, []), month=month, unmatched=unmatched)
