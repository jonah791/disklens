"""Tests for disklens.core.aggregate (architecture §4.3). All data lives in tmp_path."""
from __future__ import annotations

import os

import pytest

from disklens.core.aggregate import (
    children,
    get_entry,
    largest_dirs,
    search,
    summary,
    top_files,
    treemap,
)
from disklens.core.db import Store
from disklens.core.scan import scan

FILES = {
    "docs/report.pdf": 5000,
    "docs/notes.txt": 100,
    "docs/sub/deep.bin": 300,
    "media/clip.mp4": 20000,
    "media/song.mp3": 6000,
    "readme.md": 50,
    "Alpha.TXT": 10,
    "zeta.log": 20,
    "50%off.txt": 7,
    "a_b.txt": 8,
    "axb.txt": 9,
}
TOTAL = sum(FILES.values())  # 31504
ENTRY_KEYS = {
    "id", "snapshot_id", "parent_id", "rel_path", "name", "is_dir", "logical_bytes",
    "charge_bytes", "mtime_ns", "file_key", "nlink", "allocated_bytes",
}


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "disklens-test.db")
    try:
        yield s
    finally:
        s.close()


@pytest.fixture
def snap(tmp_path, store):
    root = tmp_path / "root"
    for rel, size in FILES.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * size)
    (root / "empty").mkdir(parents=True)
    res = scan(store, str(root))
    assert res.status == "complete"
    assert res.unique_bytes == TOTAL
    return res.snapshot_id


def test_summary(store, snap, tmp_path):
    s = summary(store, snap)
    assert type(s) is dict
    assert s["id"] == snap
    assert s["status"] == "complete"
    assert s["engine"] == "native"
    assert s["total_files"] == len(FILES) == 11
    assert s["total_dirs"] == 5  # root, docs, docs/sub, media, empty
    assert s["logical_bytes"] == TOTAL
    assert s["unique_bytes"] == TOTAL
    assert s["child_count"] == 9  # 3 dirs + 6 top-level files
    assert s["root_path"] == os.path.abspath(str(tmp_path / "root"))
    with pytest.raises(ValueError):
        summary(store, 999999)


def test_children(store, snap):
    root = get_entry(store, snap, "")
    assert root is not None
    kids = children(store, snap, root["id"])
    assert isinstance(kids, list)
    assert all(type(k) is dict for k in kids)
    assert [k["name"] for k in kids] == [
        "media", "docs", "readme.md", "zeta.log", "Alpha.TXT",
        "axb.txt", "a_b.txt", "50%off.txt", "empty",
    ]
    charges = [k["charge_bytes"] for k in kids]
    assert charges == sorted(charges, reverse=True)
    assert [k["charge_bytes"] for k in kids] == [
        26000, 5400, 50, 20, 10, 9, 8, 7, 0,
    ]
    assert ENTRY_KEYS <= set(kids[0])

    # parent_id=None is the convenience form for "children of the root"
    assert [k["id"] for k in children(store, snap, None)] == [k["id"] for k in kids]

    docs = get_entry(store, snap, "docs")
    dkids = children(store, snap, docs["id"])
    assert [k["rel_path"] for k in dkids] == [
        "docs/report.pdf", "docs/sub", "docs/notes.txt",
    ]
    assert [k["charge_bytes"] for k in dkids] == [5000, 300, 100]
    assert [k["is_dir"] for k in dkids] == [0, 1, 0]
    assert all(k["parent_id"] == docs["id"] for k in dkids)

    empty = get_entry(store, snap, "empty")
    assert children(store, snap, empty["id"]) == []
    assert children(store, snap, 10**9) == []


def test_get_entry(store, snap):
    root = get_entry(store, snap, "")
    assert type(root) is dict
    assert root["rel_path"] == ""
    assert root["is_dir"] == 1
    assert root["parent_id"] is None
    assert root["name"] == "root"
    assert root["charge_bytes"] == TOTAL
    assert ENTRY_KEYS <= set(root)

    e = get_entry(store, snap, "docs/report.pdf")
    assert e["is_dir"] == 0
    assert e["name"] == "report.pdf"
    assert e["logical_bytes"] == 5000
    assert e["charge_bytes"] == 5000
    assert e["parent_id"] == get_entry(store, snap, "docs")["id"]
    # backslashes / stray slashes are normalized
    assert get_entry(store, snap, "docs\\report.pdf")["id"] == e["id"]
    assert get_entry(store, snap, "/docs/report.pdf/")["id"] == e["id"]

    sub = get_entry(store, snap, "docs/sub")
    assert sub["is_dir"] == 1
    assert sub["charge_bytes"] == 300
    assert sub["logical_bytes"] == 0

    assert get_entry(store, snap, "docs/missing.bin") is None
    assert get_entry(store, 999999, "") is None


def test_top_files(store, snap):
    top = top_files(store, snap, limit=3)
    assert isinstance(top, list) and all(type(t) is dict for t in top)
    assert [t["rel_path"] for t in top] == [
        "media/clip.mp4", "media/song.mp3", "docs/report.pdf",
    ]
    assert [t["charge_bytes"] for t in top] == [20000, 6000, 5000]
    assert all(t["is_dir"] == 0 for t in top)

    # default: all files, charge DESC
    everything = top_files(store, snap)
    assert len(everything) == len(FILES)
    assert [t["charge_bytes"] for t in everything] == sorted(
        (t["charge_bytes"] for t in everything), reverse=True
    )
    assert all(t["is_dir"] == 0 for t in everything)

    # min_bytes is inclusive and applies to charge_bytes
    assert [t["rel_path"] for t in top_files(store, snap, limit=100, min_bytes=5000)] == [
        "media/clip.mp4", "media/song.mp3", "docs/report.pdf",
    ]
    assert [t["rel_path"] for t in top_files(store, snap, limit=100, min_bytes=5001)] == [
        "media/clip.mp4", "media/song.mp3",
    ]
    assert top_files(store, snap, limit=100, min_bytes=10**9) == []
    assert top_files(store, snap, limit=0) == []
    assert top_files(store, snap, limit=-5) == []


def test_top_files_tie_break_logical_bytes_desc(store):
    sid = store.create_snapshot("vol1", "E:\\tie")
    store.insert_entries([(sid, None, "", "tie", 1, 0, 0, 0, None, 1, None)])
    root_id = store.conn.execute(
        "SELECT id FROM entries WHERE snapshot_id=? AND rel_path=''", (sid,)
    ).fetchone()[0]
    store.insert_entries([
        (sid, root_id, "small.bin", "small.bin", 0, 30, 30, 333, "k3", 1, None),
        (sid, root_id, "dup.bin", "dup.bin", 0, 500, 0, 111, "k1", 1, None),
        (sid, root_id, "tie_low.bin", "tie_low.bin", 0, 20, 50, 555, "k5", 1, None),
        (sid, root_id, "zero.bin", "zero.bin", 0, 0, 0, 222, "k2", 1, None),
        (sid, root_id, "tie_high.bin", "tie_high.bin", 0, 80, 50, 444, "k4", 1, None),
    ])
    ordered = [t["rel_path"] for t in top_files(store, sid)]
    # equal charge_bytes (50) -> higher logical_bytes first; then 30; then charge 0 by logical
    assert ordered == [
        "tie_high.bin", "tie_low.bin", "small.bin", "dup.bin", "zero.bin",
    ]


def test_treemap_structure_and_depth(store, snap):
    t = treemap(store, snap)
    assert type(t) is dict
    assert t["name"] == "root"
    assert t["rel_path"] == ""
    assert t["bytes"] == TOTAL
    assert t["is_dir"] is True
    assert [c["name"] for c in t["children"]] == [
        "media", "docs", "readme.md", "zeta.log", "Alpha.TXT",
        "axb.txt", "a_b.txt", "50%off.txt", "empty",
    ]
    assert all(c["bytes"] >= 0 for c in t["children"])

    media = t["children"][0]
    assert media["rel_path"] == "media"
    assert media["bytes"] == 26000
    assert media["is_dir"] is True
    assert [c["name"] for c in media["children"]] == ["clip.mp4", "song.mp3"]
    clip = media["children"][0]
    assert clip["rel_path"] == "media/clip.mp4"
    assert clip["is_dir"] is False
    assert clip["bytes"] == 20000
    assert clip["children"] == []

    docs = t["children"][1]
    assert docs["bytes"] == 5400
    assert [c["name"] for c in docs["children"]] == ["report.pdf", "sub", "notes.txt"]
    sub = docs["children"][1]
    assert sub["rel_path"] == "docs/sub"
    assert sub["is_dir"] is True
    assert sub["bytes"] == 300
    assert [c["name"] for c in sub["children"]] == ["deep.bin"]
    deep = sub["children"][0]
    assert deep["rel_path"] == "docs/sub/deep.bin"
    assert deep["is_dir"] is False
    assert deep["bytes"] == 300
    assert deep["children"] == []

    # empty directories are expanded to an empty children list, not omitted
    empty = [c for c in t["children"] if c["name"] == "empty"][0]
    assert empty["is_dir"] is True
    assert empty["bytes"] == 0
    assert empty["children"] == []

    # max_depth=0: root only
    t0 = treemap(store, snap, max_depth=0)
    assert t0["bytes"] == TOTAL
    assert t0["children"] == []

    # max_depth=1: direct children present, directories not expanded
    t1 = treemap(store, snap, max_depth=1)
    assert len(t1["children"]) == 9
    assert all(c["children"] == [] for c in t1["children"])

    # max_depth=2: docs/sub (depth 2) is present but not expanded
    t2 = treemap(store, snap, max_depth=2)
    docs2 = [c for c in t2["children"] if c["name"] == "docs"][0]
    assert [c["name"] for c in docs2["children"]] == ["report.pdf", "sub", "notes.txt"]
    assert docs2["children"][1]["children"] == []


def test_treemap_rel_path_start(store, snap):
    t = treemap(store, snap, "docs/sub")
    assert t["name"] == "sub"
    assert t["rel_path"] == "docs/sub"
    assert t["bytes"] == 300
    assert t["is_dir"] is True
    assert [c["name"] for c in t["children"]] == ["deep.bin"]

    t_docs = treemap(store, snap, "docs", max_depth=2)
    assert t_docs["name"] == "docs"
    assert t_docs["rel_path"] == "docs"
    assert t_docs["bytes"] == 5400
    sub = t_docs["children"][1]
    assert [c["rel_path"] for c in sub["children"]] == ["docs/sub/deep.bin"]

    t_file = treemap(store, snap, "readme.md")
    assert t_file["name"] == "readme.md"
    assert t_file["is_dir"] is False
    assert t_file["bytes"] == 50
    assert t_file["children"] == []

    with pytest.raises(ValueError):
        treemap(store, snap, "no/such/path")


def test_treemap_max_children_aggregation(store, snap):
    t = treemap(store, snap, max_children=2, max_depth=2)
    assert [c["name"] for c in t["children"]] == ["media", "docs", "其他 7 项"]
    agg = t["children"][2]
    assert agg == {
        "name": "其他 7 项",
        "rel_path": "",
        "bytes": 50 + 20 + 10 + 9 + 8 + 7 + 0,
        "is_dir": True,
        "aggregated": True,
        "children": [],
    }
    # a directory with exactly max_children children is not aggregated
    media = t["children"][0]
    assert [c["name"] for c in media["children"]] == ["clip.mp4", "song.mp3"]
    assert all("aggregated" not in c for c in media["children"])

    # nested aggregation inside an expanded directory (docs has 3 children > 2)
    docs = t["children"][1]
    assert [c["name"] for c in docs["children"]] == ["report.pdf", "sub", "其他 1 项"]
    dagg = docs["children"][2]
    assert dagg == {
        "name": "其他 1 项",
        "rel_path": "",
        "bytes": 100,
        "is_dir": True,
        "aggregated": True,
        "children": [],
    }

    # parent bytes equal the sum of the displayed children (aggregate included)
    assert sum(c["bytes"] for c in t["children"]) == TOTAL
    assert sum(c["bytes"] for c in docs["children"]) == 5400
    assert sum(c["bytes"] for c in media["children"]) == 26000

    # exactly max_children: no aggregate node
    t_exact = treemap(store, snap, max_children=9, max_depth=1)
    assert len(t_exact["children"]) == 9
    assert all("aggregated" not in c for c in t_exact["children"])

    # max_children=0: everything merges into a single node
    t_zero = treemap(store, snap, max_children=0, max_depth=1)
    assert len(t_zero["children"]) == 1
    z = t_zero["children"][0]
    assert z["name"] == "其他 9 项"
    assert z["bytes"] == TOTAL
    assert z["aggregated"] is True
    assert z["children"] == []


def test_search(store, snap):
    res = search(store, snap, "REPORT")
    assert isinstance(res, list) and all(type(r) is dict for r in res)
    assert [r["rel_path"] for r in res] == ["docs/report.pdf"]
    assert ENTRY_KEYS <= set(res[0])

    # case-insensitive substring on rel_path / name
    res = search(store, snap, "txt")
    assert [r["rel_path"] for r in res] == [
        "docs/notes.txt", "Alpha.TXT", "axb.txt", "a_b.txt", "50%off.txt",
    ]
    assert all("txt" in r["rel_path"].lower() for r in res)
    assert [r["rel_path"] for r in search(store, snap, "alpha")] == ["Alpha.TXT"]

    # LIKE wildcards in the query are matched literally
    assert [r["rel_path"] for r in search(store, snap, "%")] == ["50%off.txt"]
    assert [r["rel_path"] for r in search(store, snap, "_")] == ["a_b.txt"]

    # rel_path subtree match and limit
    found = {r["rel_path"] for r in search(store, snap, "docs")}
    assert found == {
        "docs", "docs/report.pdf", "docs/sub", "docs/sub/deep.bin", "docs/notes.txt",
    }
    two = search(store, snap, "docs", limit=2)
    assert [r["rel_path"] for r in two] == ["docs", "docs/report.pdf"]

    assert search(store, snap, "") == []
    assert search(store, snap, "zzzz-no-match") == []
    assert search(store, snap, "a", limit=0) == []


def test_largest_dirs(store, snap):
    dirs = largest_dirs(store, snap)
    assert isinstance(dirs, list) and all(type(d) is dict for d in dirs)
    assert [d["rel_path"] for d in dirs] == ["media", "docs", "docs/sub", "empty"]
    assert [d["charge_bytes"] for d in dirs] == [26000, 5400, 300, 0]
    assert all(d["is_dir"] == 1 for d in dirs)
    assert all(d["rel_path"] != "" for d in dirs)  # root excluded

    assert [d["rel_path"] for d in largest_dirs(store, snap, limit=2)] == ["media", "docs"]
    assert [d["rel_path"] for d in largest_dirs(store, snap, min_bytes=1000)] == ["media", "docs"]
    assert [d["rel_path"] for d in largest_dirs(store, snap, min_bytes=301)] == ["media", "docs"]
    assert [d["rel_path"] for d in largest_dirs(store, snap, min_bytes=300)][-1] == "docs/sub"
    assert largest_dirs(store, snap, min_bytes=30000) == []
    assert largest_dirs(store, snap, limit=0) == []
    assert largest_dirs(store, snap, limit=-1) == []
