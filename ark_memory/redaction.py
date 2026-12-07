"""Phase 1 (privacy at ingest): secret-scrim pass for /api/retain.

Decision artifact: the pattern inventory below is PINNED (v1) and was fixed
in the approved hardening plan before coding:

  PEM_KEY          PEM private key blocks (RSA/EC/OPENSSH/PGP/DSA, incl.
                   encrypted PEM blocks; a BEGIN with no END scrims to EOL)
  AWS_ACCESS_KEY   AWS access key ids (AKIA/ASIA/ABIA/ACCA + 16 chars)
  GITHUB_TOKEN     GitHub tokens (ghp_... classic, github_pat_... fine-grained)
  API_KEY          OpenAI/Anthropic style keys (sk- prefix, any length suffix)
  BEARER_TOKEN     Generic "Bearer <token>" Authorization values
  HEX_SECRET       Long hex secrets (>= 40 hex chars; NOTE: 40-hex git
                   commit hashes will also scrim -- accepted false positive,
                   scrims are type-tagged and greppable per plan risk note)

Explicitly NOT scrimmed (plan decision): filesystem paths. Paths are not
rejected/scrimmed at ingest because ordinary memories mention them; path
stripping stays at inject time (hook._clean_content).

Extension (plan risk mitigation -- "versioned + extensible, not hardcoded"):
set ARK_REDACT_PATTERNS to a JSON file path containing a list of
  {"name": "SLACK_TOKEN", "regex": "xox[bpas]-[A-Za-z0-9-]+"}
entries. Custom patterns are compiled at first use (cached), invalid
entries are logged and skipped. Custom scrims render as
[REDACTED:<NAME>].

Design notes:
- Scrim runs BEFORE content_hash in retain, so dedup operates on the
  stored (scrirmed) text: two different secrets in otherwise identical
  memories dedup to the same row instead of storing both.
- Rejection is banned (decision D3): the hook spool retries 4xx forever,
  so a rejected retain would poison-loop. Scrim-only it is.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading

PATTERN_SET_VERSION = "v1"  # bump when the pinned inventory below changes

# (type_tag, compiled regex). Order matters only for readability.
PINNED_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    # PEM private key blocks (with END), and BEGIN-only headers (to end of string)
    ("PEM_KEY", re.compile(
        r"-----BEGIN(?: [A-Z0-9 ]+)? PRIVATE KEY(?: BLOCK)?-----[\s\S]*?(?:-----END(?: [A-Z0-9 ]+)? PRIVATE KEY(?: BLOCK)?-----|$)"
    )),
    ("AWS_ACCESS_KEY", re.compile(r"\b(?:AKIA|ASIA|ABIA|ACCA)[0-9A-Z]{16}\b")),
    ("GITHUB_TOKEN", re.compile(r"\b(?:ghp_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{22,})\b")),
    ("API_KEY", re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}\b")),
    ("BEARER_TOKEN", re.compile(r"\bBearer\s+[A-Za-z0-9\-._~+/]{20,}={0,2}")),
    ("HEX_SECRET", re.compile(r"\b[0-9a-fA-F]{40,}\b")),
]

_extra_lock = threading.Lock()
_extra_patterns: list[tuple[str, re.Pattern[str]]] | None = None


def _load_extra() -> list[tuple[str, re.Pattern[str]]]:
    """Load optional custom patterns from ARK_REDACT_PATTERNS (JSON file)."""
    global _extra_patterns
    if _extra_patterns is not None:
        return _extra_patterns
    with _extra_lock:
        if _extra_patterns is not None:  # double-checked
            return _extra_patterns
        out: list[tuple[str, re.Pattern[str]]] = []
        path = os.environ.get("ARK_REDACT_PATTERNS")
        if path:
            try:
                with open(path, "r", encoding="utf-8") as f:
                    entries = json.load(f)
                if not isinstance(entries, list):
                    logging.warning("redaction: ARK_REDACT_PATTERNS=%s must contain a JSON list; ignoring", path)
                    entries = []
                for e in entries:
                    if not isinstance(e, dict):
                        logging.warning("redaction: skipping non-object custom pattern entry: %r", e)
                        continue
                    name, rx = e.get("name"), e.get("regex")
                    if not name or not rx:
                        logging.warning("redaction: skipping custom pattern entry missing name/regex: %r", e)
                        continue
                    try:
                        out.append((str(name), re.compile(str(rx))))
                    except re.error as exc:
                        logging.warning("redaction: skipping invalid custom pattern %s: %s", name, exc)
            except (OSError, json.JSONDecodeError) as exc:
                logging.warning("redaction: could not load ARK_REDACT_PATTERNS=%s: %s", path, exc)
        _extra_patterns = out
        return _extra_patterns


def reset_cache() -> None:
    """Test hook: force the custom-pattern cache to reload."""
    global _extra_patterns
    with _extra_lock:
        _extra_patterns = None


def active_patterns() -> list[tuple[str, re.Pattern[str]]]:
    """Full inventory: pinned + custom (custom first, so a custom pattern
    can shadow a broader pinned one, e.g. a slack-specific rule before
    HEX_SECRET)."""
    return _load_extra() + PINNED_PATTERNS


def scrim_content(text: str) -> tuple[str, list[str]]:
    """Replace every pattern match with [REDACTED:<TYPE>].

    Returns (scrubbed_text, sorted list of type tags that matched).
    Idempotent: scriming an already-scrimed string is a no-op because the
    replacement tokens do not match any pattern.
    """
    types: set[str] = set()
    # Iterate patterns in priority order over the progressively-scrimed
    # text (custom patterns first, then pinned). A single alternation pass
    # cannot attribute matches to their pattern type.
    out = text
    for name, rx in active_patterns():
        def _s(m: re.Match[str], _name: str = name) -> str:
            types.add(_name)
            return f"[REDACTED:{_name}]"
        out = rx.sub(_s, out)
    return out, sorted(types)