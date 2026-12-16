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
| [`app.py`](app.py) | Main Flask application. Contains routes, inline Jinja templates, CSS and JavaScript, business rules, reporting queries, and database initialization. |
| [`pyproject.toml`](pyproject.toml) | Declares Python 3.12 or later, Flask 3.1 through the 3.x series, and the Vercel entry point. |
| [`app-before-renewal.py`](app-before-renewal.py) | Earlier copy covering admissions, fees, and the dashboard. The configured application entry point is `app:app`. |
| `studio.db` | SQLite database that the main app opens beside `app.py`. |
| `studio-backup-*.db` | Database snapshots tracked in the repository. |
| `floorplan/index.html` | Local interactive code map from the project review. The floorplan directory is Git-ignored. |

## Run locally on Windows

Use Python 3.12 or later. Create a virtual environment and install Flask from the repository root:

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install 'Flask>=3.1,<4.0'
```

The app always opens `studio.db` beside `app.py`. If you want to explore with a fresh database, copy `app.py` into a separate writable folder and run that copy using the same virtual environment. The initialization code creates the database there. To use the database in the checkout, run:

```powershell
.\.venv\Scripts\python.exe app.py
```

Open [the local CRM](http://127.0.0.1:5000/) and press `Ctrl+C` in the terminal to stop the server. Direct startup initializes tables and runs database updates, including batch normalization and a payment migration. Running against an existing `studio.db` can therefore update it during startup.

### Staff sign-in

For a fresh checkout, seed the staff accounts once before signing in:

```powershell
.\.venv\Scripts\python.exe -m flask --app app seed-staff
```

The command creates `user1`, `user2`, and `user3` with separate randomly generated passwords, printed when each account is created. Save those credentials securely. Running the command again preserves existing accounts and passwords. All three accounts have the same staff access. The owner dashboard still requires the separate owner password. Use **Sign out** in the sidebar to end both staff and owner access for the session.

Password hashes are stored in the Git-ignored `instance/staff.db`, separate from student records. A backup downloaded through **Records** contains studio data. Back up the staff database separately if you need to preserve staff accounts.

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

There is one local SQLite file and no separate database service in the repository. Flask renders the pages on the server. The WhatsApp handoff uses a link that opens a prefilled message for a person to send.

## Imports, exports, and backups

- **Import students.** Download the template from the import page, save the file as UTF-8 CSV, and preview it before saving. The importer requires phone, plan start, and expiry columns. It supports up to 2 MB and 2,000 data rows per upload. Review how the preview classifies admissions, renewals, and payments before confirming.
- **Export reports.** CSV exports cover collections, attendance, dues, and enquiries. Collections, attendance, and enquiries use the selected report month. The dues export lists outstanding plan balances across dates.
- **Download a backup.** Use **Records** to download a snapshot generated with SQLite’s backup API. Database snapshots and exports can contain student contact, attendance, and payment information.

## Deployment and access

- Running `app.py` directly binds Flask to `127.0.0.1:5000`. The repository also declares a Vercel entry point. A hosted deployment was not verified for this review.
- Database initialization and updates run under direct script startup. A deployment that imports `app:app` needs an initialized, writable database and a way to persist changes between runs.
- CRM pages, data changes, exports, and backups require staff sign-in. The owner dashboard and certain sensitive actions retain their separate access checks.
- Set `SATYOG_SESSION_SECRET` to a stable, randomly generated secret shared across workers in a hosted deployment. Without it, the app creates a new session key on each process start. Set `SATYOG_HTTPS=1` when serving the app exclusively over HTTPS to secure the session cookie.
- A deployment on a writable host needs to persist both the studio database and `instance/staff.db`. The studio SQLite file and three backups are tracked in Git. Check their contents and sharing permissions before distributing the repository.

### Staff sign-in on Vercel

Vercel Functions have a read-only application filesystem. The hosted login reads staff password hashes from environment variables. Local sign-in continues to use `instance/staff.db`.

1. For each hosted staff account, run the command below and enter a distinct password of at least 16 characters. Copy the printed hash into `SATYOG_STAFF_USER1_HASH`, `SATYOG_STAFF_USER2_HASH`, or `SATYOG_STAFF_USER3_HASH` in the Vercel project's Environment Variables. Set only the accounts you want to enable.

   ```powershell
   .\.venv\Scripts\python.exe -m flask --app app staff-password-hash
   ```

2. Set `SATYOG_SESSION_SECRET` to a random value in the same Vercel environment. Generate one with `python -c "import secrets; print(secrets.token_urlsafe(48))"`.
3. Redeploy after saving the variables. Use the original password you entered when signing in.

This configures staff login only. The CRM still uses SQLite for studio data and requires persistent writable storage for changes to student records, payments, and attendance. Vercel Function scratch space cannot provide that persistence. [Vercel filesystem support](https://vercel.com/docs/functions/runtimes#file-system-support)
