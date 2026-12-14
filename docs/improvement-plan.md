# Arkvium System Analysis & Improvement Plans (v14)

> **HISTORICAL DOCUMENT — frozen as-of-writing.** This plan describes work as
> it was scoped/completed at the time; it is not a live spec. Notably, the
> reflect pipeline it references (reflect_worker.py fixes, M-2/M-3/M-5/M-6)
> was **excised in remediation Phase 3** and replaced by the shipped nightly
> consolidation worker (`ark_memory/consolidate.py`, `python -m
> ark_memory.consolidate`). Content below is kept for history only — for
> current behavior see `docs/record_schema.md`, `tier_transition_logic.md`,
> and `AGENTS.md`.

## Changelog (v13 -> v14):

- **0a Fix**: Replaced fragile PowerShell array-index edits with regex-based Python replacement for robustness against whitespace/line changes.
- **0b Clarification**: Import fix retained -- `from __future__ import annotations` defers type evaluation at module load, but FastAPI's schema generation calls `typing.get_type_hints()` which resolves names from module namespace at runtime. Missing imports cause NameError during request validation.
- **B1 Fix (Phase 1a)**: Added explicit `import asyncio` and `import logging` placement instructions in app.py. Stats endpoint insertion point specified as exact line numbers (after line 343, before line 346).
- **B2 Fix (Phase 1b)**: Atomic claim pattern changed from single UPDATE-with-subquery to two-step SELECT-then-UPDATE-by-ID with `AND status='pending'` guard. Added TOCTOU re-check via `cur.rowcount`. SQLite does not guarantee deterministic row selection when ORDER BY is inside a subquery within UPDATE; the old pattern could update arbitrary rows or fail silently.
- **B3 Fix (Phase 1b)**: Schema migration verification now checks both column existence AND `reflect_dead_letter` table creation. Prevents silent failure if ALTER TABLE succeeds but CREATE TABLE fails.
- **B4 Fix (Phase 1b)**: Added cross-platform `_pid_alive()` helper for reflect_worker.py lock checking. `os.kill(pid, 0)` raises NotImplementedError on Windows; new function falls back to `tasklist` subprocess check. Uses `errno.ESRCH` instead of magic number `3`.
- **B5 Fix (Phase 1c)**: Chart.js imports specified at line 1 of ark-memory-browser.js with double-registration guard (`Chart._registered`). Class definition appended separately without duplicate import lines.
- **B6 Fix (Phase 1a)**: README.md update now includes exact markdown content with endpoint description, auth requirement, curl example, and full JSON response examples (200 success + empty + error cases).

## MAJOR fixes applied:
- **M-1**: Import placement clarified -- `import asyncio` after line 10, `import logging` after line 6 in app.py.
- **M-2**: TOCTOU race condition fixed in reflect_worker.py via `AND status='pending'` in UPDATE and rowcount re-check.
- **M-3**: Magic number `3` replaced with `errno.ESRCH` in `_pid_alive()`.
- **M-4**: Cron configuration clarified -- version-controlled script vs one-time deployment step on the memory server only.
- **M-5**: Test fixture `reflect_db` now includes production index `idx_reflect_status`.
- **M-6**: GET `/api/reflect/{rid}` preserves all original columns (additive fields only) for backward compatibility.

## Current Architecture Overview:

The system is a shared lightweight memory architecture that enables multiple AI agents to access the same persistent knowledge base using SQLite with WAL mode for concurrency. It features:
- Single writer (the memory server) and many readers via WAL
- Tiered data organization across working/episodic/learned/core/procedural layers
    - Working: temporary memories expiring after TTL values
    - Episodic/Learned: persistent knowledge patterns, decisions from agent interactions.
    - Core vs Learned distinction based on importance scoring/frequency

## Key Components:
1. **Storage Layer**: SQLite database with WAL mode for concurrency + FTS5 virtual tables (BM25 ranking)
2. **API Endpoints** (REST/MCP): `/api/retain`, `recall` and graph traversal (`graph_ego`)
3. **Memory Tiering System**: Automatic classification of memories into appropriate tiers
4. **Data Flow Logic:** Ingestion -> Storage with triggers -> Retrieval via BM25 + FTS
   - Graph windowed using BFS recursive CTE to limit nodes (hops=limit)

---

## Phase 0: Cleanup Tasks (Must Run Before Feature Work)

### 0a: Delete Duplicate Module

`ark_memory/logic.py` is byte-for-byte identical to `ark_memory/tiering.py`. Two standalone scripts import it directly; the app itself uses `tiering`. Update callers, then delete:

```powershell
# Step 1: Verify exactly which files import logic.py (should be only two)
Select-String -Path "<REPO_PATH>\*.py" -Pattern 'ark_memory\.logic' | Select-Object Path, LineNumber
# Expected output: init_test_db.py:7, tests/shadow_mode_sim.py:13

# Step 2: Update imports using regex-based replacement (robust against whitespace/line changes)
python -c "
import re
for path in [r'<REPO_PATH>\init_test_db.py', r'<REPO_PATH>\tests\shadow_mode_sim.py']:
    with open(path) as f: content = f.read()
    new_content = re.sub(
        r'from ark_memory\.logic import promote_episodic_to_learned',
        'from ark_memory.tiering import promote_episodic_to_learned',
        content
    )
    if new_content != content:
        with open(path, 'w') as f: f.write(new_content)
        print(f'Updated {path}')
    else:
        print(f'Skipped (no match): {path}')
"

# Step 3: Delete the duplicate file
Remove-Item ark_memory/logic.py
```

### 0b: Fix Pre-existing Import Bug (exact edit)

In `ark_memory/app.py`, add this line immediately after line 17 (after the tiering import):

```python
from .models import RetainRequest, Tier
```

**Why**: Both `RetainRequest` (used at line 191 as a Pydantic model parameter) and `Tier` (used at lines 226, 275 in query parameters) are referenced but never imported. With `from __future__ import annotations`, the module loads without error because type hints are deferred strings -- but Pydantic's runtime validation will raise `NameError` when parsing `/api/retain` request bodies or query parameters. This is a pre-existing bug that must be fixed before any other changes.

### 0c: Auth Guard Verification (Operational)

Ensure production systemd service has non-empty `ARK_API_KEY`. The existing `require_api_key()` dependency at `app.py:90-96` gates all `/api/*` routes. No code changes needed.

### 0d: Add TTL Cleanup Cron

Append to end of `deploy/cron-nightly.sh`:

```bash
# FTS5 delete trigger fires automatically on DELETE from memories table
sqlite3 /opt/ark-memory/memory.db "DELETE FROM memories WHERE ttl_seconds IS NOT NULL AND created_at + ttl_seconds < strftime('%s','now');" || true
sqlite3 /opt/ark-memory/memory.db "PRAGMA fts5_optimize(memories_fts);" || true
```

---

[EXECUTED] Phase 0: All cleanup tasks complete.
[EXECUTED] Phase 1a: /api/stats endpoint + tests + docs complete.
[EXECUTED] Phase 1b: Schema migration + reflect worker + updated endpoints complete.
[EXECUTED] Phase 1c: Timeline endpoint + Chart.js dashboard complete.

---

## Phase 1a: Memory Usage Statistics Dashboard [Priority High]

**Goal**: Add real-time monitoring of memory usage, agent interactions and tier distribution without affecting core functionality.

### Implementation Plan

- **File Changes:** `ark_memory/app.py`
    - Create new `/api/stats` endpoint using direct decorator pattern (consistent with existing codebase)
    - Use efficient SQL aggregations to avoid performance impact
    - Return total counts by Tier+Namespace + Agent interaction stats

### Step-by-step

1. **Add imports** in `ark_memory/app.py`:
   - After line 10 (`import aiosqlite`), insert new line: `import asyncio`
   - After line 6 (`from pathlib import Path`), insert new line: `import logging`

2. Insert the following block after line 343 (last line of `graph_ego` function) and before line 346 (`@app.post('/api/reflect')`):

```python
@app.get("/api/stats", dependencies=[Depends(require_api_key)])
async def get_stats(db=Depends(get_db)):
    try:
        stats = {}

        query_tier_ns = """
            SELECT m.tier, COALESCE(m.namespace, 'unknown') as ns, COUNT(*) count
            FROM memories AS m GROUP BY m.tier, COALESCE(m.namespace, 'unknown');
        """
        cur = await db.execute(query_tier_ns)
        tier_data = await cur.fetchall()
        stats['tier_counts'] = [dict(row) for row in tier_data]

        query_agents = """
            SELECT COALESCE(agent,'Unknown') as a, COUNT(*)
            FROM memories m GROUP BY agent;
        """
        cur2 = await db.execute(query_agents)
        agent_data = await cur2.fetchall()
        stats['agent_usage'] = [dict(r) for r in agent_data]

        return stats  # Flat JSON matching API conventions
    except Exception as e:
        logging.error(f"Stats endpoint failed: {e}")
        return {"tier_counts": [], "agent_usage": []}  # Graceful fallback
```

Note: This depends on `get_db()` setting `db.row_factory=aiosqlite.Row` which enables `dict(row)` conversion. The row factory is configured at app startup and applies to all async connections.

3. Test via curl call `curl http://localhost/api/stats -H "Authorization: Bearer <key>"` to verify response format.
4. Append the following block to `README.md` under a new heading `### /api/stats Endpoint`:

```markdown
#### `/api/stats` (GET)

Returns real-time memory usage statistics broken down by tier, namespace, and agent.

- **Auth**: Required (`Authorization: Bearer <key>` or `X-API-Key: <key>`)
- **Response**: Flat JSON object with two keys:
  - `tier_counts`: list of `{ "tier": str, "ns": str, "count": int }`
  - `agent_usage`: list of `{ "a": str, "count": int }`

**Example request:**
```bash
curl http://localhost/api/stats -H "Authorization: Bearer mysecret"
```

**Example response (200):**
```json
{
  "tier_counts": [
    { "tier": "working",   "ns": "coding",  "count": 142 },
    { "tier": "episodic",  "ns": "world",   "count": 87  },
    { "tier": "learned",   "ns": "coding",  "count": 34  }
  ],
  "agent_usage": [
    { "a": "opencode", "count": 198 },
    { "a": "codex",    "count": 65  },
    { "a": "Unknown",  "count": 0   }
  ]
}
```

**Example response when empty (200):**
```json
{ "tier_counts": [], "agent_usage": [] }
```

**Error responses:**
- `401` — Missing or invalid API key
- `500` — Internal error (returns same structure with empty lists)
```

**Verification:** Unit test using `httpx.AsyncClient` that `/api/stats` returns flat JSON with keys `tier_counts` (list of dicts with `tier`, `ns`, `count`) and `agent_usage` (list of dicts with `a`, count). Seed test DB by POSTing sample memories via the same client session before assertions. Verify both populated and null agent cases return correct COALESCE behavior. Add test function `test_stats_endpoint()` to `tests/test_contract.py`. Also verify unauthenticated access returns 401. Note: Stats endpoint reads from base `memories` table directly, not FTS5, so it remains accurate even if FTS5 needs rebuilding.

---

## Phase 1b: Enhanced Reflection Engine [Priority Medium]

**Goal**: Improve current stubbed reflection capability with LLM integration for knowledge synthesis.

### Implementation Plan

- **File Changes:** `ark_memory/app.py`, `ark_memory/db.py` (migration), `deploy/cron-nightly.sh`, new file `ark_memory/reflect_worker.py`, new file `ark_memory/schema_migration.py`
    - Extend reflect queue logic to use real model calls (Ollama default at `http://localhost:11434/api/generate`)
    - Add background worker as standalone cron script/process (NO asyncio.create_task in handlers)
    - Implement retry mechanisms and error handling for LLM failures

### Step-by-step

#### 1. Schema Migration

Create new file `ark_memory/schema_migration.py`:

```python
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
```

Replace the existing `lifespan()` function at lines 78-87 of app.py. Use exact old/new match:

**old** (lines 78-87):
```python
@asynccontextmanager
async def lifespan(app: FastAPI):  # type: ignore
    yield
    global _keepalive
    if _keepalive is not None:
        try:
            await _keepalive.close()
        except Exception:
            pass
        _keepalive = None
```

**new**:
```python
@asynccontextmanager
async def lifespan(app: FastAPI):  # type: ignore
    db_path = get_db_path()
    await asyncio.to_thread(apply_schema_migration, db_path)
    yield
    global _keepalive
    if _keepalive is not None:
        try:
            await _keepalive.close()
        except Exception:
            pass
        _keepalive = None
```

Note: Migration runs unconditionally (removed `_SHARED_MEM_URI` guard). The shared-memory URI path also needs migration because `init_test_db.py` and test fixtures use it. The migration function itself is idempotent -- it checks `user_version >= 2` before applying changes.

#### 2. Define LLM Contract

- **Provider**: Ollama (`http://localhost:11434/api/generate`)
- **Payload**: `{"model":"mistral","prompt":"Synthesize insights from these memories:\n\nGoal:\n<goal>\n\nContext:\n<memory_list>","stream":false,"temperature":0.7,"max_tokens":512}`
- **Response parsing**: extract `response` field from JSON, strip whitespace
- **Timeout**: 30s
- **Max retries**: 3 with exponential backoff (sleep 1s, 2s, 4s)
- Invalid/empty output treated as transient failure

#### 3. Create `ark_memory/reflect_worker.py` Standalone Script

```python
#!/usr/bin/env python3
import sqlite3, json, time, requests, os, signal, tempfile, errno

DB_PATH = os.getenv("ARK_DB", "/opt/ark-memory/memory.db")
LOCK_FILE = os.path.join(tempfile.gettempdir(), "ark-reflect.lock")
MAX_LOCK_AGE_SEC = int(os.getenv("ARK_LOCK_MAX_AGE", "300"))  # 5 min default, configurable
OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434/api/generate")
LLM_MODEL = os.getenv("ARK_LLM_MODEL", "mistral")

def _pid_alive(pid):
    """Cross-platform PID liveness check."""
    try:
        os.kill(pid, 0)
        return True
    except OSError as e:
        # errno.EPERM (1) = process exists but we lack permission; ESRCH (3) = no such process
        return e.errno != errno.ESRCH
    except (NotImplementedError, AttributeError):
        # Windows: use subprocess to check
        import subprocess
        try:
            subprocess.check_call(["tasklist", "/FI", f"PID eq {pid}"],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        except Exception:
            return False

def acquire_lock():
    if os.path.exists(LOCK_FILE):
        try:
            with open(LOCK_FILE) as f:
                parts = f.read().strip().split()
                pid, ts = int(parts[0]), float(parts[1])
                if time.time() - ts > MAX_LOCK_AGE_SEC or not _pid_alive(pid):
                    os.remove(LOCK_FILE)  # Stale lock removed
                    return True  # Proceed to acquire
            return False
        except (ValueError, ProcessLookupError):
            os.remove(LOCK_FILE)

    with open(LOCK_FILE, 'w') as f:
        f.write(f"{os.getpid()} {time.time()}")
    return True

def release_lock():
    try: os.remove(LOCK_FILE)
    except FileNotFoundError: pass

signal.signal(signal.SIGTERM, lambda s,f: (release_lock(), exit(0)))

def process_pending_jobs():
    if not acquire_lock():
        print("Worker already running or stale lock cleared")
        return
    conn = sqlite3.connect(DB_PATH)
    # Apply same pragmas as app to avoid WAL mode conflicts
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    cur = conn.cursor()

    try:
        # Two-step claim: SELECT pending IDs first, then UPDATE by ID.
        # This avoids SQLite's non-deterministic behavior with ORDER BY inside subquery UPDATE.
        cur.execute("""
            SELECT id, goal, namespace FROM reflect_queue
            WHERE status='pending' ORDER BY created_at ASC LIMIT 5
        """)
        candidates = cur.fetchall()

        if not candidates:
            return  # No work to do

        now = int(time.time())
        ids_to_claim = [row[0] for row in candidates]
        placeholders = ",".join("?" * len(ids_to_claim))
        cur.execute(
            f"UPDATE reflect_queue SET status='processing', updated_at=? WHERE id IN ({placeholders}) AND status='pending'",
            [now] + ids_to_claim
        )
        # Re-check: rows may have been claimed by another worker between SELECT and UPDATE (TOCTOU)
        affected = cur.rowcount
        if affected == 0:
            return  # All candidates already processed or claimed

        # Verify which IDs were actually claimed
        claimed_ids = [row[0] for row in cur.execute(
            f"SELECT id FROM reflect_queue WHERE id IN ({placeholders}) AND status='processing'",
            ids_to_claim
        ).fetchall()]

        # Filter candidates to only those we actually claimed
        claimed_set = set(claimed_ids)
        for job_id, goal, namespace in candidates:
            if job_id not in claimed_set:
                continue  # Another worker claimed this one
            attempts = 0
            last_error = None

            while attempts < 3:
                try:
                    # Fetch related memories scoped to the job's namespace
                    if namespace:
                        memories = cur.execute(
                            "SELECT content FROM memories WHERE namespace=? AND tier='episodic' ORDER BY created_at DESC LIMIT 10",
                            (namespace,)
                        ).fetchall()
                    else:
                        memories = cur.execute(
                            "SELECT content FROM memories WHERE tier='episodic' ORDER BY created_at DESC LIMIT 10"
                        ).fetchall()

                    memory_list = "\n".join([m[0] for m in memories]) if memories else "No recent episodic memories."

                    resp = requests.post(OLLAMA_BASE_URL, json={
                        "model": LLM_MODEL,
                        "prompt": f"Synthesize insights from these memories:\n\nGoal:\n{goal}\n\nContext:\n{memory_list}",
                        "stream": False, "temperature": 0.7, "max_tokens": 512
                    }, timeout=30)
                    result = resp.json().get("response", "").strip()

                    cur.execute("UPDATE reflect_queue SET status='done', result=?, attempts=?, error=? WHERE id=?",
                                (result, 0, None, job_id))
                    break  # Success
                except Exception as e:
                    last_error = str(e)
                    attempts += 1
                    if attempts < 3:
                        time.sleep(2 ** (attempts - 1))  # Exponential backoff: 1s, 2s, 4s

            if attempts >= 3:
                cur.execute("""INSERT INTO reflect_dead_letter(job_id, error_message, attempt_count, last_attempt_at)
                               VALUES(?,?,?,?)""", (job_id, last_error, attempts, int(time.time())))
                cur.execute("UPDATE reflect_queue SET status='failed', error=?, attempts=? WHERE id=?",
                            (last_error, attempts, job_id))

        conn.commit()
    except Exception as e:
        print(f"Worker error: {e}")
        conn.rollback()
    finally:
        release_lock()
        conn.close()

if __name__ == "__main__":
    process_pending_jobs()
```

#### 4. Update `/api/reflect` Endpoints

**Preserve POST `/api/reflect`** (lines 346-353 of app.py): Do NOT delete or replace this endpoint -- it creates reflect jobs. Update its response by replacing line 353:
- **old**: `"note": "reflect queued - worker will call LLM when ARK_LLM_BASE_URL healthy and runner idle (ionice -c3)"`
- **new**: `"note": "Waiting for processing"`

**Replace GET `/api/reflect/{rid}`** (lines 356-362) with enhanced status response:

```python
@app.get("/api/reflect/{rid}", dependencies=[Depends(require_api_key)])
async def reflect_status(rid: str, db=Depends(get_db)):
    cur = await db.execute("SELECT * FROM reflect_queue WHERE id=?", (rid,))
    row = await cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Job not found")

    d = dict(row)
    status = d['status']

    # Add status-specific fields while preserving all original columns (backward compatible).
    if status == 'pending':
        d['note'] = "Waiting for processing"
    elif status == 'processing':
        d['started_at'] = d['updated_at']
    elif status == 'done':
        result_preview = d['result'][:200] if d.get('result') else None
        d['result_preview'] = result_preview
        d['completed_at'] = d['updated_at']
    elif status == 'failed':
        d.setdefault('attempts', 0)
        d['last_attempt_at'] = d['updated_at']

    return d
```

**Replace GET `/api/reflect`** (lines 365-375) with enhanced list response:

```python
@app.get("/api/reflect", dependencies=[Depends(require_api_key)])
async def reflect_list(namespace: Optional[str] = None, db=Depends(get_db)):
    sql = "SELECT * FROM reflect_queue"
    params: list = []
    if namespace:
        sql += " WHERE namespace = ?"
        params.append(namespace)
    sql += " ORDER BY created_at DESC LIMIT 20"
    cur = await db.execute(sql, params)
    rows = await cur.fetchall()

    enriched = []
    for r in rows:
        d = dict(r)
        status = d['status']
        if status == 'done' and d.get('result'):
            d['result_preview'] = d['result'][:200]
            del d['result']  # Avoid sending full result in list view
        elif status == 'failed':
            d.setdefault('attempts', 0)
        enriched.append(d)

    return {"jobs": enriched}
```

All new fields are additive only; existing fields retain their exact names and types to maintain backward compatibility with existing consumers. The POST endpoint is preserved -- no breaking changes to job creation API.

#### 5. Cron Configuration

Two separate mechanisms (deploy on the memory server, Linux only):

**A. Nightly TTL cleanup + FTS optimize** — version-controlled in `deploy/cron-nightly.sh`:
```bash
# Append these lines to deploy/cron-nightly.sh (committed to repo)
sqlite3 /opt/ark-memory/memory.db "DELETE FROM memories WHERE ttl_seconds IS NOT NULL AND created_at + ttl_seconds < strftime('%s','now');" || true
sqlite3 /opt/ark-memory/memory.db "PRAGMA fts5_optimize(memories_fts);" || true
```

**B. Reflect worker every 15 minutes** — one-time deployment step on the memory server:
```bash
# Run this ONCE on the memory server (not committed to version control):
echo '*/15 * * * * /usr/bin/ionice -c3 python3 /opt/ark-memory/reflect_worker.py >> /var/log/ark-reflect.log 2>&1' | sudo tee -a /etc/crontab
```

Note: `ionice` is Linux-only; the dev machine is Windows but the memory server is Linux, so this works in production. For local Windows development testing, run `python reflect_worker.py` manually without `ionice`.

**Verification:** Integration testing via mocked Ollama responses using `unittest.mock.patch('requests.post')`. Verify dead-letter table captures permanently failed jobs (e.g., invalid JSON response). Test retry logic with simulated network timeouts. Confirm atomic claim prevents duplicate processing when two cron instances overlap. Test stale lock recovery after simulated crash. Add test fixture in `tests/conftest.py`:

```python
@pytest.fixture
def reflect_db():
    conn = sqlite3.connect(":memory:")
    cur = conn.cursor()
    cur.execute("""CREATE TABLE reflect_queue (
        id INTEGER PRIMARY KEY, namespace TEXT, goal TEXT,
        status TEXT DEFAULT 'pending', created_at INTEGER, updated_at INTEGER,
        result TEXT, error TEXT, attempts INTEGER DEFAULT 0
    )""")
    # Match production index from db.py line 59
    cur.execute("CREATE INDEX IF NOT EXISTS idx_reflect_status ON reflect_queue(status, created_at)")
    cur.execute("INSERT INTO reflect_queue VALUES (1, 'world', 'Summarize coding decisions', 'pending', 0, 0, NULL, NULL, 0)")
    conn.commit()
    yield conn
    conn.close()
```

---

## Phase 1c: Memory Visualization Dashboard [Priority Medium]

**Goal**: Provide visual dashboard showing memory relationships, agent activity over time.

### Implementation Plan

- **File Changes:** `ui/src/ark-memory-browser.js`, `ui/package.json`, `ui/index.html` + `ark_memory/app.py`
    - Add new `/api/stats/timeline` endpoint to return data in chart-ready format
    - Create HTML/CSS UI component for displaying stats using existing Vite build system and force-graph Web Component (NO React/Preact migration)
    - Include graph view that shows memory relationships over time

### Step-by-step

1. Extend `/api/stats` with timeline aggregation (`/api/stats/timeline`). Register this route immediately after `/api/stats`:

```python
@app.get("/api/stats/timeline", dependencies=[Depends(require_api_key)])
async def get_timeline(db=Depends(get_db)):
    cur = await db.execute("""
        SELECT strftime('%Y-%m-%d', datetime(created_at, 'unixepoch')) as day, COUNT(*)
        FROM memories GROUP BY day ORDER BY day DESC LIMIT 30;
    """)
    return {"timeline": [dict(row) for row in await cur.fetchall()]}
```

2. Add Chart.js dependency to `ui/package.json`: `"chart.js": "4.4.0"`. Then run `cd ui && npm install chart.js@4.4.0`.

   **Step 2a**: Insert these two lines at line 1 of `ui/src/ark-memory-browser.js` (before any existing code):
   ```javascript
   import { Chart, registerables } from 'chart.js';
   if (!Chart._registered) { Chart.register(...registerables); Chart._registered = true; }
   ```
   The guard prevents double-registration when multiple `<stats-dashboard>` elements render on one page.

   **Step 2b**: Append the following class at the END of `ui/src/ark-memory-browser.js`:

```javascript
export class StatsDashboard extends HTMLElement {
    constructor() { super(); this.attachShadow({ mode: 'open' }); }

    connectedCallback() {
        this.shadowRoot.innerHTML = `
            <style>
                .stats-container { display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 1rem; padding: 1rem; }
                @media (max-width: 768px) { .stats-container { grid-template-columns: 1fr; } }
                canvas { max-width: 100%; height: auto !important; }
            </style>
            <div class="stats-container">
                <canvas id="tierChart"></canvas>
                <canvas id="timelineChart"></canvas>
            </div>
        `;

        const apiKey = this.getAttribute('api-key') || localStorage.getItem('ark_api_key');
        fetch('/api/stats', { headers: apiKey ? { 'Authorization': `Bearer ${apiKey}` } : {} })
            .then(r => r.json())
            .then(data => {
                new Chart(document.getElementById('tierChart'), {
                    type: 'bar',
                    data: { labels: data.tier_counts.map(t=>t.ns), datasets: [{ label: 'Memories', data: data.tier_counts.map(t=>t.count) }] }
                });
            }).catch(e => console.error('Stats fetch failed:', e));

        fetch('/api/stats/timeline', { headers: apiKey ? { 'Authorization': `Bearer ${apiKey}` } : {} })
            .then(r => r.json())
            .then(data => {
                new Chart(document.getElementById('timelineChart'), {
                    type: 'line',
                    data: { labels: data.timeline.map(d=>d.day), datasets: [{ label: 'Daily Count', data: data.timeline.map(d=>d.count) }] }
                });
            }).catch(e => console.error('Timeline fetch failed:', e));
    }
}
customElements.define('stats-dashboard', StatsDashboard);
```

3. Update UI routing in `index.html` to include stats view tab/button that toggles visibility of the dashboard container. Add this HTML inside `<div id="app">`:

```html
<button onclick="document.getElementById('stats-panel').style.display=document.getElementById('stats-panel').style.display==='none'?'block':'none'">Stats</button>
<div id="stats-panel" style="display:none;">
    <stats-dashboard api-key=""></stats-dashboard>
</div>
```

Follow existing flexbox layout with `flex-wrap:wrap` responsive pattern. Breakpoints: mobile <768px (single column), tablet >=768px (2 columns), desktop >=1024px (full width).

4. Authentication: Extend `<ark-memory-browser>` component to accept `api-key` attribute and propagate it to all fetch calls within the component. New stats dashboard reads this attribute or falls back to localStorage key `ark_api_key`.

**Verification:** Manual testing that dashboard renders correctly and shows meaningful data. Verify responsive layout, no CORS/static-serving conflicts, and Chart.js loads without bundle size regressions. Test both authenticated and unauthenticated access paths. Confirm API key is read from component attribute first, then localStorage fallback. Register `/api/stats/timeline` route immediately after `/api/stats` (no parameterized routes exist currently, so ordering conflict is not a concern). Add contract test for timeline endpoint in `tests/test_contract.py`.

---

## Prioritization Matrix:

| Priority | Feature                        |
|--         |--|
| High      | Memory Usage Statistics Dashboard       |
| Medium    | Enhanced Reflection Engine              |
| Medium    | Memory Visualization/Dashboard          |

### Risks & Tradeoffs:
1. **Performance Impact**: All features must use efficient queries and not block main memory operations. Background workers run as separate processes to protect uvicorn event loop.
2. **Complexity Management:** Add functionality without breaking existing APIs or changing core data model
3. Dependency on external LLM services for reflection engine -- implement with fallbacks, dead-letter queues, and explicit timeout handling.

---

## Implementation Approach

### For Stats Dashboard (Highest Priority):
1. **Add route**: Create `/api/stats` endpoint in `app.py` using provided code snippet with auth guard
2. **Mount router**: Not needed -- uses direct decorator pattern consistent with existing codebase
3. **Test:** curl test with auth header + unit tests via httpx.AsyncClient
4. Update README.md with endpoint docs and example JSON responses

### For Reflection Engine (Medium Priority):
1. Run schema migration to add columns and dead-letter table via new `schema_migration.py` file called at app startup via updated lifespan()
2. Implement standalone `reflect_worker.py` script with Ollama integration, retry logic, error handling, and file locking
3. Modify `/api/reflect` endpoints to return actionable status updates without spawning background tasks
4. Add system crontab entry for periodic worker execution every 15 mins
5. Add unit tests covering mock LLM calls, retries, failure paths, and atomic claim behavior

---

## Deployment Checklist

These improvements will enhance operational visibility, knowledge synthesis capabilities while maintaining backward compatibility. All new endpoints follow existing API conventions and auth guards. No breaking changes to `/api/retain`, `/api/recall`, or `/api/graph_ego`. Existing test suite (`tests/test_contract.py`) must pass unchanged as regression gate.

Deployment to the memory server requires:
1. rsync of `reflect_worker.py` to `/opt/ark-memory/` (standalone script)
2. rsync of `schema_migration.py` with the Python package
3. `pip install requests>=2.31` on the memory server before cron activation (alternatively, replace `requests.post()` in reflect_worker.py with stdlib `urllib.request.urlopen()` — no third-party dep needed for a single HTTP call)
4. Add `"requests>=2.31"` to `[project].dependencies` in `pyproject.toml`
5. Verify systemd service restarts cleanly after lifespan() changes
