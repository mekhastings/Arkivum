"""Stdlib-only OpenAI-protocol chat client for the consolidation worker.

Single choke point for all LLM use in this codebase: every module that needs
an LLM goes through :func:`complete`. Degraded mode is structural, not
incidental (remediation plan line 95) -- if the LLM endpoint is missing,
refuses connections, times out, or returns anything unusable, this function
returns ``None`` and never raises, so callers can degrade-open without
scattered try/except blocks.

Environment (read AT CALL TIME so tests can monkeypatch):
    ARK_LLM_URL        base URL, default ``http://127.0.0.1:8080``
    ARK_LLM_MODEL      model name, default ``qwen4-35b-a3b``
    ARK_LLM_TIMEOUT_S  request timeout seconds (float), default ``30.0``

stdlib only: urllib.request, json, os, logging, time.
"""

from __future__ import annotations

import json
import logging
import os
import urllib.request

__all__ = ["complete"]

_LOG = logging.getLogger("ark_memory.llm_client")

# Documented defaults only -- env is read at call time via os.getenv.
_DEFAULT_URL = "http://127.0.0.1:8080"
_DEFAULT_MODEL = "qwen4-35b-a3b"
_DEFAULT_TIMEOUT_S = 30.0


def _timeout_s() -> float:
    raw = os.getenv("ARK_LLM_TIMEOUT_S", "")
    if not raw:
        return _DEFAULT_TIMEOUT_S
    try:
        value = float(raw)
    except ValueError:
        _LOG.warning("invalid ARK_LLM_TIMEOUT_S=%r; using default %s", raw, _DEFAULT_TIMEOUT_S)
        return _DEFAULT_TIMEOUT_S
    if value <= 0:
        _LOG.warning("ARK_LLM_TIMEOUT_S=%r not positive; using default %s", raw, _DEFAULT_TIMEOUT_S)
        return _DEFAULT_TIMEOUT_S
    return value


def complete(messages: list[dict], max_tokens: int = 512) -> str | None:
    """POST an OpenAI-protocol chat completion and return the content string.

    The single choke point for all LLM use; degraded mode is structural
    (plan line 95). Returns ``None`` on ANY failure -- connection refused,
    timeout, HTTP 4xx/5xx, malformed JSON body, missing keys, wrong types,
    empty content -- and never raises, so callers always have a safe
    degrade-open path (e.g. the consolidation worker defers the cluster).
    """
    url = os.getenv("ARK_LLM_URL", _DEFAULT_URL).rstrip("/") + "/v1/chat/completions"
    model = os.getenv("ARK_LLM_MODEL", _DEFAULT_MODEL)
    payload = json.dumps({"model": model, "messages": messages, "max_tokens": max_tokens}).encode()
    try:
        request = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=_timeout_s()) as response:
            data = json.loads(response.read().decode("utf-8"))
        content = data["choices"][0]["message"]["content"]
        if isinstance(content, str) and content:
            return content
        _LOG.warning("LLM response had empty/non-string content; treating as failure")
        return None
    except Exception as exc:  # noqa: BLE001 -- structural degrade-open contract
        _LOG.warning("LLM call failed (%s); returning None", exc)
        return None
