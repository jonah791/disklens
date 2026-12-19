"""Operation log facade for DiskLens (contract: docs/architecture.md §4.8).

Bridges the SQLite ``operations`` / ``operation_items`` rows and the
quarantine manifest:

* :func:`restore_operation` — move quarantined files back and flip matching
  ``operation_items`` rows from ``done`` to ``restored``;
* :func:`purge_quarantine` — permanently delete quarantined files and record
  the purge event in the operation summary (operation columns untouched).
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from typing import Any

from .quarantine import Quarantine

__all__ = ["list_operations", "operation_detail", "restore_operation", "purge_quarantine"]


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _path_key(path: str) -> str:
    return os.path.normcase(os.path.abspath(os.path.normpath(str(path))))


def _load_summary(op: dict[str, Any] | None) -> dict[str, Any]:
    raw = (op or {}).get("summary")
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_summary(store: Any, op_id: int, summary: dict[str, Any]) -> None:
    store.update_operation(op_id, summary=json.dumps(summary, ensure_ascii=False))


def list_operations(store: Any) -> list[dict[str, Any]]:
    return store.list_operations()


def operation_detail(store: Any, op_id: int) -> dict[str, Any]:
    return {"operation": store.get_operation(op_id), "items": store.list_operation_items(op_id)}


def restore_operation(store: Any, op_id: int, quarantine: Quarantine) -> dict[str, Any]:
    """Restore a quarantine operation and sync DB item statuses.

    Only ``mode == "quarantine"`` operations are restorable.  ``"mixed"``
    (created by ``execute(mode=None)``) is also accepted when a quarantine
    manifest exists for it, because such an operation can contain quarantined
    candidates alongside other methods.
    """
    op = store.get_operation(op_id)
    if op is None:
        return {"restored": 0, "failed": 0, "items": [], "error": f"operation {op_id} not found"}
    mode = op.get("mode")
    if mode != "quarantine":
        if not (mode == "mixed" and quarantine.manifest(op_id) is not None):
            return {
                "restored": 0,
                "failed": 0,
                "items": [],
                "error": "only quarantine operations can be restored",
            }

    res = quarantine.restore_operation(op_id)
    res.setdefault("restored", 0)
    res.setdefault("failed", 0)
    res.setdefault("items", [])
    res.setdefault("error", None)

    if res.get("restored"):
        rows = store.list_operation_items(op_id)
        used: set[int] = set()
        for item in res.get("items", []):
            if item.get("status") not in ("restored", "done"):
                continue
            orig = item.get("path") or item.get("orig_path")
            if not orig:
                continue
            key = _path_key(orig)
            for row in rows:
                if row["id"] in used or row.get("status") != "done":
                    continue
                candidates = [row.get("path") or "", row.get("orig_path") or ""]
                if any(c and _path_key(c) == key for c in candidates):
                    store.update_operation_item(row["id"], status="restored")
                    used.add(row["id"])
                    break

        summary = _load_summary(store.get_operation(op_id))
        history = summary.get("restores")
        if not isinstance(history, list):
            history = []
        history.append(
            {
                "at": _now(),
                "restored": int(res.get("restored") or 0),
                "failed": int(res.get("failed") or 0),
            }
        )
        summary["restores"] = history
        _save_summary(store, op_id, summary)

    return res


def purge_quarantine(store: Any, op_id: int, quarantine: Quarantine) -> dict[str, Any]:
    """Permanently delete quarantined files; the manifest is kept for audit."""
    res = quarantine.purge_operation(op_id)
    op = store.get_operation(op_id)
    if op is not None:
        summary = _load_summary(op)
        history = summary.get("purges")
        if not isinstance(history, list):
            history = []
        record = {
            "at": _now(),
            "freed_bytes": int(res.get("freed_bytes") or 0),
            "files": int(res.get("files") or 0),
            "error": res.get("error"),
        }
        history.append(record)
        summary["purges"] = history
        if res.get("error") is None and "purged" not in summary:
            summary["purged"] = {
                "at": record["at"],
                "freed_bytes": record["freed_bytes"],
                "files": record["files"],
            }
        _save_summary(store, op_id, summary)
    return res
