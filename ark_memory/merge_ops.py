"""Shared merge validation + SQL fragments (stdlib-only; importable by BOTH
the FastAPI endpoint and the cron merge_apply worker so they cannot drift).

Safety invariants enforced here (plus caller responsibilities noted):
- never merge across namespaces;
- never merge with a tombstoned row or re-supersede an already-superseded old
  row (check_mergeable refuses both);
- self-merge and missing-row checks are the CALLER's job (they happen before
  rows are fetched in the endpoint / suggestion is collected in the worker);
- the SQL fragments are plain UPDATEs -- no hard deletes anywhere.
"""
from collections.abc import Mapping
from typing import Any


class MergeError(Exception):
    """Merge refusal with a stable machine-readable code.

    ``code`` is one of {"tombstoned", "cross_namespace", "already_superseded"};
    ``detail`` is a human-readable reason safe to surface in an HTTP response
    or a log line.
    """

    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def check_mergeable(old_row: Mapping[str, Any], new_row: Mapping[str, Any]) -> None:
    """Raise MergeError unless ``old_row`` may be superseded by ``new_row``.

    old_row/new_row: mappings with keys 'namespace', 'superseded_by' and
    'deleted_at' (each may be None or absent -- always read via .get). Codes
    are checked IN THIS ORDER: 'tombstoned' (either row deleted_at not None),
    'cross_namespace' (namespaces differ), 'already_superseded' (old row
    superseded_by not None). Returns None when mergeable. Self-merge and
    missing-row checks are the CALLER's job (they happen before rows are
    fetched in the endpoint).
    """
    if old_row.get("deleted_at") is not None or new_row.get("deleted_at") is not None:
        raise MergeError("tombstoned", "merge refused: one of the rows is tombstoned")
    if old_row.get("namespace") != new_row.get("namespace"):
        raise MergeError("cross_namespace", "cross-namespace merge refused")
    if old_row.get("superseded_by") is not None:
        raise MergeError("already_superseded", "old memory already superseded")


def auto_merge_reason(sim: float, new_id: str) -> str:
    """deleted_reason stamp for rows tombstoned by the auto-merge worker."""
    return f"auto-merged sim={sim} into={new_id}"


MERGE_SUPERSEDE_SQL = "UPDATE memories SET superseded_by = ?, updated_at = ? WHERE id = ?"
TOMBSTONE_SQL = "UPDATE memories SET deleted_at = ?, deleted_reason = ? WHERE id = ?"
MARK_APPLIED_SQL = (
    "UPDATE merge_suggestions SET status = 'merged', applied_at = ?, applied_by = 'auto'"
    " WHERE id = ?"
)
