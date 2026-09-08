import pytest
from ark_memory.tiering import identify_content_type, get_tier_transition

def test_identify_core_procedural():
    # Core and Procedural should be returned directly regardless of importance/frequency
    assert identify_content_type(0.1, "core", 1) == "core"
    assert identify_content_type(0.9, "procedural", 10) == "procedural"

def test_identify_learned():
    # Learned requires importance > 0.8 and frequency >= 3
    assert identify_content_type(0.9, "episodic", 3) == "learned"
    assert identify_content_type(0.9, "episodic", 2) == "episodic"  # Frequency too low
    assert identify_content_type(0.7, "episodic", 5) == "episodic"  # Importance too low

def test_identify_default():
    # Default should be episodic
    assert identify_content_type(0.5, "working", 1) == "episodic"

def test_tier_transition_working_to_episodic():
    # Working -> Episodic is automatic on interaction
    assert get_tier_transition("working", 0.5, 1) == "episodic"

def test_tier_transition_episodic_to_learned():
    # Episodic -> Learned if criteria met
    assert get_tier_transition("episodic", 0.9, 3) == "learned"
    # Stay episodic if not met
    assert get_tier_transition("episodic", 0.5, 1) == "episodic"

def test_tier_transition_stay():
    # Learned stays learned (manual promotion to core is explicit/not automated here)
    assert get_tier_transition("learned", 0.9, 3) == "learned"
    # Core stays core
    assert get_tier_transition("core", 1.0, 10) == "core"
