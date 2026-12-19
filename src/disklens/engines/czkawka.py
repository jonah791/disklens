"""Czkawka CLI adapter for duplicate detection (contract: docs/architecture.md §4.5).

Verified against ``czkawka_cli.exe`` 12.0.2 on Windows:

* ``czkawka_cli.exe --version`` prints ``czkawka 12.0.2`` on the first stdout line
  (exit 0).
* ``dup`` pretty JSON (``-p``) is an object keyed by decimal file size::

      {
        "4096": [
          [
            {"path": "...", "modified_date": 1797692118, "size": 4096, "hash": "<hex>"},
            ...
          ],
          ...
        ],
        ...
      }

  The value for a size is a list of groups; each group is a list of file records.
  No duplicates -> ``{}``.
* Exit codes: 0 on success (``-W`` suppresses "duplicates found"); 11 when
  duplicates are found and ``-W`` is absent; 2 on invalid CLI arguments.  We always
  pass ``-W`` and accept 11 defensively.
* ``-d`` / ``-e`` take exactly one directory each and must be repeated per path.
* Paths in the JSON come back lower-cased on Windows; they remain valid paths.
* The engine never deletes anything here: ``-D NONE`` is always passed.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from datetime import datetime
from typing import Callable, Iterator

from .. import paths
from ..core.models import DuplicateFile, DuplicateGroup, DupRun
from .base import EngineCancelled, EngineError, EngineStatus

ENGINE_NAME = "czkawka"
_POLL_INTERVAL_S = 0.1
_HEARTBEAT_S = 1.0
_OK_RETURNCODES = (0, 11)  # 11 = duplicates found (only when -W is omitted)


def _creationflags() -> int:
    """CREATE_NO_WINDOW on Windows; 0 elsewhere."""
    if os.name == "nt":
        return getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return 0


def _tail(text: str | None, limit: int = 800) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return "…" + text[-limit:]


def _as_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        s = value.strip()
        if s.isdigit():
            return int(s)
    return None


def _iter_raw_groups(raw: object) -> Iterator[tuple[str | None, object]]:
    """Yield ``(size_key, raw_group)`` pairs from the parsed JSON document.

    Handles the real size-keyed shape, plus defensive variants (top-level list,
    or ``{"dup_files": [...]}`` with either group lists or flat file records).
    """
    if isinstance(raw, dict):
        dup_files = raw.get("dup_files")
        if isinstance(dup_files, list) and dup_files and all(
            isinstance(item, dict) and "path" in item for item in dup_files
        ):
            # Alternate flat-record shape: regroup by (size, hash).
            buckets: dict[tuple[int | None, str], list[dict]] = {}
            for item in dup_files:
                size = _as_int(item.get("size"))
                digest = str(item.get("hash") or "")
                buckets.setdefault((size, digest), []).append(item)
            for (size, _digest), entries in buckets.items():
                yield (str(size) if size is not None else None), entries
            return
        for key, value in raw.items():
            if not isinstance(value, list):
                continue
            for group in value:
                yield str(key), group
        return
    if isinstance(raw, list):
        for group in raw:
            yield None, group


def _raw_group_entries(group: object) -> list[dict]:
    if isinstance(group, dict):
        files = group.get("files")
        if isinstance(files, list):
            return [f for f in files if isinstance(f, dict)]
        if "path" in group:
            return [group]
        return []
    if isinstance(group, list):
        return [f for f in group if isinstance(f, dict) and isinstance(f.get("path"), str)]
    return []


def _build_groups(raw: object) -> list[DuplicateGroup]:
    """Turn czkawka's parsed JSON into validated DuplicateGroups sorted by reclaimable bytes."""
    groups: list[DuplicateGroup] = []
    seen_keys: set[tuple[str, int]] = set()

    for size_key, raw_group in _iter_raw_groups(raw):
        files: list[DuplicateFile] = []
        seen_phys: set[tuple[int, int]] = set()
        group_hash: str | None = None
        group_size: int | None = None

        for entry in _raw_group_entries(raw_group):
            path = entry.get("path")
            if not isinstance(path, str) or not path:
                continue
            try:
                st = os.stat(path)
            except OSError:
                continue  # vanished between czkawka indexing and post-processing
            if not stat.S_ISREG(st.st_mode):
                continue
            phys = (st.st_dev, st.st_ino)
            if phys in seen_phys:
                continue  # another hard link to a file already in this group
            entry_size = _as_int(entry.get("size"))
            if entry_size is None or entry_size <= 0:
                key_size = _as_int(size_key)
                entry_size = key_size if key_size and key_size > 0 else st.st_size
            if group_size is None:
                group_size = entry_size
            h = entry.get("hash")
            if group_hash is None and isinstance(h, str) and h.strip():
                group_hash = h.strip()
            seen_phys.add(phys)
            files.append(DuplicateFile(path=path, size=entry_size, mtime_ns=st.st_mtime_ns))

        # Fewer than two physical copies => only hard links of the same inode; nothing reclaimable.
        if len(files) < 2 or group_size is None or group_size <= 0:
            continue
        if group_hash is None:
            joined = "\n".join(sorted(f.path for f in files))
            group_hash = hashlib.sha1(joined.encode("utf-8", "surrogatepass")).hexdigest()
        dedupe_key = (group_hash, group_size)
        if dedupe_key in seen_keys:
            continue
        seen_keys.add(dedupe_key)
        groups.append(
            DuplicateGroup(
                digest=group_hash,
                size_bytes=group_size,
                files=files,
                reclaimable_bytes=(len(files) - 1) * group_size,
            )
        )

    groups.sort(key=lambda g: (-g.reclaimable_bytes, g.digest, g.size_bytes))
    return groups


class CzkawkaEngine:
    """Adapter around the vendored ``czkawka_cli.exe`` duplicate finder."""

    def __init__(self, exe: str | None = None):
        exe = exe if exe is not None else paths.find_czkawka()
        self.exe: str | None = os.path.abspath(exe) if exe else None

    def status(self) -> EngineStatus:
        exe = self.exe
        if not exe or not os.path.isfile(exe):
            return EngineStatus(
                name=ENGINE_NAME,
                available=False,
                path=exe,
                version=None,
                note="czkawka_cli.exe not found (set DISKLENS_CZKAWKA or place it under vendor/czkawka/)",
            )
        try:
            proc = subprocess.run(
                [exe, "--version"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                creationflags=_creationflags(),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return EngineStatus(
                name=ENGINE_NAME,
                available=False,
                path=exe,
                version=None,
                note=f"failed to run czkawka --version: {exc}",
            )
        first_line = ""
        for line in (proc.stdout or "").splitlines():
            if line.strip():
                first_line = line.strip()
                break
        if proc.returncode != 0 or not first_line:
            detail = _tail(proc.stderr or proc.stdout or "") or "no output"
            return EngineStatus(
                name=ENGINE_NAME,
                available=False,
                path=exe,
                version=None,
                note=f"czkawka --version failed (exit {proc.returncode}): {detail}",
            )
        return EngineStatus(
            name=ENGINE_NAME,
            available=True,
            path=exe,
            version=first_line,
            note="",
        )

    def find_duplicates(
        self,
        roots: list[str],
        *,
        min_size_bytes: int = 8192,
        excluded_dirs: list[str] | None = None,
        progress: Callable[[str], None] | None = None,
        cancel: threading.Event | None = None,
    ) -> DupRun:
        roots = list(roots or [])
        if not roots:
            raise ValueError("roots must not be empty")
        min_size = max(0, int(min_size_bytes))
        exe = self.exe
        if not exe or not os.path.isfile(exe):
            raise EngineError(
                "czkawka_cli.exe not found; place it under vendor/czkawka/ or set DISKLENS_CZKAWKA"
            )

        def emit(message: str) -> None:
            if progress is not None:
                progress(message)

        if cancel is not None and cancel.is_set():
            raise EngineCancelled("czkawka duplicate scan cancelled before start")

        abs_roots = [os.path.abspath(os.fspath(r)) for r in roots]
        abs_excluded = [os.path.abspath(os.fspath(e)) for e in (excluded_dirs or [])]

        tmpdir = tempfile.mkdtemp(prefix="disklens_czkawka_")
        json_path = os.path.join(tmpdir, "dup.json")
        try:
            cmd = [exe, "dup"]
            for root in abs_roots:
                cmd += ["-d", root]
            for excluded in abs_excluded:
                cmd += ["-e", excluded]
            cmd += [
                "-p", json_path,
                "-N", "-M", "-W",
                "-m", str(min_size),
                "-s", "HASH",
                "-t", "BLAKE3",
                "-D", "NONE",
            ]
            emit(
                f"czkawka: scanning {len(abs_roots)} director"
                f"{'y' if len(abs_roots) == 1 else 'ies'} (min size {min_size} bytes)"
            )
            started = time.monotonic()
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    creationflags=_creationflags(),
                )
            except OSError as exc:
                raise EngineError(f"failed to start czkawka: {exc}") from exc

            out = err = ""
            last_beat = started
            while True:
                if cancel is not None and cancel.is_set():
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                    try:
                        proc.communicate(timeout=2)
                    except (subprocess.SubprocessError, OSError, ValueError):
                        pass
                    raise EngineCancelled("czkawka duplicate scan cancelled")
                try:
                    out, err = proc.communicate(timeout=_POLL_INTERVAL_S)
                    break
                except subprocess.TimeoutExpired:
                    now = time.monotonic()
                    if now - last_beat >= _HEARTBEAT_S:
                        last_beat = now
                        emit(f"czkawka: running ({now - started:.0f}s)")

            rc = proc.returncode
            for line in (out or "").splitlines():
                if line.strip():
                    emit(line.strip())
            if rc not in _OK_RETURNCODES:
                raise EngineError(f"czkawka failed with exit code {rc}: {_tail(err or out)}")
            emit(f"czkawka: finished in {time.monotonic() - started:.1f}s")
            raw = self._read_json(json_path, rc, err or out)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

        groups = _build_groups(raw)
        total = sum(g.reclaimable_bytes for g in groups)
        run = DupRun(
            run_id=uuid.uuid4().hex,
            scope=list(roots),
            groups=groups,
            created_at=datetime.now().astimezone().isoformat(timespec="seconds"),
            engine=ENGINE_NAME,
            total_reclaimable=total,
        )
        emit(f"czkawka: {len(groups)} duplicate group(s), {total} bytes reclaimable")
        return run

    @staticmethod
    def _read_json(path: str, rc: int, output: str) -> object:
        if not os.path.isfile(path):
            raise EngineError(f"czkawka did not write JSON output (exit {rc}): {_tail(output)}")
        try:
            with open(path, "r", encoding="utf-8-sig") as fh:
                return json.load(fh)
        except (OSError, ValueError) as exc:
            raise EngineError(f"failed to read czkawka JSON output: {exc}") from exc
