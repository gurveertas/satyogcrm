from contextlib import closing
from datetime import date
from datetime import timedelta
from flask import abort
from flask import request
import re

from satyogcrm.core.application import app
from satyogcrm.db.database import connect_db
from satyogcrm.core.layout import render_crm_page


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

    return render_crm_page("payments/index.html", rows=rows, month=month, total=sum(row["amount"] for row in rows))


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
    return render_crm_page("payments/receipt.html", title="Payment Receipt", payment=payment, entries=entries,
        receipt_number=receipt_number, receipt_total=sum(entry["amount"] for entry in entries))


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
    return render_crm_page("payments/reconciliation.html", title="Fees Reconciliation", rows=rows)
