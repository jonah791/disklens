"""Execution engine for DiskLens (contract: docs/architecture.md §4.8).

``execute(store, candidates, ...) -> op_id`` performs the cleanup described
by the selected candidates, one ``operation_items`` row per processed path
(and one row for a successful native adapter run), then finalizes the
``operations`` row with measured free-space delta and a JSON summary.

Safety layers, in order:
  * ``mode`` must be one of the known modes; unknown per-candidate methods are
    skipped (never guessed into a destructive default);
  * ``cancel`` is checked before every candidate and every path;
  * every path goes through :func:`guards.check_allowed` before any file action;
  * native CLI mode only runs whitelisted adapters; on failure / unavailability
    it falls back to quarantine and records a note on the item;
  * any unexpected exception marks the operation ``failed`` and is re-raised.
"""
from __future__ import annotations

import json
import os
import shutil
import stat as stat_module
from datetime import datetime
from typing import Any

from .. import paths
from ..core.models import Candidate
from . import guards, native, trash
from .quarantine import Quarantine, rmtree_force

__all__ = ["execute", "path_bytes", "MODES"]

MODES = ("quarantine", "trash", "delete", "native_cli")

FREED_MEASURED_NOTE = (
    "freed_measured is real disk free-space delta; "
    "quarantine within same volume is not counted as freed"
)


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _is_cancelled(cancel: Any) -> bool:
    if cancel is None:
        return False
    is_set = getattr(cancel, "is_set", None)
    if callable(is_set):
        try:
            return bool(is_set())
        except Exception:  # noqa: BLE001
            return False
    if callable(cancel):
        try:
            return bool(cancel())
        except Exception:  # noqa: BLE001
            return False
    return bool(cancel)


def _emit_progress(progress: Any, payload: dict[str, Any]) -> None:
    """Call the progress callback; a failing UI callback must not abort cleanup."""
    if progress is None or not callable(progress):
        return
    try:
        progress(payload)
    except Exception:  # noqa: BLE001
        pass


def _is_junction(path: str) -> bool:
    isjunction = getattr(os.path, "isjunction", None)
    if isjunction is None:
        return False
    try:
        return bool(isjunction(path))
    except OSError:
        return False


def path_bytes(path: str) -> int:
    """Logical bytes of a file or a directory tree (regular files only).

    A directory counts each physical file once: extra hard links to an inode
    already seen in this tree contribute 0.  This matches the planner's
    charged bytes (``charge_bytes``) instead of reporting the logical sum
    with hard-linked content counted again (measured on a real 49k-file
    directory tree: 24.16 GB logical vs 21.02 GB charged).
    """
    try:
        st = os.lstat(path)
    except OSError:
        return 0
    if stat_module.S_ISDIR(st.st_mode):
        total = 0
        seen_links: set[tuple[int, int]] = set()
        for dirpath, _dirnames, filenames in os.walk(path, followlinks=False):
            for name in filenames:
                try:
                    fst = os.lstat(os.path.join(dirpath, name))
                except OSError:
                    continue
                if stat_module.S_ISREG(fst.st_mode):
                    if fst.st_nlink > 1:
                        key = (fst.st_dev, fst.st_ino)
                        if key in seen_links:
                            continue
                        seen_links.add(key)
                    total += int(fst.st_size)
        return total
    if stat_module.S_ISREG(st.st_mode):
        return int(st.st_size)
    return 0


def _volume_of(path: str) -> str | None:
    """Drive root such as ``C:\\`` for a path (``None`` when there is no drive)."""
    try:
        abs_path = os.path.abspath(os.fspath(path))
    except (TypeError, ValueError, OSError):
        return None
    drive, _tail = os.path.splitdrive(abs_path)
    if not drive:
        return None
    drive = drive.upper()
    if drive.endswith("\\") or drive.endswith("/"):
        return drive
    return drive + "\\"


def _free_space(volumes: list[str]) -> dict[str, int]:
    """Free bytes per volume; volumes that cannot be measured are omitted."""
    out: dict[str, int] = {}
    for vol in volumes:
        try:
            out[vol] = int(shutil.disk_usage(vol).free)
        except OSError:
            continue
    return out


def _delete_path(path: str) -> tuple[str, str | None]:
    try:
        if os.path.isdir(path) and not os.path.islink(path) and not _is_junction(path):
            rmtree_force(path)
        else:
            os.remove(path)
    except Exception as exc:  # noqa: BLE001 - recorded on the item
        return "failed", f"{type(exc).__name__}: {exc}"
    if os.path.lexists(path):
        return "failed", "path still exists after delete"
    return "done", None


def execute(
    store: Any,
    candidates: list[Candidate],
    *,
    mode: str | None = None,
    quarantine: Quarantine | None = None,
    progress: Any = None,
    cancel: Any = None,
) -> int:
    """Execute cleanup for ``candidates``; returns the new operation id.

    ``mode``:
      * ``None``  — per-candidate ``candidate.method`` (operation row mode = ``"mixed"``);
      * ``"quarantine"`` / ``"trash"`` / ``"delete"`` / ``"native_cli"`` — force
        that mode for every candidate (delete must be confirmed by the caller / UI).
    """
    if mode is not None and mode not in MODES:
        raise ValueError(f"unsupported mode: {mode!r}")
    candidates = list(candidates)
    quarantine = quarantine or Quarantine(paths.quarantine_dir())

    # ------------------------------------------------------------------ before
    volumes_set: set[str] = set()
    for c in candidates:
        for p in c.paths:
            vol = _volume_of(p)
            if vol:
                volumes_set.add(vol)
    volumes = sorted(volumes_set)
    before = _free_space(volumes)
    free_before = sum(before.values())

    planned_bytes = sum(int(c.bytes or 0) for c in candidates)
    op_id = store.create_operation(
        mode or "mixed", planned_bytes=planned_bytes, volume_key=",".join(volumes)
    )

    total_paths = sum(len(c.paths) for c in candidates)
    done = 0
    was_cancelled = False
    used_quarantine = False
    notes: list[str] = []
    by_candidate: list[dict[str, Any]] = []

    def emit(current: str) -> None:
        _emit_progress(progress, {"done": done, "total": total_paths, "current": current})

    def manifest_value() -> str | None:
        if not used_quarantine:
            return None
        mp = quarantine.manifest_path(op_id)
        return str(mp) if mp.is_file() else None

    try:
        for c in candidates:
            if _is_cancelled(cancel):
                was_cancelled = True
                break

            requested = c.method
            eff_mode = mode or requested
            cand_stat: dict[str, Any] = {
                "id": c.id,
                "title": c.title,
                "kind": c.kind,
                "bytes": int(c.bytes or 0),
                "risk": c.risk,
                "method": eff_mode,
                "requested_method": requested,
                "items_done": 0,
                "items_failed": 0,
                "items_skipped": 0,
                "executed_bytes": 0,
                "fallback": False,
                "notes": [],
            }
            by_candidate.append(cand_stat)

            if eff_mode not in MODES:
                msg = f"unsupported cleanup method: {eff_mode!r}"
                cand_stat["notes"].append(msg)
                notes.append(f"{c.id}: {msg}")
                for path in c.paths:
                    if _is_cancelled(cancel):
                        was_cancelled = True
                        break
                    store.add_operation_item(
                        op_id, path=path, bytes=0, status="skipped", error=msg,
                        rule_id=c.rule_id, risk=c.risk, verify_ok=0,
                    )
                    cand_stat["items_skipped"] += 1
                    done += 1
                    emit(path)
                if was_cancelled:
                    break
                continue

            fallback_note: str | None = None
            if eff_mode == "native_cli":
                if _is_cancelled(cancel):
                    was_cancelled = True
                    break
                native_res: dict[str, Any] | None = None
                if c.rule_id and native.adapter_available(c.rule_id):
                    native_res = native.run_native(c.rule_id)
                if native_res is not None and native_res.get("ok"):
                    first_path = c.paths[0] if c.paths else ""
                    store.add_operation_item(
                        op_id, path=first_path, bytes=int(c.bytes or 0), status="done",
                        error=None, rule_id=c.rule_id, risk=c.risk, verify_ok=1,
                    )
                    cand_stat["items_done"] = 1
                    cand_stat["executed_bytes"] = int(c.bytes or 0)
                    for p in c.paths:
                        done += 1
                        emit(p)
                    continue
                if native_res is None:
                    fallback_note = "native adapter unavailable; fell back to quarantine"
                else:
                    fallback_note = (
                        f"native failed: {native_res.get('error') or 'unknown error'}; "
                        "fell back to quarantine"
                    )
                eff_mode = "quarantine"
                cand_stat["method"] = "quarantine"
                cand_stat["fallback"] = True
                cand_stat["notes"].append(fallback_note)
                notes.append(f"{c.id}: {fallback_note}")

            for path in c.paths:
                if _is_cancelled(cancel):
                    was_cancelled = True
                    break
                ok, reason = guards.check_allowed(path, None)
                if not ok:
                    store.add_operation_item(
                        op_id, path=path, bytes=0, status="skipped", error=reason,
                        rule_id=c.rule_id, risk=c.risk, verify_ok=0,
                    )
                    cand_stat["items_skipped"] += 1
                    notes.append(f"{c.id}: skipped {path}: {reason}")
                    done += 1
                    emit(path)
                    continue

                bytes_here = path_bytes(path)
                item_status = "failed"
                err: str | None = None
                try:
                    if eff_mode == "quarantine":
                        used_quarantine = True
                        qres = quarantine.quarantine_paths(op_id, [path])[0]
                        item_status = str(qres.get("status") or "failed")
                        err = qres.get("error")
                        if fallback_note:
                            if item_status == "done":
                                err = fallback_note
                            else:
                                err = f"{fallback_note}; quarantine failed: {err}"
                    elif eff_mode == "trash":
                        tres = trash.send_to_recycle_bin([path])[0]
                        item_status = str(tres.get("status") or "failed")
                        err = tres.get("error")
                    elif eff_mode == "delete":
                        item_status, err = _delete_path(path)
                    else:  # pragma: no cover - guarded above
                        item_status, err = "skipped", f"unsupported cleanup method: {eff_mode!r}"
                except Exception as exc:  # noqa: BLE001 - per-path failure recorded, not fatal
                    item_status, err = "failed", f"{type(exc).__name__}: {exc}"

                if item_status not in ("done", "failed", "skipped"):
                    item_status = "failed"
                item_bytes = 0 if item_status == "skipped" else bytes_here
                verify_ok = 1 if item_status == "done" else 0
                store.add_operation_item(
                    op_id, path=path, bytes=item_bytes, status=item_status, error=err,
                    rule_id=c.rule_id, risk=c.risk, verify_ok=verify_ok,
                )
                if item_status == "done":
                    cand_stat["items_done"] += 1
                    cand_stat["executed_bytes"] += item_bytes
                elif item_status == "skipped":
                    cand_stat["items_skipped"] += 1
                else:
                    cand_stat["items_failed"] += 1
                    notes.append(f"{c.id}: failed {path}: {err}")
                done += 1
                emit(path)

            if was_cancelled:
                break
    except Exception as exc:  # noqa: BLE001 - finalize loudly, then re-raise
        try:
            after_err = _free_space(list(before.keys()))
            free_after_err = sum(after_err.values())
            items_err = store.list_operation_items(op_id)
            executed_err = sum(int(it["bytes"] or 0) for it in items_err if it["status"] == "done")
            err_summary = {
                "candidates": [
                    {"id": c.id, "title": c.title, "bytes": int(c.bytes or 0),
                     "risk": c.risk, "method": mode or c.method}
                    for c in candidates
                ],
                "by_candidate": by_candidate,
                "note": FREED_MEASURED_NOTE,
                "notes": notes + [f"aborted with error: {type(exc).__name__}: {exc}"],
                "error": f"{type(exc).__name__}: {exc}",
            }
            store.update_operation(
                op_id,
                status="failed",
                finished_at=_now(),
                free_before=free_before,
                free_after=free_after_err,
                executed_bytes=executed_err,
                freed_measured=max(0, free_after_err - free_before),
                summary=json.dumps(err_summary, ensure_ascii=False),
                manifest_path=manifest_value(),
            )
        except Exception:  # noqa: BLE001 - preserve the original exception
            pass
        raise

    # ------------------------------------------------------------------ after
    items = store.list_operation_items(op_id)
    done_count = sum(1 for it in items if it["status"] == "done")
    failed = sum(1 for it in items if it["status"] == "failed")
    skipped = sum(1 for it in items if it["status"] == "skipped")
    executed_bytes = sum(int(it["bytes"] or 0) for it in items if it["status"] == "done")

    if was_cancelled:
        status = "cancelled"
    elif failed == 0 and done_count > 0:
        status = "done"
    elif done_count == 0 and (failed + skipped) > 0:
        status = "failed"
    elif failed > 0 or skipped > 0:
        status = "partial"
    else:
        status = "done"

    after = _free_space(list(before.keys()))
    if len(after) < len(before):
        missing = ", ".join(sorted(set(before) - set(after)))
        notes.append(f"volume measurement unavailable after execution: {missing}")
    if was_cancelled:
        notes.append("operation cancelled before all paths were processed")
    free_after = sum(after.values())
    freed_measured = max(0, free_after - free_before)

    summary = {
        "candidates": [
            {
                "id": c.id,
                "title": c.title,
                "bytes": int(c.bytes or 0),
                "risk": c.risk,
                "method": mode or c.method,
            }
            for c in candidates
        ],
        "by_candidate": by_candidate,
        "note": FREED_MEASURED_NOTE,
        "notes": notes,
    }
    store.update_operation(
        op_id,
        status=status,
        finished_at=_now(),
        free_before=free_before,
        free_after=free_after,
        executed_bytes=executed_bytes,
        freed_measured=freed_measured,
        summary=json.dumps(summary, ensure_ascii=False),
        manifest_path=manifest_value(),
    )
    return op_id
