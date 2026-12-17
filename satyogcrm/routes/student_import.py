from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from flask import Response
from flask import request
from flask import session
from io import StringIO
import csv
import re
import secrets

from satyogcrm.core.application import app
from satyogcrm.core.common import (
    display_date, form_token, format_money, import_date, payment_modes, private_page, read_amount,
    verify_form_token,
)
from satyogcrm.db.database import connect_db, mongo_database
from satyogcrm.core.layout import render_crm_page
from satyogcrm.services.batch_catalog import OFFICIAL_BATCHES, canonical_batch


IMPORT_COLUMNS = {
    "mobile_number": ("mobile_number", "mobile", "phone", "phone_number", "whatsapp", "whatsapp_number", "contact_number"),
    "student_name": ("student_name", "member_name", "full_name", "name", "student"),
    "batch": ("batch", "batch_name"),
    "plan_start_date": ("plan_start_date", "start_date", "membership_start_date", "joining_date", "join_date"),
    "expiry_date": ("expiry_date", "plan_end_date", "last_valid_date", "end_date", "expiration_date"),
    "admission_date": ("admission_date", "first_joining_date", "joined_on"),
    "renewal_date": ("renewal_date", "renewed_on", "renewed_date"),
    "payment_amount": ("payment_amount", "amount_paid", "paid_amount"),
    "payment_date": ("payment_date", "join_payment_date", "paid_on"),
    "payment_mode": ("payment_mode", "mode"),
    "allow_overlap": ("allow_overlap",),
    "unverified_mobile": ("unverified_mobile",),
}


IMPORT_LIMIT = 2_000_000


def import_phone(raw):
    raw = raw.strip()
    if not re.fullmatch(r"\+?[0-9(). -]+", raw):
        raise ValueError("Enter a valid mobile number. Use plain text in the sheet.")
    digits = re.sub(r"[^0-9]", "", raw)
    if re.fullmatch(r"0?[6-9][0-9]{9}", digits) and not raw.startswith("+"):
        return "91" + digits[-10:]
    if re.fullmatch(r"91[6-9][0-9]{9}", digits):
        return digits
    if raw.startswith("+") and re.fullmatch(r"[1-9][0-9]{7,14}", digits):
        if digits.startswith("91"):
            raise ValueError("Enter a valid Indian mobile number with 10 digits after +91.")
        return digits
    raise ValueError("Use a 10-digit Indian mobile number or an international number starting with +.")


def read_import(file):
    if file is None or not file.filename or not file.filename.lower().endswith(".csv"):
        raise ValueError("Choose a CSV file. In Google Sheets, download the tab as CSV first.")
    raw = file.stream.read(IMPORT_LIMIT + 1)
    if len(raw) > IMPORT_LIMIT:
        raise ValueError("CSV is larger than 2 MB. Split it into smaller files.")
    try:
        decoded = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("Save your file as CSV UTF-8 and try again.") from None
    reader = csv.reader(StringIO(decoded, newline=""), strict=True)
    header = next(reader, None)
    if not header:
        raise ValueError("The CSV is empty.")
    clean = [re.sub(r"[^a-z0-9]+", "_", name.lower().strip()).strip("_") for name in header]
    positions = {}
    for key, aliases in IMPORT_COLUMNS.items():
        found = [i for i, name in enumerate(clean) if name in aliases]
        if len(found) > 1:
            raise ValueError(f"Use only one column for {key.replace('_', ' ')}.")
        if found:
            positions[key] = found[0]
    required = ("mobile_number", "plan_start_date", "expiry_date")
    missing = [name for name in required if name not in positions]
    if missing:
        raise ValueError("Missing columns: " + ", ".join(missing))
    rows = []
    for row in reader:
        if not any(cell.strip() for cell in row):
            continue
        if len(rows) >= 2000:
            raise ValueError("Import up to 2,000 rows at a time.")
        values = {key: row[i].strip() if i < len(row) else "" for key, i in positions.items()}
        rows.append((reader.line_num, values))
    if not rows:
        raise ValueError("There are no entries below the header.")
    return rows


def imported_payment(db, plan_id, payment):
    if payment is None:
        return 0, ""
    amount, paid_on, mode = payment
    payments = db.execute(
        "SELECT amount, paid_on FROM payments WHERE admission_id=?", (plan_id,)
    ).fetchall()
    if any(row["amount"] == amount and row["paid_on"] == paid_on for row in payments):
        return 0, "Payment already recorded."
    if payments:
        return 0, "Payment needs review: this plan already has a different payment."
    fee = db.execute("SELECT amount FROM plan_fees WHERE admission_id=?", (plan_id,)).fetchone()
    if fee is not None and amount > fee["amount"]:
        return 0, "Payment needs review: amount exceeds the saved plan fee."
    db.execute("INSERT INTO payments (admission_id, amount, mode, paid_on) VALUES (?, ?, ?, ?)",
               (plan_id, amount, mode, paid_on))
    return amount, f"Payment ₹{format_money(amount)} on {display_date(paid_on)}."


def student_name_key(name):
    return "".join(re.findall(r"[^\W_]+", name.casefold()))


def evaluation_phone(raw, allow_unverified=False):
    try:
        return import_phone(raw)
    except ValueError:
        if allow_unverified and re.fullmatch(r"[0-9]{7,15}", raw):
            return "unverified:" + raw
        raise


def evaluate_import(db, rows, today):
    results = []
    prepared = []
    for line, values in rows:
        name = values.get("student_name", "")
        mobile = values.get("mobile_number", "")
        try:
            phone = evaluation_phone(mobile, values.get("unverified_mobile", "").casefold() == "yes")
            start = import_date(values["plan_start_date"], "the plan start date")
            end = import_date(values["expiry_date"], "the expiry date")
            if end < start:
                raise ValueError("Expiry is before the plan start date.")
            joined_raw = values.get("admission_date", "")
            renewed_raw = values.get("renewal_date", "")
            joined = import_date(joined_raw, "the admission date") if joined_raw else min(today, start)
            renewed = import_date(renewed_raw, "the renewal date") if renewed_raw else None
            if joined > today or joined > start:
                raise ValueError("Admission date must be on or before today and the plan start date.")
            if renewed and renewed > today:
                raise ValueError("Renewal date cannot be in the future.")
            payment = None
            raw_amount = values.get("payment_amount", "").strip()
            if raw_amount:
                amount = read_amount(raw_amount.removeprefix("₹").replace(",", ""))
                if amount:
                    paid_on = import_date(values.get("payment_date", ""), "the payment date")
                    mode = values.get("payment_mode", "") or "Unspecified"
                    if paid_on > today or mode not in payment_modes:
                        raise ValueError("Enter a payment date up to today and a supported payment mode.")
                    payment = (amount, paid_on.isoformat(), mode)
            allow_overlap = values.get("allow_overlap", "").casefold() == "yes"
            prepared.append((start, line, name, phone, end, joined, renewed,
                             canonical_batch(values.get("batch", "")), payment, allow_overlap))
        except ValueError as exc:
            results.append((line, name, mobile, "Skipped", str(exc), None, 0))

    members = {}
    for row in db.execute("""
        SELECT id, name, phone, batch, joined_on, start_date FROM admissions
        WHERE id NOT IN (SELECT plan_id FROM renewals)
    """):
        try:
            phone = evaluation_phone(row["phone"], allow_unverified=True)
        except ValueError:
            continue
        members.setdefault(phone, []).append(row)

    for start, line, name, phone, end, joined, renewed, batch, payment, allow_overlap in sorted(prepared):
        phone_candidates = members.get(phone, [])
        matches = ([row for row in phone_candidates
                    if student_name_key(name) == student_name_key(row["name"])]
                   if name else phone_candidates)
        display_phone = phone.removeprefix("unverified:") if phone.startswith("unverified:") else "+" + phone
        member_id = None
        action = "Skipped"
        saved_amount = 0
        try:
            if len(matches) > 1:
                raise ValueError("This mobile number matches multiple existing students. Resolve the duplicates first.")
            if not matches:
                if not name or len(name) > 100 or batch not in OFFICIAL_BATCHES:
                    raise ValueError("A new student needs a name and one of the four studio batches.")
                cursor = db.execute("""
                    INSERT INTO admissions (name,phone,batch,joined_on,start_date,end_date)
                    VALUES (?,?,?,?,?,?)
                """, (name, display_phone, batch, joined.isoformat(), start.isoformat(), end.isoformat()))
                member_id = cursor.lastrowid
                student = db.execute("SELECT * FROM admissions WHERE id=?", (member_id,)).fetchone()
                members.setdefault(phone, []).append(student)
                action, note = "New admission", f"{display_date(start)} to {display_date(end)}"
            else:
                student = matches[0]
                member_id = student["id"]
                name = student["name"]
                plans = db.execute("""
                    SELECT a.*, EXISTS (
                        SELECT 1 FROM plan_freezes f WHERE f.admission_id=a.id AND f.resumed_on IS NULL
                    ) AS frozen
                    FROM admissions a LEFT JOIN renewals r ON r.plan_id=a.id
                    WHERE a.id=? OR r.member_id=? ORDER BY a.start_date, a.id
                """, (member_id, member_id)).fetchall()
                start_text, end_text = start.isoformat(), end.isoformat()
                existing = next((p for p in plans if p["start_date"] == start_text
                                 and p["end_date"] == end_text), None)
                if existing is not None:
                    saved_amount, payment_note = imported_payment(db, existing["id"], payment)
                    action = "Payment only" if saved_amount else "Skipped"
                    note = "Existing plan matched. " + (payment_note or "No payment supplied.")
                    results.append((line, name, display_phone, action, note, member_id, saved_amount))
                    continue
                overlaps = any(p["start_date"] <= end_text and p["end_date"] >= start_text for p in plans)
                if overlaps and not allow_overlap:
                    raise ValueError("Plan dates overlap a saved membership.")
                if start_text <= student["start_date"]:
                    raise ValueError("This period predates the student's first saved plan. Review it manually.")
                if any(p["frozen"] for p in plans):
                    raise ValueError("A plan is frozen. Resume it before importing a renewal.")
                previous = max((p for p in plans if p["start_date"] < start_text),
                               key=lambda p: p["start_date"])
                if not batch or batch.casefold() == "unassigned":
                    batch = previous["batch"]
                if batch not in OFFICIAL_BATCHES:
                    raise ValueError("Choose one of the four studio batches for this renewal.")
                cursor = db.execute("""
                    INSERT INTO admissions (name,phone,batch,joined_on,start_date,end_date)
                    VALUES (?,?,?,?,?,?)
                """, (name, student["phone"], batch, student["joined_on"], start_text, end_text))
                db.execute("INSERT INTO renewals (plan_id,member_id) VALUES (?,?)",
                           (cursor.lastrowid, member_id))
                if renewed:
                    db.execute("INSERT INTO renewal_reporting (plan_id,recorded_on) VALUES (?,?)",
                               (cursor.lastrowid, renewed.isoformat()))
                action, note = "Renewal", f"{display_date(start)} to {display_date(end)}"
                if overlaps:
                    note += " · Overlapping source dates kept; review plan dates."
            saved_amount, payment_note = imported_payment(db, cursor.lastrowid, payment)
            if payment_note:
                note += " · " + payment_note
        except ValueError as exc:
            note = str(exc)
        results.append((line, name, display_phone, action, note, member_id, saved_amount))
    return sorted(results)


def stage_import(rows, results):
    key = secrets.token_urlsafe(24)
    previews = mongo_database().import_previews
    previews.create_index("expires_at", expireAfterSeconds=0)
    previews.insert_one({"_id": key, "expires_at": datetime.now(timezone.utc) + timedelta(minutes=15),
                         "rows": rows, "results": results})
    session["student_import_key"] = key


@app.route("/students/import", methods=["GET", "POST"])
def student_import():
    error = ""
    results = []
    preview = False
    imported = False
    if request.method == "POST":
        verify_form_token()
        try:
            action = request.form.get("action")
            with closing(connect_db()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                if action == "preview":
                    rows = read_import(request.files.get("csv_file"))
                    results = evaluate_import(db, rows, date.today())
                    db.rollback()
                    stage_import(rows, results)
                    preview = True
                elif action == "confirm":
                    key = session.pop("student_import_key", None)
                    staged = mongo_database().import_previews.find_one_and_delete({
                        "_id": key, "expires_at": {"$gt": datetime.now(timezone.utc)},
                    })
                    if not staged:
                        raise ValueError("The preview expired. Upload the CSV again.")
                    rows = staged["rows"]
                    before = [tuple(row) for row in staged["results"]]
                    results = evaluate_import(db, rows, date.today())
                    if results != before:
                        db.rollback()
                        stage_import(rows, results)
                        preview = True
                        error = "Records changed since the preview. Review the updated rows before saving."
                    else:
                        imported = True
                else:
                    raise ValueError("Choose Preview or Confirm Import.")
        except csv.Error:
            error = "Could not read the CSV. Check that it has valid comma-separated columns."
        except ValueError as exc:
            error = str(exc)

    totals = {label: sum(row[3] == label for row in results)
              for label in ("New admission", "Renewal", "Skipped")}
    payment_count = sum(row[6] > 0 for row in results)
    payment_total = sum(row[6] for row in results)
    return private_page(render_crm_page("students/import.html", title="Import Students", token=form_token(), error=error,
        results=results, totals=totals, preview=preview, imported=imported,
        payment_count=payment_count, payment_total=payment_total))


@app.get("/students/import/template.csv")
def student_import_template():
    header = ",".join(IMPORT_COLUMNS)
    return Response((header + "\r\n").encode("utf-8-sig"), mimetype="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="SATYOG-student-import.csv"'})
