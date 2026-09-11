from typing import List, Dict, Any
import time
import uuid
from pathlib import Path

import aiosqlite

HDD_PRAGMAS = [
    "PRAGMA journal_mode=WAL;",
    "PRAGMA synchronous=NORMAL;",
    "PRAGMA temp_store=MEMORY;"
]

async def migrate_memories(db: aiosqlite.Connection, source_tier: str, target_tier: str) -> int:
    """Migrates memories from one tier to another and syncs FTS5 via triggers."""
    # Use an explicit transaction for the migration
    async with db.execute("BEGIN"):
        # 1. Update the tier in the main table
        cursor = await db.execute(
            "UPDATE memories SET tier = ? WHERE tier = ?",
            (target_tier, source_tier)
        )
        count = cursor.rowcount
        
        await db.commit()
    return count

async def promote_episodic_to_learned(db: aiosqlite.Connection, threshold_frequency: int = 3, threshold_importance: float = 0.8) -> int:
    """Promotes episodic memories to learned if they meet frequency and importance thresholds."""
    # Find IDs of memories that should be promoted
    cursor = await db.execute(
        "SELECT id FROM memories WHERE tier = 'episodic' AND frequency >= ? AND importance >= ?",
        (threshold_frequency, threshold_importance)
    )
    rows = await cursor.fetchall()
    ids = [row[0] for row in rows]
    
    if not ids:
        return 0
    
    # Update the tier to 'learned'
    placeholders = ', '.join(['?'] * len(ids))
    cursor = await db.execute(
        f"UPDATE memories SET tier = 'learned' WHERE id IN ({placeholders})",
        ids
    )
    count = cursor.rowcount
    await db.commit()
    return count

async def get_tier_transition(current_tier: str, importance: float, frequency: int) -> str:
    """Determines the next tier based on current state."""
    if current_tier == "working":
        if importance > 0.7 or frequency >= 3:
            return "episodic"
        return "working"
    elif current_tier == "episodic":
        if importance > 0.8 and frequency >= 3:
            return "learned"
        return "episodic"
    elif current_tier == "learned":
        # Learned memories stay learned unless explicitly cleared (not handled here)
        return "learned"
    else:
        return "general"

async def identify_content_type(importance: float, content_type: str, frequency: int) -> str:
    """Identifies the core procedural type of a memory."""
    if content_type == "core":
        return "core"
    if content_type == "procedural":
        return "procedural"
    if importance > 0.9 and frequency >= 5:
        return "core"
    if importance > 0.7 and frequency >= 3:
        return "procedural"
    return "general"
