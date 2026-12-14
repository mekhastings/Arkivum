from typing import List, Dict, Any
import time
import aiosqlite
from .db import new_id

# Constants from memory_tiering_spec.md
TIERS = ['working', 'episodic', 'learned', 'core', 'procedural']

def identify_content_type(importance: float, kind: str, frequency: int) -> str:
    """
    Identifies the tier for a piece of content based on importance, 
    kind, and cross-context frequency.

    Note (remediation Phase 2): `frequency` is now live -- the retain
    write-path increments an existing row's frequency on every near-dupe
    re-retain (app._retain_one near-dupe probe), so the learned branch
    below (importance > 0.8 AND frequency >= 3) is reachable in normal
    operation. No logic change here; this note documents the wiring.
    """
    # Core/Procedural are usually explicit
    if kind in ['core', 'procedural']:
        return kind
    
    # Learned logic: High importance (>0.8) and high frequency across contexts
    if importance > 0.8 and frequency >= 3:
        return 'learned'
    
    # Default to episodic if not learned or core
    return 'episodic'

def get_tier_transition(current_tier: str, importance: float, frequency: int) -> str:
    """
    Determines the next tier for a piece of content.
    Logic for Working -> Episodic -> Learned.
    """
    if current_tier == 'working':
        # Promotion to episodic happens automatically on first significant interaction
        return 'episodic'
    
    if current_tier == 'episodic':
        if importance > 0.8 and frequency >= 3:
            return 'learned'
        return 'episodic'
    
    if current_tier == 'learned':
        # Promotion to core is manual/explicit in this spec, but we can flag it
        return 'learned'
        
    return current_tier

async def migrate_memories(db: aiosqlite.Connection, source_tier: str, target_tier: str) -> int:
    """
    Batch moves memories between tiers while preserving FTS5 indexes.
    The triggers in db.py handle the FTS5 index updates automatically 
    on UPDATE/DELETE of the 'memories' table.
    """
    cur = await db.execute(
        "UPDATE memories SET tier = ? WHERE tier = ?",
        (target_tier, source_tier)
    )
    count = cur.rowcount
    await db.commit()
    return count

async def promote_episodic_to_learned(db: aiosqlite.Connection, threshold_frequency: int = 3, threshold_importance: float = 0.8) -> int:
    """
    Heuristic engine: Promotes episodic memories to learned if they meet frequency/importance thresholds.
    This implements Heuristic A from tier_transition_logic.md.
    """
    cur = await db.execute(
        "UPDATE memories SET tier = 'learned' WHERE tier = 'episodic' AND importance >= ? AND frequency >= ?",
        (threshold_importance, threshold_frequency)
    )
    count = cur.rowcount
    await db.commit()
    return count

def get_tier_metadata(content_id: str) -> Dict[str, Any]:
    """
    Placeholder for fetching metadata from DB to determine tier.
    To be integrated with aiosqlite calls in app.py.
    """
    pass
