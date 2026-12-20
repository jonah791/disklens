"""Tests for the DiskLens software resource knowledge base (docs/architecture.md §4.6)."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from disklens.core.db import Store
from disklens.core.models import Claim, Rule
from disklens.kb import loader, matcher, schema
from disklens.kb.store import RulePackError, RuleStore


# --------------------------------------------------------------------------- helpers
def make_rule_dict(**overrides) -> dict:
    base = {
        "schema": "disklens.rule/v1",
        "id": "test.rule",
        "software_id": "test-software",
        "software_name": "Test Software",
        "title": "测试缓存",
        "resource_type": "测试缓存类型",
        "purpose": "测试用规则",
        "regenerability": "可重新生成",
        "cleanup_impact": "仅影响测试目录",
        "recommended_action": "手动清理",
        "risk": "R0",
        "auto_clean": False,
        "confidence": "medium",
        "patterns": ["%LOCALAPPDATA%\\TestCache"],
        "cleanup_method": "quarantine",
        "native_command": None,
        "verify": "目录可重新生成",
        "references": ["https://example.invalid/doc"],
        "notes": "",
    }
    base.update(overrides)
    return base


def insert_entry(
    store: Store,
    snapshot_id: int,
    rel_path: str,
    *,
    is_dir: bool,
    logical: int = 0,
    charge: int = 0,
    name: str | None = None,
) -> None:
    """Insert one synthetic entry (tuple shape expected by Store.insert_entries)."""
    if name is None:
        name = rel_path.rsplit("/", 1)[-1] if rel_path else "root"
    store.insert_entries(
        [
            (
                snapshot_id,
                None,
                rel_path,
                name,
                1 if is_dir else 0,
                logical,
                charge,
                None,
                None if is_dir else f"dev:ino-{rel_path}",
                1,
                None,
            )
        ]
    )


def make_snapshot(store: Store, root: Path, *, key: str = "testvol") -> int:
    sid = store.create_snapshot(key, str(root))
    store.finalize_snapshot(sid, status="complete")
    return sid


def write_json(path: Path, data) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


@pytest.fixture()
def store():
    s = Store(":memory:")
    try:
        yield s
    finally:
        s.close()


# --------------------------------------------------------------------------- builtin rules
def test_builtin_rules_valid_unique_and_roundtrip():
    rules, errors = loader.load_rules_dir(loader.builtin_rules_dir())
    assert errors == []
    assert len(rules) >= 20
    ids = [r.id for r in rules]
    assert len(ids) == len(set(ids))

    raw_by_file = {}
    for file in sorted(loader.builtin_rules_dir().glob("*.json")):
        raw = json.loads(file.read_text(encoding="utf-8"))
        assert file.stem == raw["id"], f"{file.name} should be named <id>.json"
        raw_by_file[raw["id"]] = raw

    for rule in rules:
        raw = schema.rule_to_dict(rule)
        assert schema.validate_rule(raw) == [], rule.id
        assert schema.rule_from_dict(raw) == rule
        assert rule.references, f"{rule.id} must carry at least one reference"
        assert raw == raw_by_file[rule.id]

    assert loader.all_builtin_rules() == rules


def test_builtin_rules_coverage_and_safety_policies():
    rules = loader.all_builtin_rules()
    by_id = {r.id: r for r in rules}
    required = {
        # Windows
        "windows.temp",
        "windows.thumbnails",
        "windows.crashdumps",
        "windows.wer",
        "windows.inetcache",
        # browsers
        "browser.edge.cache",
        "browser.chrome.cache",
        "browser.firefox.cache",
        # dev caches
        "pip.cache",
        "uv.cache",
        "npm.cache",
        "pnpm.store",
        "yarn.cache",
        "conda.pkgs",
        "cargo.registry-cache",
        "gradle.caches",
        # AI
        "huggingface.hub",
        "ollama.models",
        "lmstudio.models",
        "torch.hub",
        # IM / games / creative / drivers / office
        "discord.cache",
        "wechat.files",
        "steam.htmlcache",
        "adobe.media-cache",
        "nvidia.shader-cache",
        "office.filecache",
    }
    assert required <= set(by_id)

    for rule in rules:
        assert rule.risk in schema.RISKS
        assert rule.confidence in schema.CONFIDENCES
        assert rule.cleanup_method in schema.CLEANUP_METHODS
        assert rule.auto_clean is False
        for pattern in rule.patterns:
            upper = pattern.upper()
            assert "%WINDIR%" not in upper and "%SYSTEMROOT%" not in upper
            assert "PROGRAM FILES" not in upper
            assert not pattern.rstrip("\\/").upper().endswith("C:")  # no bare drive root
        if rule.risk in ("R4", "R5"):
            assert rule.cleanup_method == "informational", rule.id
        if rule.risk == "R0":
            assert rule.cleanup_method != "informational"

    # AI model directories carry re-download cost -> never R0.
    for rid in ("huggingface.hub", "ollama.models", "lmstudio.models", "lmstudio.legacy-models", "torch.hub"):
        assert by_id[rid].risk == "R1", rid
    # Microsoft warns OfficeFileCache deletion can cause irreparable data loss -> R4 informational.
    assert by_id["office.filecache"].risk == "R4"
    assert by_id["office.filecache"].cleanup_method == "informational"
    # WeChat documents directory is user data -> R4 informational only.
    assert by_id["wechat.files"].risk == "R4"
    assert by_id["wechat.files"].cleanup_method == "informational"
    # Native adapters (pip/uv/npm/pnpm) are wired through cleanup_method=native_cli.
    for rid in ("pip.cache", "uv.cache", "npm.cache", "pnpm.store"):
        assert by_id[rid].cleanup_method == "native_cli", rid
        assert by_id[rid].native_command, rid


# --------------------------------------------------------------------------- schema validation
def test_validate_rule_accepts_valid_and_minimal_optional_fields():
    assert schema.validate_rule(make_rule_dict()) == []
    # optional fields may be omitted (references defaults to [], etc.)
    raw = make_rule_dict()
    for key in ("native_command", "verify", "references", "notes"):
        raw.pop(key)
    assert schema.validate_rule(raw) == []
    assert schema.rule_from_dict(raw).references == []
    assert schema.rule_from_dict(raw).notes == ""
    # R4/R5 informational is valid.
    assert schema.validate_rule(make_rule_dict(risk="R4", cleanup_method="informational")) == []
    assert schema.validate_rule(make_rule_dict(risk="R5", cleanup_method="informational")) == []


@pytest.mark.parametrize("field", list(schema.REQUIRED_TEXT_FIELDS) + ["auto_clean", "patterns"])
def test_validate_rule_rejects_missing_required_fields(field):
    raw = make_rule_dict()
    raw.pop(field)
    errors = schema.validate_rule(raw)
    assert errors, f"missing {field} should be rejected"
    assert any(field in e for e in errors)


@pytest.mark.parametrize(
    "overrides",
    [
        {"risk": "R9"},
        {"confidence": "very-high"},
        {"cleanup_method": "shred"},
        {"auto_clean": "yes"},
        {"auto_clean": 1},
        {"patterns": []},
        {"patterns": "C:\\Temp"},
        {"patterns": [123]},
        {"patterns": [""]},
        {"native_command": "python -m pip"},
        {"native_command": [1, 2]},
        {"references": "https://example.invalid"},
        {"verify": 123},
        {"notes": ["x"]},
        {"schema": "disklens.rule/v2"},
        {"id": "Bad.ID"},
        {"id": "-leading-dash"},
        {"id": "a/b"},
        {"id": "has space"},
        {"id": ".."},
        {"title": ""},
        {"purpose": "   "},
        {"software_id": 42},
        # R4/R5 must be informational and never auto-clean.
        {"risk": "R4", "cleanup_method": "quarantine"},
        {"risk": "R5", "cleanup_method": "delete"},
        {"risk": "R4", "cleanup_method": "informational", "auto_clean": True},
        {"risk": "R5", "cleanup_method": "informational", "auto_clean": True},
    ],
)
def test_validate_rule_rejects_bad_values(overrides):
    errors = schema.validate_rule(make_rule_dict(**overrides))
    assert errors, f"overrides {overrides!r} should be rejected"


@pytest.mark.parametrize("raw", [None, [], "rule", 42])
def test_validate_rule_rejects_non_dict(raw):
    assert schema.validate_rule(raw)


@pytest.mark.parametrize(
    "pattern",
    [
        "C:\\",
        "C:/",
        "D:\\*",
        "C:\\*.*",
        "%USERPROFILE%",
        "%USERPROFILE%\\*",
        "%USERPROFILE%\\*.*",
        "%LOCALAPPDATA%",
        "%LOCALAPPDATA%\\*",
        "%APPDATA%",
        "%APPDATA%\\*",
        "%WINDIR%",
        "%WINDIR%\\System32",
        "%WINDIR%\\Temp",
        "C:\\Windows\\Temp",
        "C:\\Windows\\*",
        "%SystemRoot%\\System32",
        "%SystemRoot%\\SoftwareDistribution\\Download",
        "%ProgramFiles%",
        "%ProgramFiles(x86)%",
        "%ProgramFiles%\\*",
        "C:\\Program Files*",
        "%USERPROFILE%\\Documents",
        "%USERPROFILE%\\Desktop",
        "%USERPROFILE%\\Downloads\\*",
        "%USERPROFILE%\\Pictures",
        "%USERPROFILE%\\Videos",
        "%USERPROFILE%\\Music",
        "%USERPROFILE%\\AppData",
        "C:\\Users",
        "%USERPROFILE%\\..\\..",
        "%LOCALAPPDATA%\\Temp\\..",
        "%LOCALAPPDATA%\\..",
        "%APPDATA%\\..",
        "\\\\?\\C:\\Windows\\Temp",
        "relative\\path",
        "%DISKLENS_UNDEFINED_VAR%\\x",
    ],
)
def test_safety_guards_reject_catastrophic_patterns(pattern):
    assert schema.pattern_errors(pattern), f"{pattern!r} must be refused"
    assert schema.validate_rule(make_rule_dict(patterns=[pattern]))


@pytest.mark.parametrize(
    "pattern",
    [
        "%LOCALAPPDATA%\\Temp",
        "%LOCALAPPDATA%\\Microsoft\\Windows\\Explorer\\thumbcache_*.db",
        "%USERPROFILE%\\Documents\\WeChat Files",
        "%LOCALAPPDATA%\\Microsoft\\Edge\\User Data\\*\\Cache",
        "%LOCALAPPDATA%\\npm-cache",
    ],
)
def test_safety_guards_allow_legitimate_patterns(pattern):
    assert schema.pattern_errors(pattern) == []


def test_rule_from_dict_raises_value_error_with_all_errors():
    raw = make_rule_dict(risk="R9", title="", patterns=[])
    with pytest.raises(ValueError) as excinfo:
        schema.rule_from_dict(raw)
    message = str(excinfo.value)
    assert "risk" in message and "title" in message and "patterns" in message
    with pytest.raises(ValueError):
        schema.rule_from_dict("not a dict")  # type: ignore[arg-type]


def test_rule_to_dict_is_plain_json_roundtrip():
    rule = schema.rule_from_dict(make_rule_dict(native_command=["uv", "cache", "clean"]))
    raw = schema.rule_to_dict(rule)
    assert json.loads(json.dumps(raw)) == raw
    assert list(raw.keys()) == [
        "schema", "id", "software_id", "software_name", "title", "resource_type",
        "purpose", "regenerability", "cleanup_impact", "recommended_action", "risk",
        "auto_clean", "confidence", "patterns", "cleanup_method", "native_command",
        "verify", "references", "notes",
    ]
    assert schema.rule_from_dict(json.loads(json.dumps(raw))) == rule


# --------------------------------------------------------------------------- loader
def test_load_rules_dir_reports_invalid_files_with_filename(tmp_path):
    rules_dir = tmp_path / "rules"
    write_json(rules_dir / "a.valid.json", make_rule_dict(id="a.valid"))
    (rules_dir / "b.broken.json").write_text("{not valid json", encoding="utf-8")
    write_json(rules_dir / "c.invalid.json", make_rule_dict(id="c.invalid", risk="R9"))
    write_json(rules_dir / "d.duplicate.json", make_rule_dict(id="a.valid", title="dup"))

    rules, errors = loader.load_rules_dir(rules_dir)
    assert [r.id for r in rules] == ["a.valid"]
    assert len(errors) == 3
    assert any("b.broken.json" in e for e in errors)
    assert any("c.invalid.json" in e for e in errors)
    assert any("d.duplicate.json" in e and "duplicate" in e for e in errors)

    # missing directory is not an error
    assert loader.load_rules_dir(tmp_path / "nope") == ([], [])
    # a file instead of a directory is reported
    not_a_dir = tmp_path / "file.txt"
    not_a_dir.write_text("x", encoding="utf-8")
    rules, errors = loader.load_rules_dir(not_a_dir)
    assert rules == [] and errors


def test_load_active_rules_override_errors_and_default_dir(tmp_path, monkeypatch):
    builtin = loader.all_builtin_rules()
    builtin_by_id = {r.id: r for r in builtin}

    app = tmp_path / "app"
    user_dir = app / "kb" / "user-rules"
    user_dir.mkdir(parents=True)

    # 1) override an existing builtin rule
    override = schema.rule_to_dict(builtin_by_id["windows.temp"])
    override["title"] = "自定义 Temp 标题"
    write_json(user_dir / "windows.temp.json", override)
    # 2) new user rule
    write_json(
        user_dir / "user.custom.json",
        make_rule_dict(id="user.custom", patterns=["%LOCALAPPDATA%\\MyCustomCache"]),
    )
    # 3) broken files that must be skipped and reported
    (user_dir / "bad.json").write_text("{broken", encoding="utf-8")
    write_json(user_dir / "invalid.json", make_rule_dict(id="invalid.rule", risk="R9"))

    active, errors = loader.load_active_rules_with_errors(app)
    by_id = {r.id: r for r in active}
    assert by_id["windows.temp"].title == "自定义 Temp 标题"
    assert "user.custom" in by_id
    assert "invalid.rule" not in by_id
    assert len(active) == len(builtin) + 1  # override replaces in place, custom appended
    assert active.index(by_id["user.custom"]) == len(builtin)
    assert len(errors) == 2
    assert any("bad.json" in e for e in errors)
    assert any("invalid.json" in e for e in errors)

    # load_active_rules returns valid rules only (user errors skipped)
    assert loader.load_active_rules(app) == active

    # default app_dir=None resolves through paths.user_rules_dir() (DISKLENS_DATA_DIR override)
    monkeypatch.setenv("DISKLENS_DATA_DIR", str(app))
    assert loader.load_active_rules() == active
    default_active, default_errors = loader.load_active_rules_with_errors()
    assert default_active == active and len(default_errors) == 2

    # passing app_dir explicitly must not create directories as a side effect
    fresh = tmp_path / "fresh"
    loader.load_active_rules(fresh)
    assert not (fresh / "kb").exists()


# --------------------------------------------------------------------------- matcher
def test_match_rules_basic_subtree_sql_and_persistence(store, tmp_path, monkeypatch):
    root = tmp_path / "root"
    local = root / "Users" / "tester" / "AppData" / "Local"
    cache = local / "TestCache"
    (cache / "sub").mkdir(parents=True)
    (cache / "sub" / "a.bin").write_bytes(b"a" * 120)
    (cache / "b.bin").write_bytes(b"b" * 80)
    other = local / "Other"
    other.mkdir(parents=True)
    (other / "x.bin").write_bytes(b"x" * 50)
    outside = tmp_path / "outside_cache"
    outside.mkdir()
    (outside / "o.bin").write_bytes(b"o" * 10)

    sid = make_snapshot(store, root)
    rows = [
        ("", True, 250),
        ("Users", True, 250),
        ("Users/tester", True, 250),
        ("Users/tester/AppData", True, 250),
        ("Users/tester/AppData/Local", True, 250),
        ("Users/tester/AppData/Local/TestCache", True, 200),
        ("Users/tester/AppData/Local/TestCache/sub", True, 120),
        ("Users/tester/AppData/Local/TestCache/sub/a.bin", False, 120),
        ("Users/tester/AppData/Local/TestCache/b.bin", False, 80),
        ("Users/tester/AppData/Local/Other", True, 50),
        ("Users/tester/AppData/Local/Other/x.bin", False, 50),
    ]
    for rel, is_dir, charge in rows:
        insert_entry(store, sid, rel, is_dir=is_dir, logical=0 if is_dir else charge, charge=charge)

    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setenv("KB_TEST_OUTSIDE", str(outside))

    rule = schema.rule_from_dict(make_rule_dict(id="test.cache", patterns=["%LOCALAPPDATA%\\TestCache"]))
    outside_rule = schema.rule_from_dict(make_rule_dict(id="test.outside", patterns=["%KB_TEST_OUTSIDE%"]))
    claims = matcher.match_rules(store, sid, [rule, outside_rule])

    assert len(claims) == 1
    claim = claims[0]
    assert claim.rule_id == "test.cache"
    assert claim.title == "测试缓存"
    assert claim.software_id == "test-software"
    assert claim.software_name == "Test Software"
    assert claim.resource_type == "测试缓存类型"
    assert claim.root_rel_path == "Users/tester/AppData/Local/TestCache"
    # bytes must be the directory's subtree total (200), NOT dir charge + file charges (double count).
    assert claim.bytes == 200
    assert claim.file_count == 2
    assert claim.risk == "R0"
    assert claim.confidence == "medium"

    # persisted via replace_claims
    stored = store.list_claims(sid)
    assert len(stored) == 1
    assert stored[0]["rule_id"] == "test.cache"
    assert stored[0]["bytes"] == 200
    assert stored[0]["file_count"] == 2
    assert stored[0]["root_rel_path"] == "Users/tester/AppData/Local/TestCache"


def test_match_rules_missing_snapshot_raises(store):
    with pytest.raises(ValueError):
        matcher.match_rules(store, 99999, [])


def test_subtree_stats_index_range_boundaries(store):
    """Exact path + descendants only; prefix-sharing siblings must not leak in."""
    sid = make_snapshot(store, "C:/root")
    for rel, is_dir, charge in [
        ("Cache", True, 300),
        ("Cache/a.bin", False, 100),
        ("Cache/sub", True, 200),
        ("Cache/sub/b.bin", False, 200),
        ("Cache2", True, 700),
        ("Cache2/x.bin", False, 700),
        ("Cache-x", True, 900),
        ("Cache-x/x.bin", False, 900),
    ]:
        insert_entry(store, sid, rel, is_dir=is_dir, logical=0 if is_dir else charge, charge=charge)
    assert matcher._subtree_stats(store, sid, "Cache") == (300, 2)
    assert matcher._subtree_stats(store, sid, "Cache/sub") == (200, 1)
    assert matcher._subtree_stats(store, sid, "Cache/a.bin") == (100, 1)
    assert matcher._subtree_stats(store, sid, "Cache2") == (700, 1)
    assert matcher._subtree_stats(store, sid, "Missing") == (0, 0)


def test_match_rules_replaces_stale_claims_and_dedupes_equal_paths(store, tmp_path, monkeypatch):
    root = tmp_path / "root"
    cache = root / "Cache"
    cache.mkdir(parents=True)
    (cache / "a.bin").write_bytes(b"a" * 40)
    sid = make_snapshot(store, root)
    insert_entry(store, sid, "Cache", is_dir=True, charge=40)
    insert_entry(store, sid, "Cache/a.bin", is_dir=False, logical=40, charge=40)

    monkeypatch.setenv("LOCALAPPDATA", str(root))
    # same rule repeated pattern + second rule matching the same directory
    rule_a = schema.rule_from_dict(
        make_rule_dict(id="a.rule", patterns=["%LOCALAPPDATA%\\Cache", "%LOCALAPPDATA%\\Cache"])
    )
    rule_b = schema.rule_from_dict(make_rule_dict(id="b.rule", patterns=["%LOCALAPPDATA%\\Cache"]))
    claims = matcher.match_rules(store, sid, [rule_a, rule_b])
    assert [(c.rule_id, c.root_rel_path, c.bytes) for c in claims] == [("a.rule", "Cache", 40)]

    # empty rule list clears previously persisted claims for this snapshot
    assert matcher.match_rules(store, sid, []) == []
    assert store.list_claims(sid) == []


def test_match_rules_nested_dedupe_nearest_ancestor_chain(store, tmp_path, monkeypatch):
    root = tmp_path / "root"
    (root / "CacheParent" / "Child" / "Grand").mkdir(parents=True)
    (root / "CacheParent" / "keep1.bin").write_bytes(b"k" * 100)
    (root / "CacheParent" / "Child" / "deep.bin").write_bytes(b"d" * 300)
    (root / "CacheParent" / "Child" / "Grand" / "g.bin").write_bytes(b"g" * 50)
    # a subtree whose only content is a fully claimed child -> parent remainder is 0 and dropped
    (root / "Only" / "Inner").mkdir(parents=True)
    (root / "Only" / "Inner" / "x.bin").write_bytes(b"x" * 64)

    sid = make_snapshot(store, root)
    for rel, is_dir, charge in [
        ("", True, 514),
        ("CacheParent", True, 450),
        ("CacheParent/keep1.bin", False, 100),
        ("CacheParent/Child", True, 350),
        ("CacheParent/Child/deep.bin", False, 300),
        ("CacheParent/Child/Grand", True, 50),
        ("CacheParent/Child/Grand/g.bin", False, 50),
        ("Only", True, 64),
        ("Only/Inner", True, 64),
        ("Only/Inner/x.bin", False, 64),
    ]:
        insert_entry(store, sid, rel, is_dir=is_dir, logical=0 if is_dir else charge, charge=charge)

    monkeypatch.setenv("KB_TEST_ROOT", str(root))
    rule_parent = schema.rule_from_dict(
        make_rule_dict(id="nested.parent", patterns=["%KB_TEST_ROOT%\\CacheParent"])
    )
    rule_child = schema.rule_from_dict(
        make_rule_dict(id="nested.child", patterns=["%KB_TEST_ROOT%\\CacheParent\\Child"])
    )
    rule_grand = schema.rule_from_dict(
        make_rule_dict(id="nested.grand", patterns=["%KB_TEST_ROOT%\\CacheParent\\Child\\Grand"])
    )
    rule_only = schema.rule_from_dict(
        make_rule_dict(id="nested.only", patterns=["%KB_TEST_ROOT%\\Only"])
    )
    rule_only_inner = schema.rule_from_dict(
        make_rule_dict(id="nested.only-inner", patterns=["%KB_TEST_ROOT%\\Only\\Inner"])
    )
    # order deliberately not top-down: nesting must not depend on rule order
    claims = matcher.match_rules(
        store, sid, [rule_child, rule_only, rule_parent, rule_grand, rule_only_inner]
    )
    got = {c.rule_id: (c.root_rel_path, c.bytes, c.file_count) for c in claims}

    # 3-level chain: P=450-350=100, C=350-50=300, G=50 (sum preserved = 450)
    assert got["nested.parent"] == ("CacheParent", 100, 1)
    assert got["nested.child"] == ("CacheParent/Child", 300, 1)
    assert got["nested.grand"] == ("CacheParent/Child/Grand", 50, 1)
    # fully claimed parent is dropped
    assert "nested.only" not in got
    assert got["nested.only-inner"] == ("Only/Inner", 64, 1)
    assert sum(c.bytes for c in claims) == 450 + 64
    # sorted by bytes descending
    assert [c.bytes for c in claims] == sorted((c.bytes for c in claims), reverse=True)
    assert claims[0].rule_id == "nested.child" and claims[0].bytes == 300
    assert len(store.list_claims(sid)) == len(claims)


def test_software_summary_groups_and_sorts():
    rules_by_id = loader.rules_by_id(loader.all_builtin_rules())
    claims = [
        Claim("windows.temp", "用户临时文件（Temp）", "windows", "Microsoft Windows",
              "系统临时文件", "x", 800, 9, "R0", "high"),
        Claim("pip.cache", "pip 下载缓存", "python-pip", "Python / pip",
              "软件包下载缓存", "a", 500, 5, "R1", "high"),
        Claim("npm.cache", "npm 包缓存", "node-npm", "npm（Node.js）",
              "软件包下载缓存", "b", 300, 3, "R1", "high"),
        Claim("pip.cache", "pip 下载缓存", "python-pip", "Python / pip",
              "软件包下载缓存", "c", 150, 2, "R1", "high"),
        Claim("uv.cache", "uv 依赖缓存", "astral-uv", "uv（Astral）",
              "软件包下载缓存", "d", 200, 2, "R1", "high"),
    ]
    summary = matcher.software_summary(claims, rules_by_id)
    assert [s["software_id"] for s in summary] == ["windows", "python-pip", "node-npm", "astral-uv"]
    assert [s["total_bytes"] for s in summary] == [800, 650, 300, 200]

    windows = summary[0]
    assert windows["software_name"] == "Microsoft Windows"
    assert windows["resources"][0]["rule_id"] == "windows.temp"
    assert set(windows["resources"][0].keys()) == {
        "rule_id", "title", "resource_type", "bytes", "file_count", "risk",
        "root_rel_path", "confidence",
    }
    pip = summary[1]
    assert [r["root_rel_path"] for r in pip["resources"]] == ["a", "c"]
    assert [r["bytes"] for r in pip["resources"]] == [500, 150]
    assert pip["resources"][0]["risk"] == "R1"

    # dict rows (as returned by Store.list_claims) are accepted too
    dict_rows = [
        {"rule_id": "pip.cache", "software_id": "python-pip", "software_name": "Python / pip",
         "title": "pip 下载缓存", "resource_type": "软件包下载缓存", "root_rel_path": "a",
         "bytes": 500, "file_count": 5, "risk": "R1", "confidence": "high"},
        {"rule_id": "npm.cache", "software_id": "node-npm", "software_name": "npm（Node.js）",
         "title": "npm 包缓存", "resource_type": "软件包下载缓存", "root_rel_path": "b",
         "bytes": 300, "file_count": 3, "risk": "R1", "confidence": "high"},
    ]
    summary2 = matcher.software_summary(dict_rows, rules_by_id)  # type: ignore[arg-type]
    assert [(s["software_id"], s["total_bytes"]) for s in summary2] == [
        ("python-pip", 500), ("node-npm", 300),
    ]
    # uses rules_by_id as fallback when a claim row lacks display fields
    sparse = [{"rule_id": "pip.cache", "root_rel_path": "a", "bytes": 50, "file_count": 1}]
    fallback = matcher.software_summary(sparse, rules_by_id)  # type: ignore[arg-type]
    assert fallback[0]["software_id"] == "python-pip"
    assert fallback[0]["resources"][0]["title"] == "pip 下载缓存"
    assert fallback[0]["resources"][0]["confidence"] == "high"


# --------------------------------------------------------------------------- RuleStore
def test_rulestore_import_versions_rollback_export_roundtrip(tmp_path):
    app = tmp_path / "app"
    rs = RuleStore(app)
    assert rs.user_rules_dir == app / "kb" / "user-rules"
    assert rs.backups_dir == app / "kb" / "backups"
    assert rs.history_file == app / "kb" / "history.jsonl"

    builtin = loader.all_builtin_rules()
    builtin_pack = {
        "schema": "disklens.rulepack/v1",
        "rules": [schema.rule_to_dict(r) for r in builtin],
    }
    assert rs.list_versions() == []
    assert rs.export_pack() == builtin_pack
    assert rs.list_user_rules() == []

    # ---- import #1: single rule object (overrides a builtin rule) ----------
    override = schema.rule_to_dict({r.id: r for r in builtin}["windows.temp"])
    override["title"] = "我的 Temp 规则"
    pack1 = write_json(tmp_path / "pack1.json", override)
    res1 = rs.import_pack(pack1)
    v1 = res1["version_id"]
    assert res1["imported"] == 1 and res1["ids"] == ["windows.temp"]
    assert re.fullmatch(r"\d{8}-\d{6}-\d{3}", v1)
    assert (rs.user_rules_dir / "windows.temp.json").is_file()
    versions = rs.list_versions()
    assert [(v["version_id"], v["rule_count"]) for v in versions] == [(v1, 0)]
    assert versions[0]["created_at"]
    for path in rs.backups_dir.glob("*.json"):
        backup = json.loads(path.read_text(encoding="utf-8"))
        assert set(backup) >= {"version_id", "created_at", "rules"}
        assert backup["rules"] == []

    active = {r.id: r for r in loader.load_active_rules(app)}
    assert active["windows.temp"].title == "我的 Temp 规则"
    assert len(active) == len(builtin)

    # ---- import #2: {"rules": [...]} pack with new rules -------------------
    alpha = make_rule_dict(id="user.alpha", title="Alpha 缓存", patterns=["%LOCALAPPDATA%\\AlphaCache"])
    beta = make_rule_dict(id="user.beta", title="Beta 缓存", patterns=["%LOCALAPPDATA%\\BetaCache"])
    pack2 = write_json(tmp_path / "pack2.json", {"schema": "disklens.rulepack/v1", "rules": [alpha, beta]})
    res2 = rs.import_pack(pack2)
    v2 = res2["version_id"]
    assert v2 != v1
    assert res2["imported"] == 2 and res2["ids"] == ["user.alpha", "user.beta"]
    assert sorted(p.name for p in rs.user_rules_dir.glob("*.json")) == [
        "user.alpha.json", "user.beta.json", "windows.temp.json",
    ]
    versions = rs.list_versions()
    assert [(v["version_id"], v["rule_count"]) for v in versions] == [(v2, 1), (v1, 0)]
    backup_v2 = json.loads((rs.backups_dir / f"{v2}.json").read_text(encoding="utf-8"))
    assert [r["id"] for r in backup_v2["rules"]] == ["windows.temp"]

    active = {r.id: r for r in loader.load_active_rules(app)}
    assert active["user.alpha"].title == "Alpha 缓存"
    assert active["user.beta"].title == "Beta 缓存"
    assert len(active) == len(builtin) + 2
    exported2 = rs.export_pack()
    assert exported2["schema"] == "disklens.rulepack/v1"
    assert len(exported2["rules"]) == len(builtin) + 2
    assert {"user.alpha", "user.beta"} <= {r["id"] for r in exported2["rules"]}

    # ---- import #3: plain list pack, replaces same id and adds one ---------
    alpha2 = make_rule_dict(id="user.alpha", title="Alpha 缓存 v2", patterns=["%LOCALAPPDATA%\\AlphaCache"])
    gamma = make_rule_dict(id="user.gamma", title="Gamma 缓存", patterns=["%LOCALAPPDATA%\\GammaCache"])
    pack3 = write_json(tmp_path / "pack3.json", [alpha2, gamma])
    res3 = rs.import_pack(pack3)
    v3 = res3["version_id"]
    assert versions_sorted(rs.list_versions()) == [v3, v2, v1]
    assert sorted(p.name for p in rs.user_rules_dir.glob("*.json")) == [
        "user.alpha.json", "user.beta.json", "user.gamma.json", "windows.temp.json",
    ]
    active = {r.id: r for r in loader.load_active_rules(app)}
    assert active["user.alpha"].title == "Alpha 缓存 v2"
    assert active["user.gamma"].title == "Gamma 缓存"
    backup_v3 = json.loads((rs.backups_dir / f"{v3}.json").read_text(encoding="utf-8"))
    assert sorted(r["id"] for r in backup_v3["rules"]) == ["user.alpha", "user.beta", "windows.temp"]

    # history lines: one per mutating step
    def history_lines():
        return [json.loads(line) for line in rs.history_file.read_text(encoding="utf-8").splitlines() if line.strip()]

    lines = history_lines()
    assert len(lines) == 3
    for line, (vid, ids) in zip(lines, [(v1, ["windows.temp"]), (v2, ["user.alpha", "user.beta"]), (v3, ["user.alpha", "user.gamma"])]):
        assert set(line) >= {"time", "action", "rules", "version_id", "detail"}
        assert line["action"] == "import"
        assert line["version_id"] == vid
        assert line["rules"] == ids

    # ---- export -> import into a fresh store -> export: lossless roundtrip --
    exported_path = write_json(tmp_path / "exported.json", rs.export_pack())
    fresh = RuleStore(tmp_path / "fresh_app")
    fresh_res = fresh.import_pack(exported_path)
    assert fresh_res["imported"] == len(exported2["rules"]) + 1  # + user.gamma
    assert fresh.export_pack() == rs.export_pack()

    # ---- rollback to v1 (empty baseline) -> builtin-only state --------------
    rb1 = rs.rollback(v1)
    assert rb1 == {"restored": 0, "version_id": v1}
    assert list(rs.user_rules_dir.glob("*.json")) == []
    assert rs.export_pack() == builtin_pack
    assert loader.load_active_rules(app) == builtin
    lines = history_lines()
    assert len(lines) == 4
    assert lines[-1]["action"] == "rollback"
    assert lines[-1]["version_id"] == v1 and lines[-1]["restored"] == 0
    assert lines[-1]["detail"]

    # ---- rollback to v3 restores the exact pre-import-3 state ----------------
    rb3 = rs.rollback(v3)
    assert rb3 == {"restored": 3, "version_id": v3}
    assert sorted(p.name for p in rs.user_rules_dir.glob("*.json")) == [
        "user.alpha.json", "user.beta.json", "windows.temp.json",
    ]
    active = {r.id: r for r in loader.load_active_rules(app)}
    assert active["user.alpha"].title == "Alpha 缓存"  # pre-import-3 version (not v2)
    assert active["user.beta"].title == "Beta 缓存"
    assert active["windows.temp"].title == "我的 Temp 规则"
    assert "user.gamma" not in active
    # rollback does not create backups: version list unchanged
    assert versions_sorted(rs.list_versions()) == [v3, v2, v1]

    # ---- invalid rollback targets --------------------------------------------
    for bad in ("no-such-version", "../evil", "..\\evil", "x/y", ""):
        with pytest.raises(ValueError):
            rs.rollback(bad)
    # backup file with invalid content is rejected without touching current rules
    (rs.backups_dir / "20990101-000000-001.json").write_text(
        json.dumps({"version_id": "20990101-000000-001", "created_at": "x",
                    "rules": [make_rule_dict(id="tampered.rule", risk="R9")]}),
        encoding="utf-8",
    )
    before = rs.export_pack()
    with pytest.raises(RulePackError):
        rs.rollback("20990101-000000-001")
    assert rs.export_pack() == before


def versions_sorted(versions: list[dict]) -> list[str]:
    return [v["version_id"] for v in sorted(versions, key=lambda v: v["version_id"], reverse=True)]


def test_import_pack_rejects_invalid_pack_wholesale(tmp_path):
    app = tmp_path / "app"
    rs = RuleStore(app)
    keep = make_rule_dict(id="user.keep", patterns=["%LOCALAPPDATA%\\KeepCache"])
    rs.import_pack(write_json(tmp_path / "keep.json", keep))
    files_before = sorted(p.name for p in rs.user_rules_dir.glob("*.json"))
    versions_before = rs.list_versions()
    history_before = rs.history_file.read_text(encoding="utf-8")
    export_before = rs.export_pack()

    good = make_rule_dict(id="user.good", patterns=["%LOCALAPPDATA%\\GoodCache"])
    bad_missing = make_rule_dict(id="user.bad")
    bad_missing.pop("purpose")
    bad_cleanable_r4 = make_rule_dict(id="user.r4", risk="R4", cleanup_method="quarantine")
    dup1 = make_rule_dict(id="user.dup", title="first")
    dup2 = make_rule_dict(id="user.dup", title="second")
    bad_pattern = make_rule_dict(id="user.windir", patterns=["%WINDIR%\\System32"])

    bad_pack = write_json(
        tmp_path / "bad.json",
        {"schema": "disklens.rulepack/v1", "rules": [good, bad_missing, bad_cleanable_r4, dup1, dup2, bad_pattern]},
    )
    with pytest.raises(RulePackError) as excinfo:
        rs.import_pack(bad_pack)
    errs = excinfo.value.errors
    assert isinstance(excinfo.value, ValueError)
    assert any("purpose" in e for e in errs)
    assert any("R4" in e and "informational" in e for e in errs)
    assert any("duplicate" in e and "user.dup" in e for e in errs)
    assert any("WINDIR" in e.upper() or "Windows" in e for e in errs)
    assert not any("user.good" in e for e in errs)
    assert not any("user.keep" in e for e in errs)

    # nothing changed: no partial write, no extra backup, no extra history line
    assert sorted(p.name for p in rs.user_rules_dir.glob("*.json")) == files_before
    assert rs.list_versions() == versions_before
    assert rs.history_file.read_text(encoding="utf-8") == history_before
    assert rs.export_pack() == export_before
    assert not (rs.user_rules_dir / "user.good.json").exists()

    # malformed inputs are rejected with RulePackError too
    (tmp_path / "broken.json").write_text("{nope", encoding="utf-8")
    for path in (
        tmp_path / "broken.json",
        tmp_path / "missing.json",
        write_json(tmp_path / "scalar.json", "just a string"),
        write_json(tmp_path / "empty.json", {"rules": []}),
        write_json(tmp_path / "nonlist.json", {"rules": "nope"}),
        write_json(tmp_path / "empty_list.json", []),
    ):
        with pytest.raises(RulePackError):
            rs.import_pack(path)
    assert sorted(p.name for p in rs.user_rules_dir.glob("*.json")) == files_before
    assert rs.list_versions() == versions_before
    assert rs.history_file.read_text(encoding="utf-8") == history_before


def test_store_default_resolution_and_invalid_user_file_backup_guard(tmp_path, monkeypatch):
    # RuleStore is rooted explicitly; it never consults paths.py.
    app = tmp_path / "appdata"
    rs = RuleStore(app)
    # A corrupt pre-existing user rule file makes import fail loudly (cannot back it up).
    ud = rs.user_rules_dir
    ud.mkdir(parents=True)
    (ud / "corrupt.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(RulePackError):
        rs.import_pack(write_json(tmp_path / "p.json", make_rule_dict(id="user.new")))
    assert not rs.backups_dir.exists()
    assert not rs.history_file.exists()
