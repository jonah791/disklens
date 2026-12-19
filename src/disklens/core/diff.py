"""Snapshot-to-snapshot change analysis (contract: docs/architecture.md §4.4).

Accounting rules (chosen where the contract leaves room)
--------------------------------------------------------
* ``delta_bytes`` = ``b.unique_bytes - a.unique_bytes`` (whole-snapshot net).
* ``added_bytes`` / ``removed_bytes`` / ``grew_bytes`` / ``shrank_bytes`` sum
  over **files only** (``is_dir = 0``).  Directories also carry subtree
  ``charge_bytes``; summing them would double count parent directories.
  For plain files the four sums reconcile with ``delta_bytes``:
  ``delta ≈ added − removed + grew − shrank`` (exact when hard-link charge
  placement is stable; a path that changed type between file and directory is
  neither added nor removed).
* ``grew_dirs`` lists non-root directories (``is_dir = 1`` on both sides) whose
  ``charge_bytes`` increased.  It is display-only (directory charge deltas)
  and never enters the byte sums.  The root entry is excluded (its delta is
  already ``delta_bytes``); ``grew_files`` mirrors it for files.
* ``top_dirs`` compares direct children of the root (both sides must be
  children of their snapshot's root entry and match by ``rel_path``), i.e.
  top-level files and directories alike.  All matched items are listed —
  including zero / negative deltas — ordered by ``delta`` DESC and capped at
  10 (and by ``limit``).  Newly added or removed top-level items have no
  ``rel_path`` match on both sides and therefore appear in ``added_files`` /
  ``removed_files`` instead.
* All joins are done in SQL on ``rel_path`` within each snapshot
  (indexed by ``(snapshot_id, rel_path)``); full tables are never loaded.
* ``limit`` caps every list independently (``<= 0`` yields empty lists).
* Missing snapshots, or snapshots with a different root or ``volume_key``,
  raise ``ValueError`` (the latter with message ``"snapshots are not
  comparable"``).  Root comparison is case-insensitive (Windows paths).
"""
from __future__ import annotations

import os
from typing import Any


def _norm_root_for_compare(root_path: Any) -> str:
    text = str(root_path or "")
    if not text:
        return ""
    norm = os.path.normpath(text).rstrip("\\/")
    return norm.lower()


def diff_snapshots(store: Any, a_id: int, b_id: int, limit: int = 50) -> dict:
    """Compare snapshot ``a_id`` (before) with ``b_id`` (after)."""
    a = store.get_snapshot(int(a_id))
    if a is None:
        raise ValueError(f"snapshot not found: {a_id}")
    b = store.get_snapshot(int(b_id))
    if b is None:
        raise ValueError(f"snapshot not found: {b_id}")
    if (str(a["volume_key"]) != str(b["volume_key"])
            or _norm_root_for_compare(a["root_path"]) != _norm_root_for_compare(b["root_path"])):
        raise ValueError("snapshots are not comparable")

    conn = store.conn
    limit = max(0, int(limit))
    top_limit = min(10, limit)

    def rows(sql: str, params: tuple) -> list[dict]:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def scalar(sql: str, params: tuple) -> int:
        return int(conn.execute(sql, params).fetchone()[0] or 0)

    # ---- display lists -------------------------------------------------
    grew_dirs = rows(
        """
        SELECT b.rel_path AS rel_path,
               a.charge_bytes AS before,
               b.charge_bytes AS after,
               b.charge_bytes - a.charge_bytes AS delta
        FROM entries a
        JOIN entries b ON b.snapshot_id = ? AND b.rel_path = a.rel_path
        WHERE a.snapshot_id = ? AND a.is_dir = 1 AND b.is_dir = 1
          AND b.rel_path <> '' AND b.charge_bytes > a.charge_bytes
        ORDER BY delta DESC, b.rel_path ASC
        LIMIT ?
        """,
        (int(b_id), int(a_id), limit),
    )

    grew_files = rows(
        """
        SELECT b.rel_path AS rel_path,
               a.charge_bytes AS before,
               b.charge_bytes AS after,
               b.charge_bytes - a.charge_bytes AS delta
        FROM entries a
        JOIN entries b ON b.snapshot_id = ? AND b.rel_path = a.rel_path
        WHERE a.snapshot_id = ? AND a.is_dir = 0 AND b.is_dir = 0
          AND b.charge_bytes > a.charge_bytes
        ORDER BY delta DESC, b.rel_path ASC
        LIMIT ?
        """,
        (int(b_id), int(a_id), limit),
    )

    added_files = rows(
        """
        SELECT b.rel_path AS rel_path,
               b.charge_bytes AS bytes,
               b.mtime_ns AS mtime_ns
        FROM entries b
        LEFT JOIN entries a ON a.snapshot_id = ? AND a.rel_path = b.rel_path
        WHERE b.snapshot_id = ? AND b.is_dir = 0 AND a.id IS NULL
        ORDER BY b.charge_bytes DESC, b.rel_path ASC
        LIMIT ?
        """,
        (int(a_id), int(b_id), limit),
    )

    removed_files = rows(
        """
        SELECT a.rel_path AS rel_path,
               a.charge_bytes AS bytes
        FROM entries a
        LEFT JOIN entries b ON b.snapshot_id = ? AND b.rel_path = a.rel_path
        WHERE a.snapshot_id = ? AND a.is_dir = 0 AND b.id IS NULL
        ORDER BY a.charge_bytes DESC, a.rel_path ASC
        LIMIT ?
        """,
        (int(b_id), int(a_id), limit),
    )

    root_a = conn.execute(
        "SELECT id FROM entries WHERE snapshot_id=? AND rel_path=''", (int(a_id),)
    ).fetchone()
    root_b = conn.execute(
        "SELECT id FROM entries WHERE snapshot_id=? AND rel_path=''", (int(b_id),)
    ).fetchone()
    top_dirs: list[dict] = []
    if root_a is not None and root_b is not None and top_limit > 0:
        top_dirs = rows(
            """
            SELECT b.name AS name,
                   a.charge_bytes AS before,
                   b.charge_bytes AS after,
                   b.charge_bytes - a.charge_bytes AS delta
            FROM entries b
            JOIN entries a ON a.snapshot_id = ? AND a.rel_path = b.rel_path
            WHERE b.snapshot_id = ? AND b.parent_id = ? AND a.parent_id = ?
            ORDER BY delta DESC, b.rel_path ASC
            LIMIT ?
            """,
            (int(a_id), int(b_id), int(root_b["id"]), int(root_a["id"]), top_limit),
        )

    # ---- byte sums (files only; directories would double count) --------
    added_bytes = scalar(
        """
        SELECT COALESCE(SUM(b.charge_bytes), 0)
        FROM entries b
        LEFT JOIN entries a ON a.snapshot_id = ? AND a.rel_path = b.rel_path
        WHERE b.snapshot_id = ? AND b.is_dir = 0 AND a.id IS NULL
        """,
        (int(a_id), int(b_id)),
    )
    removed_bytes = scalar(
        """
        SELECT COALESCE(SUM(a.charge_bytes), 0)
        FROM entries a
        LEFT JOIN entries b ON b.snapshot_id = ? AND b.rel_path = a.rel_path
        WHERE a.snapshot_id = ? AND a.is_dir = 0 AND b.id IS NULL
        """,
        (int(b_id), int(a_id)),
    )
    grew_bytes = scalar(
        """
        SELECT COALESCE(SUM(b.charge_bytes - a.charge_bytes), 0)
        FROM entries a
        JOIN entries b ON b.snapshot_id = ? AND b.rel_path = a.rel_path
        WHERE a.snapshot_id = ? AND a.is_dir = 0 AND b.is_dir = 0
          AND b.charge_bytes > a.charge_bytes
        """,
        (int(b_id), int(a_id)),
    )
    shrank_bytes = scalar(
        """
        SELECT COALESCE(SUM(a.charge_bytes - b.charge_bytes), 0)
        FROM entries a
        JOIN entries b ON b.snapshot_id = ? AND b.rel_path = a.rel_path
        WHERE a.snapshot_id = ? AND a.is_dir = 0 AND b.is_dir = 0
          AND a.charge_bytes > b.charge_bytes
        """,
        (int(b_id), int(a_id)),
    )

    return {
        "a": a,
        "b": b,
        "delta_bytes": int(b["unique_bytes"]) - int(a["unique_bytes"]),
        "added_bytes": added_bytes,
        "removed_bytes": removed_bytes,
        "grew_bytes": grew_bytes,
        "shrank_bytes": shrank_bytes,
        "grew_dirs": grew_dirs,
        "grew_files": grew_files,
        "added_files": added_files,
        "removed_files": removed_files,
        "top_dirs": top_dirs,
    }
