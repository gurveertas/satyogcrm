from contextlib import closing
from datetime import date
from flask import abort
from flask import redirect
from flask import request
from flask import url_for

from satyogcrm.core.application import app
from satyogcrm.core.common import read_form_date
from satyogcrm.db.database import connect_db
from satyogcrm.core.layout import render_crm_page
from satyogcrm.services.batch_catalog import batch_names, canonical_batch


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
    return render_crm_page("attendance/roster.html", roster=roster, batches=batches, batch=batch, day=day, today=today.isoformat(),
        present_count=present_count, absent_count=absent_count,
        saved=request.args.get("saved") == "1")
