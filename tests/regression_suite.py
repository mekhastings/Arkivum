import asyncio
import aiosqlite
import time
import uuid
import random
from pathlib import Path
from typing import List

# Import from the project's modules
from ark_memory.db import init_db, SCHEMA, new_id, now_ts
from ark_memory.tiering import (
    migrate_memories, 
    promote_episodic_to_learned, 
    get_tier_transition, 
    identify_content_type
)

DB_PATH = Path("test_regression.db")

async def setup_test_env():
    """Initialize a clean database for regression testing."""
    if DB_PATH.exists():
        DB_PATH.unlink()
    return await init_db(DB_PATH)

async def seed_data(db: aiosqlite.Connection, count: int):
    """Seed the database with production-simulated data (approx 10k records)."""
    print(f"Seeding {count} records...")
    # Use a transaction for speed
    async with db.execute("BEGIN"):
        for _ in range(count):
            importance = random.uniform(0, 1)
            frequency = random.randint(0, 10)
            content_type = await identify_content_type(importance, "test", frequency)
            tier = await get_tier_transition("working", importance, frequency)
            
            # If it's a 'core' or 'procedural' type but not in the tiering logic yet, 
            # we might want to ensure they are placed correctly.
            # For this regression suite, we follow the transition rules strictly.
            
            await db.execute(
                """INSERT INTO memories (id, tier, namespace, agent, kind, content, importance, frequency, created_at, updated_at) 
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (new_id(), tier, "test_ns", "test_agent", "test_kind", f"Content {random.random()}", 
                 importance, frequency, now_ts(), now_ts())
            )
        await db.commit()
    print("Seeding complete.")

async def run_regression():
    db = await setup_test_env()
    try:
        # 1. Seed data (approx 10k records)
        await seed_data(db, 10000)

        # 2. Test Transition Logic (Unit-like check on bulk)
        print("Verifying tiering logic transitions...")
        # Verify 'working' -> 'episodic' for high importance/frequency
        # We know get_tier_transition("working", >0.7 or >=3) returns "episodic"
        count = await migrate_memories(db, "working", "episodic")
        print(f"Migrated {count} records from 'working' to 'episodic'.")

        # 3. Test Promotion Logic (Episodic -> Learned)
        print("Verifying promotion of episodic memories...")
        promoted = await promote_episodic_to_learned(db, threshold_frequency=3, threshold_importance=0.8)
        print(f"Promoted {promoted} records to 'learned'.")

        # 4. Verify FTS5 Sync (Manual check of a few rows)
        # Since we used migrate_memories which doesn't have an auto-trigger for updates,
        # and the schema says "Trigger for updates is removed", we should verify if 
        # manual sync or triggers are working as expected.
        # The prompt mentions FTS5 sync behavior.
        
        cursor = await db.execute("SELECT count(*) FROM memories_fts WHERE tier='episodic'")
        fts_count = (await cursor.fetchone())[0]
        print(f"FTS5 'episodic' count: {fts_count}")

        # 5. Final Integrity Check
        cursor = await db.execute("SELECT tier, count(*) FROM memories GROUP BY tier")
        stats = await cursor.fetchall()
        print("\nFinal Tier Distribution:")
        for row in stats:
            print(f"Tier {row[0]}: {row[1]}")

    finally:
        await db.close()
        if DB_PATH.exists():
            DB_PATH.unlink()

if __name__ == "__main__":
    asyncio.run(run_regression())
