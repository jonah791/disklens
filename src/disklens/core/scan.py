"""Recursive filesystem snapshot scanner for DiskLens (contract: docs/architecture.md §4.2).

Design notes
------------
* Entries are written in batches (~2000 rows) with explicit primary keys, so
  parent/child linkage is known while scanning without reading ids back from
  SQLite.  The first id is seeded from
  ``max(MAX(entries.id), sqlite_sequence.seq) + 1`` — ids are never reused.
* Directory ``charge_bytes`` is rolled up bottom-up after traversal.  The
  rollup also runs for cancelled / truncated scans so every persisted snapshot
  stays internally consistent: sum(top-level children charges) ==
  root.charge_bytes == unique_bytes.
* Hard links: the first path seen (scan order) for a ``file_key`` is charged
  its full ``logical_bytes``; every later path sharing that key is charged 0.
  ``file_key = f"{st_dev:x}:{st_ino}"`` (st_dev hex, st_ino decimal).
  Metadata comes from ``os.lstat(entry.path)``: on Windows ``DirEntry.stat()``
  is served from the directory enumeration and reports ``st_dev = st_ino =
  st_nlink = 0``, which would collapse every file onto one identity.
* Reparse points (symlinks, junctions, any entry whose attributes carry
  FILE_ATTRIBUTE_REPARSE_POINT or a nonzero reparse tag) are never followed
  and are counted in ``reparse_skipped``.  The explicitly requested scan root
  is always entered (the caller chose it).
* ``ScanProgress.bytes`` is the cumulative logical size of files seen so far;
  ``dirs`` includes the root entry.  Progress is reported at start, every
  ~2000 entries or ~0.2 s during the scan, and once at the end.
* ``cancel`` is a ``threading.Event``; it is polled before every entry and
  after every progress callback.  Cancelling keeps written data and finalizes
  the snapshot with status ``"cancelled"``.
* Per-entry / per-directory ``OSError`` (access denied, path too long, file
  vanished...) increments the error counter and the scan continues.  A root
  that cannot be stat'ed or is not a directory raises ``ValueError`` before
  any snapshot row is created.  A root that exists but whose listing fails is
  finalized with status ``"failed"``.
* ``max_entries`` (test-only limit) caps the number of entry rows written
  (root included).  The scan then finalizes as ``"complete"`` with
  ``note = f"truncated at {max_entries}"`` and still rolls up directory charges.
"""
from __future__ import annotations

import os
import sqlite3
import stat as stat_mod
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable

FILE_ATTRIBUTE_REPARSE_POINT = 0x400

_BATCH_SIZE = 10000
_PROGRESS_ENTRIES = 2000
_PROGRESS_SECONDS = 0.2
_CHARGE_UPDATE_BATCH = 5000
# Page cache held by the connection while a scan is running.  The four
# secondary indexes (notably the long rel_path one) are written in scan order,
# which is close to random for the B-trees; with SQLite's default 2 MB cache
# almost every index page is evicted and re-read several times per batch.  512
# MB keeps the hot B-tree pages resident for the whole scan and is restored
# afterwards.  See docs/acceptance.md for the measured effect on E: (3.07M rows).
_SCAN_CACHE_KIB = 524288

_INSERT_SQL = (
    "INSERT INTO entries(id, snapshot_id, parent_id, rel_path, name, is_dir, logical_bytes,"
    " charge_bytes, mtime_ns, file_key, nlink, allocated_bytes) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)"
)


@dataclass
class ScanProgress:
    """Progress payload handed to the optional ``progress`` callback."""

    files: int = 0
    dirs: int = 0
    bytes: int = 0
    current_path: str = ""


@dataclass
class ScanResult:
    """Outcome of one ``scan()`` call."""

    snapshot_id: int
    files: int
    dirs: int
    logical_bytes: int
    unique_bytes: int
    errors: int
    duration_s: float
    status: str


def _normalize_root(root: str) -> str:
    """Absolute path with trailing separators stripped, except for a drive/UNC root."""
    if not isinstance(root, (str, os.PathLike)):
        raise ValueError(f"invalid scan root: {root!r}")
    text = os.fspath(root)
    if not isinstance(text, str) or not text.strip():
        raise ValueError("scan root must be a non-empty path")
    # "C:" alone is drive-relative for the OS; treat it as the drive root "C:\".
    if len(text) == 2 and text[1] == ":" and text[0].isalpha():
        text = text + "\\"
    path = os.path.abspath(text)
    drive, rest = os.path.splitdrive(path)
    while len(rest) > 1 and rest[-1] in ("\\", "/"):
        rest = rest[:-1]
    return drive + rest


def _root_name(root_path: str) -> str:
    drive, rest = os.path.splitdrive(root_path)
    if rest in ("", "\\", "/"):
        return drive or root_path
    name = os.path.basename(rest.rstrip("\\/"))
    return name or drive or root_path


def _is_reparse(entry: os.DirEntry, st: os.stat_result) -> bool:
    """True when the entry is a symlink / junction / any reparse point (do not follow)."""
    try:
        if entry.is_symlink():
            return True
    except OSError:
        # Cannot tell what it is -> never follow it.
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    if attrs & FILE_ATTRIBUTE_REPARSE_POINT:
        return True
    if getattr(st, "st_reparse_tag", 0):
        return True
    if attrs == 0:
        # Platform without st_file_attributes: fall back to the junction probe.
        try:
            if os.path.isjunction(entry.path):
                return True
        except OSError:
            return True
    return False


def scan(
    store: Any,
    root: str,
    engine: str = "native",
    progress: Callable[[ScanProgress], Any] | None = None,
    cancel: Any = None,
    *,
    max_entries: int | None = None,
) -> ScanResult:
    """Recursively scan ``root`` and persist an immutable snapshot of its entries."""
    t_start = time.perf_counter()
    root_path = _normalize_root(root)
    try:
        root_stat = os.stat(root_path)
    except OSError as exc:
        raise ValueError(f"cannot access scan root {root_path!r}: {exc}") from exc
    if not stat_mod.S_ISDIR(root_stat.st_mode):
        raise ValueError(f"scan root is not a directory: {root_path!r}")

    limit_entries: int | None = None if max_entries is None else int(max_entries)

    volume_key = f"{root_stat.st_dev:x}"
    snapshot_id = store.create_snapshot(volume_key, root_path, engine)
    conn = store.conn

    # Enlarge SQLite's page cache for the duration of the scan (restored below).
    try:
        prev_cache_size = int(conn.execute("PRAGMA cache_size").fetchone()[0])
        conn.execute(f"PRAGMA cache_size=-{_SCAN_CACHE_KIB}")
    except (sqlite3.Error, TypeError, ValueError):
        prev_cache_size = None

    # ---- explicit id allocation (never collide with existing rows) ----
    max_id = int(conn.execute("SELECT COALESCE(MAX(id), 0) FROM entries").fetchone()[0])
    try:
        seq_row = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='entries'").fetchone()
    except sqlite3.OperationalError:
        seq_row = None
    next_id = max(max_id, int(seq_row[0]) if seq_row is not None else 0) + 1

    batch: list[tuple] = []
    pending: deque[tuple[str, str, int]] = deque()  # (abs_path, rel_path, entry_id)
    own_charge: dict[int, int] = {}  # dir entry id -> direct file charge (then rolled up)
    dir_parent: dict[int, int | None] = {}
    dir_order: list[int] = []  # creation order; reversed == bottom-up
    seen_file_keys: set[str] = set()

    files = 0
    dirs = 1  # the root entry
    logical_bytes = 0
    total_links = 0
    errors = 0
    reparse_skipped = 0
    entries_written = 0
    entries_since_tick = 0
    last_tick = t_start
    cur_path = root_path
    cancelled = False
    truncated = False
    root_failed = False
    note: str | None = None
    rolled_up = False
    charges_written = False

    def flush() -> None:
        if batch:
            conn.executemany(_INSERT_SQL, batch)
            conn.commit()
            batch.clear()

    def roll_up() -> int:
        nonlocal rolled_up
        for d in reversed(dir_order):
            parent = dir_parent[d]
            if parent is not None:
                own_charge[parent] += own_charge[d]
        rolled_up = True
        return own_charge[root_id]

    def write_charges() -> None:
        nonlocal charges_written
        updates = [(own_charge[d], d) for d in dir_order if own_charge.get(d)]
        for i in range(0, len(updates), _CHARGE_UPDATE_BATCH):
            store.update_charge(updates[i:i + _CHARGE_UPDATE_BATCH])
        charges_written = True

    try:
        # ---- root entry: rel_path "", parent_id NULL ----
        root_id = next_id
        next_id += 1
        root_name = _root_name(root_path)
        batch.append((
            root_id, snapshot_id, None, "", root_name, 1, 0, 0,
            int(root_stat.st_mtime_ns), None, 1, None,
        ))
        own_charge[root_id] = 0
        dir_parent[root_id] = None
        dir_order.append(root_id)
        entries_written = 1
        pending.append((root_path, "", root_id))
        if limit_entries is not None and entries_written >= limit_entries:
            truncated = True

        if progress is not None:
            progress(ScanProgress(files=0, dirs=dirs, bytes=0, current_path=root_path))

        while pending and not cancelled and not truncated:
            abs_dir, rel_dir, dir_id = pending.popleft()
            if cancel is not None and cancel.is_set():
                cancelled = True
                break
            try:
                it = os.scandir(abs_dir)
            except OSError as exc:
                errors += 1
                if dir_id == root_id:
                    root_failed = True
                    note = f"failed to open root: {exc}"
                continue
            try:
                with it:
                    for entry in it:
                        if cancel is not None and cancel.is_set():
                            cancelled = True
                            break
                        if limit_entries is not None and entries_written >= limit_entries:
                            truncated = True
                            break
                        entry_path = entry.path
                        try:
                            # NOTE: on Windows DirEntry.stat() is filled from the directory
                            # enumeration and reports st_dev = st_ino = st_nlink = 0 there;
                            # os.lstat(entry_path) returns the real volume/file ids and link count.
                            st = os.lstat(entry_path)
                        except OSError:
                            errors += 1
                            continue
                        if _is_reparse(entry, st):
                            reparse_skipped += 1
                            continue

                        name = entry.name
                        rel = f"{rel_dir}/{name}" if rel_dir else name
                        cur_path = entry_path
                        entry_id = next_id
                        next_id += 1

                        if stat_mod.S_ISDIR(st.st_mode):
                            batch.append((
                                entry_id, snapshot_id, dir_id, rel, name, 1, 0, 0,
                                int(st.st_mtime_ns), None, 1, None,
                            ))
                            dirs += 1
                            own_charge[entry_id] = 0
                            dir_parent[entry_id] = dir_id
                            dir_order.append(entry_id)
                            pending.append((entry_path, rel, entry_id))
                        else:
                            logical = int(st.st_size)
                            file_key = f"{st.st_dev:x}:{st.st_ino}"
                            nlink = int(st.st_nlink)
                            if file_key in seen_file_keys:
                                charge = 0
                            else:
                                seen_file_keys.add(file_key)
                                charge = logical
                            batch.append((
                                entry_id, snapshot_id, dir_id, rel, name, 0, logical, charge,
                                int(st.st_mtime_ns), file_key, nlink, None,
                            ))
                            files += 1
                            logical_bytes += logical
                            if nlink > 1:
                                total_links += 1
                            own_charge[dir_id] += charge

                        entries_written += 1
                        entries_since_tick += 1
                        if len(batch) >= _BATCH_SIZE:
                            flush()

                        now = time.perf_counter()
                        if entries_since_tick >= _PROGRESS_ENTRIES or (now - last_tick) >= _PROGRESS_SECONDS:
                            last_tick = now
                            entries_since_tick = 0
                            if progress is not None:
                                progress(ScanProgress(
                                    files=files, dirs=dirs, bytes=logical_bytes, current_path=cur_path,
                                ))
                            if cancel is not None and cancel.is_set():
                                cancelled = True
                                break

                        if limit_entries is not None and entries_written >= limit_entries:
                            truncated = True
                            break
            except OSError as exc:
                errors += 1
                if dir_id == root_id:
                    root_failed = True
                    note = f"failed to open root: {exc}"

        # ---- persist the tail, then roll up directory charges bottom-up ----
        flush()
        unique_bytes = roll_up()
        write_charges()

        if cancelled:
            status = "cancelled"
        elif root_failed:
            status = "failed"
        else:
            status = "complete"
        if truncated:
            note = f"truncated at {max_entries}"

        if progress is not None:
            progress(ScanProgress(
                files=files, dirs=dirs, bytes=logical_bytes, current_path=cur_path,
            ))

        duration = time.perf_counter() - t_start
        store.finalize_snapshot(
            snapshot_id,
            status=status,
            engine=engine,
            total_files=files,
            total_dirs=dirs,
            total_links=total_links,
            logical_bytes=logical_bytes,
            unique_bytes=unique_bytes,
            error_count=errors,
            reparse_skipped=reparse_skipped,
            note=note,
        )
        if prev_cache_size is not None:
            try:
                conn.execute(f"PRAGMA cache_size={prev_cache_size}")
            except sqlite3.Error:
                pass
        return ScanResult(
            snapshot_id=snapshot_id,
            files=files,
            dirs=dirs,
            logical_bytes=logical_bytes,
            unique_bytes=unique_bytes,
            errors=errors,
            duration_s=duration,
            status=status,
        )
    except BaseException as exc:
        # Unexpected failure: persist what we have as a failed snapshot, then re-raise.
        try:
            flush()
        except Exception:
            pass
        if not rolled_up:
            try:
                roll_up()
            except Exception:
                pass
        if not charges_written and rolled_up:
            try:
                write_charges()
            except Exception:
                pass
        try:
            store.finalize_snapshot(
                snapshot_id,
                status="failed",
                engine=engine,
                total_files=files,
                total_dirs=dirs,
                total_links=total_links,
                logical_bytes=logical_bytes,
                unique_bytes=own_charge.get(root_id, 0),
                error_count=errors + 1,
                reparse_skipped=reparse_skipped,
                note=f"failed: {exc!r}"[:500],
            )
        except Exception:
            pass
        if prev_cache_size is not None:
            try:
                conn.execute(f"PRAGMA cache_size={prev_cache_size}")
            except Exception:
                pass
        raise

