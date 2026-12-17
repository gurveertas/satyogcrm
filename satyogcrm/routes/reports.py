from contextlib import closing
from datetime import date
from datetime import datetime
from datetime import timedelta
from decimal import Decimal
from flask import Response
from flask import abort
from flask import request
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import csv
import re
import sqlite3

from satyogcrm.core.application import app
from satyogcrm.db.database import connect_db
from satyogcrm.core.layout import render_crm_page


def report_month(month):
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}", month):
        abort(400, "Choose a valid month.")
    try:
        start = date.fromisoformat(month + "-01")
        end = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
    except (ValueError, OverflowError):
        abort(400, "Choose a valid month.")
    return start.isoformat(), end.isoformat()


@app.get("/reports")
def reports():
    month = request.args.get("month", date.today().strftime("%Y-%m"))
    start, end = report_month(month)
    with closing(connect_db()) as db:
        totals = db.execute("""
            SELECT
              (SELECT COALESCE(SUM(amount), 0) FROM payments WHERE paid_on>=? AND paid_on<?) AS collections,
              (SELECT COUNT(*) FROM attendance WHERE present=1 AND class_date>=? AND class_date<?) AS attended,
              (SELECT COUNT(*) FROM enquiries WHERE created_on>=? AND created_on<?) AS enquiries,
              (SELECT COUNT(*) FROM enquiries e JOIN admissions a ON a.id=e.admission_id
                WHERE a.joined_on>=? AND a.joined_on<?) AS joined,
              (SELECT COALESCE(SUM(f.amount-COALESCE(p.paid,0)),0) FROM plan_fees f
               LEFT JOIN (SELECT admission_id,SUM(amount) AS paid FROM payments GROUP BY admission_id) p
               ON f.admission_id=p.admission_id WHERE f.amount>COALESCE(p.paid,0)) AS dues
        """, (start, end)*4).fetchone()
    return render_crm_page("reports/index.html", title="Reports", month=month, totals=totals)


@app.get("/reports/<kind>.csv")
def report_csv(kind):
    month = request.args.get("month", date.today().strftime("%Y-%m"))
    start, end = report_month(month)
    statements = {
        "collections": (
            "Date,Student,Batch,Mode,Amount INR",
            """SELECT p.paid_on,a.name,a.batch,p.mode,p.amount
               FROM payments p JOIN admissions a ON a.id=p.admission_id
               WHERE p.paid_on>=? AND p.paid_on<? ORDER BY p.paid_on,p.id"""),
        "attendance": (
            "Date,Batch,Student,Attendance",
            """SELECT t.class_date,t.batch,a.name,CASE t.present WHEN 1 THEN 'Present' ELSE 'Absent' END
               FROM attendance t JOIN admissions a ON a.id=t.member_id
               WHERE t.class_date>=? AND t.class_date<? ORDER BY t.class_date,t.batch,a.name"""),
        "dues": (
            "Student,Batch,Plan expiry,Pending INR",
            """SELECT a.name,a.batch,a.end_date,f.amount-COALESCE(p.paid,0) FROM plan_fees f
               JOIN admissions a ON a.id=f.admission_id
               LEFT JOIN (SELECT admission_id,SUM(amount) AS paid FROM payments GROUP BY admission_id) p
               ON f.admission_id=p.admission_id WHERE f.amount>COALESCE(p.paid,0)
               ORDER BY a.name,a.end_date"""),
        "enquiries": (
            "Student,Preferred batch,Enquiry date,Status,Admission date",
            """SELECT e.name,e.batch,e.created_on,
               CASE WHEN e.admission_id IS NULL THEN e.stage ELSE 'Joined' END,a.joined_on
               FROM enquiries e LEFT JOIN admissions a ON a.id=e.admission_id
               WHERE (e.created_on>=? AND e.created_on<?) OR (a.joined_on>=? AND a.joined_on<?)
               ORDER BY e.created_on,e.id"""),
    }
    if kind not in statements:
        abort(404)
    header, sql = statements[kind]
    params = () if kind == "dues" else (start, end)* (2 if kind == "enquiries" else 1)
    output = StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(header.split(","))
    with closing(connect_db()) as db:
        for row in db.execute(sql, params):
            values = list(row)
            if kind in ("collections", "dues"):
                values[-1] = f"{Decimal(values[-1]) / 100:.2f}"
            writer.writerow(["'" + v if isinstance(v, str) and
                             (v[:1] in ("\t", "\r", "\n") or v.lstrip()[:1] in ("=", "+", "-", "@"))
                             else v for v in values])
    suffix = date.today().isoformat() if kind == "dues" else month
    return Response(output.getvalue().encode("utf-8-sig"), mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="SATYOG-{kind}-{suffix}.csv"'})


@app.get("/records")
def records():
    with closing(connect_db()) as db:
        changes = db.execute("SELECT * FROM change_log ORDER BY id DESC LIMIT 200").fetchall()
    return render_crm_page("reports/backup_history.html", title="Backup & Change History", changes=changes)


@app.post("/records/backup")
def download_backup():
    with TemporaryDirectory() as directory:
        path = Path(directory) / "backup.db"
        with closing(connect_db()) as source, closing(sqlite3.connect(path)) as target:
            source.backup(target)
        payload = path.read_bytes()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return Response(payload, mimetype="application/octet-stream",
                    headers={"Content-Disposition": f'attachment; filename="SATYOG-backup-{stamp}.db"'})
