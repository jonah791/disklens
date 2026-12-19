"""SQLite store for DiskLens (contract: docs/architecture.md §3)."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from .models import Claim, DuplicateFile, DuplicateGroup, DupRun

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    volume_key TEXT NOT NULL,
    root_path TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    engine TEXT NOT NULL DEFAULT 'native',
    total_files INTEGER NOT NULL DEFAULT 0,
    total_dirs INTEGER NOT NULL DEFAULT 0,
    total_links INTEGER NOT NULL DEFAULT 0,
    logical_bytes INTEGER NOT NULL DEFAULT 0,
    unique_bytes INTEGER NOT NULL DEFAULT 0,
    allocated_bytes INTEGER,
    error_count INTEGER NOT NULL DEFAULT 0,
    reparse_skipped INTEGER NOT NULL DEFAULT 0,
    note TEXT
);
CREATE TABLE IF NOT EXISTS entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_id INTEGER NOT NULL REFERENCES snapshots(id) ON DELETE CASCADE,
    parent_id INTEGER,
    rel_path TEXT NOT NULL,
    name TEXT NOT NULL,
    is_dir INTEGER NOT NULL,
    logical_bytes INTEGER NOT NULL DEFAULT 0,
    charge_bytes INTEGER NOT NULL DEFAULT 0,
    mtime_ns INTEGER,
    file_key TEXT,
    nlink INTEGER NOT NULL DEFAULT 1,
    allocated_bytes INTEGER
);
CREATE INDEX IF NOT EXISTS idx_entries_snap_parent ON entries(snapshot_id, parent_id);
CREATE INDEX IF NOT EXISTS idx_entries_snap_rel ON entries(snapshot_id, rel_path);
CREATE INDEX IF NOT EXISTS idx_entries_snap_key ON entries(snapshot_id, file_key);
CREATE INDEX IF NOT EXISTS idx_entries_snap_charge ON entries(snapshot_id, charge_bytes);
CREATE TABLE IF NOT EXISTS claims (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_id INTEGER NOT NULL REFERENCES snapshots(id) ON DELETE CASCADE,
    rule_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    software_id TEXT NOT NULL,
    software_name TEXT NOT NULL,
    resource_type TEXT NOT NULL,
    root_rel_path TEXT NOT NULL,
    bytes INTEGER NOT NULL,
    file_count INTEGER NOT NULL,
    risk TEXT NOT NULL,
    confidence TEXT NOT NULL DEFAULT 'high'
);
CREATE INDEX IF NOT EXISTS idx_claims_snap ON claims(snapshot_id);
CREATE TABLE IF NOT EXISTS duplicate_groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    digest TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    files_json TEXT NOT NULL,
    reclaimable_bytes INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    scope TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dup_run ON duplicate_groups(run_id);
CREATE TABLE IF NOT EXISTS operations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL DEFAULT 'cleanup',
    mode TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    started_at TEXT NOT NULL,
    finished_at TEXT,
    volume_key TEXT,
    free_before INTEGER,
    free_after INTEGER,
    planned_bytes INTEGER NOT NULL DEFAULT 0,
    executed_bytes INTEGER NOT NULL DEFAULT 0,
    freed_measured INTEGER,
    manifest_path TEXT,
    summary TEXT
);
CREATE TABLE IF NOT EXISTS operation_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    op_id INTEGER NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    path TEXT NOT NULL,
    orig_path TEXT,
    bytes INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'done',
    error TEXT,
    rule_id TEXT,
    risk TEXT,
    verify_ok INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_opitems_op ON operation_items(op_id);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class Store:
    def __init__(self, db_path: str | Path):
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        try:
            self.conn.commit()
        finally:
            self.conn.close()

    def commit(self) -> None:
        self.conn.commit()

    # ------------------------------------------------------------------ snapshots
    def create_snapshot(self, volume_key: str, root_path: str, engine: str = "native") -> int:
        cur = self.conn.execute(
            "INSERT INTO snapshots(volume_key, root_path, started_at, status, engine) VALUES (?,?,?,?,?)",
            (volume_key, root_path, _now(), "running", engine),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def finalize_snapshot(self, snapshot_id: int, **stats: Any) -> None:
        allowed = {
            "finished_at", "status", "engine", "total_files", "total_dirs", "total_links",
            "logical_bytes", "unique_bytes", "allocated_bytes", "error_count",
            "reparse_skipped", "note",
        }
        cols = {k: v for k, v in stats.items() if k in allowed}
        if "finished_at" not in cols:
            cols["finished_at"] = _now()
        if not cols:
            return
        sets = ", ".join(f"{k}=?" for k in cols)
        self.conn.execute(f"UPDATE snapshots SET {sets} WHERE id=?", [*cols.values(), snapshot_id])
        self.conn.commit()

    def get_snapshot(self, snapshot_id: int) -> dict | None:
        row = self.conn.execute("SELECT * FROM snapshots WHERE id=?", (snapshot_id,)).fetchone()
        return dict(row) if row else None

    def list_snapshots(self, volume_key: str | None = None) -> list[dict]:
        if volume_key:
            rows = self.conn.execute(
                "SELECT * FROM snapshots WHERE volume_key=? ORDER BY id DESC", (volume_key,)
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM snapshots ORDER BY id DESC").fetchall()
        return [dict(r) for r in rows]

    def delete_snapshot(self, snapshot_id: int) -> None:
        self.conn.execute("DELETE FROM snapshots WHERE id=?", (snapshot_id,))
        self.conn.commit()

    # ------------------------------------------------------------------ entries
    def insert_entries(self, rows: Iterable[tuple]) -> None:
        self.conn.executemany(
            "INSERT INTO entries(snapshot_id,parent_id,rel_path,name,is_dir,logical_bytes,charge_bytes,"
            "mtime_ns,file_key,nlink,allocated_bytes) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            list(rows),
        )
        self.conn.commit()

    def update_charge(self, updates: list[tuple[int, int]]) -> None:
        """updates: list of (charge_bytes, entry_id)."""
        if updates:
            self.conn.executemany("UPDATE entries SET charge_bytes=? WHERE id=?", updates)
            self.conn.commit()

    def iter_entries(self, snapshot_id: int):
        return self.conn.execute("SELECT * FROM entries WHERE snapshot_id=? ORDER BY id", (snapshot_id,))

    def count_entries(self, snapshot_id: int) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM entries WHERE snapshot_id=?", (snapshot_id,)).fetchone()[0])

    # ------------------------------------------------------------------ claims
    def replace_claims(self, snapshot_id: int, claims: list[Claim]) -> None:
        self.conn.execute("DELETE FROM claims WHERE snapshot_id=?", (snapshot_id,))
        self.conn.executemany(
            "INSERT INTO claims(snapshot_id,rule_id,title,software_id,software_name,resource_type,"
            "root_rel_path,bytes,file_count,risk,confidence) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    snapshot_id, c.rule_id, c.title, c.software_id, c.software_name, c.resource_type,
                    c.root_rel_path, c.bytes, c.file_count, c.risk, c.confidence,
                )
                for c in claims
            ],
        )
        self.conn.commit()

    def list_claims(self, snapshot_id: int) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM claims WHERE snapshot_id=? ORDER BY bytes DESC", (snapshot_id,)
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ duplicates
    def save_duplicate_groups(self, run: DupRun) -> None:
        self.conn.executemany(
            "INSERT INTO duplicate_groups(run_id,digest,size_bytes,files_json,reclaimable_bytes,created_at,scope)"
            " VALUES (?,?,?,?,?,?,?)",
            [
                (
                    run.run_id, g.digest, g.size_bytes,
                    json.dumps([f.path for f in g.files], ensure_ascii=False),
                    g.reclaimable_bytes, run.created_at, json.dumps(run.scope, ensure_ascii=False),
                )
                for g in run.groups
            ],
        )
        self.conn.commit()

    def list_duplicate_runs(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT run_id, MIN(created_at) AS created_at, MAX(scope) AS scope, COUNT(*) AS groups,"
            " COALESCE(SUM(reclaimable_bytes),0) AS total_reclaimable, COALESCE(MAX(size_bytes),0) AS max_group"
            " FROM duplicate_groups GROUP BY run_id ORDER BY created_at DESC, id DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    def list_duplicate_groups(self, run_id: str) -> list[DuplicateGroup]:
        rows = self.conn.execute(
            "SELECT id, digest, size_bytes, files_json, reclaimable_bytes FROM duplicate_groups"
            " WHERE run_id=? ORDER BY reclaimable_bytes DESC, id", (run_id,)
        ).fetchall()
        out: list[DuplicateGroup] = []
        for r in rows:
            paths = json.loads(r["files_json"])
            out.append(
                DuplicateGroup(
                    digest=r["digest"], size_bytes=r["size_bytes"],
                    files=[DuplicateFile(path=p, size=r["size_bytes"], mtime_ns=None) for p in paths],
                    reclaimable_bytes=r["reclaimable_bytes"], id=r["id"],
                )
            )
        return out

    # ------------------------------------------------------------------ operations
    def create_operation(self, mode: str, planned_bytes: int = 0, volume_key: str = "") -> int:
        cur = self.conn.execute(
            "INSERT INTO operations(kind,mode,status,started_at,planned_bytes,volume_key) VALUES (?,?,?,?,?,?)",
            ("cleanup", mode, "running", _now(), int(planned_bytes), volume_key or ""),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def add_operation_item(self, op_id: int, **kw: Any) -> None:
        allowed = ("path", "orig_path", "bytes", "status", "error", "rule_id", "risk", "verify_ok")
        vals = {k: kw.get(k) for k in allowed}
        vals["op_id"] = op_id
        vals["path"] = vals.get("path") or ""
        vals["bytes"] = int(vals.get("bytes") or 0)
        vals["status"] = vals.get("status") or "done"
        vals["verify_ok"] = int(vals.get("verify_ok") or 0)
        cols = ", ".join(vals.keys())
        qs = ", ".join("?" for _ in vals)
        self.conn.execute(f"INSERT INTO operation_items({cols}) VALUES ({qs})", list(vals.values()))
        self.conn.commit()

    def update_operation_item(self, item_id: int, **kw: Any) -> None:
        allowed = ("path", "orig_path", "bytes", "status", "error", "rule_id", "risk", "verify_ok")
        cols = {k: v for k, v in kw.items() if k in allowed}
        if not cols:
            return
        sets = ", ".join(f"{k}=?" for k in cols)
        self.conn.execute(f"UPDATE operation_items SET {sets} WHERE id=?", [*cols.values(), item_id])
        self.conn.commit()

    def update_operation(self, op_id: int, **cols: Any) -> None:
        allowed = (
            "status", "finished_at", "volume_key", "free_before", "free_after", "planned_bytes",
            "executed_bytes", "freed_measured", "manifest_path", "summary",
        )
        vals = {k: v for k, v in cols.items() if k in allowed}
        if not vals:
            return
        sets = ", ".join(f"{k}=?" for k in vals)
        self.conn.execute(f"UPDATE operations SET {sets} WHERE id=?", [*vals.values(), op_id])
        self.conn.commit()

    def get_operation(self, op_id: int) -> dict | None:
        row = self.conn.execute("SELECT * FROM operations WHERE id=?", (op_id,)).fetchone()
        return dict(row) if row else None

    def list_operations(self) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM operations ORDER BY id DESC").fetchall()
        return [dict(r) for r in rows]

    def list_operation_items(self, op_id: int) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM operation_items WHERE op_id=? ORDER BY id", (op_id,)).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ settings
    def setting_get(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def setting_set(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        self.conn.commit()
