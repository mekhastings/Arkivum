"""Universal pre-prompt hook - all agents share one memory server WAL.

Replicable: single file, no agent-specific code. Any agent just sets
ARK_MEMORY_URL (default http://127.0.0.1:8765) and calls:

  python -m ark_memory.hook --prompt "user question" --namespace world --limit 5

Or as opencode hook: command ["python","-m","ark_memory.hook","--prompt","{prompt}"]
The hook does targeted BM25 recall (AND) via HTTP to the memory server and prints:

  Relevant memories (world):
  - [core] world: content ...

All agents share the same DB on the memory server (single writer,
many readers, WAL); point ARK_MEMORY_URL at it (default localhost).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional


def _base_url() -> str:
    return (os.getenv("ARK_MEMORY_URL") or os.getenv("ARK_MEM_URL") or "http://127.0.0.1:8765").rstrip("/")


def _headers():
    h = {}
    k = os.getenv("ARK_API_KEY")
    if k:
        h["X-API-Key"] = k
    return h


_TIMEOUT = 0.5  # never block the agent > 500ms; on failure print a degraded marker
_RETRY_TIMEOUT = 4.0  # budget for the single cold-start retry (contract below)
_retry_spent = False  # module flag: ONE retry per PROCESS, never reset -- for
                      # long-lived library consumers this means one retry ever;
                      # accepted trade-off: cold start is a rare event.
# Amended latency contract: cold server measured ~3.2s first-query (findings
# doc; provenance external - UNVERIFIED in repo) and ~21s embedder-model cold
# load (app.py:60-64); the retry window 0.5+4.0=4.5s covers a cold HTTP server
# but NOT a cold embedder model. Worst-case fan-out (verified): inject_for_prompt
# issues up to 8 namespace recalls (resolved + world + coding + project:{slug} +
# up to 4 keyword namespaces music/art/visual-media/planning; the
# per-namespace recall loop in inject_for_prompt -- the len(all_mems) >= 10
# break there never fires when all return empty) plus 1 cross-namespace
# fallback recall (also in inject_for_prompt) = 9 urlopen calls.
# Worst case with the one-retry budget = 0.5 + 4.0 + 8x0.5 = ~8.5s per --prompt
# invocation. Connection-refused fails fast and is never retried (near-instant);
# a server that hangs long enough to burn 0.5s produces a connect-phase timeout,
# which _retryable() below classifies RETRYABLE -- so the worst sequence is
# 0.5 + 4.0 (first call, retried) + 8 x <=0.5s, never 9 x 0.5.
_degraded: list = []  # visible reasons, printed as "ark: degraded (...)" lines


def _mark_degraded(what: str, exc) -> None:
    _degraded.append(f"{what}: {type(exc).__name__}: {exc}")


def _retryable(exc) -> bool:
    """True iff exc is a timeout in any shape: raw TimeoutError (response
    phase) or URLError wrapping one (connect phase -- urllib wraps socket
    timeouts; socket.timeout aliases TimeoutError on the repo's >=3.11 floor,
    pyproject.toml:5). Any other URLError reason (ConnectionRefusedError, DNS)
    is NEVER retried: it fails fast."""
    return isinstance(exc, TimeoutError) or isinstance(
        getattr(exc, "reason", None), TimeoutError
    )


def recall(q: str, namespace: Optional[str] = None, tier: Optional[str] = None, limit: int = 10) -> list:
    """Targeted recall via the memory server REST API - shared memory."""
    global _retry_spent
    if not q or not q.strip():
        return []
    # keep q as-is, server does AND sanitization
    params = {"q": q.strip()[:500], "limit": str(limit)}
    if namespace:
        params["namespace"] = namespace
    if tier:
        params["tier"] = tier
    url = f"{_base_url()}/api/recall?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers=_headers())
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as r:
            data = json.loads(r.read().decode())
            return data.get("results", [])
    except urllib.error.HTTPError as exc:
        # server answered (401 after key rotation, 404, 5xx): degrade at once,
        # NEVER retry. HTTPError SUBCLASSES URLError so this clause must stay
        # first (repo pattern: _post_retain); its .reason is a status-message
        # string, which _retryable() would reject anyway.
        _mark_degraded("recall", exc)
        return []
    except (TimeoutError, urllib.error.URLError) as exc:
        if not _retry_spent and _retryable(exc):
            # cold start: retry exactly once at the longer budget, same Request.
            _retry_spent = True  # process-wide; never reset
            try:
                with urllib.request.urlopen(req, timeout=_RETRY_TIMEOUT) as r:
                    data = json.loads(r.read().decode())
                    return data.get("results", [])
            except Exception as retry_exc:
                _mark_degraded("recall", retry_exc)  # last exception wins
                return []
        _mark_degraded("recall", exc)
        return []
    except Exception as exc:
        _mark_degraded("recall", exc)  # any other exception: no retry
        return []


def boot(namespace: Optional[str] = None, limit: int = 10) -> list:
    """Boot memories for session start via /api/boot (importance * recency ranked)."""
    global _retry_spent
    params = {"limit": str(limit)}
    if namespace:
        params["namespace"] = namespace
    url = f"{_base_url()}/api/boot?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers=_headers())
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as r:
            data = json.loads(r.read().decode())
            return data.get("results", [])
    except urllib.error.HTTPError as exc:
        # server answered: degrade at once, never retry (see recall()).
        _mark_degraded("boot", exc)
        return []
    except (TimeoutError, urllib.error.URLError) as exc:
        if not _retry_spent and _retryable(exc):
            # shares the same one-retry-per-process budget as recall().
            _retry_spent = True
            try:
                with urllib.request.urlopen(req, timeout=_RETRY_TIMEOUT) as r:
                    data = json.loads(r.read().decode())
                    return data.get("results", [])
            except Exception as retry_exc:
                _mark_degraded("boot", retry_exc)
                return []
        _mark_degraded("boot", exc)
        return []
    except Exception as exc:
        _mark_degraded("boot", exc)  # any other exception: no retry
        return []


_RETAIN_TIMEOUT = 5.0  # explicit writes may take longer than the 0.5s recall cap
_SPOOL_MAX = 500       # bounded spool: keep the newest entries only


def _spool_path() -> str:
    p = os.getenv("ARK_SPOOL_PATH")
    if p:
        return p
    return os.path.join(os.path.expanduser("~"), ".ark", "spool.jsonl")


def _spool_append(payload: dict) -> None:
    """Phase 4: queue a failed retain as a JSON line; bounded to _SPOOL_MAX."""
    path = _spool_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    lines: list = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = [ln for ln in f.read().splitlines() if ln.strip()]
    except OSError:
        pass
    lines.append(json.dumps(payload, ensure_ascii=False))
    lines = lines[-_SPOOL_MAX:]
    # Per-process tmp name: two hook processes on one machine must never
    # write the SAME .tmp file -- concurrent writers to one tmp corrupt lines
    # that are silently dropped on read. os.replace stays atomic.
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, path)


def _post_retain(payload: dict, label: str = "remember") -> str:
    """POST one retain payload. Returns 'ok' (2xx: 201 new / 200 dup),
    'rejected' (422 never_persist -- permanent, must NEVER be retried), or
    'fail' (transport error / 5xx -- retryable, spool it). Never raises.
    `label` names the degraded-mark source for the 'fail' paths (default
    "remember"; the 422 singles fallback passes "spool_flush" so operators
    grepping the flush context find transport failures)."""
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"{_base_url()}/api/retain",
        data=data,
        headers={**_headers(), "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=_RETAIN_TIMEOUT) as r:
            r.read()
            return "ok"
    except urllib.error.HTTPError as exc:
        if exc.code == 422:
            # never_persist: server refused permanently; retrying poisons
            # the spool forever (see app.py /api/retain 422 contract).
            return "rejected"
        _mark_degraded(label, exc)
        return "fail"
    except Exception as exc:
        _mark_degraded(label, exc)
        return "fail"


_SPOOL_MARKER = "_endpoint"  # spool-line marker field; absent -> /api/retain
                             # (legacy entries), "/api/digest" -> session-end


def _post_digest(payload: dict, label: str = "session_end") -> tuple:
    """Phase 4: POST one session-digest payload to POST /api/digest (the
    auto-capture endpoint; WP-A owns the server side). Returns
    (status, captured): status in 'ok' (2xx), 'rejected' (422 terminal --
    same never_persist contract as _post_retain, never spooled), 'fail'
    (transport error / 5xx -- retryable, spool it). captured is the
    server's count from the 200 body ({"captured": N}); None when the body
    is missing/unparsable. Never raises. `label` names the degraded-mark
    source, mirroring _post_retain's convention."""
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"{_base_url()}/api/digest",
        data=data,
        headers={**_headers(), "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=_RETAIN_TIMEOUT) as r:
            body = r.read()
        captured = None
        try:
            captured = json.loads(body.decode()).get("captured")
        except Exception:
            pass  # unreadable body: still 'ok', captured stays None
        return "ok", captured
    except urllib.error.HTTPError as exc:
        if exc.code == 422:
            # terminal refusal: retrying would poison the spool forever
            # (same 422 contract as /api/retain).
            return "rejected", None
        _mark_degraded(label, exc)
        return "fail", None
    except Exception as exc:
        _mark_degraded(label, exc)
        return "fail", None


_BATCH_MAX = 100     # server contract: /api/retain_batch accepts 1-100 items
_BATCH_TIMEOUT = 15.0  # batches are slower than single retains; a timeout
                       # keeps the chunk for the next flush (dedup = idempotent)

# Post-hardening finding 7: 403 (forbidden) and 422 (unprocessable) are
# PERMANENT batch-wide refusals -- the server will refuse again, so neither
# is retried forever: 403 drops the chunk (degraded mark + stderr warning);
# 422 falls back to per-item singles so one malformed item cannot poison the
# rest of the chunk (see _spool_flush). 401 stays RETRYABLE: a misconfigured
# key can be fixed later, and exact-dedup makes re-sends idempotent.
# NOTE (M5): the single-vs-batch path asymmetry is deliberate -- a single
# retain 422 ('rejected') is terminal and never spooled; a batch-wide 422 is
# NOT treated as terminal for the chunk because FastAPI validates the whole
# RetainBatchRequest body before the endpoint runs, so ONE malformed item
# rejects all of them. _spool_flush therefore isolates per-item via a
# singles fallback (see below); a single 403 stays retryable pending a ruling.
_BATCH_PERMANENT_CODES = frozenset({403, 422})


def _post_retain_batch(payloads: list):
    """POST a retain batch. Returns {index: status} (status in created /
    duplicate / rejected / error), None on transport/retryable failure, or a
    {"__batch_rejected__": True, "code": ...} sentinel on batch-wide
    permanent refusal (403/422 -- finding 7). Never raises."""
    data = json.dumps({"items": payloads}).encode("utf-8")
    req = urllib.request.Request(
        f"{_base_url()}/api/retain_batch",
        data=data,
        headers={**_headers(), "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=_BATCH_TIMEOUT) as r:
            body = json.loads(r.read().decode())
        return {item.get("index"): item.get("status") for item in body.get("results", [])}
    except urllib.error.HTTPError as exc:
        if exc.code in _BATCH_PERMANENT_CODES:
            # permanent batch-wide refusal: caller drops the chunk
            return {"__batch_rejected__": True, "code": exc.code}
        _mark_degraded("spool_flush", exc)  # retryable (401/408/429/5xx)
        return None
    except Exception as exc:
        _mark_degraded("spool_flush", exc)
        return None


def _spool_flush() -> int:
    """Retry queued retains via POST /api/retain_batch (chunks of _BATCH_MAX);
    Phase 4: '_endpoint'-marked session-digest entries bypass the batch path
    and post one-by-one to /api/digest (marker stripped at POST time).
    Returns delivered count. Client contract (admin_guide.md): drop 'rejected'
    (never_persist) items permanently; 'error' items were NOT persisted and
    are re-sent on the next flush; a batch transport failure keeps the whole
    chunk, a batch-wide 403 drops it with a warning, and a batch-wide 422
    (FastAPI whole-body validation -- one bad item poisons the request) falls
    back to per-item singles so the good items still ship. Stdlib-only."""
    path = _spool_path()
    if not os.path.isfile(path):
        return 0
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = [ln for ln in f.read().splitlines() if ln.strip()]
    except OSError:
        return 0
    payloads: list = []
    for ln in lines:
        try:
            payloads.append(json.loads(ln))
        except json.JSONDecodeError:
            continue  # corrupt line: drop
    # Phase 4: session-end entries carry a '_endpoint' marker and have no
    # batch endpoint, so they are posted one-by-one to /api/digest below;
    # everything else (unmarked = legacy /api/retain shape) keeps the
    # existing batch path unchanged -- old spool files flush as before.
    retain_payloads: list = []
    digest_payloads: list = []
    for p in payloads:
        if isinstance(p, dict) and p.get(_SPOOL_MARKER) == "/api/digest":
            digest_payloads.append(p)
        else:
            retain_payloads.append(p)
    delivered = 0
    retry: list = []
    for payload in digest_payloads:
        # marker stripped at POST time so the server never sees it; the
        # retry copy KEEPS the marker so the next flush re-routes correctly.
        body = {k: v for k, v in payload.items() if k != _SPOOL_MARKER}
        result, _captured = _post_digest(body, label="spool_flush")
        if result == "ok":
            delivered += 1
        elif result == "fail":
            retry.append(payload)  # transport/5xx: re-spool for next flush
        # 'rejected' (422): terminal drop, same contract as the fresh path.
    for start in range(0, len(retain_payloads), _BATCH_MAX):
        chunk = retain_payloads[start:start + _BATCH_MAX]
        statuses = _post_retain_batch(chunk)
        if isinstance(statuses, dict) and statuses.get("__batch_rejected__"):
            code = statuses.get("code")
            if code == 422:
                # FastAPI validates the ENTIRE RetainBatchRequest body before
                # the endpoint runs (models.py RetainBatchRequest items), so
                # ONE malformed item (e.g. content > 10000 chars -- remember()
                # has no client-side cap -- or a bad namespace charset) rejects
                # the WHOLE batch with 422. Falling back to per-item singles
                # isolates the bad item (its per-item 422 -> 'rejected' drop)
                # and ships the good ones instead of destroying the chunk.
                # M6: _post_retain's own per-item degradation is the only
                # _mark_degraded activity here -- nothing extra is added.
                print(
                    "ark: batch rejected (HTTP 422) -- retrying items individually",
                    file=sys.stderr,
                )
                dropped = 0
                for payload in chunk:
                    result = _post_retain(payload, label="spool_flush")
                    if result == "ok":
                        delivered += 1
                    elif result == "fail":
                        retry.append(payload)
                    else:
                        # 'rejected' -> per-item 422 never_persist: permanent
                        # drop, but tallied -- a silent drop is
                        # operator-invisible, so one summary line goes out.
                        dropped += 1
                if dropped:
                    print(
                        f"ark: {dropped} item(s) permanently rejected -- dropped",
                        file=sys.stderr,
                    )
                continue
            # Other permanent code (403): keep the finding-7 drop posture, but
            # first mark degraded so operators get a visible signal.
            _mark_degraded(
                "spool_flush", RuntimeError(f"batch refused with HTTP {code}")
            )
            print(
                f"ark: batch rejected by server (HTTP {code}) "
                f"-- dropping chunk of {len(chunk)} item(s)",
                file=sys.stderr,
            )
            continue
        if statuses is None:
            # transport failure or retryable batch-wide HTTP error (401, 408,
            # 429, 5xx): keep the whole chunk -- a misconfigured key can be
            # fixed later and the items are idempotent via exact-dedup, so
            # nothing is lost. (Permanent 403/422 are handled above.)
            retry.extend(chunk)
            continue
        for i, payload in enumerate(chunk):
            status = statuses.get(i)
            if status in ("created", "duplicate"):
                delivered += 1
            elif status == "rejected":
                pass  # never_persist: permanent refusal, drop
            else:
                retry.append(payload)  # 'error' or unknown: re-send next flush
    remaining = [json.dumps(p, ensure_ascii=False) for p in retry[-_SPOOL_MAX:]]
    # Merge-on-rewrite: appends that landed DURING the network I/O window
    # above are not in this flush's original snapshot (`lines`), and a blind
    # rewrite from the stale snapshot would silently lose them (lost update,
    # no dead-letter). Re-read the spool and keep every line not present
    # verbatim in the snapshot, AFTER the retry lines (order: retries first,
    # then late-appends). A verbatim-duplicate line may be re-sent
    # redundantly -- safe, because the server exact-dedups retains.
    try:
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as f:
                current = [ln for ln in f.read().splitlines() if ln.strip()]
            snapshot = set(lines)
            late = [ln for ln in current if ln not in snapshot]
        else:
            late = []  # file vanished mid-flush: proceed with retries only
    except OSError:
        late = []  # unreadable mid-flush: proceed with retries only
    remaining.extend(late)
    try:
        if remaining:
            # Per-process tmp name: a concurrent _spool_append from another
            # process must never share this rewrite's tmp file.
            tmp = f"{path}.{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write("\n".join(remaining) + "\n")
            os.replace(tmp, path)
        else:
            os.remove(path)
    except OSError:
        pass
    return delivered


def remember(
    content: str,
    namespace: Optional[str] = None,
    kind: str = "fact",
    importance: float = 0.5,
    tier: str = "episodic",
    agent: Optional[str] = None,
) -> bool:
    """Phase 4: retain via REST with offline spool.

    On success any previously spooled entries are flushed first. On failure
    the payload is appended to ~/.ark/spool.jsonl (ARK_SPOOL_PATH overrides,
    for tests), bounded to the newest 500 entries. Stdlib-only.
    """
    if not content or not content.strip():
        return False
    payload = {
        "content": content.strip(),
        "namespace": namespace or _resolve_namespace(),
        "kind": kind,
        "importance": importance,
        "tier": tier,
    }
    if agent:
        payload["agent"] = agent
    result = _post_retain(payload)
    if result == "ok":
        _spool_flush()
        return True
    if result == "fail":
        _spool_append(payload)
    # "rejected" (422 never_persist) is permanent: never spool, never retry.
    return False


_DIGEST_TTL_DEFAULT = 604800  # 7 days; ARK_DIGEST_TTL env overrides


def digest(text: str, namespace: Optional[str] = None) -> bool:
    """WP-J1: retain a task-completion summary as kind=digest, tier=working.

    Pure client feature: same _post_retain machinery as remember(), so the
    spool-on-failure path works for free. Tier 'working' is one of the two
    client-legal tiers (server honors it per D5); ttl_seconds defaults to
    7 days (ARK_DIGEST_TTL overrides, clamped to >= 1) so stale digests
    expire from recall. Namespace follows the existing resolution convention
    (explicit arg > .ark-project > ARK_PROJECT > "world"), like remember().

    Prints exactly one outcome line to stdout, differentiated per result
    (EGM NIT-1): 'retained' on success; 'spooled (will retry on next
    success)' ONLY when the payload actually hit the retry spool;
    'rejected (server 422) -- dropped' on permanent refusal (nothing is
    spooled, so no retry is claimed); 'empty -- nothing stored' when there
    was no text to post.
    """
    if not text or not text.strip():
        print("ark: digest empty -- nothing stored")
        return False
    try:
        ttl = int(os.getenv("ARK_DIGEST_TTL", "") or _DIGEST_TTL_DEFAULT)
    except ValueError:
        ttl = _DIGEST_TTL_DEFAULT
    # EGM NIT-2: clamp non-positive TTLs -- 0/negative would create
    # expired-at-birth rows (or 422 on negative, models.py ttl_seconds ge=0).
    ttl = max(1, ttl)
    payload = {
        "content": text.strip(),
        "namespace": namespace or _resolve_namespace(),
        "kind": "digest",
        "importance": 0.5,
        "tier": "working",
        "ttl_seconds": ttl,
    }
    result = _post_retain(payload, label="digest")
    if result == "ok":
        _spool_flush()
        print("ark: digest retained")
        return True
    if result == "rejected":
        # 422 never_persist: permanent, never spool -- same as remember(),
        # but the message must not claim a pending retry (nothing was spooled).
        print("ark: digest rejected (server 422) -- dropped")
        return False
    _spool_append(payload)
    print("ark: digest spooled (will retry on next success)")
    return False


def session_end(text: str, namespace: str | None = None, turns: int = 20) -> bool:
    """Phase 4: session-end auto-capture -- post the bounded transcript tail
    to POST /api/digest; the server extracts claims (WP-A owns that side).

    Transcript bounding is a DELIBERATELY SIMPLE line-based choice: keep the
    LAST `turns` lines of the input (no transcript-format parsing; the server
    still truncates to its own budget). turns <= 0 falls back to 20.
    Namespace follows the existing resolution convention (_resolve_namespace,
    same as remember()/digest()). hook.py has no agent auto-detection, so
    agent is sent as explicit null, mirroring mcp.py's null passthrough.
    Reuses the retain spool machinery -- no new transport: transport/5xx
    spools the payload with an '_endpoint' marker so _spool_flush routes it
    back to /api/digest; 422 is terminal (never spooled). Never raises;
    prints exactly one outcome line to stdout (digest-mode style).
    """
    if not text or not text.strip():
        print("ark: session-end empty -- nothing stored")
        return False
    if turns <= 0:
        turns = 20
    lines = text.splitlines()
    bounded = "\n".join(lines[-turns:]).strip()
    if not bounded:
        print("ark: session-end empty -- nothing stored")
        return False
    payload = {
        "namespace": namespace or _resolve_namespace(),
        "agent": None,  # no agent resolution exists in hook.py; mcp.py sends null
        "transcript": bounded,
        "harness": "opencode",
    }
    result, captured = _post_digest(payload)
    if result == "ok":
        _spool_flush()
        if isinstance(captured, int) and not isinstance(captured, bool):
            print(f"ark: session-end captured {captured} claim(s)")
        else:
            print("ark: session-end captured (count unknown)")
        return True
    if result == "rejected":
        # 422 never_persist: terminal, never spool -- same contract as
        # remember()/digest(); must not claim a pending retry.
        print("ark: session-end rejected (server 422) -- dropped")
        return False
    _spool_append({**payload, _SPOOL_MARKER: "/api/digest"})
    print("ark: session-end spooled (will retry on next success)")
    return False


def _clean_content(s: str) -> str:
    """Strip file paths, SHA256, SETUP noise for clean inject."""
    import re as _re
    # remove Windows file paths C:\..., /srv/..., SHA256:...
    s = _re.sub(r"[A-Z]:\\[^\s]*", "", s)
    s = _re.sub(r"/srv/[^\s]*", "", s)
    s = _re.sub(r"SHA256:[^\s]*", "", s)
    s = _re.sub(r"ssh-ed25519\s+\S+", "", s)
    s = _re.sub(r"\s+", " ", s).strip()
    # remove SETUP noise: legacy setup-doc filenames (generic SETUP_*.md
    # pattern -- stays correct after host renames) + deploy unit reference
    s = _re.sub(r"SETUP_[A-Za-z0-9_.-]*\.md", "", s)
    s = s.replace("deploy/ark-memory.service", "").strip()
    return s[:280]


def format_memories(mems: list, header: str = "Relevant memories") -> str:
    if not mems:
        return ""
    # filter: importance >=0.4, dedupe, strip file noise, cap 10 entries
    cleaned = []
    seen_content = set()
    for m in mems:
        if m.get("importance", 0.5) < 0.4:
            continue
        raw = (m.get("content") or "").strip()
        # skip raw file-path memories
        if raw.startswith("C:\\") or "bench-readonly-ed25519.pub:1" in raw or "SHA256:" in raw:
            continue
        content = _clean_content(raw)
        if not content or content in seen_content:
            continue
        # skip very short or noisy
        if len(content) < 15:
            continue
        seen_content.add(content)
        cleaned.append({**m, "content": content})
        if len(cleaned) >= 10:
            break
    if not cleaned:
        return ""
    lines = [f"{header}:"]
    for m in cleaned:
        ns = m.get("namespace", "?")
        tier = m.get("tier", "?")
        content = m.get("content", "")
        # WP-H: per-row server "source" field; "vector" = ANN-leg-only low-confidence fill
        tag = " [vec]" if m.get("source") == "vector" else ""
        lines.append(f"- [{tier}] {ns}: {content}{tag}")
    return "\n".join(lines)


_STOPWORDS = {"what","is","are","who","how","to","on","my","a","an","the","in","for","of","and","or","do","does","did","be","am","you","your","me","us","we"}

def _keywords(q: str) -> str:
    """Extract keywords for targeted recall: remove stopwords, keep nouns/verbs."""
    toks = [t for t in q.lower().split() if t not in _STOPWORDS]
    # keep at least 1-2 keywords, fallback to original if all stopwords
    return " ".join(toks) if toks else q

def _slugify(s: str) -> str:
    import re as _re
    s = s.strip().lower().replace("_", "-")
    s = _re.sub(r"[^a-z0-9\-]+", "-", s)
    s = _re.sub(r"-+", "-", s).strip("-")
    return s[:64]


def _repo_tail(url: str) -> str:
    """Last path/colon segment of a git remote url, minus a trailing .git.
    Handles https://host/owner/repo.git, git@host:owner/repo.git, /path/to/repo."""
    return url.rstrip("/").split("/")[-1].removesuffix(".git").split(":")[-1]


def _git_origin_url(git_dir: str) -> str | None:
    """remote.origin.url read directly from .git/config (no git binary needed;
    same url-parse pattern as _detect_project). Handles .git being a gitdir
    pointer file (worktrees/submodules). Never raises."""
    import re as _re
    try:
        if os.path.isdir(git_dir):
            cfg = os.path.join(git_dir, "config")
        elif os.path.isfile(git_dir):
            target = None
            with open(git_dir, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if line.strip().startswith("gitdir:"):
                        target = line.split(":", 1)[1].strip()
                        break
            if not target:
                return None
            if not os.path.isabs(target):
                target = os.path.normpath(os.path.join(os.path.dirname(git_dir), target))
            cfg = target
        else:
            return None
        with open(cfg, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
    except Exception:
        return None
    m = _re.search(r'\[\s*remote\s+"origin"\s*\]\s*\n(.*?)(?=\n\s*\[|\Z)', text, _re.S)
    if not m:
        return None
    m2 = _re.search(r"(?m)^\s*url\s*=\s*(.+?)\s*$", m.group(1))
    return m2.group(1) if m2 else None


def _manifest_name(d: str) -> str | None:
    """First manifest name found in dir d: package.json ("@scope/pkg" -> "pkg"),
    pyproject.toml [project] name, Cargo.toml name, go.mod module last segment.
    Missing files / unparsable manifests are skipped. Never raises.
    Mirrors util._manifest_name (the hook never imports util)."""
    import re as _re
    try:
        pj = os.path.join(d, "package.json")
        if os.path.isfile(pj):
            with open(pj, "r", encoding="utf-8") as f:
                data = json.load(f)
            name = data.get("name") if isinstance(data, dict) else None
            if isinstance(name, str) and name.strip():
                name = name.strip()
                if name.startswith("@") and "/" in name:
                    name = name.split("/", 1)[1]
                return name
    except Exception:
        pass
    try:
        pp = os.path.join(d, "pyproject.toml")
        if os.path.isfile(pp):
            with open(pp, "r", encoding="utf-8", errors="replace") as f:
                text = f.read()
            m = _re.search(r"\[\s*project\s*\][^\[]*?\bname\s*=\s*[\"']([^\"']+)[\"']", text, _re.S)
            if m and m.group(1).strip():
                return m.group(1).strip()
    except Exception:
        pass
    try:
        cg = os.path.join(d, "Cargo.toml")
        if os.path.isfile(cg):
            with open(cg, "r", encoding="utf-8", errors="replace") as f:
                text = f.read()
            m = _re.search(r"\[\s*package\s*\][^\[]*?\bname\s*=\s*[\"']([^\"']+)[\"']", text, _re.S)
            if not m:
                m = _re.search(r"(?m)^\s*name\s*=\s*[\"']([^\"']+)[\"']", text)
            if m and m.group(1).strip():
                return m.group(1).strip()
    except Exception:
        pass
    try:
        gm = os.path.join(d, "go.mod")
        if os.path.isfile(gm):
            with open(gm, "r", encoding="utf-8", errors="replace") as f:
                text = f.read()
            m = _re.search(r"(?m)^\s*module\s+(\S+)", text)
            if m and m.group(1).strip():
                return m.group(1).strip().rstrip("/").split("/")[-1]
    except Exception:
        pass
    return None


def _derive_namespace(d: str) -> str | None:
    """Ladder steps 4-6 at the dir where the upward walk stopped: git origin
    remote -> manifest name -> basename, slugified as "project:<slug>".
    Returns None when nothing derivable (empty slug). Never raises."""
    git = os.path.join(d, ".git")
    if os.path.exists(git):
        url = _git_origin_url(git)
        if url:
            slug = _slugify(_repo_tail(url))
            if slug:
                return f"project:{slug}"
    name = _manifest_name(d)
    if name:
        slug = _slugify(name)
        if slug:
            return f"project:{slug}"
    slug = _slugify(os.path.basename(os.path.normpath(d)))
    return f"project:{slug}" if slug else None


def _resolve_namespace(explicit: Optional[str] = None) -> str:
    """Unified namespace derivation ladder, mirrored from util.resolve_namespace
    (inlined stdlib-only so the hook stays a single replicable file):

    1. explicit argument as-is.
    2. .ark-project ({"namespace": "<ns>", "version": 1}) found by a bounded
       upward walk from CWD (64 levels); the walk stops at the first dir
       containing .ark-project OR .git (.ark-project wins within a dir; a
       malformed .ark-project stops the walk).
    3. ARK_PROJECT env as-is.
    4. git origin remote of the walk-stop dir -> "project:<slug>".
    5. manifest name (package.json / pyproject.toml / Cargo.toml / go.mod)
       at the walk-stop dir -> "project:<slug>".
    6. basename of the walk-stop dir -> "project:<slug>".
    7. else "world".
    """
    if explicit and explicit.strip():
        return explicit.strip()
    base = os.getcwd()
    stop = base
    try:
        for _ in range(64):  # bounded upward walk; stops at .ark-project OR .git
            cand = os.path.join(base, ".ark-project")
            if os.path.isfile(cand):
                stop = base
                with open(cand, "r", encoding="utf-8") as f:
                    data = json.load(f)
                ns = (data or {}).get("namespace") if isinstance(data, dict) else None
                if isinstance(ns, str) and ns.strip():
                    return ns.strip()
                break  # malformed file: stop walking, fall through to env
            if os.path.exists(os.path.join(base, ".git")):
                stop = base
                break
            parent = os.path.dirname(base)
            if parent == base:
                break
            base = parent
    except Exception:
        pass  # unreadable/malformed .ark-project: fall through to env
    env = os.getenv("ARK_PROJECT")
    if env and env.strip():
        return env.strip()
    try:
        derived = _derive_namespace(stop)
    except Exception:
        derived = None
    return derived or "world"


def _detect_project() -> str | None:
    """Auto-detect project slug from env or cwd git. Scoped: only project:slug when in that project dir."""
    # explicit env wins
    env = os.getenv("ARK_PROJECT") or os.getenv("PROJECT_SLUG")
    if env and env.strip():
        slug = _slugify(env.strip())
        return slug if slug else None
    # try git remote origin -> repo name
    try:
        import subprocess

        # find git root
        root = None
        cwd = os.getcwd()
        # walk up 4 levels looking for .git
        for base in [cwd] + [os.path.join(cwd, *[".."] * i) for i in range(1, 5)]:
            cand = os.path.join(os.path.abspath(base), ".git")
            if os.path.exists(cand):
                root = os.path.abspath(base)
                break
        if root:
            # parse remote url
            proc = subprocess.run(["git", "config", "--get", "remote.origin.url"], cwd=root, capture_output=True, text=True, timeout=1)
            url = (proc.stdout or "").strip()
            if url:
                # handle https://github.com/owner/repo.git , git@github.com:owner/repo.git , /path/to/repo
                tail = url.rstrip("/").split("/")[-1].removesuffix(".git").split(":")[-1]
                slug = _slugify(tail)
                if slug:
                    return slug
            # fallback to directory name of git root
            slug = _slugify(os.path.basename(root))
            if slug and slug not in {"src", "repo", "ark", "ark-memory", "ark-mem"}:
                return slug
    except Exception:
        pass
    # fallback to cwd basename (project dir) if not generic
    try:
        base = _slugify(os.path.basename(os.getcwd()))
        if base and base not in {"home", "src", "repo", "projects", "work", "code", "tmp", "ark", "ark-memory"}:
            return base
    except Exception:
        pass
    return None


def inject_for_prompt(prompt: str, namespaces: list[str] | None = None, limit_per_ns: int = 2) -> str:
    """Main hook: recall for prompt across namespaces, return injection text. Filtered, deduped, no extra stuff.
    World/coding always span projects; project:slug is scoped via auto-detect (cwd git) or ARK_PROJECT env.
    """
    if not prompt or len(prompt.strip()) < 3:
        return ""
    # use keywords for recall, not full prompt with stopwords
    q = _keywords(prompt)
    if namespaces is None:
        # Phase 3: .ark-project / ARK_PROJECT namespace leads when set
        resolved = _resolve_namespace()
        namespaces = [] if resolved == "world" else [resolved]
        for d in ("world", "coding"):
            if d not in namespaces:
                namespaces.append(d)
        proj = _detect_project()
        if proj:
            namespaces.append(f"project:{proj}")
        low = prompt.lower()
        for kw, ns in [("music", "music"), ("lyric", "music"), ("art", "art"), ("visual", "visual-media"), ("plan", "planning")]:
            if kw in low and ns not in namespaces:
                namespaces.append(ns)

    all_mems = []
    seen = set()
    for ns in namespaces:
        # fetch 10 to allow filtering file-path noise down to clean entries
        mems = recall(q, namespace=ns, limit=10)
        for m in mems:
            mid = m.get("id")
            if mid not in seen:
                seen.add(mid)
                all_mems.append(m)
        if len(all_mems) >= 10:
            break

    if not all_mems:
        # fallback: search all but keep scoping - only global namespaces + detected project:slug
        # prevents project:other leaking into world queries
        proj_fb = _detect_project()
        mems = recall(q, namespace=None, limit=20)
        filtered = []
        for m in mems:
            ns = (m.get("namespace") or "").strip()
            if ns.startswith("project:"):
                if proj_fb and ns == f"project:{proj_fb}":
                    filtered.append(m)
            else:
                # global categories always allowed (world etc spans projects)
                filtered.append(m)
            if len(filtered) >= 10:
                break
        all_mems = filtered[:10]

    if not all_mems:
        return ""
    # format_memories will filter to 10 clean, importance>=0.4, no file paths
    return format_memories(all_mems)


def main():
    p = argparse.ArgumentParser(description="Ark Memory hook - auto-recall for any agent; all share one memory server (ARK_MEMORY_URL)")
    p.add_argument("--prompt", required=False, default="", help="user prompt to recall for")
    p.add_argument("--namespace", default=None, help="force namespace, else auto world+coding")
    p.add_argument("--limit", type=int, default=10, help="per-namespace limit (clean, filtered, cap 10)")
    p.add_argument("--boot", action="store_true", help="boot mode: recent memories, not recall")
    p.add_argument("--stdin", action="store_true", help="read prompt from stdin")
    p.add_argument("--remember", default=None, metavar="CONTENT",
                   help="retain content via REST; spools to ~/.ark/spool.jsonl on failure")
    p.add_argument("--digest", default=None, metavar="TEXT",
                   help="WP-J1: retain task-completion summary (kind=digest, tier=working, TTL=ARK_DIGEST_TTL)")
    p.add_argument("--session-end", nargs="?", const=True, default=False, metavar="FILE",
                   help="Phase 4: session-end auto-capture; FILE is the transcript "
                        "(stdin when FILE omitted); posts last --session-turns lines to /api/digest")
    p.add_argument("--session-turns", type=int, default=20,
                   help="max transcript lines to send with --session-end (<=0 falls back to 20)")
    args = p.parse_args()

    if args.session_end:
        # session_end() prints its own differentiated outcome line
        # (captured / spooled / rejected / empty -- digest-mode style);
        # main() must not add a blanket message. Unreadable file == empty
        # input: degrade-open to the 'empty' outcome, never raises.
        src = args.session_end
        if src is True:
            try:
                text = sys.stdin.read()
            except Exception:
                text = ""
        else:
            try:
                with open(src, "r", encoding="utf-8", errors="replace") as f:
                    text = f.read()
            except OSError:
                text = ""
        session_end(text, namespace=args.namespace, turns=args.session_turns)
        for reason in _degraded:
            print(f"ark: degraded ({reason})")
        return

    if args.digest is not None:
        # digest() prints its own differentiated outcome line (retained /
        # spooled / rejected / empty -- EGM NIT-1); main() must not add a
        # blanket message that would misreport rejected/empty results.
        digest(args.digest, namespace=args.namespace)
        for reason in _degraded:
            print(f"ark: degraded ({reason})")
        return

    if args.remember is not None:
        ok = remember(args.remember, namespace=args.namespace)
        print("ark: remembered" if ok else "ark: remember spooled (will retry on next success)")
        for reason in _degraded:
            print(f"ark: degraded ({reason})")
        return

    prompt = args.prompt
    if args.stdin:
        prompt = sys.stdin.read()

    if args.boot:
        # Phase 3: no explicit --namespace -> resolve .ark-project / ARK_PROJECT / world
        ns = args.namespace or _resolve_namespace()
        mems = boot(namespace=ns, limit=args.limit)
        out = format_memories(mems, header=f"Boot memories ({ns})")
        if out:
            print(out)
        for reason in _degraded:
            print(f"ark: degraded ({reason})")
        return

    if args.namespace:
        # use keywords for targeted recall even with explicit namespace
        q = _keywords(prompt) if prompt else prompt
        mems = recall(q, namespace=args.namespace, limit=args.limit)
        # fallback to prompt if keywords yields nothing and prompt different
        if not mems and q != prompt:
            mems = recall(prompt, namespace=args.namespace, limit=args.limit)
        out = format_memories(mems, header=f"Relevant memories ({args.namespace})")
    else:
        out = inject_for_prompt(prompt, limit_per_ns=args.limit)

    if out:
        # opencode hooks expect stdout to be injected as context
        print(out)
    for reason in _degraded:
        print(f"ark: degraded ({reason})")


if __name__ == "__main__":
    main()
