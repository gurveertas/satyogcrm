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
from satyogcrm.services.batch_catalog import canonical_batch


ENQUIRY_STAGES = ("New", "Contacted", "Trial Booked", "Closed")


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
    return render_crm_page("enquiries/index.html", rows=rows, editing=editing, form=form, stages=ENQUIRY_STAGES, today=today,
        error=error, saved=request.args.get("saved") == "1" and not error)
