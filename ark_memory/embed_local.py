# app.py may import embed_local; embed_local must never import app
from __future__ import annotations
import os
import threading

MODEL_ENV = "ARK_EMBED_LOCAL_MODEL"
MODEL_ID = os.getenv(MODEL_ENV, "nomic-ai/nomic-embed-text-v1.5-Q")
DIM = 768

_MODEL = None  # lazy singleton
_LOCK = threading.Lock()

PASSAGE_PREFIX = "search_document: "  # exact, trailing space
QUERY_PREFIX = "search_query: "  # exact, trailing space

def model_id() -> str:
    return os.environ.get(MODEL_ENV, "nomic-ai/nomic-embed-text-v1.5-Q")

def _get_model():
    global _MODEL
    if _MODEL is not None:
        return _MODEL
    with _LOCK:
        if _MODEL is not None:
            return _MODEL
        # [E-CAPS] bounded native threads (env-overridable; setdefault so an
        # operator export wins). Must run BEFORE the fastembed/onnxruntime
        # import so ORT reads them at session creation.
        os.environ.setdefault("OMP_NUM_THREADS", "2")
        os.environ.setdefault("ORT_INTRA_OP_NUM_THREADS", "2")
        from fastembed import TextEmbedding  # lazy import; never at module top
        _MODEL = TextEmbedding(model_name=MODEL_ID, cache_dir=os.getenv("FASTEMBED_CACHE_PATH") or None)
        return _MODEL

def _l2_normalize(vecs):
    # single owner of normalization; epsilon avoids div-by-zero
    import math
    out = []
    for v in vecs:
        n = math.sqrt(sum(x * x for x in v)) or 1e-12
        out.append([x / n for x in v])
    return out

def embed_passages(texts: list[str]) -> list[list[float]]:
    if not texts:
        return []  # empty passthrough, no model load
    model = _get_model()
    prefixed = [f"{PASSAGE_PREFIX}{t}" for t in texts]
    vecs = list(model.embed(prefixed))
    return _l2_normalize([list(map(float, v)) for v in vecs])

def embed_queries(texts: list[str]) -> list[list[float]]:
    if not texts:
        return []
    model = _get_model()
    prefixed = [f"{QUERY_PREFIX}{t}" for t in texts]
    vecs = list(model.embed(prefixed))
    return _l2_normalize([list(map(float, v)) for v in vecs])

def is_available() -> bool:
    try:
        _get_model()
        return True
    except Exception:
        return False
