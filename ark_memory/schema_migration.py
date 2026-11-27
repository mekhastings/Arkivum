import sqlite3


def apply_schema_migration(db_path):
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()

    # Check current schema version from PRAGMA
    cur.execute("PRAGMA user_version")
    current_version = cur.fetchone()[0] or 0

    if current_version >= 2:
        return  # Already applied

    try:
        cur.execute("BEGIN IMMEDIATE")
        cur.execute("PRAGMA busy_timeout=5000")
        cur.execute("ALTER TABLE reflect_queue ADD COLUMN result TEXT")
        cur.execute("ALTER TABLE reflect_queue ADD COLUMN error TEXT")
        cur.execute("ALTER TABLE reflect_queue ADD COLUMN attempts INTEGER DEFAULT 0")
        cur.execute("""CREATE TABLE IF NOT EXISTS reflect_dead_letter (
            id INTEGER PRIMARY KEY, job_id INTEGER REFERENCES reflect_queue(id),
            error_message TEXT, attempt_count INTEGER, last_attempt_at INTEGER
        )""")
        # Verify columns exist before setting version
        col_check = [row[1] for row in cur.execute("PRAGMA table_info(reflect_queue)").fetchall()]
        if 'result' not in col_check or 'error' not in col_check:
            raise RuntimeError("Migration verification failed -- missing columns")
        # Verify dead_letter table exists
        dl_exists = cur.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='reflect_dead_letter'"
        ).fetchone()
        if not dl_exists:
            raise RuntimeError("Migration verification failed -- reflect_dead_letter table missing")
        cur.execute("PRAGMA user_version = 2")
        conn.commit()
    except Exception as e:
        conn.rollback()
        raise RuntimeError(f"Schema migration failed: {e}")
