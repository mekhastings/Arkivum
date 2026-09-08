import sqlite3
from datetime import datetime

db_path = "ark-memory-test.db"
conn = sqlite3.connect(db_path)
cursor = conn.cursor()

# Create tables first since the file is new
cursor.executescript("""
CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY,
    tier TEXT CHECK(tier IN ('working', 'episodic', 'learned', 'core', 'procedural')),
    namespace TEXT,
    agent TEXT,
    kind TEXT,
    content TEXT,
    importance REAL DEFAULT 0.1,
    frequency INTEGER DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS migration_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp INTEGER,
    namespace TEXT,
    action_type TEXT,
    count INTEGER,
    success INTEGER
);
""")

# Insert a clean 'working' memory
now = int(datetime.now().timestamp())
cursor.execute("""
    INSERT INTO memories (id, tier, namespace, agent, kind, content, importance, frequency, created_at, updated_at) 
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
""", ("test_mem", "working", "e2e_test", "tester", "fact", "Test content", 0.1, 0, now, now))

conn.commit()
print("Database initialized and test memory inserted.")
conn.close()