import asyncio
import time
from ark_memory.db import init_db, now_ts

# Configuration for E2E test
DB_PATH = "ark-memory.db"

async def simulate_interaction(mem_id: str, namespace: str):
    """Simulates interactions to increase frequency and importance."""
    for i in range(10):
        db = await init_db(DB_PATH)
        try:
            # Use the correct column names from SCHEMA in db.py
            await db.execute(
                "UPDATE memories SET frequency = frequency + 1, updated_at = ? WHERE id = ?",
                (now_ts(), mem_id)
            )
            if i % 2 == 0:
                await db.execute(
                    "UPDATE memories SET importance = importance + 0.1 WHERE id = ?",
                    (mem_id,)
                )
        finally:
            await db.close()
        await asyncio.sleep(0.05)

async def run_e2e_migration():
    print("Starting E2E Migration Validation...")
    db = await init_db(DB_PATH)
    try:
        # 1. Create a 'Working' memory item
        mem_id = "e2e_test_001"
        await db.execute(
            "INSERT INTO memories (id, tier, namespace, agent, kind, content, importance, frequency, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (mem_id, "working", "e2e_test", "tester", "fact", "Initial working memory", 0.1, 0, now_ts(), now_ts())
        )
        await db.commit()
        print(f"Created 'Working' memory: {mem_id}")

        # Verify initial state
        async with db.execute("SELECT tier FROM memories WHERE id = ?", (mem_id,)) as cursor:
            row = await cursor.fetchone()
            if row:
                print(f"Initial Tier: {row['tier']}") # Expected: working
            else:
                print("Error: Memory not found after insertion.")

        # 2. Promote to 'Episodic'
        print("Simulating interactions for Episodic promotion...")
        await simulate_interaction(mem_id, "e2e_test")
        
        # Trigger migration logic via subprocess since we can't easily import it in this script context
        import subprocess
        subprocess.run(["python", "-m", "ark_memory.migration", DB_PATH, "e2e_test"], check=True)

        async with db.execute("SELECT tier FROM memories WHERE id = ?", (mem_id,)) as cursor:
            row = await cursor.fetchone()
            if row:
                print(f"Tier after interactions & migration: {row['tier']}") # Expected: episodic or learned depending on threshold
            else:
                print("Error: Memory not found after migration.")

        # 3. Promote to 'Learned'
        if row and row['tier'] != "learned":
            print("Not learned yet, simulating more interactions...")
            await simulate_interaction(mem_id, "e2e_test")
            subprocess.run(["python", "-m", "ark_memory.migration", DB_PATH, "e2e_test"], check=True)

        async with db.execute("SELECT tier FROM memories WHERE id = ?", (mem_id,)) as cursor:
            row = await cursor.fetchone()
            if row:
                print(f"Final Tier after heavy interactions & migration: {row['tier']}") # Expected: learned
            else:
                print("Error: Memory not found after final migration.")

    finally:
        await db.close()

if __name__ == "__main__":
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(run_e2e_migration())
    finally:
        time.sleep(1)
        loop.close()
