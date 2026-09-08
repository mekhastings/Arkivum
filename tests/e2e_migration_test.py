import asyncio
import time
import uuid
from ark_memory.db import init_db, now_ts

# Configuration for E2E test
DB_PATH = "ark-memory-test.db"

async def simulate_interaction(db, mem_id: str):
    """Simulates interactions to increase frequency and importance using a persistent connection."""
    print(f"Starting simulation for {mem_id}...")
    for i in range(5):  # Reduced iterations to speed up test while still crossing thresholds
        try:
            await db.execute(
                "UPDATE memories SET frequency = frequency + 1, updated_at = ? WHERE id = ?",
                (now_ts(), mem_id)
            )
            if i % 2 == 0:
                await db.execute(
                    "UPDATE memories SET importance = importance + 0.1 WHERE id = ?",
                    (mem_id,)
                )
        except Exception as e:
            print(f"Error during simulation iteration {i}: {e}")
        await asyncio.sleep(0.01)
    print("Simulation complete.")

async def run_e2e_migration():
    print("Starting E2E Migration Validation...")
    db = await init_db(DB_PATH)
    try:
        # 1. Create a 'Working' memory item
        mem_id = f"test_{uuid.uuid4().hex[:8]}"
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
        await simulate_interaction(db, mem_id)
        
        # COMMIT AND CLOSE BEFORE SUBPROCESS TO PREVENT LOCKS
        await db.commit()
        await db.close()
        print("Database closed before migration subprocess.")

        import subprocess
        # Run the migration script as a separate process
        subprocess.run(["python", "-m", "ark_memory.migration", DB_PATH, "e2e_test"], check=True)

        # RE-OPEN CONNECTION TO VERIFY RESULTS
        db = await init_db(DB_PATH)
        try:
            async with db.execute("SELECT tier FROM memories WHERE id = ?", (mem_id,)) as cursor:
                row = await cursor.fetchone()
                if row:
                    print(f"Tier after interactions & migration: {row['tier']}") # Expected: episodic or learned
                else:
                    print("Error: Memory not found after migration.")

            # 3. Promote to 'Learned'
            if row and row['tier'] != "learned":
                print("Not learned yet, simulating more interactions...")
                await simulate_interaction(db, mem_id)
                await db.commit()
                await db.close()
                
                subprocess.run(["python", "-m", "ark_memory.migration", DB_PATH, "e2e_test"], check=True)

                # Re-open again for final verification
                db = await init_db(DB_PATH)
                async with db.execute("SELECT tier FROM memories WHERE id = ?", (mem_id,)) as cursor:
                    row = await cursor.fetchone()
                    if row:
                        print(f"Final Tier after heavy interactions & migration: {row['tier']}") # Expected: learned
                    else:
                        print("Error: Memory not found after final migration.")
        finally:
            await db.close()

    finally:
        pass

async def test_run_e2e_migration():
    await run_e2e_migration()

if __name__ == "__main__":
    import asyncio
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(test_run_e2e_migration())
    finally:
        time.sleep(1)
        loop.close()