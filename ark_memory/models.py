from enum import Enum
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


class Tier(str, Enum):
    working = "working"
    episodic = "episodic"
    learned = "learned"
    core = "core"
    procedural = "procedural"


class RetainRequest(BaseModel):
    # None = client did not specify a tier -> server policy decides.
    # Explicit working/episodic is honored; core/procedural/learned are
    # server-gated (kind / promotion) and logged+ignored -- see app.py retain (F3/D5).
    tier: Optional[Tier] = None
    namespace: str = Field(pattern=r"^[a-z0-9:_\-\.]+$", description="world|coding|music|art|visual-media|planning|project:slug")
    content: str = Field(min_length=1, max_length=10000)
    kind: str = Field(default="fact", max_length=32)
    agent: Optional[str] = Field(default=None, max_length=64)
    ttl_seconds: Optional[int] = Field(default=None, ge=0)
    metadata: Optional[Dict[str, Any]] = None
    importance: float = Field(default=0.5, ge=0.0, le=1.0)
    # Phase 2 provenance-lite: client-declared harness label (opencode|codex|
    # claude|custom...), recorded verbatim. Honest label only -- identity is
    # the shared API key, not device-level assurance.
    harness: Optional[str] = Field(default=None, max_length=64)


class RetainBatchRequest(BaseModel):
    # Phase 3 (Branch A, gate PASS 2026-12-07): serves the hook spool flush as
    # one request. Bounded: never unbounded write amplification (same
    # philosophy as the Branch B overflow rule -- the batch cap makes that
    # branch moot on this workload).
    items: List[RetainRequest] = Field(min_length=1, max_length=100)


class DigestRequest(BaseModel):
    # Phase 4 (plan 4.1): session-end digest auto-capture payload. The server
    # truncates the transcript to a budget BEFORE prompting (app.py
    # TRANSCRIPT_BUDGET_CHARS, keeps the tail); the generous body cap keeps
    # oversized client payloads a 422 instead of unbounded memory pressure.
    namespace: str = Field(pattern=r"^[a-z0-9:_\-\.]+$", description="world|coding|music|art|visual-media|planning|project:slug")
    agent: Optional[str] = Field(default=None, max_length=64)
    transcript: str = Field(min_length=1, max_length=200000)
    harness: Optional[str] = Field(default=None, max_length=64)


class FeedbackRequest(BaseModel):
    memory_id: str = Field(min_length=1, max_length=64)
    score: float = Field(ge=-1.0, le=1.0, description="thumbs: +1 up, -1 down")
    # Phase 4 (plan 4.1): optional correction text attached to a thumbs-down;
    # captured as a high-importance episodic claim when the vote lands.
    correction: Optional[str] = Field(default=None, max_length=2000)


class MergeRequest(BaseModel):
    old_id: str = Field(min_length=1, max_length=64, description="memory to supersede")
    new_id: str = Field(min_length=1, max_length=64, description="canonical memory to keep")


class RecallParams(BaseModel):
    q: str = Field(min_length=1, max_length=500)
    namespace: Optional[str] = None
    tier: Optional[Tier] = None
    limit: int = Field(default=20, ge=1, le=100)
    semantic: bool = False  # gated, requires vec (v1 false)


class GraphEgoParams(BaseModel):
    center: str = Field(description="entity id")
    hops: int = Field(default=2, ge=1, le=3)
    limit: int = Field(default=80, ge=1, le=200)
    namespace: Optional[str] = None
    min_weight: float = Field(default=0.0, ge=0.0)


class MemoryOut(BaseModel):
    id: str
    tier: Tier
    namespace: str
    agent: Optional[str]
    kind: str
    content: str
    metadata: Optional[Dict[str, Any]]
    importance: float
    created_at: int
    updated_at: int
    score: Optional[float] = None  # BM25 rank for recall
