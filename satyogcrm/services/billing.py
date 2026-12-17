import secrets

from satyogcrm.core.common import payment_modes, read_amount, read_form_date


def read_admission_fees(form, preset, today):
    raw_total = form.get("total_fee", "").strip()
    total_fee = read_amount(raw_total) if raw_total else (preset["fee"] if preset else None)
    received = read_amount(form.get("received_fee", "").strip() or "0")
    if not received:
        return total_fee, None
    if total_fee is None:
        raise ValueError("Enter the total fee before saving a payment.")
    if received > total_fee:
        raise ValueError("Received fee cannot exceed the total fee.")
    try:
        paid_on = read_form_date(form.get("payment_date", ""))
    except ValueError:
        raise ValueError("Enter a valid payment date.") from None
    if paid_on > today:
        raise ValueError("Payment date cannot be in the future.")
    mode = form.get("payment_mode", "Unspecified")
    return total_fee, payment_parts(form, received, mode, paid_on.isoformat())


def save_admission_fees(db, plan_id, total_fee, payment):
    if total_fee is not None:
        db.execute("""
            INSERT INTO plan_fees (admission_id, amount) VALUES (?, ?)
            ON CONFLICT(admission_id) DO UPDATE SET amount=excluded.amount
            WHERE plan_fees.amount<>excluded.amount
        """, (plan_id, total_fee))
    if payment:
        add_payment_parts(db, plan_id, payment)


def payment_parts(form, amount, mode, paid_on):
    if mode == "Cash + Online":
        online = read_amount(form.get("online_amount", "").strip())
        if online > amount:
            raise ValueError("Online amount cannot exceed the total received.")
        return [(part, method, paid_on) for part, method in
                ((online, "UPI"), (amount - online, "Cash")) if part > 0]
    if mode not in payment_modes:
        raise ValueError("Choose a valid payment mode.")
    return [(amount, mode, paid_on)]


def add_payment_parts(db, plan_id, parts, existing_id=None):
    ids = [existing_id] if existing_id is not None else []
    for part in parts:
        payment = db.execute("""
            INSERT INTO payments (admission_id, amount, mode, paid_on) VALUES (?, ?, ?, ?)
        """, (plan_id, *part))
        ids.append(payment.lastrowid)
    if len(ids) < 2:
        return
    existing = db.execute("SELECT group_key FROM payment_receipt_groups WHERE payment_id=?",
                          (existing_id,)).fetchone()
    group_key = existing["group_key"] if existing else secrets.token_hex(8).upper()
    db.executemany("INSERT OR IGNORE INTO payment_receipt_groups VALUES (?, ?)",
                   [(payment_id, group_key) for payment_id in ids])
