"""One-time import of an exported SQLite bot database into PostgreSQL.

Usage:
  SQLITE_SOURCE=/path/to/verification.sqlite3 DATABASE_URL=postgresql://... python migrate_sqlite_to_postgres.py

The migration intentionally discards any legacy DOB value in the users table.
Pending review evidence is preserved in its dedicated table so review albums can be rebuilt after chat resets.
"""
import os
import sqlite3
import sys

import psycopg


SCHEMA = [
    """CREATE TABLE IF NOT EXISTS users (
        user_id BIGINT PRIMARY KEY, status TEXT NOT NULL DEFAULT 'new',
        dob TEXT, updated_at TEXT NOT NULL, review_message_ids TEXT,
        keep_review INTEGER NOT NULL DEFAULT 0, source TEXT NOT NULL DEFAULT 'application'
    )""",
    """CREATE TABLE IF NOT EXISTS review_evidence (
        user_id BIGINT PRIMARY KEY, dob TEXT NOT NULL, assets TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS sessions (
        user_id BIGINT PRIMARY KEY, stage TEXT NOT NULL, payload TEXT NOT NULL DEFAULT '{}',
        updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS user_profiles (
        user_id BIGINT PRIMARY KEY, first_name TEXT NOT NULL DEFAULT '',
        last_name TEXT NOT NULL DEFAULT '', username TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS chat_messages (
        chat_id BIGINT NOT NULL, message_id BIGINT NOT NULL, created_at TEXT NOT NULL,
        PRIMARY KEY(chat_id,message_id)
    )""",
    "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    """CREATE TABLE IF NOT EXISTS deletion_tasks (
        id BIGSERIAL PRIMARY KEY, chat_id BIGINT NOT NULL, message_id BIGINT NOT NULL,
        reason TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT,
        created_at TEXT NOT NULL, next_attempt_at TEXT NOT NULL DEFAULT '', UNIQUE(chat_id,message_id)
    )""",
    """CREATE TABLE IF NOT EXISTS invite_links (
        user_id BIGINT PRIMARY KEY, invite_link TEXT NOT NULL, expires_at TEXT NOT NULL,
        updated_at TEXT NOT NULL, delivery_status TEXT NOT NULL DEFAULT 'pending',
        notification_status TEXT NOT NULL DEFAULT 'pending'
    )""",
    """CREATE TABLE IF NOT EXISTS community_removal_tasks (
        user_id BIGINT PRIMARY KEY, attempts INTEGER NOT NULL DEFAULT 0,
        last_error TEXT, created_at TEXT NOT NULL, next_attempt_at TEXT NOT NULL DEFAULT '',
        action TEXT NOT NULL DEFAULT 'remove'
    )""",
    """CREATE TABLE IF NOT EXISTS audit_events (
        id BIGSERIAL PRIMARY KEY, actor_id BIGINT NOT NULL, target_id BIGINT NOT NULL,
        event TEXT NOT NULL, detail TEXT, created_at TEXT NOT NULL
    )""",
]


def table_exists(source, table):
    return source.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None


def migrate(sqlite_path, database_url):
    if not os.path.isfile(sqlite_path):
        raise FileNotFoundError(f"SQLite source not found: {sqlite_path}")
    database_url = database_url.replace("postgres://", "postgresql://", 1)
    source = sqlite3.connect(sqlite_path)
    source.row_factory = sqlite3.Row
    target = psycopg.connect(database_url)
    counts = {}
    try:
        with target.cursor() as cur:
            for statement in SCHEMA:
                cur.execute(statement)
            cur.execute("ALTER TABLE invite_links ADD COLUMN IF NOT EXISTS delivery_status TEXT NOT NULL DEFAULT 'pending'")
            cur.execute("ALTER TABLE invite_links ADD COLUMN IF NOT EXISTS notification_status TEXT NOT NULL DEFAULT 'pending'")
            cur.execute("ALTER TABLE deletion_tasks ADD COLUMN IF NOT EXISTS next_attempt_at TEXT NOT NULL DEFAULT ''")
            # Upgrade existing PostgreSQL databases before importing any queued tasks.
            cur.execute("ALTER TABLE community_removal_tasks ADD COLUMN IF NOT EXISTS action TEXT NOT NULL DEFAULT 'remove'")

            if table_exists(source, "users"):
                cols = {r["name"] for r in source.execute("PRAGMA table_info(users)")}
                for row in source.execute("SELECT * FROM users"):
                    values = {
                        "user_id": row["user_id"],
                        "status": row["status"],
                        "dob": None,
                        "updated_at": row["updated_at"],
                        "review_message_ids": row["review_message_ids"] if "review_message_ids" in cols else "[]",
                        "keep_review": row["keep_review"] if "keep_review" in cols else 0,
                        "source": row["source"] if "source" in cols else "application",
                    }
                    cur.execute(
                        """INSERT INTO users(user_id,status,dob,updated_at,review_message_ids,keep_review,source)
                           VALUES(%(user_id)s,%(status)s,NULL,%(updated_at)s,%(review_message_ids)s,%(keep_review)s,%(source)s)
                           ON CONFLICT(user_id) DO NOTHING""",
                        values,
                    )
                counts["users"] = source.execute("SELECT COUNT(*) FROM users").fetchone()[0]

            if table_exists(source, "review_evidence"):
                rows = source.execute(
                    "SELECT user_id,dob,assets,created_at FROM review_evidence"
                ).fetchall()
                cur.executemany(
                    """INSERT INTO review_evidence(user_id,dob,assets,created_at)
                       VALUES(%s,%s,%s,%s) ON CONFLICT(user_id) DO NOTHING""",
                    [tuple(row) for row in rows],
                )
                counts["review_evidence"] = len(rows)

            if table_exists(source, "sessions"):
                rows = source.execute("SELECT user_id,stage,payload,updated_at FROM sessions").fetchall()
                cur.executemany(
                    """INSERT INTO sessions(user_id,stage,payload,updated_at) VALUES(%s,%s,%s,%s)
                       ON CONFLICT(user_id) DO NOTHING""",
                    [tuple(r) for r in rows],
                )
                counts["sessions"] = len(rows)

            if table_exists(source, "user_profiles"):
                rows = source.execute(
                    "SELECT user_id,first_name,last_name,username,updated_at FROM user_profiles"
                ).fetchall()
                cur.executemany(
                    """INSERT INTO user_profiles(user_id,first_name,last_name,username,updated_at)
                       VALUES(%s,%s,%s,%s,%s) ON CONFLICT(user_id) DO NOTHING""",
                    [tuple(row) for row in rows],
                )
                counts["user_profiles"] = len(rows)

            if table_exists(source, "chat_messages"):
                rows = source.execute(
                    "SELECT chat_id,message_id,created_at FROM chat_messages"
                ).fetchall()
                cur.executemany(
                    """INSERT INTO chat_messages(chat_id,message_id,created_at)
                       VALUES(%s,%s,%s) ON CONFLICT(chat_id,message_id) DO NOTHING""",
                    [tuple(row) for row in rows],
                )
                counts["chat_messages"] = len(rows)

            if table_exists(source, "settings"):
                rows = [
                    tuple(r) for r in source.execute("SELECT key,value FROM settings").fetchall()
                    if r["key"] not in {"verification_channel_id", "verification_post_id"}
                ]
                if rows:
                    cur.executemany(
                        "INSERT INTO settings(key,value) VALUES(%s,%s) ON CONFLICT(key) DO NOTHING",
                        rows,
                    )
                counts["settings"] = len(rows)

            if table_exists(source, "deletion_tasks"):
                cols = {r["name"] for r in source.execute("PRAGMA table_info(deletion_tasks)")}
                rows = source.execute("SELECT * FROM deletion_tasks").fetchall()
                for row in rows:
                    cur.execute(
                        """INSERT INTO deletion_tasks(chat_id,message_id,reason,attempts,last_error,created_at,next_attempt_at)
                           VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(chat_id,message_id) DO NOTHING""",
                        (row["chat_id"], row["message_id"], row["reason"],
                         row["attempts"] if "attempts" in cols else 0,
                         row["last_error"] if "last_error" in cols else None,
                         row["created_at"],
                         row["next_attempt_at"] if "next_attempt_at" in cols else ""),
                    )
                counts["deletion_tasks"] = len(rows)

            if table_exists(source, "invite_links"):
                cols = {r["name"] for r in source.execute("PRAGMA table_info(invite_links)")}
                rows = source.execute("SELECT * FROM invite_links").fetchall()
                for row in rows:
                    delivery_status = row["delivery_status"] if "delivery_status" in cols else "pending"
                    notification_status = row["notification_status"] if "notification_status" in cols else "pending"
                    cur.execute(
                        """INSERT INTO invite_links(user_id,invite_link,expires_at,updated_at,delivery_status,notification_status)
                           VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT(user_id) DO NOTHING""",
                        (row["user_id"], row["invite_link"], row["expires_at"], row["updated_at"], delivery_status, notification_status),
                    )
                counts["invite_links"] = len(rows)

            if table_exists(source, "community_removal_tasks"):
                cols = {r["name"] for r in source.execute("PRAGMA table_info(community_removal_tasks)")}
                rows = source.execute("SELECT * FROM community_removal_tasks").fetchall()
                for row in rows:
                    cur.execute(
                        """INSERT INTO community_removal_tasks(user_id,attempts,last_error,created_at,next_attempt_at,action)
                           VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT(user_id) DO NOTHING""",
                        (row["user_id"],
                         row["attempts"] if "attempts" in cols else 0,
                         row["last_error"] if "last_error" in cols else None,
                         row["created_at"],
                         row["next_attempt_at"] if "next_attempt_at" in cols else "",
                         row["action"] if "action" in cols else "remove"),
                    )
                counts["community_removal_tasks"] = len(rows)

            if table_exists(source, "audit_events"):
                cols = {r["name"] for r in source.execute("PRAGMA table_info(audit_events)")}
                rows = source.execute("SELECT * FROM audit_events").fetchall()
                for row in rows:
                    fields = (
                        row["actor_id"], row["target_id"], row["event"],
                        row["detail"] if "detail" in cols else None,
                        row["created_at"],
                    )
                    if "id" in cols:
                        cur.execute(
                            """INSERT INTO audit_events(id,actor_id,target_id,event,detail,created_at)
                               VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT(id) DO NOTHING""",
                            (row["id"], *fields),
                        )
                    else:
                        cur.execute(
                            """INSERT INTO audit_events(actor_id,target_id,event,detail,created_at)
                               VALUES(%s,%s,%s,%s,%s)""", fields,
                        )
                counts["audit_events"] = len(rows)

            for table in ("deletion_tasks", "audit_events"):
                cur.execute(
                    f"SELECT setval(pg_get_serial_sequence('{table}', 'id')::regclass, "
                    f"GREATEST(COALESCE((SELECT MAX(id) FROM {table}), 1), 1), "
                    f"(SELECT COUNT(*) > 0 FROM {table}))"
                )
        target.commit()
        return counts
    except Exception:
        target.rollback()
        raise
    finally:
        source.close()
        target.close()


if __name__ == "__main__":
    sqlite_path = os.environ.get("SQLITE_SOURCE")
    database_url = os.environ.get("DATABASE_URL")
    if not sqlite_path or not database_url:
        print("Set SQLITE_SOURCE and DATABASE_URL.", file=sys.stderr)
        raise SystemExit(2)
    result = migrate(sqlite_path, database_url)
    print("Migration completed. Imported source row counts:")
    for table, count in result.items():
        print(f"  {table}: {count}")
    print("Legacy users.dob values were discarded; pending review evidence was preserved.")
