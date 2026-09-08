import asyncio
import aiosqlite
from ark_memory.db import init_db, now_ts

async def main():
    print("--- Testing Simple Increment ---")
    db = await init_db("ark-memory-test.db")
    try:
        # Try the exact query that failed in the test
        await db.execute(
            "UPDATE memories SET frequency = frequency + 1, updated_at = ? WHERE id = ?",
            (now_ts(), "test_28a678a9") # Using an ID from previous run or a known one
        )
        print("Update successful.")
    except Exception as e:
        print(f"Update failed: {e}")
    finally:
        await db.close()

    print("\n--- Testing Insert ---")
    db = await init_db("ark-memory-test.db")
    try:
        await db.execute(
            "INSERT INTO memories (id, tier, namespace, agent, kind, content, importance, frequency, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("debug_insert_test", "working", "e2e_test", "tester", "fact", "content", 0.5, 0, now_ts(), now_ts())
        )
        await db.commit()
        print("Insert successful.")
    except Exception as e:
        print(f"Insert failed: {e}")
    finally:
        await db.close()

if __name__ == "__main__":
    asyncio.run(main())