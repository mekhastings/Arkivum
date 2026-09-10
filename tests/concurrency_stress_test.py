import asyncio
import random
import time
from pathlib import Path
import aiosqlite
from ark_memory.db import init_db, now_ts

# Configuration for stress test
CONCURRENT_AGENTS = 50
TOTAL_OPERATIONS_PER_AGENT = 100
STRESS_DURATION_SECONDS = 30

async def agent_task(agent_id):
    path = f"ark-memory_{agent_id}.db"
    # Ensure we use a clean DB for each test run to avoid pollution
    if Path(path).exists():
        Path(path).unlink()
    
    db = await init_db(path)
    try:
        start_time = time.time()
        ops_done = 0
        while ops_done < TOTAL_OPERATIONS_PER_AGENT and (time.time() - start_time) < STRESS_DURATION_SECONDS:
            await db.execute(
                "INSERT INTO memories (id, tier, namespace, kind, content, importance, frequency, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (f"agent_{agent_id}_mem_{random.randint(0, 1000000)}", "episodic", "test", "fact", "content content content", random.random(), random.randint(1, 10), now_ts(), now_ts())
            )
            await db.commit()
            ops_done += 1
            if ops_done % 10 == 0:
                await asyncio.sleep(0.001)  # Yield to event loop
    except Exception as e:
        print(f"Agent {agent_id} error: {e}")
    finally:
        await db.close()

async def main():
    print(f"Starting stress test with {CONCURRENT_AGENTS} agents...")
    tasks = [agent_task(i) for i in range(CONCURRENT_AGENTS)]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    for i, res in enumerate(results):
        if isinstance(res, Exception):
            print(f"Task {i} failed with: {res}")
    print("Stress test complete.")

if __name__ == "__main__":
    asyncio.run(main())