from contextlib import closing
from datetime import date
from flask import abort
from flask import redirect
from flask import request
from flask import url_for
from urllib.parse import quote
import re

from satyogcrm.core.application import app
from satyogcrm.core.common import form_token, format_money, membership_status, private_page, read_form_date, verify_form_token
from satyogcrm.db.database import connect_db
from satyogcrm.core.layout import render_crm_page
from satyogcrm.routes.memberships import frozen_plan_ids, member_overview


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

    return render_crm_page("dashboard/overview.html", counts=counts, pending_total=pending_total, followups=visible_followups,
        due_enquiries=due_enquiries, renewal_due=renewal_due, followup_tabs=followup_tabs,
        selected_tab=selected_tab, due_by_plan=due_by_plan)


FOLLOWUP_STAGES = ("To Contact", "Contacted", "Will Renew", "Not Renewing")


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
    return private_page(render_crm_page("dashboard/renewal_followups.html", title="Renewal Follow-ups", queue=queue, stages=FOLLOWUP_STAGES,
        due_count=due_count, saved=request.args.get("saved")=="1" and not error,
        token=form_token(), view=view, error=error))
