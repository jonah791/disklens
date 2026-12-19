"""Read-only aggregation helpers over an immutable snapshot (contract: docs/architecture.md §4.3).

All return values are plain Python ``dict`` / ``list`` objects (never
``sqlite3.Row``).  Entry dicts carry the full ``entries`` row columns:
``id, snapshot_id, parent_id, rel_path, name, is_dir, logical_bytes,
charge_bytes, mtime_ns, file_key, nlink, allocated_bytes``.

Sizes: ``charge_bytes`` is the accounted (global-unique) size.  For files it is
``logical_bytes`` on the first hard-link path and 0 on later paths; for
directories it is the subtree sum.  Every size-based view here uses
``charge_bytes`` so that all sums reconcile with ``unique_bytes``.

Conventions chosen where the contract leaves room:
* ``summary`` returns the snapshot row plus ``child_count`` = number of direct
  children of the snapshot root.  Missing snapshot -> ``ValueError``.
* ``children(store, sid, parent_id)``: ``parent_id=None`` is a convenience for
  "children of the snapshot root".
* ``top_files`` / ``largest_dirs`` filter with ``charge_bytes >= min_bytes``;
  ``largest_dirs`` excludes the root entry (``rel_path == ""``).
* ``treemap``: the start node is depth 0 and is expanded while ``depth <
  max_depth`` (so a depth of 3 yields four levels: 0..3).  Each expanded
  directory keeps its top ``max_children`` children by ``charge_bytes`` and
  merges the remainder into a single ``{"name": "其他 N 项", "rel_path": "",
  "bytes": sum, "is_dir": True, "aggregated": True, "children": []}`` node.
  Files always get ``"children": []``.  Unknown ``rel_path`` -> ``ValueError``.
* ``search``: literal case-insensitive (ASCII, SQLite LIKE semantics) substring
  match on ``rel_path`` or ``name``; ``%`` / ``_`` in the query are literal.
  Empty query or ``limit <= 0`` -> ``[]``.  Ordered by ``charge_bytes`` DESC.
"""
from __future__ import annotations

from typing import Any

_ENTRY_COLS = (
    "id, snapshot_id, parent_id, rel_path, name, is_dir, logical_bytes, charge_bytes,"
    " mtime_ns, file_key, nlink, allocated_bytes"
)


def _norm_rel(rel_path: str | None) -> str:
    if rel_path is None:
        return ""
    return str(rel_path).replace("\\", "/").strip("/")


def summary(store: Any, snapshot_id: int) -> dict:
    """Snapshot row (all ``snapshots`` columns) plus ``child_count`` (top-level entries)."""
    conn = store.conn
    row = conn.execute("SELECT * FROM snapshots WHERE id=?", (int(snapshot_id),)).fetchone()
    if row is None:
        raise ValueError(f"snapshot not found: {snapshot_id}")
    out = dict(row)
    top = conn.execute(
        "SELECT COUNT(*) FROM entries WHERE snapshot_id=? AND parent_id="
        "(SELECT id FROM entries WHERE snapshot_id=? AND rel_path='')",
        (int(snapshot_id), int(snapshot_id)),
    ).fetchone()
    out["child_count"] = int(top[0]) if top is not None else 0
    return out


def children(store: Any, snapshot_id: int, parent_id: int | None) -> list[dict]:
    """Direct children of ``parent_id`` ordered by ``charge_bytes`` DESC.

    ``parent_id=None`` means "children of the snapshot root".
    """
    conn = store.conn
    sid = int(snapshot_id)
    if parent_id is None:
        row = conn.execute(
            "SELECT id FROM entries WHERE snapshot_id=? AND rel_path=''", (sid,)
        ).fetchone()
        if row is None:
            return []
        parent_id = int(row["id"])
    rows = conn.execute(
        f"SELECT {_ENTRY_COLS} FROM entries WHERE snapshot_id=? AND parent_id=?"
        " ORDER BY charge_bytes DESC, id ASC",
        (sid, int(parent_id)),
    ).fetchall()
    return [dict(r) for r in rows]


def get_entry(store: Any, snapshot_id: int, rel_path: str) -> dict | None:
    """Entry by relative path (``""`` = root); ``None`` when absent."""
    row = store.conn.execute(
        f"SELECT {_ENTRY_COLS} FROM entries WHERE snapshot_id=? AND rel_path=?",
        (int(snapshot_id), _norm_rel(rel_path)),
    ).fetchone()
    return dict(row) if row is not None else None


def top_files(store: Any, snapshot_id: int, limit: int = 100, min_bytes: int = 0) -> list[dict]:
    """Files (``is_dir=0``) with ``charge_bytes >= min_bytes``, largest first.

    Order: ``charge_bytes`` DESC, then ``logical_bytes`` DESC, then ``rel_path``.
    """
    limit = int(limit)
    if limit <= 0:
        return []
    rows = store.conn.execute(
        f"SELECT {_ENTRY_COLS} FROM entries"
        " WHERE snapshot_id=? AND is_dir=0 AND charge_bytes>=?"
        " ORDER BY charge_bytes DESC, logical_bytes DESC, rel_path ASC LIMIT ?",
        (int(snapshot_id), int(min_bytes), limit),
    ).fetchall()
    return [dict(r) for r in rows]


def treemap(
    store: Any,
    snapshot_id: int,
    rel_path: str = "",
    max_depth: int = 3,
    max_children: int = 40,
) -> dict:
    """Hierarchical nodes for treemap rendering (see module docstring for rules)."""
    conn = store.conn
    sid = int(snapshot_id)
    rel = _norm_rel(rel_path)
    row = conn.execute(
        f"SELECT {_ENTRY_COLS} FROM entries WHERE snapshot_id=? AND rel_path=?", (sid, rel)
    ).fetchone()
    if row is None:
        raise ValueError(f"entry not found in snapshot {snapshot_id}: {rel_path!r}")
    depth_limit = max(0, int(max_depth))
    keep = max(0, int(max_children))
    return _build_node(conn, sid, dict(row), 0, depth_limit, keep)


def _build_node(conn: Any, snapshot_id: int, entry: dict, depth: int, max_depth: int, keep: int) -> dict:
    is_dir = bool(entry["is_dir"])
    node: dict = {
        "name": entry["name"],
        "rel_path": entry["rel_path"],
        "bytes": int(entry["charge_bytes"]),
        "is_dir": is_dir,
        "children": [],
    }
    if not is_dir or depth >= max_depth:
        return node
    rows = conn.execute(
        f"SELECT {_ENTRY_COLS} FROM entries WHERE snapshot_id=? AND parent_id=?"
        " ORDER BY charge_bytes DESC, id ASC",
        (snapshot_id, int(entry["id"])),
    ).fetchall()
    if not rows:
        return node
    kids = [dict(r) for r in rows]
    if len(kids) > keep:
        shown = kids[:keep]
        rest = kids[keep:]
        out = [_build_node(conn, snapshot_id, k, depth + 1, max_depth, keep) for k in shown]
        out.append({
            "name": f"其他 {len(rest)} 项",
            "rel_path": "",
            "bytes": sum(int(k["charge_bytes"]) for k in rest),
            "is_dir": True,
            "aggregated": True,
            "children": [],
        })
        node["children"] = out
    else:
        node["children"] = [
            _build_node(conn, snapshot_id, k, depth + 1, max_depth, keep) for k in kids
        ]
    return node


def _like_pattern(query: str) -> str:
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def search(store: Any, snapshot_id: int, query: str, limit: int = 200) -> list[dict]:
    """Substring search on ``rel_path`` / ``name`` (case-insensitive), biggest first."""
    limit = int(limit)
    if query is None or str(query) == "" or limit <= 0:
        return []
    pattern = _like_pattern(str(query))
    rows = store.conn.execute(
        f"SELECT {_ENTRY_COLS} FROM entries"
        " WHERE snapshot_id=? AND (rel_path LIKE ? ESCAPE '\\' OR name LIKE ? ESCAPE '\\')"
        " ORDER BY charge_bytes DESC, id ASC LIMIT ?",
        (int(snapshot_id), pattern, pattern, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def largest_dirs(store: Any, snapshot_id: int, limit: int = 50, min_bytes: int = 0) -> list[dict]:
    """All directories except the root, by ``charge_bytes`` DESC."""
    limit = int(limit)
    if limit <= 0:
        return []
    rows = store.conn.execute(
        f"SELECT {_ENTRY_COLS} FROM entries"
        " WHERE snapshot_id=? AND is_dir=1 AND rel_path<>'' AND charge_bytes>=?"
        " ORDER BY charge_bytes DESC, id ASC LIMIT ?",
        (int(snapshot_id), int(min_bytes), limit),
    ).fetchall()
    return [dict(r) for r in rows]
