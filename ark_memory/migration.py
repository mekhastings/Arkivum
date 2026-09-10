import sqlite3
import logging
from typing import List
from datetime import datetime

# Configuration for Heuristic A
PROMOTION_THRESHOLD = 3

# Setup Logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[
        logging.FileHandler("migration_audit.log"),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

def log_migration_action(db, namespace: str, action_type: str, count: int, success: bool, dry_run: bool = False):
    """Records migration actions into the database audit table."""
    try:
        if not dry_run:
            db.execute(
                "INSERT INTO migration_audit (timestamp, namespace, action_type, count, success) VALUES (?, ?, ?, ?, ?)",
                (int(datetime.now().timestamp()), namespace, action_type, count, 1 if success else 0)
            )
            db.commit()
        else:
            logger.info(f"[Dry-run] Audit log skipped for: {action_type} ({count} items) in {namespace}")
    except Exception as e:
        logger.error(f"Failed to log migration audit: {e}")

def migrate_working_to_episodic(db, namespace: str, dry_run: bool = False) -> int:
    """Moves all 'working' data associated with the active context into the 'episodic' tier."""
    query = "UPDATE memories SET tier = 'episodic', updated_at = ? WHERE namespace = ? AND tier = 'working'"
    params = (int(datetime.now().timestamp()), namespace)
    
    logger.info(f"Action: Working -> Episodic | Namespace: {namespace} | Dry-run: {dry_run}")
    
    if dry_run:
        cursor = db.execute("SELECT COUNT(*) FROM memories WHERE namespace = ? AND tier = 'working'", (namespace,))
        count = cursor.fetchone()[0]
        logger.info(f"Dry-run complete. Would have moved {count} items.")
        return count
    
    db.execute(query, params)
    db.commit()
    # The triggers in db.py handle FTS5 synchronization automatically on update.
# NOTE: This is being transitioned to manual sync for production stability during migrations.

    logger.info(f"Moved items from Working to Episodic in {namespace}.")
    log_migration_action(db, namespace, "Working->Episodic", 0, True)
    return 0

def migrate_episodic_to_learned_heuristic_a(db, namespace: str, dry_run: bool = False) -> List[str]:
    """Heuristic A (Frequency): If a specific fact/preference is accessed > N times across different episodic contexts, it is promoted to 'Learned'."""
    query = "SELECT id FROM memories WHERE namespace = ? AND tier = 'episodic' AND frequency >= ?"
    cursor = db.execute(query, (namespace, PROMOTION_THRESHOLD))
    rows = cursor.fetchall()
    promoted_ids = [row[0] for row in rows]
    
    if not promoted_ids:
        logger.info(f"Action: Episodic -> Learned | Namespace: {namespace} | Dry-run: {dry_run} | Result: No items met criteria.")
        return []
    
    if dry_run:
        logger.info(f"Dry-run complete. Would have promoted {len(promoted_ids)} items to Learned via Heuristic A.")
        return promoted_ids
    
    placeholders = ', '.join(['?'] * len(promoted_ids))
    update_query = f"UPDATE memories SET tier = 'learned', updated_at = ? WHERE id IN ({placeholders})"
    db.execute(update_query, ([int(datetime.now().timestamp())] + promoted_ids))
    db.commit()
    
    log_migration_action(db, namespace, "Episodic->Learned", len(promoted_ids), True)
    return promoted_ids

def migrate_learned_to_core(db, memory_id: str, namespace: str, dry_run: bool = False) -> bool:
    """Explicit Promotion: Move data to 'Core' and remove from 'Learned'."""
    cursor = db.execute(
        "SELECT id FROM memories WHERE id = ? AND tier = 'learned' AND namespace = ?",
        (memory_id, namespace)
    )
    row = cursor.fetchone()
    
    if row:
        if dry_run:
            logger.info(f"Dry-run complete. Would have promoted memory {memory_id} to Core.")
            return True
            
        db.execute(
            "UPDATE memories SET tier = 'core', updated_at = ? WHERE id = ?",
            (int(datetime.now().timestamp()), memory_id)
        )
        db.commit()
        log_migration_action(db, namespace, f"Learned->Core({memory_id})", 1, True)
        return True
    
    logger.warning(f"Promotion failed: Memory {memory_id} not found in Learned tier for namespace {namespace}.")
    return False

def run_batch_migrations(db_path: str, namespaces: List[str], dry_run: bool = False):
    """Entry point for batch migration tasks."""
    if not namespaces:
        namespaces = ["*"]
    
    # Use standard sqlite3 connection - avoids the aiosqlite thread issue entirely.
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    logger.info(f"Starting migrations | Dry-run: {dry_run} | Target Namespaces: {namespaces}")
    
    try:
        for ns in namespaces:
            if ns == "*":
                cursor = conn.execute("SELECT DISTINCT namespace FROM memories")
                rows = cursor.fetchall()
                ns_list = [row[0] for row in rows if row[0]]
            else:
                ns_list = [ns]
            
            for current_ns in ns_list:
                logger.info(f"--- Processing Namespace: {current_ns} ---")
                migrate_working_to_episodic(conn, current_ns, dry_run)
                promoted = migrate_episodic_to_learned_heuristic_a(conn, current_ns, dry_run)
                if promoted:
                    logger.info(f"Promoted {len(promoted)} items to Learned via Heuristic A.")
        
        conn.commit()
        logger.info("Migration batch complete.")
    except Exception as e:
        logger.error(f"Migration failed: {e}")
        conn.rollback()
    finally:
        conn.close()

if __name__ == "__main__":
    import sys
    if len(sys.argv) < 3:
        print("Usage: python ark_memory/migration.py <db_path> <namespace1,namespace2,...> [--dry-run]")
    else:
        db_p = sys.argv[1]
        ns_input = sys.argv[2]
        namespaces = ns_input.split(",") if "," in ns_input else [ns_input]
        dry_run_flag = "--dry-run" in sys.argv
        run_batch_migrations(db_p, namespaces, dry_run=dry_run_flag)