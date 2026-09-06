# Backend Architecture Map - Arkivum

## Persistence Layer (SQLite)
The system utilizes a high-concurrency SQLite configuration optimized for low-latency reads and reliable writes via WAL mode.

### Configuration Parameters
- **Journal Mode:** `WAL` (Write-Ahead Logging) is mandatory to allow concurrent readers while a single writer holds the lock. Verified in `ark_memory/db.py`.
- **Synchronous Mode:** `NORMAL` for optimal performance in WAL mode, ensuring integrity without the overhead of `FULL`. Verified in `ark_memory/db.py`.
- **Journal Size Limit:** Set to 33554432 bytes (32MB) to manage log growth. Verified in `ark_memory/db.py`.

### Core Schema Entities
- **memories**: The primary storage for all data points. Includes multi-tier classification (`working`, `episodic`, `learned`, `core`, `procedural`), namespace isolation, and importance scoring.
- **memories_fts**: FTS5 virtual table providing full-text search capabilities on content, namespace, and tier. Synchronized via triggers (`memories_ai`, `memories_ad`, `memories_au`).
- **memory_vec**: Storage for high-dimensional embeddings (BLOB).
- **entities & links**: Graph database structure representing relationships between memory nodes. Supports weighted edges and multi-labeling.
- **reflect_queue**: A state machine for the reflection engine, tracking goals through `pending`, `processing`, `done`, and `failed` statuses.

## Data Flow Summary
1. **Ingestion:** Data enters via API/MCP tools -> processed into `memories`.
2. **Indexing:** Triggers automatically update `memories_fts` for immediate recall availability.
3. **Retrieval:** 
    - **Semantic:** Vector search in `memory_vec`.
    - **Keyword:** FTS5 query on `memories_fts`.
    - **Relational:** Graph traversal via `entities` and `links`.
4. **Reflection:** The reflection engine polls `reflect_queue`, updates status, and triggers memory consolidation/retrieval as needed.

## Tiering Logic Integration (Task Chunk 2)
- **Learned vs Core Identification:** Implemented in `ark_memory/tiering.py` and integrated into the `/api/retain` endpoint in `ark_memory/app.py`.
- **Logic Flow:** Content is classified based on an importance score (>0.8) and frequency of appearance across contexts. "Core" content remains immutable constants, while "Learned" patterns are promoted from Episodic data.
- **Persistence Mapping:** The `retain` method now dynamically assigns the correct tier value to the `memories` table during insertion.