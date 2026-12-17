# SATYOG CRM

SATYOG CRM is an internal web app for SATYOG Yoga Studio. Staff use it to track prospective students, enroll them in classes, mark attendance, record fees, and follow up when plans expire. The studio owner has a password-protected dashboard for collections, membership activity, and renewal trends.

## What staff can do

| Area | What it covers |
| --- | --- |
| Enquiries | Record prospective students, their preferred batch, and follow-up dates. Link an enquiry to an admission when the student joins. |
| Admissions and profiles | Admit students, look up existing records by phone, and view each student’s membership, payment, attendance, and follow-up history. |
| Membership plans | Manage reusable plan choices, assign plan dates and fees, record renewals, and freeze or resume memberships. |
| Batches and attendance | Manage class batches and schedules, mark attendance for a batch and date, and review batch performance. |
| Fees and payments | Record cash, UPI, card, and bank transfer payments, including split cash and online payments. Review remaining balances and open printable receipts. |
| Follow-ups | Find expiring memberships, pending fees, and enquiries due for contact. The app can open a prefilled WhatsApp message for staff to review and send. |
| Reporting | Review collections, attendance, dues, and enquiries. Owner views show monthly membership and payment activity and track renewals within 30 days of expiry. |
| Records | Preview student CSV imports before saving, download CSV reports, and download a SQLite backup. |

## A typical studio workflow

1. Add a prospective student in **Enquiries** and record the next follow-up date.
2. When the student joins, open **Members** to record their admission, batch, plan dates, fees, and any initial payment.
3. Use **Attendance** to choose the class date and batch and save the roster.
4. Use the **Dashboard** to find students with fees due or plans nearing expiry. Open a student profile to see the history before contacting them.
5. Record a payment or renewal against the student’s plan. Use **Payments** for receipts and **Fees Reconciliation** to review outstanding balances.
6. Use **Reports** for CSV exports and the **Owner Dashboard** for monthly summaries and renewal trends.

## Project structure

| Path | Purpose |
| --- | --- |
| [`app.py`](app.py) | WSGI entry point. Registers the feature modules and starts the local server when run as a script. |
| [`satyogcrm/core/`](satyogcrm/core/) | Flask configuration, shared validation and formatting, and navigation context. |
| [`satyogcrm/routes/`](satyogcrm/routes/) | Request handlers organized by feature, including sign-in, students, memberships, payments, attendance, and reports. |
| [`satyogcrm/services/`](satyogcrm/services/) | Shared billing operations and class batch rules. |
| [`satyogcrm/db/`](satyogcrm/db/) | MongoDB persistence, the in-memory reporting schema, and commands to import legacy studio and staff records. |
| [`satyogcrm/templates/`](satyogcrm/templates/) | Jinja pages grouped by feature, with a base layout and shared components. |
| [`pyproject.toml`](pyproject.toml) | Declares Python 3.12 or later, Flask, PyMongo, and the Vercel entry point. |
| `studio.db` | Legacy studio SQLite file. Use it as a migration source if it contains the records you want to keep. |

## Run locally on Windows

Use Python 3.12 or later and MongoDB 5.0 or later on a replica set or sharded cluster, such as MongoDB Atlas. Run these commands from the repository root:

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Fill in `MONGODB_URI`, `SATYOG_SESSION_SECRET`, and `SATYOG_OWNER_PASSWORD` in `.env`. Values already set in the process environment take precedence. For a hosted deployment, set the variables in the hosting platform instead. To carry over existing studio records, run the migration before entering new data:

```powershell
.\.venv\Scripts\python.exe -m flask --app app migrate-sqlite studio.db
```

You can supply a downloaded `.db` studio backup in place of `studio.db`. The command opens the source read-only and refuses to overwrite an existing MongoDB studio dataset. Use a different `MONGODB_DATABASE` name to try the migration against an empty destination. For a fresh studio, skip the migration.

Set up staff access using one of the options below, then start Flask:

```powershell
.\.venv\Scripts\python.exe app.py
```

Open [the local CRM](http://127.0.0.1:5000/) and press `Ctrl+C` in the terminal to stop the server.

### Staff sign-in

To create new staff accounts in MongoDB, run:

```powershell
.\.venv\Scripts\python.exe -m flask --app app seed-staff
```

The command creates `user1`, `user2`, and `user3` with separate randomly generated passwords, printed when each account is created. Save those credentials securely. Running the command again preserves existing accounts and passwords. All three accounts have the same staff access. The owner dashboard still requires the separate owner password. Use **Sign out** in the sidebar to end both staff and owner access for the session.

On a local installation that already has an `instance/staff.db`, you can retain the existing passwords by running `.\.venv\Scripts\python.exe -m flask --app app migrate-staff instance/staff.db` before seeding. This copies password hashes to MongoDB and preserves any existing MongoDB accounts. A backup downloaded through **Records** contains studio data. Use your database backup process for the separate `staff_accounts` collection.

## Main screens

| URL | Screen |
| --- | --- |
| `/login` | Staff sign-in |
| `/` | Member directory and admissions |
| `/dashboard` | Daily follow-ups, outstanding fees, expiring plans, and due enquiries |
| `/enquiries` | Prospective students and follow-up tracking |
| `/batches` | Class batch setup |
| `/attendance` | Attendance by class date and batch |
| `/plans` | Membership plan catalog |
| `/payments` | Payment history and links to receipts |
| `/renewal-followups` | Renewal follow-up queue |
| `/fees-reconciliation` | Expected fees, payments, and balances |
| `/batch-performance` | Activity and attendance by batch |
| `/reports` | CSV reporting |
| `/records` | Record management and backups |
| `/students/import` | Student CSV upload and preview |
| `/owner-dashboard` | Password-protected owner dashboard |
| `/owner-dashboard/trends` | Period comparisons and 30-day renewal tracking |

## How the app stores records

- **Admissions and renewals.** `admissions` stores dated plan records. `renewals` links subsequent plans to the original student record so a profile can show membership history.
- **Fees and payments.** `plan_fees` stores the expected amount for a plan. `payments` stores individual transactions, dates, and payment modes. Amounts are stored as integer paise and displayed in rupees.
- **Class operations.** Attendance records tie a student to a class date and batch. Batches have their own schedule records. Enquiries can link to the admission created when a prospective student joins.
- **Supporting records.** Additional tables track plan choices, freezes, renewal reporting and follow-ups, grouped receipts, and selected record changes.

MongoDB stores studio rows as individual documents in `studio_records`, keyed by record type and its existing identifier. Staff hashes live in `staff_accounts` and short-lived CSV previews in `import_previews`. The app builds a short-lived, in-memory SQLite projection from MongoDB for existing joins, reports, validation, and backup downloads. It publishes changed records back to MongoDB in a transaction and rejects competing updates with an HTTP 409. The projection loads the studio dataset for each query session, so this design is intended for a small studio dataset.

## Imports, exports, and backups

- **Import students.** Download the template from the import page, save the file as UTF-8 CSV, and preview it before saving. The importer requires phone, plan start, and expiry columns. It supports up to 2 MB and 2,000 data rows per upload. Review how the preview classifies admissions, renewals, and payments before confirming.
- **Export reports.** CSV exports cover collections, attendance, dues, and enquiries. Collections, attendance, and enquiries use the selected report month. The dues export lists outstanding plan balances across dates.
- **Download a backup.** Use **Records** to download a snapshot generated with SQLite’s backup API. Database snapshots and exports can contain student contact, attendance, and payment information.

## Deployment and access

- Running `app.py` directly binds Flask to `127.0.0.1:5000`. The repository also declares a Vercel entry point. A hosted deployment was not verified for this review.
- Configure `MONGODB_URI` and optionally `MONGODB_DATABASE` in the deployment environment. Use a MongoDB account with read/write access to the selected database. Vercel must be able to reach that MongoDB deployment. Run the legacy migration once against the configured destination if needed.
- CRM pages, data changes, exports, and backups require staff sign-in. The owner dashboard and certain sensitive actions retain their separate access checks.
- Set `SATYOG_SESSION_SECRET` to a stable, randomly generated secret shared across workers in a hosted deployment. Without it, the app creates a new session key on each process start. Set `SATYOG_HTTPS=1` when serving the app exclusively over HTTPS to secure the session cookie.
- Set `SATYOG_OWNER_PASSWORD` for a shared deployment. The legacy SQLite studio file is tracked in Git. Check its contents and sharing permissions before distributing the repository.

### Staff sign-in on Vercel

Both local and hosted sign-in look up password hashes in MongoDB's `staff_accounts` collection.

1. Set `MONGODB_URI`, `MONGODB_DATABASE`, and `SATYOG_SESSION_SECRET` in Vercel's Production environment. To share existing accounts and studio records, use the same MongoDB cluster and database name as your local app.
2. If the destination has no staff accounts, run `python -m flask --app app seed-staff` with your environment pointed at that database. The command keeps existing passwords. Use distinct staff passwords for the hosted CRM.
3. Deploy the updated code. You can remove the old per-user Vercel hash variables once the new deployment is serving traffic.

MongoDB holds live student, payment, and attendance data. The Vercel Function filesystem is used only for temporary backup generation. [Vercel filesystem support](https://vercel.com/docs/functions/runtimes#file-system-support)
