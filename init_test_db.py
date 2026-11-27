import asyncio
import json
import random
from datetime import datetime
import aiosqlite
from ark_memory.db import init_db, new_id, now_ts
from ark_memory.tiering import promote_episodic_to_learned

async def simulate_interaction(db: aiosqlite.Connection):
    namespaces = ["coding", "world", "fiction", "planning"]
    kinds = ["fact", "instruction", "preference", "identity"]
    
    memories = []
    for i in range(50):
        ns = random.choice(namespaces)
        kind = random.choice(kinds)
        importance = round(random.uniform(0.1, 1.0), 2)
        frequency = random.randint(0, 5)
        content = f"Synthetic memory {i} in {ns}: some content about {kind}"
        
        mem_id = new_id()
        await db.execute(
            "INSERT INTO memories (id, tier, namespace, agent, kind, content, importance, frequency, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (mem_id, "working", ns, "sim_agent", kind, content, importance, frequency, now_ts(), now_ts())
        )
        memories.append({"id": mem_id, "ns": ns, "importance": importance, "frequency": frequency})

    for i in range(len(memories)):
        m = memories[i]
        if random.random() > 0.5:
            new_importance = round(m["importance"] + random.uniform(-0.1, 0.2), 2)
            new_frequency = m["frequency"] + (1 if random.random() > 0.7 else 0)
            await db.execute(
                "UPDATE memories SET importance = ?, frequency = ?, updated_at = ? WHERE id = ?",
                (new_importance, new_frequency, now_ts(), m["id"])
            )

    promoted = await promote_episodic_to_learned(db)
    print(f"Promoted {promoted} memories to 'learned' tier.")

    cur = await db.execute("SELECT tier, COUNT(*) FROM memories GROUP BY tier")
    results = await cur.fetchall()
    return results

async def main():
    db_path = "ark_memory.db"
    await init_db(db_path)
    
    print("Running simulation...")
    distribution = await simulate_interaction(db_path)
    
    cur = await db.execute("SELECT COUNT(*) FROM memories WHERE tier = 'working'")
    stuck_count = (await cur.fetchone())[0]

    print("\nFinal Distribution:")
    for row in distribution:
        print(f"Tier {row[0]}: {row[1]}")
    print(f"Stuck in Working: {stuck_count}")

    report = {
        "timestamp": datetime.now().isoformat(),
        "distribution": [dict(zip(['tier', 'count'], row)) for row in distribution],
        "stuck_working": stuck_count,
        "total_simulated": 50
    }
    
    with open("tuning_report.json", "w") as f:
        json.dump(report, f, indent=2)
    print("\nReport saved to tuning_report.json")

if __name__ == "__main__":
    asyncio.run(main())
