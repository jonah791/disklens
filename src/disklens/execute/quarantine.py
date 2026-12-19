"""Reversible quarantine storage for DiskLens (contract: docs/architecture.md §4.8).

Layout::

    <root_dir>/op-<op_id>/manifest.json
    <root_dir>/op-<op_id>/files/<index>__<basename>

* One manifest per operation; every mutation is written atomically (tmp + os.replace).
* Moves use ``os.replace`` first (same-volume rename) and fall back to
  ``shutil.move`` (cross-volume copy+delete) on ``OSError``.
* This module only *stores* files.  ``operation_items`` rows are written by
  the executor; ``ops.py`` coordinates DB status updates on restore/purge.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat as stat_module
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

__all__ = ["Quarantine", "manifest_path", "rmtree_force"]

_INDEX_RE = re.compile(r"^(\d+)__")
_INVALID_NAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_MAX_BASENAME = 150


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _is_junction(path: str) -> bool:
    isjunction = getattr(os.path, "isjunction", None)
    if isjunction is None:
        return False
    try:
        return bool(isjunction(path))
    except OSError:
        return False


def rmtree_force(path: str | os.PathLike[str]) -> None:
    """``shutil.rmtree`` that also clears read-only attributes (Windows)."""
    target = os.fspath(path)

    def _fix(func, p, exc):  # noqa: ANN001 - shutil callback shapes differ by version
        error = exc[1] if isinstance(exc, tuple) else exc
        try:
            os.chmod(p, stat_module.S_IWRITE | stat_module.S_IREAD)
            func(p)
        except OSError:
            raise error

    if sys.version_info >= (3, 12):
        shutil.rmtree(target, onexc=_fix)
    else:  # pragma: no cover - Python 3.11 compatibility
        shutil.rmtree(target, onerror=_fix)


def manifest_path(root_dir: str | Path, op_id: int) -> Path:
    """Manifest location for one operation."""
    return Path(root_dir) / f"op-{int(op_id)}" / "manifest.json"


def _move_path(src: str, dest: str) -> None:
    try:
        os.replace(src, dest)
    except OSError:
        shutil.move(src, dest)


def _safe_basename(orig: str) -> str:
    base = os.path.basename(orig.rstrip("\\/")) or "item"
    base = _INVALID_NAME_CHARS.sub("_", base).rstrip(" .") or "item"
    if len(base) > _MAX_BASENAME:
        stem, ext = os.path.splitext(base)
        if len(ext) <= 20:
            base = stem[: _MAX_BASENAME - len(ext)] + ext
        else:
            base = base[:_MAX_BASENAME]
        base = base.rstrip(" .") or "item"
    return base


def _measure_source(orig: str) -> dict[str, Any]:
    """Size / identity of a file or directory tree (never follows links)."""
    st = os.lstat(orig)
    is_dir = stat_module.S_ISDIR(st.st_mode)
    size = 0
    file_count = 0
    if is_dir:
        for dirpath, _dirnames, filenames in os.walk(orig, followlinks=False):
            for name in filenames:
                fp = os.path.join(dirpath, name)
                try:
                    fst = os.lstat(fp)
                except OSError:
                    continue
                if stat_module.S_ISREG(fst.st_mode):
                    size += int(fst.st_size)
                    file_count += 1
    else:
        size = int(st.st_size)
        file_count = 1
    return {
        "size": size,
        "file_count": file_count,
        "file_key": f"{st.st_dev:x}:{st.st_ino}",
        "mtime_ns": int(st.st_mtime_ns),
        "is_dir": is_dir,
    }


class Quarantine:
    """Per-operation quarantine area under ``root_dir``."""

    def __init__(self, root_dir: str | Path):
        self.root_dir = Path(os.path.abspath(os.fspath(root_dir)))
        self.root = self.root_dir  # convenience alias
        self.root_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ paths
    def op_dir(self, op_id: int) -> Path:
        return self.root_dir / f"op-{int(op_id)}"

    def manifest_path(self, op_id: int) -> Path:
        return manifest_path(self.root_dir, op_id)

    def files_dir(self, op_id: int) -> Path:
        return self.op_dir(op_id) / "files"

    # ------------------------------------------------------------------ manifest
    def manifest(self, op_id: int) -> dict[str, Any] | None:
        path = self.manifest_path(op_id)
        if not path.is_file():
            return None
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)

    def _new_manifest(self, op_id: int) -> dict[str, Any]:
        return {"op_id": int(op_id), "created_at": _now(), "entries": [], "purged_at": None}

    def _write_manifest(self, op_id: int, data: dict[str, Any]) -> None:
        path = self.manifest_path(op_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        payload = json.dumps(data, ensure_ascii=False, indent=2)
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp, path)

    @staticmethod
    def _next_index(op_dir: Path, manifest: dict[str, Any]) -> int:
        used: set[int] = set()
        files_dir = op_dir / "files"
        if files_dir.is_dir():
            for name in os.listdir(files_dir):
                m = _INDEX_RE.match(name)
                if m:
                    used.add(int(m.group(1)))
        for entry in manifest.get("entries", []) or []:
            rel = str(entry.get("stored_rel") or "").replace("\\", "/")
            if rel.startswith("files/"):
                m = _INDEX_RE.match(rel[len("files/"):])
                if m:
                    used.add(int(m.group(1)))
        return (max(used) + 1) if used else 1

    # ------------------------------------------------------------------ quarantine
    def quarantine_paths(self, op_id: int, paths: list[str]) -> list[dict[str, Any]]:
        """Move each path into ``op-<op_id>/files/<n>__<basename>``.

        Returns one item per input path:
        ``{"path", "stored_rel", "size", "bytes", "status": "done"|"failed", "error"}``.
        Failures never abort the batch.
        """
        results: list[dict[str, Any]] = []
        if not paths:
            return results

        manifest = self.manifest(op_id)
        existed = manifest is not None
        if manifest is None:
            manifest = self._new_manifest(op_id)
        manifest.setdefault("entries", [])
        op_dir = self.op_dir(op_id)
        files_dir = op_dir / "files"
        files_dir.mkdir(parents=True, exist_ok=True)
        if not existed:
            self._write_manifest(op_id, manifest)
        index = self._next_index(op_dir, manifest)

        for raw in paths:
            path_str = os.fspath(raw) if isinstance(raw, os.PathLike) else str(raw)
            orig = os.path.abspath(os.path.normpath(path_str))
            result: dict[str, Any] = {
                "path": raw if isinstance(raw, str) else path_str,
                "stored_rel": None,
                "size": 0,
                "bytes": 0,
                "status": "failed",
                "error": None,
            }
            results.append(result)

            if not os.path.lexists(orig):
                result["error"] = "not found"
                continue
            if os.path.islink(orig) or _is_junction(orig):
                result["error"] = "refusing to quarantine a reparse point (symlink or junction)"
                continue
            try:
                meta = _measure_source(orig)
            except OSError as exc:
                result["error"] = f"cannot inspect {type(exc).__name__}: {exc}"
                continue

            base = _safe_basename(orig)
            while True:
                candidate = f"{index}__{base}"
                if not os.path.lexists(files_dir / candidate):
                    break
                index += 1
            index += 1
            dest = files_dir / candidate
            try:
                _move_path(orig, str(dest))
            except Exception as exc:  # noqa: BLE001 - record failure, keep batch going
                result["error"] = f"{type(exc).__name__}: {exc}"
                continue

            stored_rel = f"files/{candidate}"
            entry = {
                "orig_path": orig,
                "stored_rel": stored_rel,
                "size": int(meta["size"]),
                "file_key": meta["file_key"],
                "mtime_ns": meta["mtime_ns"],
                "is_dir": bool(meta["is_dir"]),
                "file_count": int(meta["file_count"]),
                "status": "done",
                "quarantined_at": _now(),
            }
            manifest["entries"].append(entry)
            self._write_manifest(op_id, manifest)
            result.update(
                {
                    "stored_rel": stored_rel,
                    "size": int(meta["size"]),
                    "bytes": int(meta["size"]),
                    "status": "done",
                    "error": None,
                }
            )
        return results

    # ------------------------------------------------------------------ restore
    def restore_operation(self, op_id: int) -> dict[str, Any]:
        """Move every still-quarantined entry back to its original path.

        Existing destinations are never overwritten: the item fails with
        ``"destination exists"`` and the manifest entry stays ``"done"`` so a
        later retry can still restore it.
        """
        manifest = self.manifest(op_id)
        if manifest is None:
            return {"restored": 0, "failed": 0, "items": [], "error": "manifest not found"}
        if manifest.get("purged_at"):
            return {
                "restored": 0,
                "failed": 0,
                "items": [],
                "error": "quarantine was purged; files can no longer be restored",
            }

        op_dir = self.op_dir(op_id)
        items: list[dict[str, Any]] = []
        restored = 0
        failed = 0
        changed = False

        for entry in manifest.get("entries", []) or []:
            if entry.get("status") != "done":
                continue
            orig = str(entry.get("orig_path") or "")
            stored_rel = str(entry.get("stored_rel") or "")
            stored = op_dir / stored_rel if stored_rel else None
            item: dict[str, Any] = {"path": orig, "status": "failed", "error": None}
            items.append(item)

            if not orig or stored is None:
                item["error"] = "manifest entry is incomplete"
                failed += 1
                continue
            if os.path.lexists(orig):
                item["error"] = "destination exists"
                failed += 1
                continue
            if not os.path.lexists(stored):
                item["error"] = "stored copy missing"
                failed += 1
                continue
            try:
                parent = os.path.dirname(orig)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                _move_path(str(stored), orig)
            except Exception as exc:  # noqa: BLE001 - per-item failure
                item["error"] = f"{type(exc).__name__}: {exc}"
                failed += 1
                continue
            if os.path.lexists(orig) and not os.path.lexists(stored):
                entry["status"] = "restored"
                entry["restored_at"] = _now()
                item["status"] = "restored"
                item["error"] = None
                restored += 1
                changed = True
            else:
                item["error"] = "restore could not be verified"
                failed += 1

        if changed:
            self._write_manifest(op_id, manifest)
        return {"restored": restored, "failed": failed, "items": items, "error": None}

    # ------------------------------------------------------------------ purge
    def purge_operation(self, op_id: int) -> dict[str, Any]:
        """Permanently delete stored files; the manifest is kept for audit."""
        manifest = self.manifest(op_id)
        if manifest is None:
            return {"freed_bytes": 0, "files": 0, "error": "manifest not found"}

        files_dir = self.files_dir(op_id)
        if manifest.get("purged_at"):
            # Already purged: nothing left to free. Clean leftovers defensively.
            if files_dir.exists():
                try:
                    rmtree_force(files_dir)
                except OSError:
                    pass
            return {"freed_bytes": 0, "files": 0, "error": None}

        done_entries = [e for e in (manifest.get("entries") or []) if e.get("status") == "done"]
        freed = sum(int(e.get("size") or 0) for e in done_entries)
        files = sum(
            int(e.get("file_count") if e.get("file_count") is not None else (0 if e.get("is_dir") else 1))
            for e in done_entries
        )
        try:
            if files_dir.exists():
                rmtree_force(files_dir)
        except Exception as exc:  # noqa: BLE001 - reported to caller
            return {
                "freed_bytes": 0,
                "files": 0,
                "error": f"failed to purge quarantine files: {type(exc).__name__}: {exc}",
            }
        manifest["purged_at"] = _now()
        self._write_manifest(op_id, manifest)
        return {"freed_bytes": int(freed), "files": int(files), "error": None}

    # ------------------------------------------------------------------ usage
    def disk_usage(self, op_id: int) -> int:
        """Bytes currently held in quarantine for this operation."""
        files_dir = self.files_dir(op_id)
        if not files_dir.is_dir():
            return 0
        total = 0
        for dirpath, _dirnames, filenames in os.walk(files_dir, followlinks=False):
            for name in filenames:
                try:
                    st = os.lstat(os.path.join(dirpath, name))
                except OSError:
                    continue
                if stat_module.S_ISREG(st.st_mode):
                    total += int(st.st_size)
        return total
