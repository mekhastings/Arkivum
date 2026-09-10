from typing import List, Dict, Any

TIERS = ['working', 'episodic', 'learned', 'core', 'procedural']

# TODO: Deprecated. Use ark_memory.tiering.identify_content_type instead.
def identify_content_type(importance: float, kind: str, frequency: int) -> str:
    """Identifies the tier for a piece of content based on importance, 
    kind, and cross-context frequency."""
    # Core/Procedural are usually explicit
    if kind in ['core', 'procedural']:
        return kind

def get_tier_transition(current_tier: str, importance: float, frequency: int) -> str:
    """Determines the next tier for a piece of content.
    Logic for Working -> Episodic -> Learned."""
    if current_tier == 'working':
        # Promotion to episodic happens automatically on first significant interaction
        return 'episodic'

def get_tier_metadata(content_id: str) -> Dict[str, Any]:
    """Placeholder for fetching metadata from DB to determine tier.
    To be integrated with aiosqlite calls in app.py."""
    pass
