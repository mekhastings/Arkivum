import pytest
import os

@pytest.fixture(autouse=True)
async def _cleanup_keepalive():
    yield
    # Ensure shared-mem keeper doesn't leak / hang event loop.
    # Close keeper after each test that used shared-mem (no ARK_DB file override)
    # so next test gets a fresh isolated DB and pytest doesn't hang on exit.
    try:
        import ark_memory.app as appmod
        ka = getattr(appmod, "_keepalive", None)
        if ka is not None and not os.getenv("ARK_DB"):
            try:
                await ka.close()
            except Exception:
                pass
            appmod._keepalive = None
    except Exception:
        pass


import sqlite3 as _sqlite3


@pytest.fixture
def reflect_db():
    conn = _sqlite3.connect(':memory:')
    cur = conn.cursor()
    cur.execute("""CREATE TABLE reflect_queue (
        id TEXT PRIMARY KEY, namespace TEXT, goal TEXT,
        status TEXT DEFAULT 'pending', created_at INTEGER, updated_at INTEGER,
        result TEXT, error TEXT, attempts INTEGER DEFAULT 0
    )""")
    # Match production index from db.py line 59
    cur.execute('CREATE INDEX IF NOT EXISTS idx_reflect_status ON reflect_queue(status, created_at)')
    cur.execute("INSERT INTO reflect_queue VALUES (1, 'world', 'Summarize coding decisions', 'pending', 0, 0, NULL, NULL, 0)")
    conn.commit()
    yield conn
    conn.close()
