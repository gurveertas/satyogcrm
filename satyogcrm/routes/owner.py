from contextlib import closing
from datetime import date
from datetime import timedelta
from flask import abort
from flask import redirect
from flask import request
from flask import session
from flask import url_for

from satyogcrm.core.application import app
from satyogcrm.core.common import display_date, form_token, membership_status, private_page, verify_form_token
from satyogcrm.db.database import connect_db
from satyogcrm.core.layout import render_crm_page
from satyogcrm.routes.auth import check_owner_password
from satyogcrm.routes.memberships import frozen_plan_ids, member_overview
from satyogcrm.routes.reports import report_month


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
    return private_page(render_crm_page("owner/students.html", title=title, month=month, month_label=date.fromisoformat(month + "-01").strftime("%B %Y"),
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
        return private_page(render_crm_page("owner/unlock.html", title="Owner Dashboard", error=error, token=form_token()))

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
    return private_page(render_crm_page("owner/dashboard.html", title="Owner Dashboard", stats=stats, month=today.strftime("%B %Y"),
        monthly=monthly, year=year, current_year=today.year, token=form_token(),
        selected_month=selected_month, latest_month=today.strftime("%Y-%m"),
        selected_month_label=date.fromisoformat(selected_month + "-01").strftime("%B %Y"),
        report_labels=OWNER_STUDENT_REPORTS, group_counts={key: len(rows) for key, rows in groups.items()}))


@app.post("/owner-dashboard/lock")
def owner_logout():
    verify_form_token()
    session.pop("owner_unlocked", None)
    return redirect(url_for("owner_dashboard"), code=303)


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
    return private_page(render_crm_page("owner/trends.html", title="Owner Trends", month=month, latest_month=today.strftime("%Y-%m"),
        month_label=first.strftime("%B %Y"), period_labels=labels, cells=cells, cohort=cohort,
        total=total, rate=rate))
