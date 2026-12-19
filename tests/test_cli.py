"""CLI tests for DiskLens (contract: docs/architecture.md §4.10)."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from disklens.cli import human_bytes, main
from disklens.core.db import Store


# --------------------------------------------------------------------------- fixtures / helpers
@pytest.fixture
def env(tmp_path, monkeypatch):
    """Isolated app data dir + tiny directory tree + DB path inside tmp_path."""
    monkeypatch.setenv("DISKLENS_DATA_DIR", str(tmp_path / "appdata"))
    root = tmp_path / "root"
    (root / "docs" / "nested").mkdir(parents=True)
    (root / "cache").mkdir()
    (root / "empty").mkdir()
    (root / "docs" / "a.txt").write_bytes(b"hello disklens " * 64)  # 15 * 64 = 960 bytes
    (root / "docs" / "b.txt").write_bytes(b"b" * 2048)
    (root / "docs" / "nested" / "d.txt").write_bytes(b"d" * 100)
    (root / "cache" / "c.bin").write_bytes(b"c" * 4096)
    return {
        "tmp": tmp_path,
        "root": root,
        "db": tmp_path / "t.db",
        "files": 4,
        "dirs": 5,  # root + docs + docs/nested + cache + empty
        "total": 960 + 2048 + 100 + 4096,
    }


def run_cli(capsys, argv):
    try:
        code = main(list(argv))
    except SystemExit as exc:  # argparse errors / --version
        code = exc.code if isinstance(exc.code, int) else 1
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def run_json(capsys, argv):
    code, out, err = run_cli(capsys, argv)
    assert code == 0, f"{argv} -> exit {code}; stderr={err!r}"
    try:
        return json.loads(out)
    except json.JSONDecodeError as exc:  # pragma: no cover - failure path
        pytest.fail(f"stdout is not JSON for {argv}: {exc}\nstdout={out!r}\nstderr={err!r}")


def _rule(rule_id="test.cli.cache", **overrides):
    base = {
        "schema": "disklens.rule/v1",
        "id": rule_id,
        "software_id": "test-software",
        "software_name": "测试软件",
        "title": "测试缓存",
        "resource_type": "缓存",
        "purpose": "验证 CLI 规则校验",
        "regenerability": "可重新生成",
        "cleanup_impact": "仅影响测试缓存",
        "recommended_action": "移入隔离区",
        "risk": "R1",
        "auto_clean": False,
        "confidence": "high",
        "patterns": ["%TEMP%\\disklens_cli_test_cache"],
        "cleanup_method": "quarantine",
        "verify": "再次运行测试时自动重建",
        "references": ["https://example.com/test"],
        "notes": "cli test",
    }
    base.update(overrides)
    return base


# --------------------------------------------------------------------------- tests
def test_human_bytes():
    assert human_bytes(0) == "0 B"
    assert human_bytes(999) == "999 B"
    assert human_bytes(1024) == "1.0 KB"
    assert human_bytes(1536) == "1.5 KB"
    assert human_bytes(1024 ** 2) == "1.0 MB"
    assert human_bytes(3 * 1024 ** 3) == "3.0 GB"
    assert human_bytes(1024 ** 4) == "1.0 TB"
    assert human_bytes(None) == "-"
    assert human_bytes(-2048) == "-2.0 KB"


def test_cli_scan_and_read_commands(env, capsys):
    db = str(env["db"])
    root = str(env["root"])
    total = env["total"]

    # ---- scan --json: pure JSON on stdout
    data = run_json(capsys, ["--db", db, "scan", root, "--json"])
    sid = data["snapshot_id"]
    assert isinstance(sid, int) and sid >= 1
    for key in ("files", "dirs", "logical_bytes", "unique_bytes", "errors", "duration_s", "status"):
        assert key in data, f"ScanResult JSON missing {key}"
    assert data["files"] == env["files"]
    assert data["dirs"] == env["dirs"]
    assert data["logical_bytes"] == total
    assert data["unique_bytes"] == total
    assert data["errors"] == 0
    assert data["status"] == "complete"
    assert isinstance(data["duration_s"], (int, float))

    # snapshot really persisted
    store = Store(env["db"])
    try:
        row = store.get_snapshot(sid)
        assert row is not None
        assert row["status"] == "complete"
        assert row["unique_bytes"] == total
        assert store.count_entries(sid) == env["dirs"] + env["files"]
    finally:
        store.close()

    # ---- snapshots
    snaps = run_json(capsys, ["--db", db, "snapshots", "--json"])
    assert [s["id"] for s in snaps] == [sid]
    assert os.path.normcase(snaps[0]["root_path"]) == os.path.normcase(root)
    assert snaps[0]["status"] == "complete"
    vol = snaps[0]["volume_key"]
    snaps_v = run_json(capsys, ["--db", db, "snapshots", "--volume", vol, "--json"])
    assert [s["id"] for s in snaps_v] == [sid]
    assert run_json(capsys, ["--db", db, "snapshots", "--volume", "no-such-volume", "--json"]) == []

    # ---- top
    top = run_json(capsys, ["--db", db, "top", str(sid), "--json"])
    assert [t["rel_path"] for t in top] == ["cache/c.bin", "docs/b.txt", "docs/a.txt", "docs/nested/d.txt"]
    assert all(t["is_dir"] == 0 for t in top)
    assert top[0]["charge_bytes"] == 4096
    top1 = run_json(capsys, ["--db", db, "top", str(sid), "--limit", "1", "--json"])
    assert [t["rel_path"] for t in top1] == ["cache/c.bin"]
    top_min = run_json(capsys, ["--db", db, "top", str(sid), "--min-bytes", "2000", "--json"])
    assert [t["rel_path"] for t in top_min] == ["cache/c.bin", "docs/b.txt"]

    # ---- tree
    tree = run_json(capsys, ["--db", db, "tree", str(sid), "--json"])
    assert tree["rel_path"] == "" and tree["bytes"] == total and tree["is_dir"] is True
    names = [c["name"] for c in tree["children"]]
    assert names[0] == "cache"
    assert {"docs", "empty"} <= set(names)
    docs = run_json(capsys, ["--db", db, "tree", str(sid), "--rel", "docs", "--depth", "1", "--json"])
    assert docs["bytes"] == 960 + 2048 + 100
    assert {c["name"] for c in docs["children"]} == {"a.txt", "b.txt", "nested"}

    # ---- engines
    eng = run_json(capsys, ["--db", db, "engines", "--json"])
    assert eng["name"] == "czkawka"
    assert isinstance(eng["available"], bool)
    for key in ("path", "version", "note"):
        assert key in eng

    # ---- rules list
    rules = run_json(capsys, ["--db", db, "rules", "list", "--json"])
    assert isinstance(rules, list) and len(rules) >= 20
    assert all("id" in r and "risk" in r for r in rules)
    # --json also works before the rules action
    rules2 = run_json(capsys, ["--db", db, "rules", "--json", "list"])
    assert rules2 == rules

    # ---- software
    sw = run_json(capsys, ["--db", db, "software", str(sid), "--json"])
    assert isinstance(sw, list)

    # ---- plan (tiny target: feasible or not, shape is what matters)
    plans = run_json(capsys, ["--db", db, "plan", str(sid), "--target-gb", "0.000001", "--json"])
    assert isinstance(plans, list) and len(plans) == 3
    assert [p["profile"] for p in plans] == ["conservative", "balanced", "deep"]
    for p in plans:
        for key in ("id", "profile", "label", "target_bytes", "total_bytes", "feasible", "notes", "items"):
            assert key in p, f"plan JSON missing {key}"
        assert p["target_bytes"] == 1000
        assert isinstance(p["total_bytes"], int)
        assert isinstance(p["feasible"], bool)
        assert isinstance(p["notes"], list)
        assert isinstance(p["items"], list)
        for it in p["items"]:
            for key in ("id", "title", "risk", "bytes", "kind", "method", "explanation"):
                assert key in it, f"plan item missing {key}"
    assert plans[0]["id"] == "conservative-1000"

    # ---- ops list (empty on a fresh database)
    ops = run_json(capsys, ["--db", db, "ops", "list", "--json"])
    assert ops == []
    ops2 = run_json(capsys, ["--db", db, "ops", "--json", "list"])
    assert ops2 == []


def test_cli_text_mode_and_errors(env, capsys, tmp_path):
    db = str(env["db"])
    root = str(env["root"])

    code, out, err = run_cli(capsys, ["--db", db, "scan", root])
    assert code == 0, err
    assert "扫描完成" in out and "快照 #" in out
    sid = int(out.split("快照 #", 1)[1].split(" ", 1)[0])

    code, out, err = run_cli(capsys, ["--db", db, "snapshots"])
    assert code == 0 and str(sid) in out and "complete" in out

    code, out, err = run_cli(capsys, ["--db", db, "top", str(sid), "--limit", "2"])
    assert code == 0 and "cache/c.bin" in out and "4.0 KB" in out

    code, out, err = run_cli(capsys, ["--db", db, "tree", str(sid), "--depth", "1"])
    assert code == 0 and "cache" in out and "7.0 KB" in out

    code, out, err = run_cli(capsys, ["--db", db, "engines"])
    assert code == 0 and "czkawka" in out

    code, out, err = run_cli(capsys, ["--db", db, "rules", "list"])
    assert code == 0 and len(out.splitlines()) >= 2

    code, out, err = run_cli(capsys, ["--db", db, "software", str(sid)])
    assert code == 0

    code, out, err = run_cli(capsys, ["--db", db, "plan", str(sid), "--target-gb", "0.000001"])
    assert code == 0 and "保守方案" in out and "均衡方案" in out and "深度方案" in out

    code, out, err = run_cli(capsys, ["--db", db, "ops", "list"])
    assert code == 0

    # friendly errors -> stderr, non-zero exit
    code, out, err = run_cli(capsys, ["--db", db, "top", "9999", "--json"])
    assert code == 1 and out == "" and "未找到快照" in err

    code, out, err = run_cli(capsys, ["--db", db, "tree", str(sid), "--rel", "no/such/path", "--json"])
    assert code == 1 and "未找到路径" in err

    code, out, err = run_cli(capsys, ["--db", db, "scan", str(tmp_path / "does-not-exist")])
    assert code != 0 and "错误" in err

    code, out, err = run_cli(capsys, ["--db", db, "plan", str(sid), "--target-gb", "0", "--json"])
    assert code == 2 and "target-gb" in err


def test_version_flag(capsys):
    code, out, err = run_cli(capsys, ["--version"])
    assert code == 0
    assert out.strip().startswith("disklens ")


def test_rules_validate(env, capsys):
    tmp = env["tmp"]
    db = str(env["db"])

    single = tmp / "rule.json"
    single.write_text(json.dumps(_rule(), ensure_ascii=False), encoding="utf-8")
    res = run_json(capsys, ["--db", db, "rules", "validate", str(single), "--json"])
    assert res["ok"] is True and res["kind"] == "rule" and res["count"] == 1 and res["errors"] == []

    pack = tmp / "pack.json"
    pack.write_text(json.dumps({"rules": [_rule("a.rule"), _rule("b.rule")]}, ensure_ascii=False), encoding="utf-8")
    res = run_json(capsys, ["--db", db, "rules", "validate", str(pack), "--json"])
    assert res["ok"] is True and res["kind"] == "pack" and res["count"] == 2 and res["errors"] == []

    bad = tmp / "bad.json"
    bad.write_text(
        json.dumps({"rules": [_rule("ok.one"), _rule("bad.one", risk="R9", patterns=[])]}, ensure_ascii=False),
        encoding="utf-8",
    )
    code, out, err = run_cli(capsys, ["--db", db, "rules", "validate", str(bad), "--json"])
    assert code == 1
    res = json.loads(out)
    assert res["ok"] is False and res["count"] == 2 and res["errors"]
    assert any("rules[1]" in e for e in res["errors"])

    # pack with duplicate rule ids -> rejected
    dup = tmp / "dup_ids.json"
    dup.write_text(json.dumps({"rules": [_rule("same.id"), _rule("same.id")]}, ensure_ascii=False), encoding="utf-8")
    code, out, err = run_cli(capsys, ["--db", db, "rules", "validate", str(dup), "--json"])
    assert code == 1
    res = json.loads(out)
    assert res["ok"] is False and any("重复" in e for e in res["errors"])

    # text mode: invalid -> stderr, exit 1
    code, out, err = run_cli(capsys, ["--db", db, "rules", "validate", str(bad)])
    assert code == 1 and "校验失败" in err

    broken = tmp / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    code, out, err = run_cli(capsys, ["--db", db, "rules", "validate", str(broken), "--json"])
    assert code == 1 and json.loads(out)["ok"] is False

    missing = tmp / "missing.json"
    code, out, err = run_cli(capsys, ["--db", db, "rules", "validate", str(missing), "--json"])
    assert code == 1 and json.loads(out)["ok"] is False


def test_diff_command(env, capsys):
    db = str(env["db"])
    root = env["root"]
    first = run_json(capsys, ["--db", db, "scan", str(root), "--json"])
    a = first["snapshot_id"]

    # mutate the tree: add a file, grow one, remove one
    (root / "docs" / "e.txt").write_bytes(b"e" * 3000)
    (root / "docs" / "b.txt").write_bytes(b"B" * 5000)
    (root / "docs" / "a.txt").unlink()
    second = run_json(capsys, ["--db", db, "scan", str(root), "--json"])
    b = second["snapshot_id"]

    d = run_json(capsys, ["--db", db, "diff", str(a), str(b), "--limit", "20", "--json"])
    for key in ("a", "b", "delta_bytes", "added_bytes", "removed_bytes", "grew_bytes", "shrank_bytes",
                "grew_dirs", "grew_files", "added_files", "removed_files", "top_dirs"):
        assert key in d, f"diff JSON missing {key}"
    assert d["a"]["id"] == a and d["b"]["id"] == b
    assert d["delta_bytes"] == second["unique_bytes"] - first["unique_bytes"]
    assert "docs/e.txt" in [f["rel_path"] for f in d["added_files"]]
    assert "docs/a.txt" in [f["rel_path"] for f in d["removed_files"]]
    assert "docs/b.txt" in [f["rel_path"] for f in d["grew_files"]]

    code, out, err = run_cli(capsys, ["--db", db, "diff", str(a), str(b)])
    assert code == 0, err
    assert "新增文件" in out and "docs/e.txt" in out and "去除" not in out
    assert "唯一占用" in out

    # unknown snapshot id -> friendly error, exit 1
    code, out, err = run_cli(capsys, ["--db", db, "diff", str(a), "9999", "--json"])
    assert code == 1 and "未找到快照" in err


def test_rules_store_cli_roundtrip(env, capsys):
    tmp = env["tmp"]
    db = str(env["db"])

    # baseline export: active rule set (built-ins at least)
    pack = run_json(capsys, ["--db", db, "rules", "export", "--json"])
    assert isinstance(pack, dict) and isinstance(pack.get("rules"), list) and len(pack["rules"]) >= 20

    out_file = tmp / "exported.json"
    res = run_json(capsys, ["--db", db, "rules", "export", "--out", str(out_file), "--json"])
    assert res["count"] == len(pack["rules"]) and Path(res["out"]) == out_file
    exported = json.loads(out_file.read_text(encoding="utf-8"))
    assert exported["rules"][0]["schema"] == "disklens.rule/v1"

    # no versions before any import
    assert run_json(capsys, ["--db", db, "rules", "versions", "--json"]) == []
    code, out, err = run_cli(capsys, ["--db", db, "rules", "versions"])
    assert code == 0

    # import the exported pack through the CLI
    imp = run_json(capsys, ["--db", db, "rules", "import", str(out_file), "--json"])
    assert imp["imported"] == len(pack["rules"])
    assert isinstance(imp.get("version_id"), str)

    versions = run_json(capsys, ["--db", db, "rules", "versions", "--json"])
    assert len(versions) == 1 and versions[0]["version_id"] == imp["version_id"]
    assert versions[0]["rule_count"] == 0  # pre-import baseline was empty
    code, out, err = run_cli(capsys, ["--db", db, "rules", "versions"])
    assert code == 0 and imp["version_id"] in out

    # --json may also precede the rules action
    code, out, err = run_cli(capsys, ["--db", db, "rules", "--json", "list"])
    assert code == 0 and json.loads(out)[0]["id"]

    # invalid pack -> rejected wholesale, exit 1, JSON error payload
    bad = tmp / "bad_pack.json"
    bad.write_text(
        json.dumps({"rules": [_rule("ok.one"), _rule("bad.one", risk="R9")]}, ensure_ascii=False),
        encoding="utf-8",
    )
    code, out, err = run_cli(capsys, ["--db", db, "rules", "import", str(bad), "--json"])
    assert code == 1
    payload = json.loads(out)
    assert payload["ok"] is False and payload["errors"]
    # rejected import did not create a new version or change the rule set
    assert len(run_json(capsys, ["--db", db, "rules", "versions", "--json"])) == 1
    assert len(run_json(capsys, ["--db", db, "rules", "list", "--json"])) == len(pack["rules"])

    # rollback to the pre-import baseline -> user rules removed
    rb = run_json(capsys, ["--db", db, "rules", "rollback", imp["version_id"], "--json"])
    assert rb["restored"] == 0 and rb["version_id"] == imp["version_id"]
    user_dir = tmp / "appdata" / "kb" / "user-rules"
    assert not list(user_dir.glob("*.json"))
    code, out, err = run_cli(capsys, ["--db", db, "rules", "rollback", imp["version_id"]])
    assert code == 0 and imp["version_id"] in out

    # unknown version -> friendly error, exit 1
    code, out, err = run_cli(capsys, ["--db", db, "rules", "rollback", "20990101-000000-001", "--json"])
    assert code == 1 and "回滚失败" in err


def test_software_plan_apply_ops_flow(env, capsys):
    db = str(env["db"])
    root = env["root"]
    cache_dir = root / "cache"
    data = run_json(capsys, ["--db", db, "scan", str(root), "--json"])
    sid = data["snapshot_id"]

    # import a user rule that claims <root>/cache (pattern = absolute cache dir)
    rule_file = env["tmp"] / "user_rule.json"
    rule_file.write_text(json.dumps(_rule(patterns=[str(cache_dir)]), ensure_ascii=False), encoding="utf-8")
    imp = run_json(capsys, ["--db", db, "rules", "import", str(rule_file), "--json"])
    assert imp["imported"] == 1 and imp["ids"] == ["test.cli.cache"]
    rules = run_json(capsys, ["--db", db, "rules", "list", "--json"])
    mine = [r for r in rules if r["id"] == "test.cli.cache"]
    assert len(mine) == 1 and mine[0]["patterns"] == [str(cache_dir)]

    # software summary includes the user rule's claim
    sw = run_json(capsys, ["--db", db, "software", str(sid), "--json"])
    hit = [s for s in sw if s["software_id"] == "test-software"]
    assert len(hit) == 1, sw
    assert hit[0]["total_bytes"] == 4096
    assert hit[0]["resources"][0]["rule_id"] == "test.cli.cache"
    assert hit[0]["resources"][0]["root_rel_path"] == "cache"
    code, out, err = run_cli(capsys, ["--db", db, "software", str(sid)])
    assert code == 0 and "测试软件" in out and "4.0 KB" in out

    # plan: balanced/deep include the rule candidate (R1); conservative has none
    plans = run_json(capsys, ["--db", db, "plan", str(sid), "--target-gb", "0.000001", "--json"])
    by_profile = {p["profile"]: p for p in plans}
    cid = "rule:test.cli.cache:cache"
    bal = by_profile["balanced"]
    assert bal["feasible"] is True and bal["total_bytes"] == 4096
    assert [it["id"] for it in bal["items"]] == [cid]
    assert bal["items"][0]["method"] == "quarantine" and bal["items"][0]["risk"] == "R1"
    assert by_profile["deep"]["feasible"] is True
    assert by_profile["conservative"]["items"] == [] and by_profile["conservative"]["feasible"] is False

    # text plan output mentions the candidate id
    code, out, err = run_cli(capsys, ["--db", db, "plan", str(sid), "--target-gb", "0.000001"])
    assert code == 0 and cid in out and "均衡方案" in out

    # apply with an unknown candidate id -> exit 2, lists the unknown ids, nothing executed
    code, out, err = run_cli(
        capsys,
        ["--db", db, "apply", str(sid), "--candidate", "rule:nope:cache", "--candidate", cid, "--yes", "--json"],
    )
    assert code == 2 and out == "" and "rule:nope:cache" in err
    assert (cache_dir / "c.bin").is_file()

    # apply without --yes on a non-tty stdin -> exit 2, nothing executed
    code, out, err = run_cli(capsys, ["--db", db, "apply", str(sid), "--candidate", cid, "--mode", "quarantine", "--json"])
    assert code == 2 and "--yes" in err and "拒绝执行" in err
    assert (cache_dir / "c.bin").is_file()
    assert run_json(capsys, ["--db", db, "ops", "list", "--json"]) == []

    # apply with --yes -> JSON envelope {"op_id", "operation"}
    res = run_json(capsys, ["--db", db, "apply", str(sid), "--candidate", cid, "--mode", "quarantine", "--yes", "--json"])
    op_id = res["op_id"]
    op = res["operation"]
    assert isinstance(op_id, int) and op["id"] == op_id
    assert op["status"] == "done" and op["mode"] == "quarantine"
    assert op["planned_bytes"] == 4096 and op["executed_bytes"] == 4096
    assert op["started_at"] and op["finished_at"]
    assert not cache_dir.exists()
    q_root = env["tmp"] / "appdata" / "quarantine"
    assert (q_root / f"op-{op_id}" / "files").is_dir()
    assert (q_root / f"op-{op_id}" / "manifest.json").is_file()

    # ops list / show
    ops_rows = run_json(capsys, ["--db", db, "ops", "list", "--json"])
    assert [o["id"] for o in ops_rows] == [op_id]
    detail = run_json(capsys, ["--db", db, "ops", "show", str(op_id), "--json"])
    assert detail["operation"]["id"] == op_id
    assert len(detail["items"]) == 1
    item = detail["items"][0]
    assert item["status"] == "done" and item["bytes"] == 4096
    assert os.path.normcase(item["path"]) == os.path.normcase(str(cache_dir))
    code, out, err = run_cli(capsys, ["--db", db, "ops", "list"])
    assert code == 0 and str(op_id) in out
    code, out, err = run_cli(capsys, ["--db", db, "ops", "show", str(op_id)])
    assert code == 0 and "cache" in out

    # restore brings the tree back and flips the item status
    res_r = run_json(capsys, ["--db", db, "ops", "restore", str(op_id), "--json"])
    assert res_r["restored"] == 1 and res_r["failed"] == 0 and not res_r.get("error")
    assert (cache_dir / "c.bin").read_bytes() == b"c" * 4096
    detail = run_json(capsys, ["--db", db, "ops", "show", str(op_id), "--json"])
    assert detail["items"][0]["status"] == "restored"

    # second apply + purge (permanent); restore afterwards fails loudly
    res2 = run_json(capsys, ["--db", db, "apply", str(sid), "--candidate", cid, "--mode", "quarantine", "--yes", "--json"])
    op2 = res2["op_id"]
    assert res2["operation"]["status"] == "done" and not cache_dir.exists()
    res_p = run_json(capsys, ["--db", db, "ops", "purge", str(op2), "--json"])
    assert res_p["freed_bytes"] == 4096 and not res_p.get("error")
    assert not (q_root / f"op-{op2}" / "files").exists()
    code, out, err = run_cli(capsys, ["--db", db, "ops", "restore", str(op2), "--json"])
    assert code == 1 and json.loads(out).get("error")
    assert not cache_dir.exists()

    # unknown op ids -> friendly error, exit 1
    for sub in ("show", "restore", "purge"):
        code, out, err = run_cli(capsys, ["--db", db, "ops", sub, "9999", "--json"])
        assert code == 1 and "未找到操作" in err


def test_apply_interactive_confirmation(env, capsys, monkeypatch):
    db = str(env["db"])
    root = env["root"]
    cache_dir = root / "cache"
    sid = run_json(capsys, ["--db", db, "scan", str(root), "--json"])["snapshot_id"]
    rule_file = env["tmp"] / "user_rule.json"
    rule_file.write_text(json.dumps(_rule(patterns=[str(cache_dir)]), ensure_ascii=False), encoding="utf-8")
    run_json(capsys, ["--db", db, "rules", "import", str(rule_file), "--json"])
    cid = "rule:test.cli.cache:cache"

    class FakeTty:
        def isatty(self):
            return True

    prompts: list[str] = []
    answers = iter(["no", "yes"])

    def fake_input(prompt=""):
        prompts.append(prompt)
        return next(answers)

    monkeypatch.setattr(sys, "stdin", FakeTty())
    monkeypatch.setattr("builtins.input", fake_input)

    # decline: prompt ends with "输入 yes 继续：", exit 2, nothing moved
    code, out, err = run_cli(capsys, ["--db", db, "apply", str(sid), "--candidate", cid, "--mode", "quarantine"])
    assert code == 2
    assert prompts and prompts[0].endswith("输入 yes 继续：")
    assert (cache_dir / "c.bin").is_file()
    assert run_json(capsys, ["--db", db, "ops", "list", "--json"]) == []

    # accept with --json: prompt goes to stderr, stdout stays pure JSON
    code, out, err = run_cli(capsys, ["--db", db, "apply", str(sid), "--candidate", cid, "--mode", "quarantine", "--json"])
    assert code == 0, err
    assert "输入 yes 继续：" in err
    payload = json.loads(out)
    assert payload["operation"]["status"] == "done"
    assert payload["op_id"] == payload["operation"]["id"]
    assert not cache_dir.exists()


def test_dupes_and_plan_uses_latest_run(env, capsys):
    db = str(env["db"])
    root = env["root"]
    # two identical 4096-byte files (different dirs => independent copies) + a unique one
    (root / "dup_a.bin").write_bytes(b"D" * 4096)
    (root / "docs" / "dup_b.bin").write_bytes(b"D" * 4096)
    (root / "uniq.bin").write_bytes(b"U" * 4096)
    data = run_json(capsys, ["--db", db, "scan", str(root), "--json"])
    sid = data["snapshot_id"]

    eng = run_json(capsys, ["--db", db, "engines", "--json"])
    if not eng.get("available"):
        pytest.skip("czkawka engine not available in this environment")

    res = run_json(capsys, ["--db", db, "dupes", str(root), "--min-size", "1024", "--json"])
    assert isinstance(res["run_id"], str) and res["run_id"]
    assert res["scope"] == [str(root)]
    assert res["created_at"]
    assert res["total_reclaimable"] == 4096
    assert len(res["groups"]) == 1
    g = res["groups"][0]
    assert g["size_bytes"] == 4096 and g["reclaimable_bytes"] == 4096
    # czkawka on Windows returns lower-cased paths; compare case-insensitively
    assert {os.path.normcase(p) for p in g["files"]} == {
        os.path.normcase(str(root / "dup_a.bin")),
        os.path.normcase(str(root / "docs" / "dup_b.bin")),
    }
    assert isinstance(g["digest"], str) and g["digest"]

    # run persisted in the store
    store = Store(env["db"])
    try:
        runs = store.list_duplicate_runs()
        assert runs and runs[0]["run_id"] == res["run_id"]
        assert runs[0]["total_reclaimable"] == 4096
        assert len(store.list_duplicate_groups(res["run_id"])) == 1
    finally:
        store.close()

    # newest dup run feeds the plan's duplicate candidates
    plans = run_json(capsys, ["--db", db, "plan", str(sid), "--target-gb", "0.000001", "--json"])
    by_profile = {p["profile"]: p for p in plans}
    bal = by_profile["balanced"]
    assert bal["feasible"] is True and bal["total_bytes"] == 4096
    assert len(bal["items"]) == 1
    item = bal["items"][0]
    assert item["id"].startswith(f"dup:{res['run_id']}:{g['digest']}:")
    assert item["kind"] == "duplicate" and item["risk"] == "R2" and item["method"] == "quarantine"
    assert item["bytes"] == 4096
    assert by_profile["conservative"]["items"] == []

    # text mode + no-match threshold
    code, out, err = run_cli(capsys, ["--db", db, "dupes", str(root), "--min-size", "1024"])
    assert code == 0 and "查重完成" in out and "可释放" in out
    res_none = run_json(capsys, ["--db", db, "dupes", str(root), "--min-size", "100000", "--json"])
    assert res_none["total_reclaimable"] == 0 and res_none["groups"] == []
