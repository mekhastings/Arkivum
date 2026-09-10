import pytest
from ark_memory.tiering import identify_content_type, get_tier_transition

@pytest.mark.asyncio
async def test_identify_core_procedural():
    # Core and Procedural should be returned directly regardless of importance/frequency
    assert await identify_content_type(1.0, "core", 1) == "core"
    assert await identify_content_type(0.8, "procedural", 4) == "procedural"
    assert await identify_content_type(0.5, "general", 2) == "general"

@pytest.mark.asyncio
async def test_tier_transition_working_to_episodic():
    # Working -> Episodic is automatic on interaction if importance > 0.7 or frequency >= 3
    assert await get_tier_transition("working", 0.8, 1) == "episodic"
    assert await get_tier_transition("working", 0.5, 4) == "episodic"
    assert await get_tier_transition("working", 0.5, 1) == "working"

@pytest.mark.asyncio
async def test_tier_transition_episodic_to_learned():
    # Episodic -> Learned if importance > 0.8 and frequency >= 3
    assert await get_tier_transition("episodic", 0.9, 4) == "learned"
    assert await get_tier_transition("episodic", 0.7, 5) == "episodic"

@pytest.mark.asyncio
async def test_identify_content_type_logic():
    # Test the specific logic for content type identification
    assert await identify_content_type(0.1, "core", 1) == "general"
    assert await identify_content_type(0.95, "core", 6) == "core"
