import asyncio
import aiosqlite
import logging
from typing import List, Optional
from datetime import datetime
from pathlib import Path
from ark_memory.db import init_db, now_ts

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

async def log_migration_action(db: aiosqlite.Connection, namespace: str, action_type: str, count: int, success: bool, dry_run: bool = False):
    """Records migration actions into the database audit table."""
    try:
        if not dry_run:
            await db.execute(
                "INSERT INTO migration_audit (timestamp, namespace, action_type, count, success) VALUES (?, ?, ?, ?, ?)",
                (now_ts(), namespace, action_type, count, 1 if success else 0)
            )
            await db.commit()
        else:
            logger.info(f"[Dry-run] Audit log skipped for: {action_type} ({count} items) in {namespace}")
    except Exception as e:
        logger.error(f"Failed to log migration audit: {e}")

async def migrate_working_to_episodic(db: aiosqlite.Connection, namespace: str, dry_run: bool = False) -> int:
    """
    Moves all 'working' data associated with the active context into the 'episodic' tier.
    Tags with current timestamp and source thread (if available in metadata).
    """
    query = "UPDATE memories SET tier = 'episodic', updated_at = ? WHERE namespace = ? AND tier = 'working'"
    params = (now_ts(), namespace)
    
    logger.info(f"Action: Working -> Episodic | Namespace: {namespace} | Dry-run: {dry_run}")
    
    if dry_run:
        cursor = await db.execute("SELECT COUNT(*) FROM memories WHERE namespace = ? AND tier = 'working'", (namespace,))
        count = (await cursor.fetchone())[0]
        logger.info(f"Dry-run complete. Would have moved {count} items.")
        return count

    cursor = await db.execute(query, params)
    await db.commit()
    count = cursor.rowcount
    await log_migration_action(db, namespace, "Working->Episodic", count, True)
    return count

async def migrate_episodic_to_learned_heuristic_a(db: aiosqlite.Connection, namespace: str, dry_run: bool = False) -> List[str]:
    """
    Heuristic A (Frequency): If a specific fact/preference is accessed > N times 
    across different episodic contexts, it is promoted to 'Learned'.
    Returns list of IDs that were promoted.
    """
    # Find memories in episodic tier with frequency >= PROMOTION_THRESHOLD
    query = "SELECT id FROM memories WHERE namespace = ? AND tier = 'episodic' AND frequency >= ?"
    cursor = await db.execute(query, (namespace, PROMOTION_THRESHOLD))
    rows = await cursor.fetchall()
    promoted_ids = [row[0] for row in rows]

    if not promoted_ids:
        logger.info(f"Action: Episodic -> Learned | Namespace: {namespace} | Dry-run: {dry_run} | Result: No items met criteria.")
        return []

    if dry_run:
        logger.info(f"Dry-run complete. Would have promoted {len(promoted_ids)} items to Learned via Heuristic A.")
        return promoted_ids

    # Batch update to Learned tier
    placeholders = ', '.join(['?'] * len(promoted_ids))
    update_query = f"UPDATE memories SET tier = 'learned', updated_at = ? WHERE id IN ({placeholders})"
    await db.execute(update_query, ([now_ts()] + promoted_ids))
    await db.commit()
    
    await log_migration_action(db, namespace, "Episodic->Learned", len(promoted_ids), True)
    return promoted_ids

async def migrate_learned_to_core(db: aiosqlite.Connection, memory_id: str, namespace: str, dry_run: bool = False) -> bool:
    """
    Explicit Promotion: Move data to 'Core' and remove from 'Learned'.
    Constraint: Only immutable facts or global preferences are permitted in the Core tier.
    """
    # Check if it exists and is learned
    cursor = await db.execute(
        "SELECT id FROM memories WHERE id = ? AND tier = 'learned' AND namespace = ?",
        (memory_id, namespace)
    )
    row = await cursor.fetchone()
    
    if row:
        if dry_run:
            logger.info(f"Dry-run complete. Would have promoted memory {memory_id} to Core.")
            return True
            
        await db.execute(
            "UPDATE memories SET tier = 'core', updated_at = ? WHERE id = ?",
            (now_ts(), memory_id)
        )
        await db.commit()
        await log_migration_action(db, namespace, f"Learned->Core({memory_id})", 1, True)
        return True
    
    logger.warning(f"Promotion failed: Memory {memory_id} not found in Learned tier for namespace {namespace}.")
    return False

async def run_batch_migrations(db_path: str, namespaces: List[str], dry_run: bool = False):
    """
    Entry point for batch migration tasks.
    Supports multiple namespaces or a single one.
    """
    if not namespaces:
        namespaces = ["*"] # Default to all if list is empty? Or handle as error. 
        # For now, let's assume the user provides at least one namespace string.

    # NOTE: `async with await init_db(...)` (the previous form) awaits the
    # connection AND re-enters __aenter__, which restarts the aiosqlite worker
    # thread ("threads can only be started once") -- the module crashed on
    # every invocation. Plain await + finally-close is the correct shape.
    db = await init_db(db_path)
    try:
        logger.info(f"Starting migrations | Dry-run: {dry_run} | Target Namespaces: {namespaces}")

        for ns in namespaces:
            if ns == "*":
                # Fetch all unique namespaces from the database
                cursor = await db.execute("SELECT DISTINCT namespace FROM memories")
                rows = await cursor.fetchall()
                ns_list = [row[0] for row in rows if row[0]]
            else:
                ns_list = [ns]

            for current_ns in ns_list:
                logger.info(f"--- Processing Namespace: {current_ns} ---")

                # 1. Working -> Episodic (Contextual Archiving)
                count = await migrate_working_to_episodic(db, current_ns, dry_run)
                print(f"Moved {count} items from Working to Episodic.")

                # 2. Episodic -> Learned (Heuristic A)
                promoted = await migrate_episodic_to_learned_heuristic_a(db, current_ns, dry_run)
                if promoted:
                    print(f"Promoted {len(promoted)} items to Learned via Heuristic A.")
                else:
                    print("No items met promotion criteria for Heuristic A.")

        logger.info("Migration batch complete.")
    finally:
        await db.close()

if __name__ == "__main__":
    import sys
    # Usage: python ark_memory/migration.py <db_path> <namespace1,namespace2,...> [--dry-run]
    if len(sys.argv) < 3:
        print("Usage: python ark_memory/migration.py <db_path> <namespace1,namespace2,...> [--dry-run]")
    else:
        db_p = sys.argv[1]
        # Handle comma separated namespaces
        ns_input = sys.argv[2]
        namespaces = ns_input.split(",") if "," in ns_input else [ns_input]
        
        dry_run_flag = "--dry-run" in sys.argv
        
        asyncio.run(run_batch_migrations(db_p, namespaces, dry_run=dry_run_flag))
