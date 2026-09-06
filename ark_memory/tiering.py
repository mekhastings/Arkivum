from typing import List, Dict, Any
import time

# Constants from memory_tiering_spec.md
TIERS = ['working', 'episodic', 'learned', 'core', 'procedural']

def identify_content_type(importance: float, kind: str, frequency: int) -> str:
    """
    Identifies the tier for a piece of content based on importance, 
    kind, and cross-context frequency.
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

def get_tier_metadata(content_id: str) -> Dict[str, Any]:
    """
    Placeholder for fetching metadata from DB to determine tier.
    To be integrated with aiosqlite calls in app.py.
    """
    pass
