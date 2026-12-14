import unittest
import asyncio
import aiosqlite
import os
from ark_memory.db import init_db, new_id
from ark_memory.tiering import (
    identify_content_type,
    migrate_memories,
    promote_episodic_to_learned,
)

class TestMemoryTierTransitions(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db_path = "test_memory.db"
        self.db = await init_db(self.db_path)

    async def asyncTearDown(self):
        await self.db.close()
        if os.path.exists(self.db_path):
            os.remove(self.db_path)

    async def test_migration_working_to_episodic(self):
        """Verify batch migration from working to episodic."""
        # Setup: Insert 3 'working' memories (all non-default columns)
        for _ in range(3):
            await self.db.execute(
                "INSERT INTO memories (id, tier, namespace, agent, kind, content, metadata_json, importance, frequency, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (new_id(), 'working', 'test', None, 'fact', 'content', None, 0.5, 1, 123456789, 123456789)
            )
        await self.db.commit()

        count = await migrate_memories(self.db, 'working', 'episodic')
        self.assertEqual(count, 3)

        # Verify
        cur = await self.db.execute("SELECT count(*) FROM memories WHERE tier = 'episodic'")
        row = await cur.fetchone()
        self.assertEqual(row[0], 3)

    async def test_promotion_heuristic(self):
        """Verify heuristic promotion from episodic to learned."""
        # Setup: 2 memories that should promote, 1 that shouldn't (low frequency)
        memories = [
            ('id1', 'episodic', 0.9, 5), # Should promote
            ('id2', 'episodic', 0.9, 4), # Should promote
            ('id3', 'episodic', 0.9, 1)  # Should NOT promote (freq < 3)
        ]
        for mid, tier, imp, freq in memories:
            await self.db.execute(
                "INSERT INTO memories (id, tier, namespace, agent, kind, content, metadata_json, importance, frequency, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (mid, tier, 'test', None, 'fact', 'content', None, imp, freq, 123456789, 123456789)
            )
        await self.db.commit()

        count = await promote_episodic_to_learned(self.db, threshold_frequency=3, threshold_importance=0.8)
        self.assertEqual(count, 2)

        # Verify
        cur = await self.db.execute("SELECT tier FROM memories WHERE id = 'id1'")
        row1 = await cur.fetchone()
        self.assertEqual(row1[0], 'learned')

        cur = await self.db.execute("SELECT tier FROM memories WHERE id = 'id3'")
        row3 = await cur.fetchone()
        self.assertEqual(row3[0], 'episodic')

class TestFrequencyLiveLearnedBranch(unittest.IsolatedAsyncioTestCase):
    """Remediation Phase 2, criterion 4: frequency is LIVE on the retain
    write path -- a fresh row starts at frequency 1 and each near-dupe fold
    increments it (app._retain_one), so the learned branch of
    identify_content_type (tiering.py:25-26: importance > 0.8 AND
    frequency >= 3) is reachable in normal operation."""

    async def asyncSetUp(self):
        self.db_path = "test_memory_freq.db"
        self.db = await init_db(self.db_path)

    async def asyncTearDown(self):
        await self.db.close()
        if os.path.exists(self.db_path):
            os.remove(self.db_path)

    async def test_identify_learned_frequency_thresholds(self):
        """Pin the learned branch directly: freq 1-2 stays episodic,
        freq 3 at importance 0.9 is learned; importance exactly 0.8 does
        NOT qualify (strictly-greater comparison)."""
        self.assertEqual(identify_content_type(0.9, 'fact', 1), 'episodic')
        self.assertEqual(identify_content_type(0.9, 'fact', 2), 'episodic')
        self.assertEqual(identify_content_type(0.9, 'fact', 3), 'learned')
        self.assertEqual(identify_content_type(0.8, 'fact', 5), 'episodic')

    async def test_near_dupe_folds_reach_learned(self):
        """Simulate the retain fold UPDATE (frequency = frequency + 1,
        app.py:1419-1423) twice on an episodic row: after two folds the
        stored frequency crosses the learned threshold, identify_content_type
        agrees, and promote_episodic_to_learned (>= 0.8 / >= 3) promotes it."""
        await self.db.execute(
            "INSERT INTO memories (id, tier, namespace, agent, kind, content,"
            " metadata_json, importance, frequency, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (new_id(), 'episodic', 'test', None, 'fact', 'content', None,
             0.9, 1, 123456789, 123456789)
        )
        await self.db.commit()
        mid = (await (await self.db.execute("SELECT id FROM memories")).fetchone())[0]

        # still episodic at frequency 1 (pre-fold state)
        self.assertEqual(identify_content_type(0.9, 'fact', 1), 'episodic')

        # two near-dupe re-retains == two increments (freq 1 -> 3)
        for _ in range(2):
            await self.db.execute(
                "UPDATE memories SET frequency = frequency + 1 WHERE id = ?", (mid,)
            )
        await self.db.commit()
        freq = (await (await self.db.execute(
            "SELECT frequency FROM memories WHERE id = ?", (mid,))).fetchone())[0]
        self.assertEqual(freq, 3)
        self.assertEqual(identify_content_type(0.9, 'fact', freq), 'learned')

        # the heuristic engine agrees and promotes the stored row
        count = await promote_episodic_to_learned(self.db)
        self.assertEqual(count, 1)
        tier = (await (await self.db.execute(
            "SELECT tier FROM memories WHERE id = ?", (mid,))).fetchone())[0]
        self.assertEqual(tier, 'learned')


if __name__ == "__main__":
    unittest.main()
