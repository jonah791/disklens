"""Tests for the Czkawka engine adapter (real vendored binary, temp dirs only)."""
from __future__ import annotations

import os
import tempfile
import threading
import time
from pathlib import Path

import pytest

from disklens import paths
from disklens.core.models import DuplicateGroup, DupRun
from disklens.engines import base, czkawka
from disklens.engines.base import EngineCancelled, EngineError, EngineStatus
from disklens.engines.czkawka import CzkawkaEngine


# --------------------------------------------------------------------------- helpers


def _unit_key(path: str | os.PathLike[str]) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def _write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _payload(length: int, seed: int) -> bytes:
    return bytes(((i * 31 + seed * 17 + i // 251) % 251) for i in range(length))


@pytest.fixture
def engine() -> CzkawkaEngine:
    return CzkawkaEngine()


@pytest.fixture
def track_tempdirs(monkeypatch):
    """Record every temp dir czkawka.py creates so cleanup can be asserted."""
    created: list[str] = []
    real_mkdtemp = tempfile.mkdtemp

    def recording(*args, **kwargs):
        path = real_mkdtemp(*args, **kwargs)
        created.append(path)
        return path

    monkeypatch.setattr(czkawka.tempfile, "mkdtemp", recording)
    return created


# --------------------------------------------------------------------------- status / base


def test_models_and_exceptions():
    st = EngineStatus(name="x", available=True, path="p", version="v")
    assert st.note == ""
    assert issubclass(EngineCancelled, EngineError)
    assert issubclass(EngineError, Exception)


def test_status_available_and_version(engine):
    st = engine.status()
    assert isinstance(st, EngineStatus)
    assert st.name == "czkawka"
    assert st.available is True
    assert st.path and os.path.isfile(st.path)
    assert st.version and "12.0.2" in st.version
    assert st.note == ""
    # Default resolution must find the vendored binary.
    assert paths.find_czkawka() is not None


def test_status_missing_binary(tmp_path):
    missing = tmp_path / "no_such_czkawka.exe"
    engine = CzkawkaEngine(str(missing))
    st = engine.status()
    assert st.available is False
    assert st.path == str(missing)
    assert st.version is None
    assert st.note  # explains why

    with pytest.raises(EngineError):
        engine.find_duplicates([str(tmp_path)], min_size_bytes=1024)


# --------------------------------------------------------------------------- duplicates


def test_find_duplicates_groups_and_reclaimable(tmp_path, engine, track_tempdirs):
    root = tmp_path / "重复测试"
    a = _payload(4096, 1)
    b = _payload(9000, 2)

    p1 = _write(root / "目录甲" / "alpha.bin", a)
    p2 = _write(root / "目录乙" / "中文副本.bin", a)
    t1 = _write(root / "t1.dat", b)
    t2 = _write(root / "目录甲" / "t2.dat", b)
    t3 = _write(root / "目录乙" / "t3_重复.dat", b)
    unique = _write(root / "唯一的文件.dat", _payload(5000, 3))
    small1 = _write(root / "tiny1.bin", b"x" * 512)
    small2 = _write(root / "tiny2.bin", b"x" * 512)  # duplicate but below min_size_bytes

    run = engine.find_duplicates([str(root)], min_size_bytes=1024)

    assert isinstance(run, DupRun)
    assert run.engine == "czkawka"
    assert run.scope == [str(root)]
    assert len(run.run_id) == 32 and all(c in "0123456789abcdef" for c in run.run_id)
    assert "T" in run.created_at and run.created_at[-6] in "+-"
    assert len(run.groups) == 2

    triple, pair = run.groups
    assert all(isinstance(g, DuplicateGroup) for g in run.groups)

    # Sorted by reclaimable_bytes descending: triple (18000) before pair (4096).
    assert triple.size_bytes == 9000
    assert triple.reclaimable_bytes == 2 * 9000
    assert len(triple.files) == 3
    assert {_unit_key(f.path) for f in triple.files} == {_unit_key(t1), _unit_key(t2), _unit_key(t3)}

    assert pair.size_bytes == 4096
    assert pair.reclaimable_bytes == 1 * 4096
    assert len(pair.files) == 2
    assert {_unit_key(f.path) for f in pair.files} == {_unit_key(p1), _unit_key(p2)}

    assert run.total_reclaimable == 18000 + 4096

    # Digests: blake3 hex per group, distinct between groups, shared by members.
    assert all(len(g.digest) == 64 and all(c in "0123456789abcdef" for c in g.digest) for g in run.groups)
    assert triple.digest != pair.digest
    assert all(f.size == g.size_bytes for g in run.groups for f in g.files)
    assert all(isinstance(f.mtime_ns, int) and f.mtime_ns > 0 for g in run.groups for f in g.files)
    # mtime_ns comes from os.stat on the real path.
    for g in run.groups:
        for f in g.files:
            assert os.path.exists(f.path)
            assert f.mtime_ns == os.stat(f.path).st_mtime_ns

    # Unique and below-threshold files never appear.
    seen = {_unit_key(f.path) for g in run.groups for f in g.files}
    for excluded in (unique, small1, small2):
        assert _unit_key(excluded) not in seen

    # Temp dir always cleaned up (JSON gone with it).
    assert len(track_tempdirs) == 1
    assert not os.path.exists(track_tempdirs[0])


def test_find_duplicates_default_min_size_excludes_small(tmp_path, engine):
    root = tmp_path / "small"
    _write(root / "a.bin", _payload(4096, 5))
    _write(root / "b.bin", _payload(4096, 5))
    run = engine.find_duplicates([str(root)])  # default min_size_bytes=8192
    assert run.groups == []
    assert run.total_reclaimable == 0

    # Raising the threshold above the group's size excludes it too.
    big = _payload(9000, 6)
    _write(root / "big1.dat", big)
    _write(root / "big2.dat", big)
    run2 = engine.find_duplicates([str(root)], min_size_bytes=10000)
    assert run2.groups == []


def test_excluded_dirs(tmp_path, engine):
    root = tmp_path / "root"
    keep = _payload(4096, 7)
    skip = _payload(5000, 8)
    k1 = _write(root / "keep" / "k1.bin", keep)
    k2 = _write(root / "keep" / "k2.bin", keep)
    s1 = _write(root / "skip" / "s1.dat", skip)
    s2 = _write(root / "skip" / "s2.dat", skip)

    run = engine.find_duplicates(
        [str(root)], min_size_bytes=1024, excluded_dirs=[str(root / "skip")]
    )
    assert len(run.groups) == 1
    g = run.groups[0]
    assert g.size_bytes == 4096
    assert g.reclaimable_bytes == 4096
    assert {_unit_key(f.path) for f in g.files} == {_unit_key(k1), _unit_key(k2)}
    assert all(_unit_key(f.path) not in {_unit_key(s1), _unit_key(s2)} for f in g.files)


def test_multiple_roots(tmp_path, engine):
    r1 = tmp_path / "root_one"
    r2 = tmp_path / "root_two"
    shared = _payload(5000, 9)
    a = _write(r1 / "a.dat", shared)
    b = _write(r2 / "b.dat", shared)
    run = engine.find_duplicates([str(r1), str(r2)], min_size_bytes=1024)
    assert run.scope == [str(r1), str(r2)]
    assert len(run.groups) == 1
    assert run.groups[0].reclaimable_bytes == 5000
    assert {_unit_key(f.path) for f in run.groups[0].files} == {_unit_key(a), _unit_key(b)}


# --------------------------------------------------------------------------- hard links


def test_hardlinks_only_group_absent(tmp_path, engine, track_tempdirs):
    root = tmp_path / "hl_only"
    data = _payload(4096, 10)
    original = _write(root / "original.bin", data)
    link = root / "hardlink.bin"
    os.link(original, link)
    # A completely unrelated file so the tree is not trivial.
    _write(root / "other.bin", _payload(4096, 11))

    run = engine.find_duplicates([str(root)], min_size_bytes=1024)
    assert run.groups == []
    assert run.total_reclaimable == 0
    assert len(track_tempdirs) == 1 and not os.path.exists(track_tempdirs[0])


def test_hardlink_plus_real_copy_counts_one_copy(tmp_path, engine):
    root = tmp_path / "hl_mixed"
    data = _payload(4096, 12)
    original = _write(root / "real.bin", data)
    link = root / "hardlink.bin"
    os.link(original, link)
    copy = _write(root / "独立副本.bin", data)

    run = engine.find_duplicates([str(root)], min_size_bytes=1024)
    assert len(run.groups) == 1
    g = run.groups[0]
    assert g.size_bytes == 4096
    # One real copy beyond the original => exactly one copy's bytes are reclaimable.
    assert g.reclaimable_bytes == 4096
    assert run.total_reclaimable == 4096

    # Distinct physical identities only in the group: the copy + one of the hardlink pair.
    phys = [(os.stat(f.path).st_dev, os.stat(f.path).st_ino) for f in g.files]
    assert len(phys) == len(set(phys)) == 2
    assert len(g.files) == 2
    assert _unit_key(copy) in {_unit_key(f.path) for f in g.files}
    assert all(os.path.exists(f.path) for f in g.files)


# --------------------------------------------------------------------------- cancel


def test_cancel_pre_set(tmp_path, engine, track_tempdirs):
    root = tmp_path / "cancel_pre"
    data = _payload(4096, 13)
    _write(root / "a.bin", data)
    _write(root / "b.bin", data)
    ev = threading.Event()
    ev.set()
    t0 = time.monotonic()
    with pytest.raises(EngineCancelled):
        engine.find_duplicates([str(root)], min_size_bytes=1024, cancel=ev)
    assert time.monotonic() - t0 < 2.0
    assert track_tempdirs == []  # cancelled before creating temp dir or spawning the binary


def test_cancel_during_run_cleans_tempdir(tmp_path, engine, track_tempdirs):
    root = tmp_path / "cancel_mid"
    data = _payload(4096, 14)
    _write(root / "a.bin", data)
    _write(root / "b.bin", data)
    ev = threading.Event()
    messages: list[str] = []

    def progress(line: str) -> None:
        messages.append(line)
        if line.startswith("czkawka: scanning"):
            ev.set()  # cancel as soon as the subprocess has been launched

    with pytest.raises(EngineCancelled):
        engine.find_duplicates(
            [str(root)], min_size_bytes=1024, progress=progress, cancel=ev
        )
    assert any(m.startswith("czkawka: scanning") for m in messages)
    assert len(track_tempdirs) == 1
    assert not os.path.exists(track_tempdirs[0])  # temp JSON cleaned in finally


def test_progress_lines_emitted(tmp_path, engine):
    root = tmp_path / "progress"
    data = _payload(4096, 15)
    _write(root / "a.bin", data)
    _write(root / "b.bin", data)
    messages: list[str] = []
    run = engine.find_duplicates([str(root)], min_size_bytes=1024, progress=messages.append)
    assert len(run.groups) == 1
    assert any("scanning" in m for m in messages)
    assert any("duplicate group" in m for m in messages)


# --------------------------------------------------------------------------- defensive parser


def test_build_groups_filters_hardlinks_and_falls_back_digest(tmp_path, monkeypatch):
    """Defensive post-processing even if czkawka emitted hard links or omitted the hash."""
    a = _write(tmp_path / "a.bin", b"A" * 4096)
    hl = tmp_path / "a_link.bin"
    os.link(a, hl)
    raw = {
        "4096": [
            [  # group with only hardlinks => single physical identity => skipped
                {"path": str(a), "size": 4096, "modified_date": 1},
                {"path": str(hl), "size": 4096, "modified_date": 1},
            ],
            [  # missing hash field => sha1 fallback; missing file dropped
                {"path": str(tmp_path / "gone.bin"), "size": 4096, "hash": "deadbeef"},
            ],
        ]
    }
    # Hard-link-only group: skipped.
    assert czkawka._build_groups(raw) == []

    # Real copy + hardlink, no hash field, plus a vanished third path.
    copy = _write(tmp_path / "copy.bin", b"A" * 4096)
    raw2 = {
        "4096": [
            [
                {"path": str(a), "size": 4096},
                {"path": str(hl), "size": 4096},
                {"path": str(copy), "size": 4096},
                {"path": str(tmp_path / "gone.bin"), "size": 4096},
            ]
        ]
    }
    groups = czkawka._build_groups(raw2)
    assert len(groups) == 1
    g = groups[0]
    assert g.reclaimable_bytes == 4096
    assert len(g.files) == 2
    import hashlib

    expected = hashlib.sha1(
        "\n".join(sorted([str(a), str(copy)])).encode("utf-8", "surrogatepass")
    ).hexdigest()
    assert g.digest == expected

    # Duplicate (digest, size) groups are deduplicated defensively.
    raw3 = {"4096": [list(raw2["4096"][0]), list(raw2["4096"][0])]}
    assert len(czkawka._build_groups(raw3)) == 1

    # Alternate flat-record shape still parses.
    raw4 = {
        "dup_files": [
            {"path": str(a), "size": 4096, "hash": "h1"},
            {"path": str(copy), "size": 4096, "hash": "h1"},
        ]
    }
    groups4 = czkawka._build_groups(raw4)
    assert len(groups4) == 1 and groups4[0].reclaimable_bytes == 4096


def test_build_groups_zero_size_ignored(tmp_path):
    a = _write(tmp_path / "z1.bin", b"")
    b = _write(tmp_path / "z2.bin", b"")
    raw = {"0": [[{"path": str(a), "size": 0, "hash": "x"}, {"path": str(b), "size": 0, "hash": "x"}]]}
    assert czkawka._build_groups(raw) == []
    assert isinstance(base.EngineError("x"), Exception)
