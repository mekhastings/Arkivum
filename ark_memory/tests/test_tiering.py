import unittest
import asyncio
import aiosqlite
import os
from ark_memory.db import init_db, new_id
from ark_memory.tiering import migrate_memories, promote_episodic_to_learned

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

if __name__ == "__main__":
    unittest.main()
