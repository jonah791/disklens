"""Tests for disklens.core.diff (architecture §4.4). All data lives in tmp_path."""
from __future__ import annotations

import os
import shutil

import pytest

from disklens.core.db import Store
from disklens.core.diff import diff_snapshots
from disklens.core.scan import scan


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


def _snapshot_a(root):
    """Build the 'before' tree."""
    _write(root / "keep" / "grow.bin", size=1000)
    _write(root / "keep" / "shrink.bin", size=5000)
    _write(root / "keep" / "same.bin", size=700)
    _write(root / "keep" / "removed.bin", size=800)
    _write(root / "gone_dir" / "old.bin", size=3000)
    _write(root / "top_a" / "big.bin", size=4000)
    _write(root / "top_b" / "small.bin", size=900)


def _mutate_to_b(root):
    """Turn the 'before' tree into the 'after' tree."""
    _write(root / "keep" / "grow.bin", size=2500)       # +1500
    _write(root / "keep" / "shrink.bin", size=2000)     # -3000
    # keep/same.bin unchanged
    (root / "keep" / "removed.bin").unlink()            # removed 800
    _write(root / "keep" / "new_keep.bin", size=1500)   # added 1500
    shutil.rmtree(root / "gone_dir")                    # removed 3000
    _write(root / "top_a" / "big.bin", size=10000)      # +6000
    _write(root / "top_b" / "small.bin", size=1400)     # +500
    _write(root / "new_dir" / "fresh.bin", size=5000)   # added 5000, new top-level dir


@pytest.fixture
def pair(store, tmp_path):
    root = tmp_path / "vol" / "data"
    _snapshot_a(root)
    a = scan(store, str(root))
    _mutate_to_b(root)
    b = scan(store, str(root))
    return store, a.snapshot_id, b.snapshot_id, root


def test_diff_values_and_keys(pair):
    store, a_id, b_id, root = pair
    d = diff_snapshots(store, a_id, b_id)
    assert type(d) is dict
    assert set(d) == {
        "a", "b", "delta_bytes", "added_bytes", "removed_bytes", "grew_bytes",
        "shrank_bytes", "grew_dirs", "grew_files", "added_files", "removed_files", "top_dirs",
    }
    assert type(d["a"]) is dict and type(d["b"]) is dict
    assert d["a"]["id"] == a_id and d["b"]["id"] == b_id
    assert d["a"]["unique_bytes"] == 15400
    assert d["b"]["unique_bytes"] == 23100

    assert d["delta_bytes"] == 23100 - 15400 == 7700
    assert d["added_bytes"] == 1500 + 5000 == 6500
    assert d["removed_bytes"] == 800 + 3000 == 3800
    assert d["grew_bytes"] == 1500 + 6000 + 500 == 8000
    assert d["shrank_bytes"] == 3000
    # reconciliation identity for file-only sums
    assert d["added_bytes"] - d["removed_bytes"] + d["grew_bytes"] - d["shrank_bytes"] == d["delta_bytes"]

    assert d["grew_files"] == [
        {"rel_path": "top_a/big.bin", "before": 4000, "after": 10000, "delta": 6000},
        {"rel_path": "keep/grow.bin", "before": 1000, "after": 2500, "delta": 1500},
        {"rel_path": "top_b/small.bin", "before": 900, "after": 1400, "delta": 500},
    ]
    # directories in grew_dirs are display-only: root excluded, shrank dirs excluded
    assert d["grew_dirs"] == [
        {"rel_path": "top_a", "before": 4000, "after": 10000, "delta": 6000},
        {"rel_path": "top_b", "before": 900, "after": 1400, "delta": 500},
    ]
    assert sum(x["delta"] for x in d["grew_dirs"]) == 6500
    assert sum(x["delta"] for x in d["grew_files"]) == d["grew_bytes"] == 8000

    assert d["added_files"] == [
        {
            "rel_path": "new_dir/fresh.bin", "bytes": 5000,
            "mtime_ns": os.stat(root / "new_dir" / "fresh.bin").st_mtime_ns,
        },
        {
            "rel_path": "keep/new_keep.bin", "bytes": 1500,
            "mtime_ns": os.stat(root / "keep" / "new_keep.bin").st_mtime_ns,
        },
    ]
    assert d["removed_files"] == [
        {"rel_path": "gone_dir/old.bin", "bytes": 3000},
        {"rel_path": "keep/removed.bin", "bytes": 800},
    ]
    # top_dirs: direct children of root matched by rel_path (new_dir has no match in a)
    assert d["top_dirs"] == [
        {"name": "top_a", "before": 4000, "after": 10000, "delta": 6000},
        {"name": "top_b", "before": 900, "after": 1400, "delta": 500},
        {"name": "keep", "before": 7500, "after": 6700, "delta": -800},
    ]

    for key in ("grew_dirs", "grew_files", "added_files", "removed_files", "top_dirs"):
        assert type(d[key]) is list
        assert all(type(item) is dict for item in d[key])


def test_diff_limit_caps_each_list(pair):
    store, a_id, b_id, _ = pair

    d = diff_snapshots(store, a_id, b_id, limit=1)
    assert [x["rel_path"] for x in d["grew_files"]] == ["top_a/big.bin"]
    assert [x["rel_path"] for x in d["grew_dirs"]] == ["top_a"]
    assert [x["rel_path"] for x in d["added_files"]] == ["new_dir/fresh.bin"]
    assert [x["rel_path"] for x in d["removed_files"]] == ["gone_dir/old.bin"]
    assert [x["name"] for x in d["top_dirs"]] == ["top_a"]
    # sums and delta are not affected by limit
    assert (d["delta_bytes"], d["added_bytes"], d["removed_bytes"], d["grew_bytes"], d["shrank_bytes"]) == (
        7700, 6500, 3800, 8000, 3000,
    )

    d2 = diff_snapshots(store, a_id, b_id, limit=2)
    assert [x["rel_path"] for x in d2["grew_files"]] == ["top_a/big.bin", "keep/grow.bin"]
    assert [x["rel_path"] for x in d2["added_files"]] == ["new_dir/fresh.bin", "keep/new_keep.bin"]
    assert [x["rel_path"] for x in d2["removed_files"]] == ["gone_dir/old.bin", "keep/removed.bin"]
    assert [x["name"] for x in d2["top_dirs"]] == ["top_a", "top_b"]

    d0 = diff_snapshots(store, a_id, b_id, limit=0)
    for key in ("grew_dirs", "grew_files", "added_files", "removed_files", "top_dirs"):
        assert d0[key] == []
    assert d0["delta_bytes"] == 7700 and d0["grew_bytes"] == 8000


def test_diff_identical_snapshot(pair):
    store, a_id, _, _ = pair
    d = diff_snapshots(store, a_id, a_id)
    assert d["delta_bytes"] == 0
    for key in ("added_bytes", "removed_bytes", "grew_bytes", "shrank_bytes"):
        assert d[key] == 0
    for key in ("grew_dirs", "grew_files", "added_files", "removed_files"):
        assert d[key] == []
    # matched direct children of the root are listed even at delta 0 (sorted by rel_path on ties)
    assert [x["name"] for x in d["top_dirs"]] == ["gone_dir", "keep", "top_a", "top_b"]
    assert all(x["before"] == x["after"] and x["delta"] == 0 for x in d["top_dirs"])


def test_diff_incomparable_roots_raise(store, tmp_path):
    r1 = tmp_path / "x" / "one"
    r2 = tmp_path / "x" / "two"
    _write(r1 / "a.bin", size=10)
    _write(r2 / "a.bin", size=10)
    s1 = scan(store, str(r1)).snapshot_id
    s2 = scan(store, str(r2)).snapshot_id
    with pytest.raises(ValueError) as excinfo:
        diff_snapshots(store, s1, s2)
    assert str(excinfo.value) == "snapshots are not comparable"


def test_diff_incomparable_volume_key_raises(store, tmp_path):
    root = tmp_path / "volx" / "data"
    _snapshot_a(root)
    a_id = scan(store, str(root)).snapshot_id
    other = store.create_snapshot("another-volume", str(root), "native")
    store.finalize_snapshot(other, status="complete")
    with pytest.raises(ValueError, match="snapshots are not comparable"):
        diff_snapshots(store, a_id, other)


def test_diff_root_comparison_is_case_insensitive_and_normalized(store, tmp_path):
    root = tmp_path / "CaseDir" / "Data"
    _snapshot_a(root)
    a_id = scan(store, str(root)).snapshot_id
    b_id = scan(store, str(root).upper() + os.sep).snapshot_id
    assert store.get_snapshot(b_id)["root_path"] != store.get_snapshot(a_id)["root_path"]
    assert store.get_snapshot(b_id)["root_path"].lower() == str(root).lower()
    d = diff_snapshots(store, a_id, b_id)  # must not raise
    assert d["delta_bytes"] == 0
    for key in ("added_bytes", "removed_bytes", "grew_bytes", "shrank_bytes"):
        assert d[key] == 0
    for key in ("grew_dirs", "grew_files", "added_files", "removed_files"):
        assert d[key] == []


def test_diff_missing_snapshot_raises(store, pair):
    store, a_id, b_id, _ = pair
    with pytest.raises(ValueError, match="not found"):
        diff_snapshots(store, 999999, b_id)
    with pytest.raises(ValueError, match="not found"):
        diff_snapshots(store, a_id, 999999)


def test_diff_top_dirs_capped_at_ten(store, tmp_path):
    root = tmp_path / "tops"
    for i in range(12):
        _write(root / f"d{i:02d}" / "f.bin", size=1000 + i * 100)
    a_id = scan(store, str(root)).snapshot_id
    for i in range(12):
        _write(root / f"d{i:02d}" / "f.bin", size=1000 + i * 100 + (i + 1) * 10)
    b_id = scan(store, str(root)).snapshot_id

    d = diff_snapshots(store, a_id, b_id)
    assert len(d["top_dirs"]) == 10
    assert [x["delta"] for x in d["top_dirs"]] == [120, 110, 100, 90, 80, 70, 60, 50, 40, 30]
    assert [x["name"] for x in d["top_dirs"][:2]] == ["d11", "d10"]
    assert [x["name"] for x in d["top_dirs"][-1:]] == ["d02"]
    # grew_dirs is governed by the caller limit (default 50) -> all 12 fit
    assert len(d["grew_dirs"]) == 12
    assert [x["delta"] for x in d["grew_dirs"][:3]] == [120, 110, 100]
    assert d["grew_bytes"] == sum((i + 1) * 10 for i in range(12)) == 780
    assert d["delta_bytes"] == 780
    # caller limit below 10 also caps top_dirs
    assert len(diff_snapshots(store, a_id, b_id, limit=3)["top_dirs"]) == 3


def test_diff_top_dirs_matches_all_direct_children(store, tmp_path):
    root = tmp_path / "topfiles"
    _write(root / "rootfile.bin", size=100)
    _write(root / "dir_a" / "inside.bin", size=200)
    _write(root / "dir_b" / "inside.bin", size=300)
    a_id = scan(store, str(root)).snapshot_id

    _write(root / "rootfile.bin", size=400)          # +300
    _write(root / "dir_a" / "inside.bin", size=250)  # +50
    # dir_b unchanged (delta 0)
    _write(root / "new_rootfile.bin", size=50)       # new top-level file
    _write(root / "new_dir" / "new.bin", size=500)   # new top-level dir
    b_id = scan(store, str(root)).snapshot_id

    d = diff_snapshots(store, a_id, b_id)
    assert d["top_dirs"] == [
        {"name": "rootfile.bin", "before": 100, "after": 400, "delta": 300},
        {"name": "dir_a", "before": 200, "after": 250, "delta": 50},
        {"name": "dir_b", "before": 300, "after": 300, "delta": 0},
    ]
    assert [x["rel_path"] for x in d["added_files"]] == ["new_dir/new.bin", "new_rootfile.bin"]
    assert [x["bytes"] for x in d["added_files"]] == [500, 50]
    assert d["added_bytes"] == 550
    assert d["grew_bytes"] == 350
    assert d["grew_files"] == [
        {"rel_path": "rootfile.bin", "before": 100, "after": 400, "delta": 300},
        {"rel_path": "dir_a/inside.bin", "before": 200, "after": 250, "delta": 50},
    ]
    # grew_dirs includes only real directories (a top-level file is not a directory)
    assert d["grew_dirs"] == [{"rel_path": "dir_a", "before": 200, "after": 250, "delta": 50}]
    assert d["delta_bytes"] == 900 == 550 + 350


def test_diff_hardlink_addition_adds_no_unique_bytes(store, tmp_path):
    root = tmp_path / "hl_diff"
    orig = _write(root / "orig.bin", size=1000)
    a_id = scan(store, str(root)).snapshot_id
    try:
        os.link(orig, root / "z_link.bin")
    except (OSError, NotImplementedError):
        pytest.skip("hard links not supported on this filesystem")
    b_id = scan(store, str(root)).snapshot_id
    d = diff_snapshots(store, a_id, b_id)
    assert d["delta_bytes"] == 0
    assert d["a"]["unique_bytes"] == d["b"]["unique_bytes"] == 1000
    assert d["added_bytes"] - d["removed_bytes"] + d["grew_bytes"] - d["shrank_bytes"] == 0
    b_rows = {r["rel_path"]: r for r in store.iter_entries(b_id)}
    if b_rows["z_link.bin"]["charge_bytes"] == 0:
        # NTFS scan order visits orig.bin first, so the new link is charged 0
        assert d["added_bytes"] == 0
        assert [x["rel_path"] for x in d["added_files"]] == ["z_link.bin"]
        assert d["added_files"][0]["bytes"] == 0
