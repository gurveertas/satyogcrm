from flask import render_template, request

from satyogcrm.core.common import form_token


NAVIGATION = (
    ("Daily Work", (
        ("dashboard", "Dashboard"), ("home", "Students"),
        ("renewal_followups", "Renewal Follow-ups"), ("attendance", "Attendance"),
        ("enquiries", "Enquiries"), ("payments_overview", "Payments"),
    )),
    ("Management", (
        ("batches", "Batches"), ("plan_catalog", "Plans"),
        ("student_import", "Import Students"), ("fees_reconciliation", "Fees Reconciliation"),
        ("records", "Backup & History"),
    )),
    ("Reports", (
        ("owner_dashboard", "Owner Dashboard"), ("batch_performance", "Batch Performance"),
        ("reports", "Reports"),
    )),
)


def render_crm_page(template, **context):
    context.setdefault("split_values", context.get("form", {}))
    section = request.endpoint
    if section == "fees":
        section = "payments_overview"
    elif section in ("owner_student_report", "owner_trends"):
        section = "owner_dashboard"
    elif section == "receipt":
        section = "payments_overview"
    elif section in ("renew", "student_profile", "bulk_delete_students"):
        section = "home"
    elif section == "edit_record":
        section = "payments_overview" if request.view_args.get("kind") == "payment" else "home"
    return render_template(
        template, crm_navigation=NAVIGATION, crm_section=section, logout_token=form_token(), **context,
    )
