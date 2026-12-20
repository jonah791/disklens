"""Tests for the DiskLens safe execution layer (contract: docs/architecture.md §4.8).

All destructive operations happen inside ``tmp_path``.  The only exception is
the recycle-bin probe, which sends a single tiny tmp file to the real Windows
recycle bin and tolerates a ``failed`` result (the API contract allows both).
No real user data is ever touched.
"""
from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path

import pytest

from disklens.core.db import Store
from disklens.core.models import Candidate, Rule
from disklens.execute import guards, native, ops, trash
from disklens.execute.executor import execute, path_bytes
from disklens.execute.quarantine import Quarantine
import disklens.execute.quarantine as quarantine_mod


# --------------------------------------------------------------------------- helpers
@pytest.fixture
def fake_env(monkeypatch):
    """Deterministic Windows-style environment for guard tests."""
    monkeypatch.setenv("WINDIR", r"C:\Windows")
    monkeypatch.setenv("SystemRoot", r"C:\Windows")
    monkeypatch.setenv("ProgramFiles", r"C:\Program Files")
    monkeypatch.setenv("ProgramFiles(x86)", r"C:\Program Files (x86)")
    monkeypatch.setenv("ProgramData", r"C:\ProgramData")
    monkeypatch.setenv("USERPROFILE", r"C:\Users\alice")
    monkeypatch.setenv("OneDrive", r"C:\Users\alice\OneDrive")
    return monkeypatch


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "t.db")
    try:
        yield s
    finally:
        s.close()


def _cand(
    cid: str = "rule:test.cache:C:/data",
    *,
    paths: list[str] | None = None,
    bytes_: int = 0,
    method: str = "quarantine",
    rule_id: str | None = "test.cache",
    risk: str = "R1",
    title: str = "测试缓存",
    kind: str = "rule",
) -> Candidate:
    return Candidate(
        id=cid,
        kind=kind,
        title=title,
        detail="",
        bytes=bytes_,
        risk=risk,
        paths=list(paths or []),
        file_count=0,
        rule_id=rule_id,
        method=method,
    )


def _make_payload(base: Path) -> tuple[Path, Path, int]:
    """A small file (100 B) and a small directory tree (100 B, 2 files)."""
    base.mkdir(parents=True, exist_ok=True)
    f = base / "cache.dat"
    f.write_bytes(b"A" * 100)
    d = base / "cache_dir"
    (d / "sub").mkdir(parents=True)
    (d / "one.bin").write_bytes(b"B" * 30)
    (d / "sub" / "two.bin").write_bytes(b"C" * 70)
    return f, d, 200


def _make_quarantine_tree(root: Path) -> tuple[Path, Path]:
    root.mkdir(parents=True, exist_ok=True)
    f = root / "hello.txt"
    f.write_bytes(b"hello world")  # 11
    d = root / "folder"
    (d / "nested").mkdir(parents=True)
    (d / "a.bin").write_bytes(b"12345")  # 5
    (d / "nested" / "b.bin").write_bytes(b"1234567")  # 7
    return f, d


def _make_junction(link: Path, target: Path) -> bool:
    if os.name != "nt":
        return False
    try:
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
        return True
    except Exception:
        return False


def _rule(rule_id: str = "pip.cache", native_command: list[str] | None = None) -> Rule:
    return Rule(
        schema="disklens.rule/v1",
        id=rule_id,
        software_id="x",
        software_name="X",
        title="t",
        resource_type="r",
        purpose="p",
        regenerability="g",
        cleanup_impact="i",
        recommended_action="a",
        risk="R1",
        auto_clean=False,
        confidence="high",
        patterns=["%TEMP%\\x"],
        cleanup_method="native_cli",
        native_command=native_command,
    )


# --------------------------------------------------------------------------- guards
def test_guards_windows_dir_and_temp_exception(fake_env):
    assert guards.is_protected_path(r"C:\Windows\System32\x")[0] is True
    assert guards.is_protected_path(r"C:\Windows\System32\drivers\etc\hosts")[0] is True
    assert guards.is_protected_path(r"C:\Windows\WinSxS\amd64_foo")[0] is True
    assert guards.is_protected_path(r"C:\Windows\Installer\abc.msi")[0] is True
    assert guards.is_protected_path(r"C:\Windows")[0] is True
    assert guards.is_protected_path(r"C:\Windows\Temp") == (False, "")
    assert guards.is_protected_path(r"C:\Windows\Temp\a.tmp") == (False, "")
    assert guards.is_protected_path(r"C:\Windows\Temp\sub\b.tmp") == (False, "")
    # sibling directory that merely shares the Temp prefix is NOT Temp
    assert guards.is_protected_path(r"C:\Windows\Temp2\a.tmp")[0] is True
    # normalization defeats .. traversal
    assert guards.is_protected_path(r"C:\Windows\System32\..\Temp\ok.tmp")[0] is False
    assert guards.is_protected_path(r"C:\Windows\Temp\..\System32\evil.dll")[0] is True
    # case-insensitive + trailing slash + extended-length prefix
    assert guards.is_protected_path("c:\\wInDoWs\\sYsTeM32\\x")[0] is True
    assert guards.is_protected_path("C:\\Windows\\System32\\")[0] is True
    assert guards.is_protected_path(r"\\?\C:\Windows\System32\x")[0] is True
    # Win32 strips trailing spaces/dots per component: comparison must too
    assert guards.is_protected_path("C:\\Windows \\System32\\x")[0] is True
    assert guards.is_protected_path("C:\\Windows\\System32.\\x")[0] is True
    # NT namespace paths that cannot be mapped to a drive/UNC stay fail-closed
    assert guards.is_protected_path(
        r"\\?\Volume{01234567-0000-0000-0000-000000000000}\Windows\System32\x"
    )[0] is True


def test_guards_windows_dir_follows_env(fake_env):
    fake_env.setenv("WINDIR", r"D:\Win")
    fake_env.setenv("SystemRoot", r"D:\Win")
    assert guards.is_protected_path(r"D:\Win\System32\x")[0] is True
    assert guards.is_protected_path(r"D:\Win\Temp\x")[0] is False


def test_guards_program_files_and_start_menu(fake_env):
    assert guards.is_protected_path(r"C:\Program Files\X\app.exe")[0] is True
    assert guards.is_protected_path(r"C:\Program Files (x86)\Y\app.exe")[0] is True
    assert guards.is_protected_path(r"C:\Program Files (x86)")[0] is True
    assert guards.is_protected_path(r"C:\Program Files2\X")[0] is False
    assert guards.is_protected_path(r"C:\ProgramData\Microsoft\Windows\Start Menu\Programs\a.lnk")[0] is True
    assert guards.is_protected_path(r"C:\ProgramData\SomeVendor\cache\x.bin")[0] is False


def test_guards_reserved_segments(fake_env):
    assert guards.is_protected_path(r"D:\$RECYCLE.BIN\S-1-5-21-1\$R123.txt")[0] is True
    assert guards.is_protected_path(r"D:\$Recycle.Bin\S-1-5-21-1\$R123.txt")[0] is True
    assert guards.is_protected_path(r"D:\System Volume Information\tracking.log")[0] is True
    assert guards.is_protected_path(r"E:\backup\$RECYCLE.BIN\old.bin")[0] is True
    assert guards.is_protected_path(r"E:\backup\System Volume Information\x")[0] is True
    assert guards.is_protected_path(r"E:\backup\$RECYCLE.BIN_notes\x.txt")[0] is False


@pytest.mark.parametrize("folder", ["Documents", "Desktop", "Pictures", "Videos", "Music"])
def test_guards_user_shell_folders(fake_env, folder):
    assert guards.is_protected_path(rf"C:\Users\alice\{folder}\notes.txt")[0] is True
    assert guards.is_protected_path(rf"C:\Users\alice\{folder}")[0] is True
    assert guards.is_protected_path(rf"C:\Users\alice\{folder}2\x.txt")[0] is False
    assert guards.is_protected_path(rf"C:\Users\alice\OneDrive\{folder}\x.txt")[0] is True


def test_guards_user_folders_follow_env(fake_env):
    assert guards.is_protected_path(r"C:\Users\alice\Desktop\x")[0] is True
    fake_env.setenv("USERPROFILE", r"D:\Home")
    assert guards.is_protected_path(r"D:\Home\Desktop\x")[0] is True
    assert guards.is_protected_path(r"C:\Users\alice\Desktop\x")[0] is False

    # OneDrive is only protected while its env var is set
    assert guards.is_protected_path(r"C:\Users\alice\OneDrive\Documents\x")[0] is True
    fake_env.delenv("OneDrive", raising=False)
    assert guards.is_protected_path(r"C:\Users\alice\OneDrive\Documents\x")[0] is False
    fake_env.setenv("OneDrive", r"D:\Drive")
    assert guards.is_protected_path(r"D:\Drive\Documents\x")[0] is True
    assert guards.is_protected_path(r"D:\Drive\Downloads\x")[0] is False


def test_guards_not_protected_user_cleanup_targets(fake_env):
    allowed_paths = [
        r"C:\Users\alice\Downloads\setup.exe",
        r"C:\Users\alice\AppData\Local\Temp\pytest\x.tmp",
        r"C:\Users\alice\AppData\Local\pip\cache\wheel\a.whl",
        r"C:\Users\alice\AppData\Local\npm-cache\_cacache\a",
        r"C:\Users\alice\AppData\Roaming\Code\Cache\a",
        r"E:\projects\disklens\build\out.bin",
        r"D:\Games\cache\shader.bin",
    ]
    for p in allowed_paths:
        assert guards.is_protected_path(p) == (False, ""), p


def test_guards_drive_roots(fake_env):
    assert guards.is_protected_path("E:\\")[0] is True
    assert guards.is_protected_path("C:\\")[0] is True
    assert guards.is_protected_path("e:/")[0] is True
    assert guards.is_protected_path("E:\\some\\dir")[0] is False
    assert guards.is_protected_path("C:\\Temp\\file.tmp")[0] is False


def test_guards_reparse_points(fake_env, tmp_path):
    target = tmp_path / "real_target"
    target.mkdir()
    (target / "inside.txt").write_text("x")
    link = tmp_path / "junction_link"
    if not _make_junction(link, target):
        pytest.skip("cannot create a junction on this machine")
    assert os.path.isjunction(link)
    protected, reason = guards.is_protected_path(str(link))
    assert protected is True
    assert "reparse" in reason

    # dangling junction (target does not exist) is still a reparse point
    dangling = tmp_path / "dangling_link"
    if _make_junction(dangling, tmp_path / "missing_target"):
        assert guards.is_protected_path(str(dangling))[0] is True

    # ordinary tmp files/dirs are fine
    plain = tmp_path / "plain.txt"
    plain.write_text("hello")
    assert guards.is_protected_path(str(plain)) == (False, "")
    assert guards.is_protected_path(str(tmp_path)) == (False, "")


def test_check_allowed_protected_and_roots(fake_env, tmp_path):
    assert guards.check_allowed(r"C:\Windows\System32\x")[0] is False
    assert guards.check_allowed(r"C:\Windows\System32\x", None)[0] is False

    root = tmp_path / "allowed"
    root.mkdir()
    sub = root / "sub"
    sub.mkdir()
    f = sub / "file.bin"
    f.write_text("a")
    other = tmp_path / "other"
    other.mkdir()

    assert guards.check_allowed(str(f)) == (True, "")
    assert guards.check_allowed(str(f), [str(tmp_path)]) == (True, "")
    assert guards.check_allowed(str(f), [str(root)]) == (True, "")
    assert guards.check_allowed(str(root), [str(root)]) == (True, "")
    assert guards.check_allowed(str(f), [str(other)]) == (False, "path is outside allowed roots")
    # an explicitly provided empty list allows nothing (fail-closed)
    assert guards.check_allowed(str(f), []) == (False, "path is outside allowed roots")

    # prefix trap: allowed2 is not under allowed
    sibling = tmp_path / "allowed2"
    sibling.mkdir()
    g = sibling / "x.txt"
    g.write_text("b")
    assert guards.check_allowed(str(g), [str(root)])[0] is False

    # protection wins even when the path is inside an allowed root
    ok, reason = guards.check_allowed(r"C:\Windows\System32\x", [r"C:\Windows"])
    assert ok is False
    assert reason != "path is outside allowed roots"


# --------------------------------------------------------------------------- quarantine
def test_quarantine_move_manifest_restore_conflict_and_purge(tmp_path):
    q = Quarantine(tmp_path / "q")
    src = tmp_path / "src"
    src.mkdir()
    f, d = _make_quarantine_tree(src)
    missing = src / "nope.txt"

    results = q.quarantine_paths(1, [str(f), str(d), str(missing)])
    assert [r["status"] for r in results] == ["done", "done", "failed"]
    assert results[0]["bytes"] == 11 and results[0]["size"] == 11
    assert results[0]["stored_rel"] == "files/1__hello.txt"
    assert results[0]["error"] is None
    assert results[1]["bytes"] == 12 and results[1]["size"] == 12
    assert results[1]["stored_rel"] == "files/2__folder"
    assert results[2]["bytes"] == 0 and results[2]["error"] == "not found"

    mp = q.manifest_path(1)
    assert mp == tmp_path / "q" / "op-1" / "manifest.json"
    assert mp.is_file()
    assert not os.path.lexists(f) and not os.path.lexists(d)
    assert (mp.parent / "files" / "1__hello.txt").read_bytes() == b"hello world"
    assert (mp.parent / "files" / "2__folder" / "nested" / "b.bin").read_bytes() == b"1234567"

    m = q.manifest(1)
    assert m["op_id"] == 1 and m["purged_at"] is None and len(m["entries"]) == 2
    e0, e1 = m["entries"]
    assert e0["orig_path"] == str(f) and e0["size"] == 11 and e0["is_dir"] is False
    assert e0["status"] == "done" and isinstance(e0["file_key"], str) and ":" in e0["file_key"]
    assert isinstance(e0["mtime_ns"], int)
    assert e1["orig_path"] == str(d) and e1["is_dir"] is True and e1["size"] == 12
    assert e1["file_count"] == 2
    assert q.disk_usage(1) == 23
    assert q.manifest(999) is None

    # second call for the same op keeps incrementing the index
    extra = src / "extra.bin"
    extra.write_bytes(b"xyz")
    r2 = q.quarantine_paths(1, [str(extra)])
    assert r2[0]["status"] == "done" and r2[0]["stored_rel"] == "files/3__extra.bin"
    assert len(q.manifest(1)["entries"]) == 3

    # restore: a conflicting destination must NOT be overwritten
    f.write_text("new content")
    res = q.restore_operation(1)
    assert res["error"] is None
    assert res["restored"] == 2 and res["failed"] == 1
    by_path = {it["path"]: it for it in res["items"]}
    assert by_path[str(f)]["status"] == "failed"
    assert by_path[str(f)]["error"] == "destination exists"
    assert by_path[str(d)]["status"] == "restored"
    assert by_path[str(extra)]["status"] == "restored"
    assert f.read_text() == "new content"
    assert (d / "a.bin").read_bytes() == b"12345"
    assert (d / "nested" / "b.bin").read_bytes() == b"1234567"
    entries_by_path = {e["orig_path"]: e for e in q.manifest(1)["entries"]}
    assert entries_by_path[str(f)]["status"] == "done"
    assert entries_by_path[str(d)]["status"] == "restored"
    assert q.disk_usage(1) == 11  # only the still-quarantined file remains

    # resolve conflict and retry → the remaining entry restores
    f.unlink()
    res2 = q.restore_operation(1)
    assert res2["restored"] == 1 and res2["failed"] == 0
    assert f.read_bytes() == b"hello world"
    assert q.disk_usage(1) == 0
    assert all(e["status"] == "restored" for e in q.manifest(1)["entries"])

    # purge on a fresh op
    f2, d2 = _make_quarantine_tree(tmp_path / "src2")
    q.quarantine_paths(2, [str(f2), str(d2)])
    assert q.disk_usage(2) == 23
    purged = q.purge_operation(2)
    assert purged["freed_bytes"] == 23 and purged["files"] == 3 and purged["error"] is None
    assert not (q.op_dir(2) / "files").exists()
    m2 = q.manifest(2)
    assert m2 is not None and m2["purged_at"] and len(m2["entries"]) == 2
    assert q.disk_usage(2) == 0
    again = q.purge_operation(2)
    assert again["freed_bytes"] == 0 and again["files"] == 0 and again["error"] is None
    after_purge = q.restore_operation(2)
    assert after_purge["restored"] == 0 and "purged" in (after_purge["error"] or "")

    # missing manifest
    assert q.restore_operation(999)["error"] == "manifest not found"
    assert q.purge_operation(999)["error"] == "manifest not found"


def test_quarantine_refuses_junction(tmp_path):
    q = Quarantine(tmp_path / "q")
    target = tmp_path / "target"
    target.mkdir()
    (target / "keep.txt").write_text("keep")
    link = tmp_path / "junc"
    if not _make_junction(link, target):
        pytest.skip("cannot create a junction on this machine")
    res = q.quarantine_paths(1, [str(link)])
    assert res[0]["status"] == "failed"
    assert "reparse" in (res[0]["error"] or "")
    assert os.path.lexists(link) and (target / "keep.txt").read_text() == "keep"
    # the manifest exists (initialised) but records no stored entry
    assert q.manifest(1)["entries"] == []


def test_quarantine_falls_back_to_shutil_move(tmp_path, monkeypatch):
    q = Quarantine(tmp_path / "q")
    f = tmp_path / "x.bin"
    f.write_bytes(b"abcdef")
    real_replace = os.replace

    def fake_replace(src, dst):
        if os.path.abspath(str(src)) == str(f):
            raise OSError("simulated cross-volume rename failure")
        return real_replace(src, dst)

    monkeypatch.setattr(quarantine_mod.os, "replace", fake_replace)
    res = q.quarantine_paths(1, [str(f)])
    assert res[0]["status"] == "done" and res[0]["bytes"] == 6
    assert not f.exists()
    assert (q.op_dir(1) / res[0]["stored_rel"]).read_bytes() == b"abcdef"
    out = q.restore_operation(1)
    assert out["restored"] == 1
    assert f.read_bytes() == b"abcdef"


def test_quarantine_purge_handles_readonly_files(tmp_path):
    q = Quarantine(tmp_path / "q")
    f = tmp_path / "readonly.bin"
    f.write_bytes(b"r" * 8)
    os.chmod(f, 0o444)
    res = q.quarantine_paths(1, [str(f)])
    assert res[0]["status"] == "done"
    d = tmp_path / "ro_dir"
    d.mkdir()
    g = d / "ro.txt"
    g.write_bytes(b"w" * 5)
    os.chmod(g, 0o444)
    res2 = q.quarantine_paths(1, [str(d)])
    assert res2[0]["status"] == "done"
    purged = q.purge_operation(1)
    assert purged["error"] is None
    assert purged["freed_bytes"] == 13 and purged["files"] == 2
    assert not q.files_dir(1).exists()


# --------------------------------------------------------------------------- trash
def test_send_to_recycle_bin_tmp_file(tmp_path):
    f = tmp_path / "disklens_trash_probe.txt"
    f.write_text("trash me")
    res = trash.send_to_recycle_bin([str(f)])
    assert len(res) == 1
    item = res[0]
    assert item["path"] == str(f)
    assert item["status"] in ("done", "failed")
    if item["status"] == "done":
        assert item["error"] is None
        assert not os.path.lexists(f)
    else:
        assert item["error"]

    missing = tmp_path / "definitely_missing_file.txt"
    res2 = trash.send_to_recycle_bin([str(missing)])
    assert res2[0]["status"] == "failed" and res2[0]["error"]


# --------------------------------------------------------------------------- native
def test_native_unknown_adapter():
    assert native.adapter_available("nonexistent.adapter") is False
    assert native.build_command("nonexistent.adapter") is None
    res = native.run_native("nonexistent.adapter")
    assert res["ok"] is False
    assert res["error"] and "nonexistent.adapter" in res["error"]
    assert isinstance(res["exit_code"], int)
    assert res["command"] == []


def test_native_registry_and_pip_command():
    assert set(native.NATIVE_ADAPTERS) == {"pip.cache", "uv.cache", "npm.cache", "pnpm.store"}
    for rid in native.NATIVE_ADAPTERS:
        cmd = native.build_command(rid)
        assert cmd is None or (isinstance(cmd, list) and len(cmd) >= 2)

    if not getattr(sys, "frozen", False) and sys.executable:
        cmd = native.build_command("pip.cache")
        assert isinstance(cmd, list)
        assert cmd[0] == sys.executable
        assert cmd[1:] == ["-m", "pip", "cache", "purge"]
        assert native.adapter_available("pip.cache") is True
        # Rule objects are accepted too, and rule.native_command is never used
        rule = _rule("pip.cache", native_command=["cmd.exe", "/c", "echo should-not-run"])
        assert native.adapter_available(rule) is True
        assert native.build_command(rule) == cmd
    bad = _rule("nonexistent.adapter", native_command=["cmd.exe", "/c", "echo nope"])
    assert native.adapter_available(bad) is False
    assert native.build_command(bad) is None


def test_native_dryrun_guard_blocks_execution(monkeypatch):
    if getattr(sys, "frozen", False):
        pytest.skip("pip adapter resolution differs when frozen")
    monkeypatch.setenv("DISKLENS_NATIVE_DRYRUN", "1")
    res = native.run_native("pip.cache")
    assert res["ok"] is False
    assert "DISKLENS_NATIVE_DRYRUN" in (res["error"] or "")
    assert res["command"][1:] == ["-m", "pip", "cache", "purge"]
    assert res["exit_code"] == -1


# --------------------------------------------------------------------------- executor
def test_executor_quarantine_flow_restore_and_purge(tmp_path, store):
    q = Quarantine(tmp_path / "q")
    f, d, total = _make_payload(tmp_path / "payload")
    c = _cand(paths=[str(f), str(d)], bytes_=total)
    progress: list[dict] = []

    op_id = execute(store, [c], mode="quarantine", quarantine=q, progress=progress.append)
    op = store.get_operation(op_id)
    assert op is not None
    assert op["mode"] == "quarantine"
    assert op["status"] == "done"
    assert op["planned_bytes"] == total
    assert op["executed_bytes"] == total
    assert op["freed_measured"] == max(0, op["free_after"] - op["free_before"])
    assert op["freed_measured"] >= 0
    assert op["finished_at"]
    assert op["manifest_path"] == str(q.manifest_path(op_id))
    assert q.manifest(op_id) is not None
    assert not f.exists() and not os.path.lexists(d)

    items = store.list_operation_items(op_id)
    assert [it["status"] for it in items] == ["done", "done"]
    assert [it["path"] for it in items] == [str(f), str(d)]
    assert [it["bytes"] for it in items] == [100, 100]
    for it in items:
        assert it["verify_ok"] == 1
        assert it["rule_id"] == "test.cache" and it["risk"] == "R1"
        assert it["error"] is None

    summary = json.loads(op["summary"])
    assert summary["candidates"][0]["id"] == c.id
    assert summary["candidates"][0]["method"] == "quarantine"
    assert "freed_measured" in summary["note"]
    assert summary["by_candidate"][0]["items_done"] == 2
    assert progress and progress[-1] == {"done": 2, "total": 2, "current": str(d)}

    # ops facade
    assert any(o["id"] == op_id for o in ops.list_operations(store))
    detail = ops.operation_detail(store, op_id)
    assert detail["operation"]["id"] == op_id and len(detail["items"]) == 2

    # restore through ops syncs DB item statuses
    res = ops.restore_operation(store, op_id, q)
    assert res["restored"] == 2 and res["failed"] == 0 and res["error"] is None
    assert f.read_bytes() == b"A" * 100
    assert (d / "one.bin").read_bytes() == b"B" * 30
    assert (d / "sub" / "two.bin").read_bytes() == b"C" * 70
    assert all(it["status"] == "restored" for it in store.list_operation_items(op_id))
    assert "restores" in json.loads(store.get_operation(op_id)["summary"])
    # second restore is a harmless no-op
    res_again = ops.restore_operation(store, op_id, q)
    assert res_again["restored"] == 0 and res_again["failed"] == 0 and res_again["error"] is None

    # purge flow on another operation
    f2, d2, total2 = _make_payload(tmp_path / "payload2")
    c2 = _cand(cid="rule:test.cache:C:/data2", paths=[str(f2), str(d2)], bytes_=total2)
    op2 = execute(store, [c2], mode="quarantine", quarantine=q)
    purged = ops.purge_quarantine(store, op2, q)
    assert purged["error"] is None
    assert purged["freed_bytes"] == total2 and purged["files"] == 3
    assert not q.files_dir(op2).exists()
    m2 = q.manifest(op2)
    assert m2["purged_at"] is not None and len(m2["entries"]) == 2
    assert q.disk_usage(op2) == 0
    op2_row = store.get_operation(op2)
    assert op2_row["status"] == "done" and op2_row["executed_bytes"] == total2
    s2 = json.loads(op2_row["summary"])
    assert s2["purged"]["freed_bytes"] == total2
    assert s2["purges"][0]["files"] == 3
    after_purge = ops.restore_operation(store, op2, q)
    assert after_purge["restored"] == 0 and after_purge["error"]


def test_executor_delete_mode(tmp_path, store):
    q = Quarantine(tmp_path / "q")
    f, d, total = _make_payload(tmp_path / "payload")
    c = _cand(paths=[str(f), str(d)], bytes_=total, method="delete")
    op_id = execute(store, [c], mode="delete", quarantine=q)
    op = store.get_operation(op_id)
    assert op["mode"] == "delete" and op["status"] == "done"
    assert op["executed_bytes"] == total and op["planned_bytes"] == total
    assert op["manifest_path"] is None
    assert not f.exists() and not os.path.lexists(d)
    assert not q.op_dir(op_id).exists()  # quarantine untouched
    items = store.list_operation_items(op_id)
    assert [it["status"] for it in items] == ["done", "done"]
    assert [it["verify_ok"] for it in items] == [1, 1]

    # a non-quarantine operation is refused by ops.restore_operation
    bad = ops.restore_operation(store, op_id, q)
    assert bad == {
        "restored": 0,
        "failed": 0,
        "items": [],
        "error": "only quarantine operations can be restored",
    }

    # forced mode overrides the candidate's own method
    f2 = tmp_path / "payload" / "forced.txt"
    f2.write_bytes(b"Z" * 12)
    c2 = _cand(cid="forced", paths=[str(f2)], bytes_=12, method="quarantine")
    op2 = execute(store, [c2], mode="delete", quarantine=q)
    assert store.get_operation(op2)["status"] == "done"
    assert not f2.exists()
    assert store.get_operation(op2)["manifest_path"] is None


def test_executor_trash_mode(tmp_path, store):
    q = Quarantine(tmp_path / "q")
    f = tmp_path / "trash_target.txt"
    f.write_text("bye")
    c = _cand(paths=[str(f)], bytes_=3, method="trash", rule_id="test.trash")
    op_id = execute(store, [c], mode="trash", quarantine=q)
    op = store.get_operation(op_id)
    items = store.list_operation_items(op_id)
    assert len(items) == 1
    item = items[0]
    assert item["status"] in ("done", "failed")
    if item["status"] == "done":
        assert not os.path.lexists(f)
        assert item["verify_ok"] == 1 and item["error"] is None
        assert op["status"] == "done" and op["executed_bytes"] == 3
    else:
        assert item["error"]
        assert os.path.lexists(f)
        assert op["status"] == "failed" and op["executed_bytes"] == 0
    assert op["manifest_path"] is None


def test_executor_protected_path_is_skipped_without_file_ops(tmp_path, store):
    protected = r"C:\Windows\System32\disklens_should_never_exist.txt"
    if os.path.lexists(protected):
        pytest.skip("probe path unexpectedly exists")
    q = Quarantine(tmp_path / "q")
    c = _cand(
        cid="rule:bad:C:/Windows/System32",
        paths=[protected],
        bytes_=123,
        method="quarantine",
    )
    op_id = execute(store, [c], mode="quarantine", quarantine=q)
    op = store.get_operation(op_id)
    items = store.list_operation_items(op_id)
    assert len(items) == 1
    it = items[0]
    assert it["status"] == "skipped"
    assert it["bytes"] == 0 and it["verify_ok"] == 0
    assert it["error"] and "Windows" in it["error"]
    assert os.path.lexists(protected) is False
    assert op["status"] == "failed"
    assert op["executed_bytes"] == 0 and op["manifest_path"] is None
    assert not q.op_dir(op_id).exists()


def test_executor_cancel_before_start(tmp_path, store):
    q = Quarantine(tmp_path / "q")
    f, d, total = _make_payload(tmp_path / "payload")
    c = _cand(paths=[str(f), str(d)], bytes_=total)
    ev = threading.Event()
    ev.set()
    progress: list[dict] = []
    op_id = execute(store, [c], mode="quarantine", quarantine=q, cancel=ev, progress=progress.append)
    op = store.get_operation(op_id)
    assert op["status"] == "cancelled"
    assert store.list_operation_items(op_id) == []
    assert op["executed_bytes"] == 0
    assert op["manifest_path"] is None
    assert f.exists() and d.exists()
    assert progress == []


def test_executor_cancel_mid_run(tmp_path, store):
    q = Quarantine(tmp_path / "q")
    f, d, total = _make_payload(tmp_path / "payload")
    c = _cand(paths=[str(f), str(d)], bytes_=total)
    ev = threading.Event()

    def on_progress(payload):
        if payload["done"] >= 1:
            ev.set()

    op_id = execute(store, [c], mode="quarantine", quarantine=q, cancel=ev, progress=on_progress)
    op = store.get_operation(op_id)
    assert op["status"] == "cancelled"
    items = store.list_operation_items(op_id)
    assert len(items) == 1
    assert items[0]["path"] == str(f) and items[0]["status"] == "done"
    assert not f.exists() and d.exists()
    assert op["executed_bytes"] == 100
    assert q.manifest(op_id) is not None
    assert op["manifest_path"] == str(q.manifest_path(op_id))


def test_executor_done_plus_skipped_status_formula(tmp_path, store):
    """Per the contract formula: failed==0 and done_count>0 -> 'done' even with skips."""
    q = Quarantine(tmp_path / "q")
    f, _d, _total = _make_payload(tmp_path / "payload")
    protected = r"C:\Windows\System32\disklens_should_never_exist.txt"
    if os.path.lexists(protected):
        pytest.skip("probe path unexpectedly exists")
    c = _cand(paths=[str(f), protected], bytes_=100)
    op_id = execute(store, [c], mode="quarantine", quarantine=q)
    op = store.get_operation(op_id)
    items = store.list_operation_items(op_id)
    assert [it["status"] for it in items] == ["done", "skipped"]
    assert op["status"] == "done"
    assert op["executed_bytes"] == 100
    assert not f.exists()


def test_executor_native_success_is_single_item(tmp_path, store, monkeypatch):
    q = Quarantine(tmp_path / "q")
    monkeypatch.setattr(native, "adapter_available", lambda rule: True)
    monkeypatch.setattr(
        native,
        "run_native",
        lambda rule, progress=None: {
            "ok": True,
            "exit_code": 0,
            "stdout_tail": "purged",
            "stderr_tail": "",
            "command": ["fake"],
            "error": None,
        },
    )
    c = _cand(
        cid="rule:pip.cache:C:/fake",
        paths=[r"C:\Users\alice\AppData\Local\pip\cache"],
        bytes_=4321,
        method="native_cli",
        rule_id="pip.cache",
    )
    op_id = execute(store, [c], quarantine=q)
    op = store.get_operation(op_id)
    assert op["mode"] == "mixed" and op["status"] == "done"
    assert op["executed_bytes"] == 4321
    assert op["manifest_path"] is None
    items = store.list_operation_items(op_id)
    assert len(items) == 1
    it = items[0]
    assert it["status"] == "done" and it["verify_ok"] == 1
    assert it["bytes"] == 4321 and it["rule_id"] == "pip.cache"
    assert it["path"] == c.paths[0]
    summary = json.loads(op["summary"])
    assert summary["by_candidate"][0]["method"] == "native_cli"
    assert summary["by_candidate"][0]["fallback"] is False


def test_executor_native_unavailable_falls_back_to_quarantine(tmp_path, store):
    q = Quarantine(tmp_path / "q")
    f, _d, total = _make_payload(tmp_path / "payload")
    c = _cand(
        cid="rule:unknown:C:/x",
        paths=[str(f)],
        bytes_=100,
        method="native_cli",
        rule_id="definitely.not.an.adapter",
    )
    op_id = execute(store, [c], quarantine=q)
    op = store.get_operation(op_id)
    assert op["status"] == "done"
    items = store.list_operation_items(op_id)
    assert len(items) == 1
    it = items[0]
    assert it["status"] == "done" and it["verify_ok"] == 1
    assert "native adapter unavailable" in (it["error"] or "")
    assert not f.exists()
    assert op["manifest_path"] == str(q.manifest_path(op_id))
    assert q.manifest(op_id)["entries"][0]["orig_path"] == str(f)
    summary = json.loads(op["summary"])
    assert summary["by_candidate"][0]["fallback"] is True
    assert summary["by_candidate"][0]["method"] == "quarantine"


def test_executor_native_failure_falls_back_and_notes_error(tmp_path, store, monkeypatch):
    q = Quarantine(tmp_path / "q")
    monkeypatch.setattr(native, "adapter_available", lambda rule: True)
    monkeypatch.setattr(
        native,
        "run_native",
        lambda rule, progress=None: {
            "ok": False,
            "exit_code": 1,
            "stdout_tail": "",
            "stderr_tail": "boom",
            "command": ["fake"],
            "error": "command exited with code 1",
        },
    )
    f, _d, _total = _make_payload(tmp_path / "payload")
    c = _cand(
        cid="rule:uv.cache:C:/x",
        paths=[str(f)],
        bytes_=100,
        method="native_cli",
        rule_id="uv.cache",
    )
    op_id = execute(store, [c], quarantine=q)
    items = store.list_operation_items(op_id)
    assert len(items) == 1
    assert items[0]["status"] == "done"
    assert "native failed: command exited with code 1" in (items[0]["error"] or "")
    assert not f.exists()
    assert store.get_operation(op_id)["status"] == "done"
    assert store.get_operation(op_id)["manifest_path"] == str(q.manifest_path(op_id))


def test_executor_mixed_mode_respects_candidate_methods(tmp_path, store):
    q = Quarantine(tmp_path / "q")
    f1 = tmp_path / "one.txt"
    f1.write_bytes(b"1" * 10)
    f2 = tmp_path / "two.txt"
    f2.write_bytes(b"2" * 20)
    c1 = _cand(cid="c1", paths=[str(f1)], bytes_=10, method="quarantine")
    c2 = _cand(cid="c2", paths=[str(f2)], bytes_=20, method="delete", rule_id="test.delete")
    op_id = execute(store, [c1, c2], quarantine=q)
    op = store.get_operation(op_id)
    assert op["mode"] == "mixed" and op["status"] == "done"
    assert op["executed_bytes"] == 30
    items = store.list_operation_items(op_id)
    assert [it["status"] for it in items] == ["done", "done"]
    assert not f1.exists() and not f2.exists()
    assert q.manifest(op_id)["entries"][0]["orig_path"] == str(f1)
    # mixed operation holding quarantined items is restorable via ops
    res = ops.restore_operation(store, op_id, q)
    assert res["restored"] == 1 and res["failed"] == 0 and res["error"] is None
    assert f1.read_bytes() == b"1" * 10
    assert not f2.exists()
    assert store.list_operation_items(op_id)[0]["status"] == "restored"
    assert store.list_operation_items(op_id)[1]["status"] == "done"


def test_executor_unknown_candidate_method_is_skipped(tmp_path, store):
    q = Quarantine(tmp_path / "q")
    f = tmp_path / "x.bin"
    f.write_bytes(b"x")
    c = _cand(paths=[str(f)], bytes_=1, method="informational")
    op_id = execute(store, [c], quarantine=q)
    it = store.list_operation_items(op_id)[0]
    assert it["status"] == "skipped" and "unsupported" in (it["error"] or "")
    assert f.exists()
    assert store.get_operation(op_id)["status"] == "failed"


def test_executor_invalid_mode_raises_and_empty_candidates(tmp_path, store):
    q = Quarantine(tmp_path / "q")
    with pytest.raises(ValueError):
        execute(store, [], mode="bogus", quarantine=q)
    assert store.list_operations() == []

    op_id = execute(store, [], quarantine=q)
    op = store.get_operation(op_id)
    assert op["mode"] == "mixed" and op["status"] == "done"
    assert op["planned_bytes"] == 0 and op["executed_bytes"] == 0
    assert op["manifest_path"] is None
    assert store.list_operation_items(op_id) == []


def test_path_bytes_counts_files_and_dirs(tmp_path):
    f, d, total = _make_payload(tmp_path / "payload")
    assert path_bytes(str(f)) == 100
    assert path_bytes(str(d)) == 100
    assert path_bytes(str(tmp_path / "payload")) == total
    assert path_bytes(str(tmp_path / "missing")) == 0
    assert guards.is_protected_path(str(f)) == (False, "")


def test_path_bytes_counts_hardlinked_content_once_in_dir(tmp_path):
    d = tmp_path / "hardlinked"
    d.mkdir()
    original = d / "a.bin"
    original.write_bytes(b"A" * 100)
    os.link(original, d / "alias.bin")
    assert path_bytes(str(d)) == 100
