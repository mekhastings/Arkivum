import aiosqlite
import asyncio

async def main():
    db = await aiosqlite.connect('ark-memory.db')
    db.row_factory = aiosqlite.Row
    cursor = await db.execute('SELECT * FROM memories')
    rows = await cursor.fetchall()
    for row in rows:
        print(dict(row))
    await db.close()

if __name__ == "__main__":
    asyncio.run(main())