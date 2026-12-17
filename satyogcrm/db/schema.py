def initialize(db):
    init_db(db)
    init_renewals(db)
    init_attendance(db)
    init_enquiries(db)
    init_batches(db)
    init_upgrade(db)
    init_renewal_reporting(db)
    init_tracking(db)
    db.execute("CREATE TABLE IF NOT EXISTS crm_migrations (name TEXT PRIMARY KEY)")


def init_db(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS admissions (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            phone TEXT NOT NULL,
            batch TEXT NOT NULL,
            joined_on TEXT NOT NULL,
            start_date TEXT NOT NULL,
            end_date TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS plan_fees (
            admission_id INTEGER PRIMARY KEY REFERENCES admissions(id),
            amount INTEGER NOT NULL CHECK (amount >= 0)
        );

        CREATE TABLE IF NOT EXISTS payments (
            id INTEGER PRIMARY KEY,
            admission_id INTEGER NOT NULL REFERENCES admissions(id),
            amount INTEGER NOT NULL CHECK (amount > 0),
            mode TEXT NOT NULL,
            paid_on TEXT NOT NULL
        );
    """)


def init_renewals(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS renewals (
            plan_id INTEGER PRIMARY KEY REFERENCES admissions(id),
            member_id INTEGER NOT NULL REFERENCES admissions(id)
        )
    """)


def init_attendance(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS attendance (
            class_date TEXT NOT NULL,
            batch TEXT NOT NULL,
            member_id INTEGER NOT NULL REFERENCES admissions(id),
            present INTEGER NOT NULL CHECK (present IN (0, 1)),
            PRIMARY KEY (class_date, batch, member_id)
        )
    """)


def init_enquiries(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS enquiries (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            phone TEXT NOT NULL,
            batch TEXT NOT NULL,
            stage TEXT NOT NULL,
            trial_date TEXT,
            followup_date TEXT,
            created_on TEXT NOT NULL,
            admission_id INTEGER UNIQUE REFERENCES admissions(id)
        )
    """)


def init_batches(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS batches (
            name TEXT PRIMARY KEY,
            days TEXT NOT NULL,
            start_time TEXT NOT NULL,
            end_time TEXT NOT NULL,
            instructor TEXT NOT NULL,
            capacity INTEGER NOT NULL CHECK (capacity > 0)
        )
    """)


def init_upgrade(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS plan_presets (
            id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,
            days INTEGER NOT NULL, class_limit INTEGER, fee INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS plan_choices (
            admission_id INTEGER PRIMARY KEY REFERENCES admissions(id),
            name TEXT NOT NULL, class_limit INTEGER
        );
        CREATE TABLE IF NOT EXISTS plan_freezes (
            id INTEGER PRIMARY KEY, admission_id INTEGER NOT NULL REFERENCES admissions(id),
            started_on TEXT NOT NULL, resumed_on TEXT
        );
        CREATE UNIQUE INDEX IF NOT EXISTS one_open_freeze ON plan_freezes(admission_id)
            WHERE resumed_on IS NULL;
        CREATE TABLE IF NOT EXISTS change_log (
            id INTEGER PRIMARY KEY, event_time TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            table_name TEXT NOT NULL, record_id INTEGER NOT NULL,
            field TEXT NOT NULL, old_value TEXT, new_value TEXT
        );
    """)
    for table, id_field, fields in (
        ("admissions", "id", ("name", "phone", "batch", "joined_on", "start_date", "end_date")),
        ("plan_fees", "admission_id", ("amount",)),
        ("payments", "id", ("amount", "mode", "paid_on")),
    ):
        for field in fields:
            db.execute(f"""
                CREATE TRIGGER IF NOT EXISTS log_{table}_{field}
                AFTER UPDATE OF {field} ON {table} WHEN OLD.{field} IS NOT NEW.{field}
                BEGIN
                    INSERT INTO change_log (table_name, record_id, field, old_value, new_value)
                    VALUES ('{table}', NEW.{id_field}, '{field}', OLD.{field}, NEW.{field});
                END
            """)


def init_renewal_reporting(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS renewal_reporting (
            plan_id INTEGER PRIMARY KEY,
            recorded_on TEXT NOT NULL
        )
    """)


def init_tracking(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS renewal_followups (
            plan_id INTEGER PRIMARY KEY REFERENCES admissions(id) ON DELETE CASCADE,
            stage TEXT NOT NULL,
            next_on TEXT,
            note TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS payment_receipt_groups (
            payment_id INTEGER PRIMARY KEY REFERENCES payments(id) ON DELETE CASCADE,
            group_key TEXT NOT NULL
        );
    """)
