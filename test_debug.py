import asyncio, aiosqlite, os
from ark_memory.db import SCHEMA, HDD_PRAGMAS, new_id

async def main():
    db = await aiosqlite.connect('test_debug4.db')
    for p in HDD_PRAGMAS:
        try:
            await db.execute(p)
        except Exception:
            pass
    
    # Full schema
    await db.executescript(SCHEMA)
    await db.commit()

    mid = new_id()
    await db.execute(
        'INSERT INTO memories (id,tier,namespace,agent,kind,content,metadata_json,importance,frequency,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
        (mid,'working','test',None,'fact','content',None,0.5,1,123456789,123456789)
    )
    await db.commit()
    
    cur = await db.execute("SELECT rowid FROM memories")
    rid = (await cur.fetchone())[0]
    print(f'Row: rowid={rid}')

    # Try standard DELETE syntax instead of FTS5 'delete' special command
    try:
        await db.execute("DELETE FROM memories_fts WHERE rowid=?", (rid,))
        await db.commit()
        print('Standard DELETE from FTS OK')
    except Exception as e:
        print(f'Standard DELETE FAILED: {type(e).__name__}: {e}')

    # Now test the full trigger replacement
    mid2 = new_id()
    await db.execute(
        'INSERT INTO memories (id,tier,namespace,agent,kind,content,metadata_json,importance,frequency,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
        (mid2,'working','test',None,'fact','content2',None,0.5,1,987654321,987654321)
    )
    await db.commit()
    
    cur = await db.execute("SELECT rowid FROM memories")
    rid2 = (await cur.fetchone())[0]

    # Replace triggers with DELETE-based versions
    try:
        await db.execute("DROP TRIGGER IF EXISTS memories_au")
        await db.execute("""CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE ON memories BEGIN
          DELETE FROM memories_fts WHERE rowid=old.rowid;
          INSERT INTO memories_fts(rowid, content, namespace, tier) VALUES (new.rowid, new.content, new.namespace, new.tier);
        END""")
        await db.commit()
        print('Trigger replacement OK')
        
        # Now try the update that was failing before
        cur = await db.execute("UPDATE memories SET tier='episodic' WHERE id=?", (mid2,))
        print(f'UPDATE with new trigger: rowcount={cur.rowcount}')
    except Exception as e:
        print(f'Trigger replacement or UPDATE FAILED: {type(e).__name__}: {e}')

    await db.close()
    os.remove('test_debug4.db')

asyncio.run(main())
