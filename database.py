import os
import sqlite3

DATABASE_URL = os.environ.get("DATABASE_URL")
DB_PATH = os.environ.get("DB_PATH", "verification.sqlite3")
class Database:
    """Small DB-API adapter: shared SQL with SQLite for tests and Postgres in production."""
    def __init__(self, connection, backend):
        self.connection = connection
        self.backend = backend

    def execute(self, sql, params=()):
        if self.backend == "postgres":
            sql = sql.replace("?", "%s")
        return self.connection.execute(sql, params)

    def commit(self):
        if self.backend == "sqlite":
            self.connection.commit()

    def transaction(self):
        """Return a backend-native transaction context for multi-write invariants."""
        return self.connection.transaction() if self.backend == "postgres" else self.connection


if DATABASE_URL:
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)
    import psycopg
    from psycopg.rows import dict_row

    db = Database(
        psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=10, autocommit=True),
        "postgres",
    )
    BIGINT = "BIGINT"
    ID_PRIMARY_KEY = "BIGSERIAL PRIMARY KEY"
else:
    if os.environ.get("ALLOW_SQLITE", "").lower() != "true":
        raise RuntimeError(
            "DATABASE_URL is required. Add EthioDeploy's managed Postgres addon; "
            "SQLite is permitted only for local tests with ALLOW_SQLITE=true."
        )
    connection = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA secure_delete=ON")
    db = Database(connection, "sqlite")
    BIGINT = "INTEGER"
    ID_PRIMARY_KEY = "INTEGER PRIMARY KEY AUTOINCREMENT"


schema = [
    f"""CREATE TABLE IF NOT EXISTS join_tasks (
        user_id {BIGINT} PRIMARY KEY, stamp TEXT NOT NULL, attempts INTEGER NOT NULL, due TEXT NOT NULL
    )""",
    f"""CREATE TABLE IF NOT EXISTS users (
        user_id {BIGINT} PRIMARY KEY, status TEXT NOT NULL DEFAULT 'new',
        dob TEXT, updated_at TEXT NOT NULL, review_message_ids TEXT,
        keep_review INTEGER NOT NULL DEFAULT 0, source TEXT NOT NULL DEFAULT 'application'
    )""",
    f"""CREATE TABLE IF NOT EXISTS review_evidence (
        user_id {BIGINT} PRIMARY KEY, dob TEXT NOT NULL, assets TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""",
    f"""CREATE TABLE IF NOT EXISTS sessions (
        user_id {BIGINT} PRIMARY KEY, stage TEXT NOT NULL, payload TEXT NOT NULL DEFAULT '{{}}',
        updated_at TEXT NOT NULL
    )""",
    "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    f"""CREATE TABLE IF NOT EXISTS user_profiles (
        user_id {BIGINT} PRIMARY KEY, first_name TEXT NOT NULL DEFAULT '',
        last_name TEXT NOT NULL DEFAULT '', username TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL
    )""",
    f"""CREATE TABLE IF NOT EXISTS chat_messages (
        chat_id {BIGINT} NOT NULL, message_id {BIGINT} NOT NULL,
        created_at TEXT NOT NULL, PRIMARY KEY(chat_id,message_id)
    )""",
    f"""CREATE TABLE IF NOT EXISTS deletion_tasks (
        id {ID_PRIMARY_KEY}, chat_id {BIGINT} NOT NULL, message_id {BIGINT} NOT NULL,
        reason TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT,
        created_at TEXT NOT NULL, next_attempt_at TEXT NOT NULL DEFAULT '', UNIQUE(chat_id,message_id)
    )""",
    f"""CREATE TABLE IF NOT EXISTS invite_links (
        user_id {BIGINT} PRIMARY KEY, invite_link TEXT NOT NULL, expires_at TEXT NOT NULL,
        updated_at TEXT NOT NULL, delivery_status TEXT NOT NULL DEFAULT 'pending',
        notification_status TEXT NOT NULL DEFAULT 'pending'
    )""",
    f"""CREATE TABLE IF NOT EXISTS community_removal_tasks (
        user_id {BIGINT} PRIMARY KEY, attempts INTEGER NOT NULL DEFAULT 0,
        last_error TEXT, created_at TEXT NOT NULL, next_attempt_at TEXT NOT NULL DEFAULT '',
        action TEXT NOT NULL DEFAULT 'remove'
    )""",
    f"""CREATE TABLE IF NOT EXISTS audit_events (
        id {ID_PRIMARY_KEY}, actor_id {BIGINT} NOT NULL, target_id {BIGINT} NOT NULL,
        event TEXT NOT NULL, detail TEXT, created_at TEXT NOT NULL
    )""",
]
for statement in schema:
    db.execute(statement)
db.execute("CREATE INDEX IF NOT EXISTS idx_users_status_updated_at ON users(status,updated_at)")
db.commit()

# Upgrade databases created by earlier bot versions.
if db.backend == "postgres":
    db.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS review_message_ids TEXT")
    db.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS keep_review INTEGER NOT NULL DEFAULT 0")
    db.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS source TEXT NOT NULL DEFAULT 'application'")
    db.execute("ALTER TABLE invite_links ADD COLUMN IF NOT EXISTS delivery_status TEXT NOT NULL DEFAULT 'pending'")
    db.execute("ALTER TABLE invite_links ADD COLUMN IF NOT EXISTS notification_status TEXT NOT NULL DEFAULT 'pending'")
    db.execute("ALTER TABLE deletion_tasks ADD COLUMN IF NOT EXISTS next_attempt_at TEXT NOT NULL DEFAULT ''")
    db.execute("ALTER TABLE community_removal_tasks ADD COLUMN IF NOT EXISTS action TEXT NOT NULL DEFAULT 'remove'")
else:
    cols = {r["name"] for r in db.execute("PRAGMA table_info(users)")}
    for name, declaration in (
        ("review_message_ids", "TEXT"),
        ("keep_review", "INTEGER NOT NULL DEFAULT 0"),
        ("source", "TEXT NOT NULL DEFAULT 'application'"),
    ):
        if name not in cols:
            db.execute(f"ALTER TABLE users ADD COLUMN {name} {declaration}")
    invite_cols = {r["name"] for r in db.execute("PRAGMA table_info(invite_links)")}
    if "delivery_status" not in invite_cols:
        db.execute("ALTER TABLE invite_links ADD COLUMN delivery_status TEXT NOT NULL DEFAULT 'pending'")
    if "notification_status" not in invite_cols:
        db.execute("ALTER TABLE invite_links ADD COLUMN notification_status TEXT NOT NULL DEFAULT 'pending'")
    deletion_cols = {r["name"] for r in db.execute("PRAGMA table_info(deletion_tasks)")}
    if "next_attempt_at" not in deletion_cols:
        db.execute("ALTER TABLE deletion_tasks ADD COLUMN next_attempt_at TEXT NOT NULL DEFAULT ''")
    removal_cols = {r["name"] for r in db.execute("PRAGMA table_info(community_removal_tasks)")}
    if "action" not in removal_cols:
        db.execute("ALTER TABLE community_removal_tasks ADD COLUMN action TEXT NOT NULL DEFAULT 'remove'")

# Create indexes only after all legacy columns have been upgraded.
db.execute("CREATE INDEX IF NOT EXISTS idx_deletion_tasks_retry ON deletion_tasks(attempts,next_attempt_at,id)")
db.execute("CREATE INDEX IF NOT EXISTS idx_community_removal_retry ON community_removal_tasks(attempts,next_attempt_at)")

# DOB is deliberately never retained in the permanent user record.
db.execute("UPDATE users SET dob=NULL")
db.commit()
