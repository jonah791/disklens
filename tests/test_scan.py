"""Tests for disklens.core.scan (architecture §4.2). All data lives in tmp_path."""
from __future__ import annotations

import os
import subprocess
import threading

import pytest

from disklens.core import scan as scan_mod
from disklens.core.db import Store
from disklens.core.scan import ScanProgress, ScanResult, scan


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "disklens-test.db")
    try:
        yield s
    finally:
        s.close()


def _write(path, size=0, data=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size if data is None else data)
    return path


def test_scan_basic_counts_stats_and_parents(tmp_path, store):
    root = tmp_path / "root"
    _write(root / "a.txt", data=b"hello")
    _write(root / "big.bin", size=10000)
    _write(root / "sub" / "b.txt", data=b"world!")
    _write(root / "sub" / "deep" / "c.bin", size=2048)
    (root / "empty_dir").mkdir(parents=True)

    res = scan(store, str(root))
    assert isinstance(res, ScanResult)
    assert res.status == "complete"
    assert res.files == 4
    assert res.dirs == 4  # root, sub, sub/deep, empty_dir
    total = 5 + 10000 + 6 + 2048
    assert res.logical_bytes == total
    assert res.unique_bytes == total
    assert res.errors == 0
    assert res.duration_s >= 0

    snap = store.get_snapshot(res.snapshot_id)
    assert snap["status"] == "complete"
    assert snap["engine"] == "native"
    assert snap["root_path"] == os.path.abspath(str(root))
    assert not snap["root_path"].endswith("\\")
    assert snap["volume_key"] == f"{os.stat(root).st_dev:x}"
    assert snap["total_files"] == 4
    assert snap["total_dirs"] == 4
    assert snap["total_links"] == 0
    assert snap["logical_bytes"] == total
    assert snap["unique_bytes"] == total
    assert snap["error_count"] == 0
    assert snap["reparse_skipped"] == 0
    assert snap["note"] is None
    assert snap["started_at"] and snap["finished_at"]
    assert snap["finished_at"] >= snap["started_at"]
    assert snap["allocated_bytes"] is None

    entries = {r["rel_path"]: r for r in store.iter_entries(res.snapshot_id)}
    assert set(entries) == {
        "", "a.txt", "big.bin", "sub", "sub/b.txt", "sub/deep", "sub/deep/c.bin", "empty_dir",
    }
    for row in entries.values():
        assert row["snapshot_id"] == res.snapshot_id

    root_e = entries[""]
    assert root_e["parent_id"] is None
    assert root_e["name"] == "root"
    assert root_e["is_dir"] == 1
    assert root_e["logical_bytes"] == 0
    assert root_e["charge_bytes"] == res.unique_bytes
    assert root_e["file_key"] is None

    # parents
    assert entries["a.txt"]["parent_id"] == root_e["id"]
    assert entries["sub"]["parent_id"] == root_e["id"]
    assert entries["empty_dir"]["parent_id"] == root_e["id"]
    assert entries["sub/b.txt"]["parent_id"] == entries["sub"]["id"]
    assert entries["sub/deep"]["parent_id"] == entries["sub"]["id"]
    assert entries["sub/deep/c.bin"]["parent_id"] == entries["sub/deep"]["id"]

    # file fields
    for rel, expected_size in [
        ("a.txt", 5), ("big.bin", 10000), ("sub/b.txt", 6), ("sub/deep/c.bin", 2048),
    ]:
        row = entries[rel]
        st = os.lstat(root / rel)
        assert row["is_dir"] == 0
        assert row["name"] == rel.rsplit("/", 1)[-1]
        assert row["logical_bytes"] == expected_size
        assert row["charge_bytes"] == expected_size
        assert row["mtime_ns"] == st.st_mtime_ns
        assert row["nlink"] == st.st_nlink == 1
        assert row["file_key"] == f"{st.st_dev:x}:{st.st_ino}"
        assert row["allocated_bytes"] is None

    # directory charges roll up bottom-up
    assert entries["sub/deep"]["logical_bytes"] == 0
    assert entries["sub/deep"]["charge_bytes"] == 2048
    assert entries["sub"]["charge_bytes"] == 6 + 2048
    assert entries["empty_dir"]["charge_bytes"] == 0
    assert entries["sub/deep"]["charge_bytes"] == 2048
    for rel in ("sub", "sub/deep", "empty_dir"):
        assert entries[rel]["is_dir"] == 1
        assert entries[rel]["logical_bytes"] == 0
        assert entries[rel]["file_key"] is None


def test_scan_normalizes_root_path(tmp_path, store):
    root = tmp_path / "normalize_me"
    root.mkdir()
    _write(root / "f.bin", size=7)
    expected = os.path.abspath(str(root))

    res = scan(store, str(root) + os.sep)
    snap = store.get_snapshot(res.snapshot_id)
    assert snap["root_path"] == expected
    assert snap["root_path"].rstrip("\\") == expected.rstrip("\\")
    rows = {r["rel_path"]: r for r in store.iter_entries(res.snapshot_id)}
    assert rows[""]["name"] == "normalize_me"
    assert rows[""]["charge_bytes"] == 7

    res2 = scan(store, str(root).replace("\\", "/") + "/")
    assert store.get_snapshot(res2.snapshot_id)["root_path"] == expected

    assert scan_mod._normalize_root("C:\\") == "C:\\"
    assert scan_mod._normalize_root("C:/") == "C:\\"
    assert scan_mod._normalize_root("C:") == "C:\\"
    assert scan_mod._normalize_root(str(root) + "///") == expected
    assert scan_mod._normalize_root("E:\\some\\dir\\") == "E:\\some\\dir"


def test_scan_empty_directory(tmp_path, store):
    root = tmp_path / "empty"
    root.mkdir()
    res = scan(store, str(root))
    assert (res.files, res.dirs, res.logical_bytes, res.unique_bytes, res.status) == (
        0, 1, 0, 0, "complete",
    )
    rows = list(store.iter_entries(res.snapshot_id))
    assert len(rows) == 1
    assert rows[0]["rel_path"] == ""
    assert rows[0]["parent_id"] is None
    assert rows[0]["is_dir"] == 1
    assert rows[0]["charge_bytes"] == 0
    snap = store.get_snapshot(res.snapshot_id)
    assert snap["status"] == "complete"
    assert snap["total_files"] == 0 and snap["total_dirs"] == 1
    assert snap["note"] is None


def test_scan_records_engine(tmp_path, store):
    root = tmp_path / "engine"
    root.mkdir()
    res = scan(store, str(root), engine="custom-engine")
    assert store.get_snapshot(res.snapshot_id)["engine"] == "custom-engine"


@pytest.mark.parametrize("kind", ["missing", "file", "empty-string"])
def test_scan_invalid_root_raises_before_creating_snapshot(tmp_path, store, kind):
    if kind == "missing":
        target = str(tmp_path / "does_not_exist")
    elif kind == "file":
        target = str(_write(tmp_path / "not_a_dir.txt", size=3))
    else:
        target = ""
    with pytest.raises(ValueError):
        scan(store, target)
    assert store.list_snapshots() == []


def test_scan_distinct_files_in_same_dir_are_each_charged(tmp_path, store):
    """Regression: on Windows ``DirEntry.stat()`` (from directory enumeration) reports
    st_dev = st_ino = st_nlink = 0, which would give every file file_key "0:0" and
    charge only the first one. Metadata must come from ``os.lstat``."""
    root = tmp_path / "regress"
    root.mkdir()
    sizes = {"f1.bin": 11, "f2.bin": 22, "f3.bin": 33, "f4.bin": 44}
    for name, size in sizes.items():
        (root / name).write_bytes(bytes([len(name)]) * size)

    res = scan(store, str(root))
    assert res.status == "complete"
    assert res.files == 4
    assert res.logical_bytes == sum(sizes.values()) == 110
    assert res.unique_bytes == sum(sizes.values()) == 110

    rows = {r["rel_path"]: r for r in store.iter_entries(res.snapshot_id)}
    keys = set()
    for name, size in sizes.items():
        row = rows[name]
        assert row["logical_bytes"] == size
        assert row["charge_bytes"] == size
        st = os.lstat(root / name)
        assert row["file_key"] == f"{st.st_dev:x}:{st.st_ino}"
        assert row["nlink"] == 1
        keys.add(row["file_key"])
    assert len(keys) == 4  # four distinct physical identities
    assert rows[""]["charge_bytes"] == 110
    snap = store.get_snapshot(res.snapshot_id)
    assert snap["unique_bytes"] == 110
    assert snap["total_links"] == 0


def test_scan_hardlink_dedupe_charges(tmp_path, store):
    root = tmp_path / "hl"
    orig = _write(root / "a" / "orig.bin", size=4096)
    (root / "b").mkdir()
    try:
        os.link(orig, root / "b" / "link.bin")
    except (OSError, NotImplementedError):
        pytest.skip("hard links not supported on this filesystem")
    _write(root / "other.bin", size=100)

    res = scan(store, str(root))
    assert res.status == "complete"
    assert res.files == 3
    assert res.logical_bytes == 4096 * 2 + 100
    assert res.unique_bytes == 4096 + 100
    snap = store.get_snapshot(res.snapshot_id)
    assert snap["total_links"] == 2  # both paths report nlink == 2
    assert snap["logical_bytes"] == 4096 * 2 + 100
    assert snap["unique_bytes"] == 4096 + 100

    rows = {r["rel_path"]: r for r in store.iter_entries(res.snapshot_id)}
    orig_e, link_e = rows["a/orig.bin"], rows["b/link.bin"]
    st = os.lstat(orig)
    assert orig_e["logical_bytes"] == link_e["logical_bytes"] == 4096
    assert orig_e["file_key"] == link_e["file_key"] == f"{st.st_dev:x}:{st.st_ino}"
    assert orig_e["nlink"] == link_e["nlink"] == 2

    # first scanned path carries the full charge, later ones 0
    first, second = sorted([orig_e, link_e], key=lambda r: r["id"])
    assert first["charge_bytes"] == 4096
    assert second["charge_bytes"] == 0
    assert rows["a"]["charge_bytes"] + rows["b"]["charge_bytes"] == 4096
    assert rows["other.bin"]["charge_bytes"] == 100
    assert rows[""]["charge_bytes"] == res.unique_bytes == 4196


def test_scan_skips_junction_and_symlinks(tmp_path, store):
    outside = tmp_path / "outside"
    _write(outside / "hidden.txt", size=1234)
    root = tmp_path / "root"
    root.mkdir()
    _write(root / "visible.txt", size=10)
    skipped = 0

    junction = root / "jdir"
    made = False
    try:
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junction), str(outside)],
            capture_output=True, text=True, timeout=30,
        )
        made = proc.returncode == 0 and os.path.isjunction(junction)
    except Exception:
        made = False
    if made:
        skipped += 1

    target_file = _write(tmp_path / "target_file.txt", size=77)
    try:
        os.symlink(outside, root / "sdir", target_is_directory=True)
        skipped += 1
    except (OSError, NotImplementedError):
        pass
    try:
        os.symlink(target_file, root / "sfile.txt")
        skipped += 1
    except (OSError, NotImplementedError):
        pass

    if skipped == 0:
        pytest.skip("could not create a junction or symlink on this system")

    res = scan(store, str(root))
    assert res.status == "complete"
    assert res.files == 1
    assert res.dirs == 1
    assert res.logical_bytes == 10
    assert res.unique_bytes == 10
    rows = {r["rel_path"]: r for r in store.iter_entries(res.snapshot_id)}
    assert set(rows) == {"", "visible.txt"}
    snap = store.get_snapshot(res.snapshot_id)
    assert snap["reparse_skipped"] == skipped
    assert snap["total_files"] == 1
    assert snap["total_dirs"] == 1


def test_scan_progress_callback_initial_and_final(tmp_path, store):
    root = tmp_path / "prog"
    _write(root / "f1.bin", size=10)
    _write(root / "d" / "f2.bin", size=20)
    calls = []

    def on_progress(p):
        assert isinstance(p, ScanProgress)
        calls.append((p.files, p.dirs, p.bytes, p.current_path))

    res = scan(store, str(root), progress=on_progress)
    assert res.status == "complete"
    assert len(calls) >= 2
    assert calls[0][:3] == (0, 1, 0)
    assert calls[0][3] == os.path.abspath(str(root))
    assert calls[-1][:3] == (2, 2, 30)
    files_seq = [c[0] for c in calls]
    assert files_seq == sorted(files_seq)
    assert files_seq[0] == 0 and files_seq[-1] == 2
    assert all(isinstance(c[3], str) and c[3] for c in calls)


def test_scan_cancel_from_progress_callback(tmp_path, store):
    root = tmp_path / "cancel"
    _write(root / "f.bin", size=5)
    cancel = threading.Event()
    calls = []

    def on_progress(p):
        calls.append(p)
        cancel.set()

    res = scan(store, str(root), progress=on_progress, cancel=cancel)
    assert res.status == "cancelled"
    assert res.files == 0
    assert res.dirs == 1
    assert res.logical_bytes == 0
    assert res.unique_bytes == 0
    snap = store.get_snapshot(res.snapshot_id)
    assert snap["status"] == "cancelled"
    assert snap["finished_at"]
    rows = list(store.iter_entries(res.snapshot_id))
    assert len(rows) == 1
    assert rows[0]["rel_path"] == ""
    assert rows[0]["charge_bytes"] == 0


def test_scan_cancel_midway_after_periodic_progress(tmp_path, store):
    root = tmp_path / "many"
    root.mkdir()
    total_files = 2050
    for i in range(total_files):
        (root / f"f{i:04d}.txt").write_bytes(b"ab")

    cancel = threading.Event()
    seen = []

    def on_progress(p):
        seen.append((p.files, p.dirs, p.bytes))
        if p.files >= 1000:
            cancel.set()

    res = scan(store, str(root), progress=on_progress, cancel=cancel)
    assert res.status == "cancelled"
    assert 1000 <= res.files < total_files
    assert any(f >= 1000 for f, _, _ in seen)
    snap = store.get_snapshot(res.snapshot_id)
    assert snap["status"] == "cancelled"
    assert snap["total_files"] == res.files
    assert snap["logical_bytes"] == res.logical_bytes == res.files * 2
    assert snap["unique_bytes"] == res.unique_bytes == res.files * 2
    assert snap["note"] is None

    # persisted data is internally consistent: root charge == sum of children == unique
    rows = list(store.iter_entries(res.snapshot_id))
    assert len(rows) == res.files + 1
    root_row = next(r for r in rows if r["rel_path"] == "")
    assert root_row["charge_bytes"] == res.unique_bytes
    child_sum = sum(r["charge_bytes"] for r in rows if r["parent_id"] == root_row["id"])
    assert child_sum == res.unique_bytes


def test_scan_max_entries_truncates_and_still_rolls_up(tmp_path, store):
    root = tmp_path / "trunc"
    for i in range(12):
        _write(root / f"d{i % 3}" / f"f{i:02d}.bin", size=100 * (i + 1))

    res = scan(store, str(root), max_entries=6)
    assert res.status == "complete"
    assert res.files + res.dirs == 6
    assert res.unique_bytes == res.logical_bytes > 0
    snap = store.get_snapshot(res.snapshot_id)
    assert snap["status"] == "complete"
    assert snap["note"] == "truncated at 6"
    assert snap["total_files"] == res.files
    assert snap["total_dirs"] == res.dirs
    assert snap["unique_bytes"] == res.unique_bytes
    assert snap["logical_bytes"] == res.logical_bytes
    assert store.count_entries(res.snapshot_id) == 6

    rows = {r["rel_path"]: r for r in store.iter_entries(res.snapshot_id)}
    root_row = rows[""]
    assert root_row["charge_bytes"] == res.unique_bytes
    children_of: dict = {}
    for r in rows.values():
        children_of.setdefault(r["parent_id"], []).append(r)
    for r in rows.values():
        if r["is_dir"]:
            assert r["charge_bytes"] == sum(k["charge_bytes"] for k in children_of.get(r["id"], []))
    assert sum(k["charge_bytes"] for k in children_of[root_row["id"]]) == res.unique_bytes


def test_scan_max_entries_one_and_not_truncated(tmp_path, store):
    root = tmp_path / "one"
    _write(root / "x.bin", size=9)

    res = scan(store, str(root), max_entries=1)
    assert res.status == "complete"
    assert (res.files, res.dirs, res.unique_bytes) == (0, 1, 0)
    snap = store.get_snapshot(res.snapshot_id)
    assert snap["note"] == "truncated at 1"
    assert store.count_entries(res.snapshot_id) == 1

    res2 = scan(store, str(root), max_entries=1000)
    assert res2.files == 1
    assert store.get_snapshot(res2.snapshot_id)["note"] is None


class _GhostEntry:
    """Entry whose stat always fails (simulates a file vanishing mid-scan)."""

    def __init__(self, parent, name):
        self.name = name
        self.path = os.path.join(str(parent), name)

    def is_symlink(self):
        return False

    def is_dir(self, follow_symlinks=True):
        return False

    def stat(self, follow_symlinks=True):
        raise PermissionError(13, "Access is denied (simulated)", self.path)

    def __fspath__(self):
        return self.path


class _ScandirWrapper:
    def __init__(self, inner, extra=()):
        self._inner = inner
        self._extra = list(extra)

    def __iter__(self):
        yield from self._inner
        yield from self._extra

    def close(self):
        self._inner.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def test_scan_per_entry_and_per_dir_errors_are_counted(tmp_path, store, monkeypatch):
    root = tmp_path / "errs"
    _write(root / "ok.txt", size=11)
    _write(root / "locked" / "secret.bin", size=500)
    _write(root / "sub" / "fine.bin", size=22)
    real_scandir = os.scandir
    root_norm = os.path.normcase(os.path.abspath(str(root)))
    locked_norm = os.path.normcase(os.path.abspath(str(root / "locked")))

    def fake_scandir(path):
        norm = os.path.normcase(os.path.abspath(os.fspath(path)))
        if norm == root_norm:
            return _ScandirWrapper(real_scandir(path), [_GhostEntry(root, "ghost.tmp")])
        if norm == locked_norm:
            raise PermissionError(13, "Access is denied (simulated)", str(path))
        return real_scandir(path)

    monkeypatch.setattr(scan_mod.os, "scandir", fake_scandir)
    res = scan(store, str(root))
    monkeypatch.undo()

    assert res.status == "complete"
    assert res.errors == 2
    assert res.files == 2
    assert res.logical_bytes == 33
    assert res.unique_bytes == 33
    snap = store.get_snapshot(res.snapshot_id)
    assert snap["status"] == "complete"
    assert snap["error_count"] == 2
    rows = {r["rel_path"]: r for r in store.iter_entries(res.snapshot_id)}
    assert set(rows) == {"", "ok.txt", "locked", "sub", "sub/fine.bin"}
    assert "ghost.tmp" not in rows
    assert rows["locked"]["is_dir"] == 1
    assert rows["locked"]["charge_bytes"] == 0
    assert rows["sub"]["charge_bytes"] == 22
    assert rows[""]["charge_bytes"] == 33


def test_scan_root_listing_failure_finalizes_failed(tmp_path, store, monkeypatch):
    root = tmp_path / "denied"
    root.mkdir()
    real_scandir = os.scandir
    root_norm = os.path.normcase(os.path.abspath(str(root)))

    def fake_scandir(path):
        if os.path.normcase(os.path.abspath(os.fspath(path))) == root_norm:
            raise PermissionError(13, "denied (simulated)", str(path))
        return real_scandir(path)

    monkeypatch.setattr(scan_mod.os, "scandir", fake_scandir)
    res = scan(store, str(root))
    monkeypatch.undo()

    assert res.status == "failed"
    assert res.errors == 1
    snap = store.get_snapshot(res.snapshot_id)
    assert snap["status"] == "failed"
    assert snap["error_count"] == 1
    assert "failed to open root" in (snap["note"] or "")
    rows = list(store.iter_entries(res.snapshot_id))
    assert len(rows) == 1
    assert rows[0]["rel_path"] == ""
    assert rows[0]["charge_bytes"] == 0


def test_scan_repeated_and_after_snapshot_delete(tmp_path, store):
    root = tmp_path / "again"
    _write(root / "a.bin", size=10)
    _write(root / "d" / "b.bin", size=20)

    r1 = scan(store, str(root))
    r2 = scan(store, str(root))
    assert r1.snapshot_id != r2.snapshot_id
    assert r1.unique_bytes == r2.unique_bytes == 30

    rows2 = {r["rel_path"]: r for r in store.iter_entries(r2.snapshot_id)}
    assert rows2[""]["parent_id"] is None
    assert rows2["a.bin"]["parent_id"] == rows2[""]["id"]
    assert rows2["d"]["parent_id"] == rows2[""]["id"]
    assert rows2["d/b.bin"]["parent_id"] == rows2["d"]["id"]

    ids1 = {r["id"] for r in store.iter_entries(r1.snapshot_id)}
    ids2 = {r["id"] for r in store.iter_entries(r2.snapshot_id)}
    assert ids1.isdisjoint(ids2)
    assert max(ids1) < min(ids2)

    # deleting the newest snapshot does not let ids be reused
    store.delete_snapshot(r2.snapshot_id)
    r3 = scan(store, str(root))
    ids3 = {r["id"] for r in store.iter_entries(r3.snapshot_id)}
    assert ids3.isdisjoint(ids1)
    assert min(ids3) > max(ids2)
    rows3 = {r["rel_path"]: r for r in store.iter_entries(r3.snapshot_id)}
    assert rows3[""]["parent_id"] is None
    assert rows3["d"]["parent_id"] == rows3[""]["id"]
    assert rows3["d/b.bin"]["parent_id"] == rows3["d"]["id"]
    assert rows3[""]["charge_bytes"] == 30
