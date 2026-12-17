"""WSGI entry point for SATYOG CRM."""

from satyogcrm.core.application import app
from satyogcrm.db import migration  # noqa: F401

# Import the feature modules to register their routes and CLI commands.
from satyogcrm.routes import (  # noqa: F401
    attendance, auth, batches, dashboard, enquiries, memberships,
    owner, payments, records, reports, student_import, students,
)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000)
