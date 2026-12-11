import asyncio
import json
from pathlib import Path
from typing import List, Dict, Any

import aiosqlite
from ark_memory.db import init_db, new_id, now_ts
from ark_memory.models import Tier

DB_PATH = Path("ark-memory.db")

    # Load core seeds from JSON file
CORE_SEEDS_PATH = Path("ark_memory/core_seeds.json")
if CORE_SEEDS_PATH.exists():
    with open(CORE_SEEDS_PATH, "r") as f:
        CORE_SEEDS = json.load(f)
else:
    CORE_SEEDS = []

# Sample data to seed (kept for backward compatibility or manual overrides)
SEED_DATA: List[Dict[str, Any]] = CORE_SEEDS + [
    {
        "namespace": "user_prefs",
        "tier": Tier.working,
        "kind": "preference",
        "content": "User prefers dark mode and high contrast UI.",
        "importance": 0.9,
        "metadata": {"ui_theme": "dark", "contrast": "high"}
    },
    {
        "namespace": "user_prefs",
        "tier": Tier.learned,
        "kind": "fact",
        "content": "User is a software engineer specializing in Python and Rust.",
        "importance": 0.8,
        "metadata": {"profession": "engineer"}
    },
    {
        "namespace": "session_context",
        "tier": Tier.working,
        "kind": "state",
        "content": "Currently debugging a race condition in the memory synchronization logic.",
        "importance": 0.7,
        "metadata": {"active_task": "debugging"}
    },
    {
        "namespace": "session_context",
        "tier": Tier.episodic,
        "kind": "event",
        "content": "User successfully deployed the first version of Arkivum to the memory server.",
        "importance": 0.6,
        "metadata": {"deployment_date": "2024-05-12"}
    },
    {
        "namespace": "global_facts",
        "tier": Tier.core,
        "kind": "fact",
        "content": "The system uses a WAL-based SQLite database for persistent memory storage.",
        "importance": 1.0,
        "metadata": {"architecture": "WAL"}
    },
    {
        "namespace": "global_facts",
        "tier": Tier.procedural,
        "kind": "instruction",
        "content": "To add a new memory, use the /api/retain endpoint with valid namespace and tier.",
        "importance": 0.95,
        "metadata": {"type": "documentation"}
    },
]

async def seed_database():
    print(f"Connecting to database at {DB_PATH}...")
    db = await init_db(DB_PATH)
    try:
        count = 0
        for item in SEED_DATA:
            id_val = new_id()
            await db.execute(
                """
                INSERT INTO memories (id, tier, namespace, agent, kind, content, metadata_json, importance, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    id_val,
                    item["tier"],
                    item["namespace"],
                    None,
                    item["kind"],
                    item["content"],
                    json.dumps(item.get("metadata", {})),
                    item["importance"],
                    now_ts(),
                    now_ts()
                )
            )
            count += 1
        await db.commit()
        print(f"Successfully seeded {count} memories.")
    except Exception as e:
        print(f"Error during seeding: {e}")
        await db.rollback()
    finally:
        await db.close()

if __name__ == "__main__":
    asyncio.run(seed_database())
