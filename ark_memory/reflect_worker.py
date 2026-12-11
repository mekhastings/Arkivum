#!/usr/bin/env python3
import sqlite3, json, time, requests, os, signal, tempfile, errno

# DB location: ARK_DB wins; otherwise ARK_DATA_DIR/memory.db (ARK_DATA_DIR
# defaults to ./data). No hardcoded server paths -- set env on the server.
DB_PATH = os.getenv("ARK_DB") or os.path.join(os.getenv("ARK_DATA_DIR", "data"), "memory.db")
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
    try:
        os.remove(LOCK_FILE)
    except FileNotFoundError:
        pass


signal.signal(signal.SIGTERM, lambda s, f: (release_lock(), exit(0)))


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

        # Phase 2: tombstoned memories must not flow into LLM prompts or the
        # persisted reflect result (guarded: pre-v4 DBs lack the column).
        cur.execute("PRAGMA table_info(memories)")
        _del = " AND deleted_at IS NULL" if "deleted_at" in [r[1] for r in cur.fetchall()] else ""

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
                            f"SELECT content FROM memories WHERE namespace=? AND tier='episodic'{_del} ORDER BY created_at DESC LIMIT 10",
                            (namespace,)
                        ).fetchall()
                    else:
                        memories = cur.execute(
                            f"SELECT content FROM memories WHERE tier='episodic'{_del} ORDER BY created_at DESC LIMIT 10"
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
