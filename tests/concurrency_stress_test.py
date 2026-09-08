import asyncio
import random
import time
import aiosqlite
from ark_memory.db import init_db, now_ts

# Configuration for stress test
CONCURRENT_AGENTS = 5
TOTAL_OPERATIONS_PER_AGENT = 20
DB_PATH = "ark-memory.db"

async def agent_task(agent_id):
    print(f"Agent {agent_id} starting...")
    # Use a single connection per agent to avoid excessive locking during init
    db = await init_db(DB_PATH)
    try:
        for i in range(TOTAL_OPERATIONS_PER_AGENT):
            mem_id = f"stress_{agent_id}_{i}"
            try:
                # Use a retry loop for database locks
                success = False
                retries = 5
                while not success and retries > 0:
                    try:
                        await db.execute(
                            "INSERT INTO memories (id, tier, namespace, agent, kind, content, importance, frequency, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (mem_id, "working", f"ns_{agent_id}", "stress_bot", "fact", "content", 0.1, i, now_ts(), now_ts())
                        )
                        await db.commit()
                        success = True
                    except aiosqlite.OperationalError as e:
                        if "locked" in str(e).lower():
                            retries -= 1
                            await asyncio.sleep(random.uniform(0.1, 0.3))
                        else:
                            raise e
            except Exception as e:
                print(f"Agent {agent_id} error on op {i}: {e}")
            
            await asyncio.sleep(random.uniform(0.01, 0.05))
        print(f"Agent {agent_id} finished.")
    except Exception as e:
        print(f"Agent {agent_id} critical error: {e}")
    finally:
        await db.close()

async def run_stress_test():
    import os
    if os.path.exists(DB_PATH):
        os.remove(DB_PATH)
    
    print(f"Starting concurrency stress test with {CONCURRENT_AGENTS} agents...")
    tasks = [agent_task(i) for i in range(CONCURRENT_AGENTS)]
    await asyncio.gather(*tasks)
    print("Stress test completed.")

async def test_run_stress_test():
    await run_stress_test()

async def test_run_stress_test():
    await run_stress_test()

async def test_run_stress_test():
    await run_stress_test()

if __name__ == "__main__":
    import asyncio
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(run_stress_test())
    finally:
        time.sleep(1)
        loop.close()
