"""Tests for the DiskLens decision layer (decide/risk.py, candidates.py, planner.py)."""
from __future__ import annotations

import copy
import os
import sys
import types
from typing import Any

import pytest

from disklens.core.db import Store
from disklens.core.models import (
    Candidate,
    Claim,
    DuplicateFile,
    DuplicateGroup,
    DupRun,
    RISK_DEFAULT_ACTION,
    RISK_LABELS,
    Rule,
)
from disklens.decide import candidates as candidates_mod
from disklens.decide.candidates import (
    build_candidates,
    candidates_from_claims,
    candidates_from_dup_run,
    stat_candidates,
)
from disklens.decide.planner import PROFILES, make_plans
from disklens.decide.risk import RISK_INFO, is_cleanable


# --------------------------------------------------------------------------- fixtures / builders
@pytest.fixture
def store():
    s = Store(":memory:")
    try:
        yield s
    finally:
        s.close()


def make_rule(**overrides: Any) -> Rule:
    base: dict[str, Any] = dict(
        schema="disklens.rule/v1",
        id="pip.cache",
        software_id="python-pip",
        software_name="Python / pip",
        title="pip 下载缓存",
        resource_type="软件包下载缓存",
        purpose="缓存已下载的 wheel/sdist，加速后续依赖安装",
        regenerability="可重新下载（受软件源可用性影响）",
        cleanup_impact="后续安装可能需要重新下载；不影响已安装的包",
        recommended_action="python -m pip cache purge",
        risk="R1",
        auto_clean=False,
        confidence="high",
        patterns=["%LOCALAPPDATA%\\pip\\cache"],
        cleanup_method="quarantine",
        native_command=["{python}", "-m", "pip", "cache", "purge"],
        verify="再次运行 pip install 时能自动重建缓存",
        references=[],
        notes="",
    )
    base.update(overrides)
    return Rule(**base)


def make_claim(**overrides: Any) -> Claim:
    base: dict[str, Any] = dict(
        rule_id="pip.cache",
        title="pip 下载缓存",
        software_id="python-pip",
        software_name="Python / pip",
        resource_type="软件包下载缓存",
        root_rel_path="Users/alice/AppData/Local/pip/cache",
        bytes=1_500_000,
        file_count=12,
        risk="R1",
        confidence="high",
    )
    base.update(overrides)
    return Claim(**base)


def make_candidate(cid: str, risk: str, size: int, **overrides: Any) -> Candidate:
    base: dict[str, Any] = dict(
        id=cid,
        kind="rule",
        title=f"item {cid}",
        detail="detail",
        bytes=size,
        risk=risk,
        paths=[f"C:\\fake\\{cid}"],
        file_count=1,
        method="quarantine",
        native_command=None,
        reversible=True,
        auto_cleanable=False,
        explanation="",
        meta={},
    )
    base.update(overrides)
    return Candidate(**base)


def sample_candidates() -> list[Candidate]:
    """Unsorted mix across risks; totals: R0=700, R1=1500, R2=800, R3=2500."""
    return [
        make_candidate("r0b", "R0", 300),
        make_candidate("r1b", "R1", 1000),
        make_candidate("r3b", "R3", 500),
        make_candidate("r2a", "R2", 800),
        make_candidate("r0a", "R0", 400),
        make_candidate("r4", "R4", 9999),
        make_candidate("r3a", "R3", 2000),
        make_candidate("r1a", "R1", 500),
        make_candidate("r5", "R5", 9999),
        make_candidate("zero", "R0", 0),
        make_candidate("neg", "R0", -10),
        make_candidate("weird", "R9", 123456),
    ]


def _install_fake_native(monkeypatch: pytest.MonkeyPatch, adapter) -> None:
    """Put a fake ``disklens.execute.native`` module in sys.modules."""
    fake = types.ModuleType("disklens.execute.native")
    fake.adapter_available = adapter  # type: ignore[attr-defined]
    try:
        import disklens.execute  # noqa: F401
    except Exception:
        pkg = types.ModuleType("disklens.execute")
        pkg.__path__ = []  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "disklens.execute", pkg)
    monkeypatch.setitem(sys.modules, "disklens.execute.native", fake)


def _dup_run(groups: list[DuplicateGroup], run_id: str = "run1") -> DupRun:
    return DupRun(
        run_id=run_id,
        scope=["C:\\"],
        groups=groups,
        created_at="2026-01-01T00:00:00+08:00",
    )


def _seed_stat_entries(store: Store, root: str = "C:\\") -> int:
    """Snapshot with two >1GB files, one small file and one zero-charge hardlink."""
    sid = store.create_snapshot("C:", root, "native")
    mtime_ns = 1_700_000_000_000_000_000
    rows = [
        (sid, None, "", "C:\\", 1, 0, 7_000_001_000, None, None, 1, None),
        (sid, 1, "Games", "Games", 1, 0, 5_000_000_000, None, None, 1, None),
        (sid, 2, "Games/big.iso", "big.iso", 0, 5_000_000_000, 5_000_000_000, mtime_ns, "dev:1", 1, None),
        (sid, 1, "Videos", "Videos", 1, 0, 2_000_000_000, None, None, 1, None),
        (sid, 4, "Videos/movie.mkv", "movie.mkv", 0, 2_000_000_000, 2_000_000_000, mtime_ns + 1, "dev:2", 1, None),
        (sid, 1, "notes.txt", "notes.txt", 0, 1000, 1000, mtime_ns + 2, "dev:3", 1, None),
        (sid, 1, "Games/old.bin", "old.bin", 0, 0, 0, None, "dev:4", 2, None),
    ]
    store.insert_entries(rows)
    return sid


# --------------------------------------------------------------------------- risk.py
def test_risk_info_has_all_levels_with_contract_labels_and_weights():
    assert set(RISK_INFO) == {"R0", "R1", "R2", "R3", "R4", "R5"}
    expected_weights = {"R0": 0, "R1": 1, "R2": 2, "R3": 5, "R4": 50, "R5": 99}
    for risk, weight in expected_weights.items():
        assert RISK_INFO[risk]["label"] == RISK_LABELS[risk]
        assert RISK_INFO[risk]["default"] == RISK_DEFAULT_ACTION[risk]
        assert RISK_INFO[risk]["weight"] == weight
    assert RISK_INFO["R0"]["label"] == "明确可再生的临时资源"
    assert RISK_INFO["R0"]["default"] == "允许配置自动清理"


def test_is_cleanable_only_r0_to_r3():
    for risk in ("R0", "R1", "R2", "R3"):
        assert is_cleanable(risk) is True
    for risk in ("R4", "R5", "R9", "", "r0"):
        assert is_cleanable(risk) is False


# --------------------------------------------------------------------------- candidates_from_claims
def test_candidates_from_claims_builds_rule_candidate(store):
    sid = store.create_snapshot("C:", "C:\\", "native")
    rule = make_rule()
    claim = make_claim()
    out = candidates_from_claims(store, sid, [claim], {rule.id: rule})
    assert len(out) == 1
    c = out[0]
    assert c.id == "rule:pip.cache:Users/alice/AppData/Local/pip/cache"
    assert c.kind == "rule"
    assert c.title == rule.title
    assert c.detail == rule.resource_type
    assert c.bytes == claim.bytes
    assert c.risk == rule.risk
    expected_abs = os.path.join("C:\\", claim.root_rel_path.replace("/", os.sep))
    assert c.paths == [expected_abs]
    assert c.file_count == claim.file_count
    assert c.software_id == claim.software_id
    assert c.software_name == claim.software_name
    assert c.resource_type == claim.resource_type
    assert c.rule_id == rule.id
    assert c.method == "quarantine"
    assert c.native_command is None
    assert c.reversible is True
    assert c.auto_cleanable is False
    assert c.meta == {
        "root_rel_path": claim.root_rel_path,
        "verify": rule.verify,
        "rule_cleanup_method": "quarantine",
    }


def test_rule_explanation_is_rich_chinese_multiline(store):
    sid = store.create_snapshot("C:", "C:\\")
    rule = make_rule(risk="R1")
    claim = make_claim(confidence="medium")
    c = candidates_from_claims(store, sid, [claim], {rule.id: rule})[0]
    exp = c.explanation
    assert exp.count("\n") >= 8
    for token in (
        "所属软件：Python / pip",
        "资源类型：软件包下载缓存",
        f"用途：{rule.purpose}",
        f"可再生产性：{rule.regenerability}",
        f"清理影响：{rule.cleanup_impact}",
        f"推荐方式：{rule.recommended_action}",
        "风险等级：R1",
        RISK_LABELS["R1"],
        RISK_DEFAULT_ACTION["R1"],
        "恢复方式：",
        "移入隔离区，可恢复",
        "规则依据：pip.cache",
        "置信度 medium",
    ):
        assert token in exp, token


@pytest.mark.parametrize(
    ("risk", "auto_clean", "expected"),
    [
        ("R0", True, True),
        ("R0", False, False),
        ("R1", True, False),
        ("R2", True, False),
        ("R3", True, False),
    ],
)
def test_auto_cleanable_only_for_r0_with_rule_auto_clean(store, risk, auto_clean, expected):
    sid = store.create_snapshot("C:", "C:\\")
    rule = make_rule(id="r", risk=risk, auto_clean=auto_clean)
    claim = make_claim(rule_id="r", risk=risk, root_rel_path="Temp/r")
    out = candidates_from_claims(store, sid, [claim], {"r": rule})
    assert len(out) == 1
    assert out[0].auto_cleanable is expected


def test_candidates_from_claims_skips_informational_protected_zero_and_unknown(store):
    sid = store.create_snapshot("C:", "C:\\")
    rules = {
        "info": make_rule(id="info", risk="R0", cleanup_method="informational"),
        "r4": make_rule(id="r4", risk="R4", cleanup_method="quarantine"),
        "r5": make_rule(id="r5", risk="R5", cleanup_method="native_cli"),
        "ok": make_rule(id="ok", risk="R0", cleanup_method="quarantine"),
    }
    claims = [
        make_claim(rule_id="info", root_rel_path="WeChat", risk="R0", bytes=999),
        make_claim(rule_id="r4", root_rel_path="Documents", risk="R4", bytes=999),
        make_claim(rule_id="r5", root_rel_path="Windows", risk="R5", bytes=999),
        make_claim(rule_id="missing", root_rel_path="ghost", risk="R1", bytes=999),
        make_claim(rule_id="ok", root_rel_path="zero", risk="R0", bytes=0),
        make_claim(rule_id="ok", root_rel_path="neg", risk="R0", bytes=-5),
        make_claim(rule_id="ok", root_rel_path="keep", risk="R0", bytes=42),
    ]
    out = candidates_from_claims(store, sid, claims, rules)
    assert [c.id for c in out] == ["rule:ok:keep"]
    assert out[0].bytes == 42
    assert out[0].risk == "R0"


def test_candidates_from_claims_dedupes_identical_ids(store):
    sid = store.create_snapshot("C:", "C:\\")
    rule = make_rule()
    claims = [
        make_claim(root_rel_path="Temp/a"),
        make_claim(root_rel_path="Temp/a"),
        make_claim(root_rel_path="Temp/b"),
    ]
    out = candidates_from_claims(store, sid, claims, {rule.id: rule})
    assert [c.id for c in out] == ["rule:pip.cache:Temp/a", "rule:pip.cache:Temp/b"]


def test_candidates_from_claims_missing_snapshot_raises(store):
    with pytest.raises(ValueError):
        candidates_from_claims(store, 12345, [make_claim()], {"pip.cache": make_rule()})


def test_candidates_from_claims_empty_list_returns_empty(store):
    sid = store.create_snapshot("C:", "C:\\")
    assert candidates_from_claims(store, sid, [], {}) == []


# --------------------------------------------------------------------------- native_cli resolution
def test_native_cli_used_when_adapter_available(store, monkeypatch):
    sid = store.create_snapshot("C:", "C:\\")
    rule = make_rule(
        id="pip.cache",
        cleanup_method="native_cli",
        native_command=["{python}", "-m", "pip", "cache", "purge"],
    )
    seen: list[str] = []

    def adapter(r: Rule) -> bool:
        seen.append(r.id)
        return r.id == "pip.cache"

    _install_fake_native(monkeypatch, adapter)
    claim = make_claim(rule_id="pip.cache")
    c = candidates_from_claims(store, sid, [claim], {rule.id: rule})[0]
    assert seen == ["pip.cache"]
    assert c.method == "native_cli"
    assert c.native_command == ["{python}", "-m", "pip", "cache", "purge"]
    assert c.native_command is not rule.native_command  # copied, not shared
    assert c.reversible is True
    assert c.auto_cleanable is False
    assert c.meta["rule_cleanup_method"] == "native_cli"
    assert "不可直接恢复但可再生" in c.explanation
    assert "移入隔离区，可恢复" not in c.explanation


def test_native_cli_unavailable_adapter_falls_back_to_quarantine(store, monkeypatch):
    sid = store.create_snapshot("C:", "C:\\")
    rule = make_rule(id="uv.cache", cleanup_method="native_cli", native_command=["uv", "cache", "clean"])
    _install_fake_native(monkeypatch, lambda r: False)
    c = candidates_from_claims(
        store, sid, [make_claim(rule_id="uv.cache")], {"uv.cache": rule}
    )[0]
    assert c.method == "quarantine"
    assert c.native_command is None
    assert c.reversible is True
    assert c.meta["rule_cleanup_method"] == "native_cli"
    assert "移入隔离区，可恢复" in c.explanation


def test_native_cli_adapter_exception_falls_back_to_quarantine(store, monkeypatch):
    sid = store.create_snapshot("C:", "C:\\")
    rule = make_rule(id="npm.cache", cleanup_method="native_cli", native_command=["npm", "cache", "clean", "--force"])

    def boom(r: Rule) -> bool:
        raise RuntimeError("adapter exploded")

    _install_fake_native(monkeypatch, boom)
    c = candidates_from_claims(
        store, sid, [make_claim(rule_id="npm.cache")], {"npm.cache": rule}
    )[0]
    assert c.method == "quarantine"
    assert c.native_command is None
    assert "移入隔离区，可恢复" in c.explanation


def test_native_cli_import_failure_falls_back_without_crashing(store, monkeypatch):
    sid = store.create_snapshot("C:", "C:\\")
    rule = make_rule(id="npm.cache", cleanup_method="native_cli", native_command=["npm", "cache", "clean", "--force"])
    # ``None`` in sys.modules makes the import raise ModuleNotFoundError.
    monkeypatch.setitem(sys.modules, "disklens.execute.native", None)
    c = candidates_from_claims(
        store, sid, [make_claim(rule_id="npm.cache")], {"npm.cache": rule}
    )[0]
    assert c.method == "quarantine"
    assert c.native_command is None
    assert c.meta["rule_cleanup_method"] == "native_cli"
    assert "移入隔离区，可恢复" in c.explanation


def test_quarantine_rule_never_calls_native_adapter(store, monkeypatch):
    sid = store.create_snapshot("C:", "C:\\")
    rule = make_rule(id="trash.rule", cleanup_method="trash")

    def must_not_be_called(r: Rule) -> bool:
        raise AssertionError("adapter_available must not be called for non-native rules")

    _install_fake_native(monkeypatch, must_not_be_called)
    c = candidates_from_claims(
        store, sid, [make_claim(rule_id="trash.rule")], {"trash.rule": rule}
    )[0]
    assert c.method == "quarantine"
    assert c.native_command is None
    assert c.meta["rule_cleanup_method"] == "trash"


# --------------------------------------------------------------------------- duplicates
def test_dup_candidate_keeps_oldest_and_removes_the_rest():
    files = [
        DuplicateFile(path="C:\\data\\z_old.bin", size=1000, mtime_ns=100),
        DuplicateFile(path="C:\\data\\a_new.bin", size=1000, mtime_ns=200),
        DuplicateFile(path="C:\\data\\b_new.bin", size=1000, mtime_ns=200),
    ]
    group = DuplicateGroup(digest="abc123", size_bytes=1000, files=files, reclaimable_bytes=2000)
    out = candidates_from_dup_run(_dup_run([group]))
    assert len(out) == 1
    c = out[0]
    assert c.id == "dup:run1:abc123:0"
    assert c.kind == "duplicate"
    assert c.title == "重复文件 ×3（每份 1000 字节）"
    assert c.detail == "保留 C:\\data\\z_old.bin"
    assert c.bytes == 2000
    assert c.risk == "R2"
    assert c.paths == ["C:\\data\\a_new.bin", "C:\\data\\b_new.bin"]
    assert "C:\\data\\z_old.bin" not in c.paths
    assert c.file_count == 2
    assert c.method == "quarantine"
    assert c.native_command is None
    assert c.reversible is True
    assert c.auto_cleanable is False
    assert c.meta == {
        "run_id": "run1",
        "digest": "abc123",
        "size_bytes": 1000,
        "keep": "C:\\data\\z_old.bin",
        "group_size": 3,
    }
    assert c.explanation.count("\n") >= 3
    for token in (
        "内容相同的 3 份独立副本",
        "建议保留：C:\\data\\z_old.bin",
        "移除其余 2 份可释放 2000 字节",
        "移入隔离区，可恢复",
    ):
        assert token in c.explanation, token


def test_dup_keeper_tie_breaks_shorter_path_then_lexicographic():
    # Same mtime: shorter path wins even though it sorts after the long one.
    shorter = [
        DuplicateFile("C:\\data\\aaa_long_name.bin", 10, 500),
        DuplicateFile("C:\\data\\zz.bin", 10, 500),
    ]
    out = candidates_from_dup_run(
        _dup_run([DuplicateGroup("short", 10, shorter, 10)])
    )
    assert out[0].meta["keep"] == "C:\\data\\zz.bin"
    assert out[0].paths == ["C:\\data\\aaa_long_name.bin"]

    # Same mtime and same path length: lexicographically smaller path wins.
    same_len = [
        DuplicateFile("C:\\data\\bb.bin", 10, 500),
        DuplicateFile("C:\\data\\aa.bin", 10, 500),
    ]
    out = candidates_from_dup_run(
        _dup_run([DuplicateGroup("lex", 10, same_len, 10)])
    )
    assert out[0].meta["keep"] == "C:\\data\\aa.bin"
    assert out[0].paths == ["C:\\data\\bb.bin"]


def test_dup_keeper_treats_missing_mtime_as_oldest():
    files = [
        DuplicateFile("C:\\x\\new.bin", 10, 999),
        DuplicateFile("C:\\x\\unknown.bin", 10, None),
    ]
    out = candidates_from_dup_run(_dup_run([DuplicateGroup("none", 10, files, 10)]))
    assert out[0].meta["keep"] == "C:\\x\\unknown.bin"
    assert out[0].paths == ["C:\\x\\new.bin"]


def test_dup_candidate_skips_singletons_zero_reclaimable_and_empty_groups():
    groups = [
        # Only one path: nothing to remove.
        DuplicateGroup("single", 10, [DuplicateFile("C:\\x\\a", 10, 1)], 10),
        # Same path listed twice: no distinct removal path.
        DuplicateGroup(
            "twice", 10,
            [DuplicateFile("C:\\x\\dup", 10, 1), DuplicateFile("C:\\x\\dup", 10, 2)],
            10,
        ),
        # Hardlink-only group: reclaimable is 0.
        DuplicateGroup(
            "hard", 10,
            [DuplicateFile("C:\\x\\b", 10, 1), DuplicateFile("C:\\x\\c", 10, 2)],
            0,
        ),
        # Empty file list.
        DuplicateGroup("empty", 10, [], 10),
        # First real candidate sits at index 4 in the original group list.
        DuplicateGroup(
            "ok", 10,
            [DuplicateFile("C:\\x\\d", 10, 1), DuplicateFile("C:\\x\\e", 10, 2)],
            10,
        ),
    ]
    out = candidates_from_dup_run(_dup_run(groups))
    assert [c.id for c in out] == ["dup:run1:ok:4"]
    assert out[0].paths == ["C:\\x\\e"]
    assert out[0].file_count == 1


def test_dup_candidate_uses_group_reclaimable_for_bytes():
    # 3 copies of 100 bytes but hardlink dedup means only 100 reclaimable.
    files = [
        DuplicateFile("C:\\x\\a.bin", 100, 1),
        DuplicateFile("C:\\x\\b.bin", 100, 2),
        DuplicateFile("C:\\x\\c.bin", 100, 3),
    ]
    group = DuplicateGroup("hard3", 100, files, 100)
    out = candidates_from_dup_run(_dup_run([group]))
    assert len(out) == 1
    assert out[0].bytes == 100
    assert out[0].file_count == 2
    assert "可释放 100 字节" in out[0].explanation


# --------------------------------------------------------------------------- stat_candidates
def test_stat_candidates_lists_large_files_desc_and_fields(store):
    sid = _seed_stat_entries(store)
    out = stat_candidates(store, sid)  # default min_bytes=1 GB, limit=30
    assert [c.id for c in out] == ["stat:Games/big.iso", "stat:Videos/movie.mkv"]
    c = out[0]
    assert c.kind == "stat"
    assert c.title == "超大文件（需审核）：big.iso"
    assert c.detail == "Games/big.iso"
    assert c.bytes == 5_000_000_000
    assert c.risk == "R3"
    assert c.paths == [os.path.join("C:\\", "Games/big.iso".replace("/", os.sep))]
    assert c.file_count == 1
    assert c.method == "quarantine"
    assert c.native_command is None
    assert c.reversible is True
    assert c.auto_cleanable is False
    assert c.rule_id is None
    assert c.meta == {
        "rel_path": "Games/big.iso",
        "mtime_ns": 1_700_000_000_000_000_000,
        "requires_review": True,
    }
    exp = c.explanation
    for token in (
        "统计候选",
        "不是清理建议",
        "5000000000 字节",
        "修改时间：",
        "人工审核",
        "移入隔离区",
        "可恢复",
    ):
        assert token in exp, token
    assert "未知" not in exp
    assert out[1].bytes == 2_000_000_000


def test_stat_candidates_limit_and_min_bytes(store):
    sid = _seed_stat_entries(store)
    assert [c.id for c in stat_candidates(store, sid, min_bytes=1_000_000_000, limit=1)] == [
        "stat:Games/big.iso"
    ]
    assert [c.id for c in stat_candidates(store, sid, min_bytes=2_000_000_001, limit=30)] == [
        "stat:Games/big.iso"
    ]
    assert stat_candidates(store, sid, min_bytes=10_000_000_000, limit=30) == []
    # LIMIT 0 and negative limits return nothing (SQLite would treat -1 as unlimited).
    assert stat_candidates(store, sid, limit=0) == []
    assert stat_candidates(store, sid, limit=-5) == []
    # Dirs with large charge_bytes are excluded; only files are considered.
    ids = [c.id for c in stat_candidates(store, sid, min_bytes=1, limit=30)]
    assert ids == ["stat:Games/big.iso", "stat:Videos/movie.mkv", "stat:notes.txt"]


def test_stat_candidates_handles_missing_mtime(store):
    sid = _seed_stat_entries(store)
    out = stat_candidates(store, sid, min_bytes=0, limit=30)
    zero = [c for c in out if c.id == "stat:Games/old.bin"]
    assert len(zero) == 1
    assert zero[0].bytes == 0
    assert zero[0].meta["mtime_ns"] is None
    assert "修改时间：未知" in zero[0].explanation


def test_stat_candidates_missing_snapshot_raises(store):
    with pytest.raises(ValueError):
        stat_candidates(store, 999)


# --------------------------------------------------------------------------- build_candidates
def test_build_candidates_missing_snapshot_raises_before_matching(store, monkeypatch):
    called: list[int] = []

    def fake_match(s, snapshot_id, rules):
        called.append(snapshot_id)
        return []

    monkeypatch.setattr(candidates_mod, "match_rules", fake_match)
    with pytest.raises(ValueError):
        build_candidates(store, 42, [])
    assert called == []


def test_build_candidates_filters_duplicates_inside_rule_trees(store, monkeypatch):
    sid = store.create_snapshot("C:", "C:\\")
    rules = [
        make_rule(id="pip.cache", risk="R1", title="pip 下载缓存"),
        make_rule(
            id="temp",
            risk="R0",
            auto_clean=True,
            software_id="windows",
            software_name="Windows",
            title="用户临时文件",
            resource_type="临时文件",
        ),
    ]
    claims = [
        make_claim(
            rule_id="pip.cache",
            root_rel_path="Users/alice/AppData/Local/pip/cache",
            bytes=1000,
            file_count=4,
            risk="R1",
        ),
        make_claim(
            rule_id="temp",
            root_rel_path="Users/alice/AppData/Local/Temp",
            bytes=300,
            file_count=2,
            risk="R0",
        ),
    ]
    calls: list[tuple[Any, int, list[str]]] = []

    def fake_match(store_arg, snapshot_id, rules_arg):
        calls.append((store_arg, snapshot_id, [r.id for r in rules_arg]))
        return claims

    monkeypatch.setattr(candidates_mod, "match_rules", fake_match)

    # All removal paths inside the pip rule tree (mixed case to prove normcase).
    inside = DuplicateGroup(
        digest="in",
        size_bytes=100,
        files=[
            DuplicateFile("c:\\users\\alice\\appdata\\local\\pip\\cache\\a.whl", 100, 1),
            DuplicateFile("C:\\Users\\Alice\\AppData\\Local\\pip\\cache\\b.whl", 100, 2),
        ],
        reclaimable_bytes=100,
    )
    # Keeper outside, one removal path inside -> dropped entirely (ANY rule).
    partial = DuplicateGroup(
        digest="part",
        size_bytes=100,
        files=[
            DuplicateFile("C:\\Data\\c.whl", 100, 1),
            DuplicateFile("C:\\Users\\alice\\AppData\\Local\\pip\\cache\\c.whl", 100, 2),
        ],
        reclaimable_bytes=100,
    )
    # Completely outside -> kept.
    outside = DuplicateGroup(
        digest="out",
        size_bytes=200,
        files=[
            DuplicateFile("C:\\Data\\Photos\\a.jpg", 200, 1),
            DuplicateFile("C:\\Data\\Photos\\b.jpg", 200, 2),
        ],
        reclaimable_bytes=200,
    )
    # Sibling directory sharing a string prefix (cache2 vs cache) -> NOT inside -> kept.
    sibling_prefix = DuplicateGroup(
        digest="sib",
        size_bytes=50,
        files=[
            DuplicateFile("C:\\Users\\alice\\AppData\\Local\\pip\\cache2\\a.bin", 50, 1),
            DuplicateFile("C:\\Users\\alice\\AppData\\Local\\pip\\cache2\\b.bin", 50, 2),
        ],
        reclaimable_bytes=50,
    )
    # Keeper inside the rule tree but the only removal path is outside -> kept
    # (the contract only checks removal paths).
    keeper_inside = DuplicateGroup(
        digest="kout",
        size_bytes=70,
        files=[
            DuplicateFile("C:\\Users\\alice\\AppData\\Local\\pip\\cache\\keeper.whl", 70, 1),
            DuplicateFile("C:\\Data\\other.whl", 70, 2),
        ],
        reclaimable_bytes=70,
    )
    run = DupRun(
        run_id="runX",
        scope=["C:\\"],
        groups=[inside, partial, outside, sibling_prefix, keeper_inside],
        created_at="2026-01-01T00:00:00+08:00",
    )
    out = build_candidates(store, sid, rules, dup_run=run)

    assert len(calls) == 1
    assert calls[0][0] is store
    assert calls[0][1] == sid
    assert calls[0][2] == ["pip.cache", "temp"]

    # rule candidates first, then kept duplicates; stable bytes-desc order:
    # 1000 (pip rule) > 300 (temp rule) > 200 (out) > 70 (kout) > 50 (sib).
    assert [c.id for c in out] == [
        "rule:pip.cache:Users/alice/AppData/Local/pip/cache",
        "rule:temp:Users/alice/AppData/Local/Temp",
        "dup:runX:out:2",
        "dup:runX:kout:4",
        "dup:runX:sib:3",
    ]
    assert [c.bytes for c in out] == [1000, 300, 200, 70, 50]

    kept_out = next(c for c in out if c.id == "dup:runX:out:2")
    assert "overlaps_rule" not in kept_out.meta
    kept_kout = next(c for c in out if c.id == "dup:runX:kout:4")
    assert kept_kout.meta["keep"] == "C:\\Users\\alice\\AppData\\Local\\pip\\cache\\keeper.whl"
    assert kept_kout.paths == ["C:\\Data\\other.whl"]
    kept_sib = next(c for c in out if c.id == "dup:runX:sib:3")
    assert kept_sib.paths == ["C:\\Users\\alice\\AppData\\Local\\pip\\cache2\\b.bin"]

    # Dropped duplicates leave an observable note on the covering rule candidate.
    pip_cand = next(c for c in out if c.id == "rule:pip.cache:Users/alice/AppData/Local/pip/cache")
    assert pip_cand.meta["root_rel_path"] == "Users/alice/AppData/Local/pip/cache"
    assert pip_cand.meta["verify"] == rules[0].verify
    notes = {n["candidate_id"]: n for n in pip_cand.meta["dropped_duplicate_overlaps"]}
    assert set(notes) == {"dup:runX:in:0", "dup:runX:part:1"}
    assert notes["dup:runX:in:0"]["overlaps_rule"] == pip_cand.id
    assert notes["dup:runX:in:0"]["overlap_paths"] == [
        "C:\\Users\\Alice\\AppData\\Local\\pip\\cache\\b.whl"
    ]
    assert notes["dup:runX:part:1"]["overlap_paths"] == [
        "C:\\Users\\alice\\AppData\\Local\\pip\\cache\\c.whl"
    ]
    assert "overlaps_rule" in notes["dup:runX:in:0"]["reason"] or "规则" in notes["dup:runX:in:0"]["reason"]

    temp_cand = next(c for c in out if c.id == "rule:temp:Users/alice/AppData/Local/Temp")
    assert "dropped_duplicate_overlaps" not in temp_cand.meta


def test_build_candidates_include_stat_and_stable_sort(store, monkeypatch):
    sid = _seed_stat_entries(store)
    rules = [make_rule(id="a", risk="R0"), make_rule(id="b", risk="R1")]
    claims = [
        make_claim(rule_id="a", root_rel_path="Temp/a", bytes=500, risk="R0"),
        make_claim(rule_id="b", root_rel_path="Temp/b", bytes=500, risk="R1"),
        make_claim(rule_id="a", root_rel_path="Temp/c", bytes=100, risk="R0"),
    ]
    monkeypatch.setattr(candidates_mod, "match_rules", lambda s, sid_arg, r: claims)

    without_stat = build_candidates(store, sid, rules)
    assert [c.id for c in without_stat] == [
        "rule:a:Temp/a",
        "rule:b:Temp/b",
        "rule:a:Temp/c",  # equal bytes keep construction order (stable sort)
    ]
    assert all(c.kind == "rule" for c in without_stat)

    with_stat = build_candidates(store, sid, rules, include_stat=True)
    assert [c.id for c in with_stat] == [
        "stat:Games/big.iso",
        "stat:Videos/movie.mkv",
        "rule:a:Temp/a",
        "rule:b:Temp/b",
        "rule:a:Temp/c",
    ]
    assert [c.bytes for c in with_stat] == sorted((c.bytes for c in with_stat), reverse=True)
    assert all(c.bytes > 0 for c in with_stat)
    stat = with_stat[0]
    assert stat.kind == "stat" and stat.risk == "R3"
    assert stat.meta["requires_review"] is True


def test_build_candidates_without_dups_or_stat_returns_only_rule_candidates(store, monkeypatch):
    sid = store.create_snapshot("C:", "C:\\")
    rules = [make_rule()]
    monkeypatch.setattr(
        candidates_mod, "match_rules", lambda s, sid_arg, r: [make_claim()]
    )
    out = build_candidates(store, sid, rules)
    assert [c.id for c in out] == ["rule:pip.cache:Users/alice/AppData/Local/pip/cache"]
    assert all(c.kind == "rule" for c in out)


# --------------------------------------------------------------------------- planner
def test_profiles_contract():
    assert list(PROFILES) == ["conservative", "balanced", "deep"]
    assert PROFILES["conservative"] == {
        "label": "保守方案",
        "allowed": {"R0"},
        "desc": "只清明确可再生的临时资源（R0）",
    }
    assert PROFILES["balanced"]["label"] == "均衡方案"
    assert PROFILES["balanced"]["allowed"] == {"R0", "R1", "R2"}
    assert PROFILES["balanced"]["desc"] == "在保守方案上增加需重新下载的缓存（R1）与重复副本（R2）"
    assert PROFILES["deep"]["label"] == "深度方案"
    assert PROFILES["deep"]["allowed"] == {"R0", "R1", "R2", "R3"}
    assert PROFILES["deep"]["desc"] == "再加入需要逐项审核的超大/闲置/疑似残留资源（R3）"


@pytest.mark.parametrize("target", [0, -1, -1000])
def test_make_plans_rejects_non_positive_target(target):
    with pytest.raises(ValueError):
        make_plans(sample_candidates(), target)


def test_make_plans_conservative_picks_only_r0_until_target():
    cands = sample_candidates()
    plans = make_plans(cands, 650)
    assert [p.profile for p in plans] == ["conservative", "balanced", "deep"]
    cons = plans[0]
    assert cons.id == "conservative-650"
    assert cons.label == "保守方案"
    assert cons.target_bytes == 650
    assert [i.id for i in cons.items] == ["r0a", "r0b"]  # weight 0, larger first
    assert cons.total_bytes == 700
    assert cons.feasible is True
    assert cons.notes == [
        "只清明确可再生的临时资源（R0）",
        "已选 2 项，可释放 700 字节（目标 650）",
    ]
    assert all(i.risk == "R0" for i in cons.items)
    assert not any("R1" in n or "R2" in n or "R3" in n for n in cons.notes)


def test_make_plans_balanced_adds_r1_and_r2_as_needed():
    plans = make_plans(sample_candidates(), 2600)
    cons, bal, deep = plans

    # Conservative cannot reach 2600 with R0 only (700 total): infeasible, all eligible.
    assert cons.feasible is False
    assert cons.total_bytes == 700
    assert [i.id for i in cons.items] == ["r0a", "r0b"]
    assert cons.notes == [
        "只清明确可再生的临时资源（R0）",
        "可选资源不足：该方案全部可选合计 700 字节，未达目标 2600 字节",
    ]

    # Balanced: R0 700 -> R1 1000 -> R1 500 -> R2 800 = 3000 >= 2600, stops before R3.
    assert bal.id == "balanced-2600"
    assert bal.label == "均衡方案"
    assert [i.id for i in bal.items] == ["r0a", "r0b", "r1b", "r1a", "r2a"]
    assert bal.total_bytes == 3000
    assert bal.feasible is True
    assert bal.notes == [
        PROFILES["balanced"]["desc"],
        "已选 5 项，可释放 3000 字节（目标 2600）",
        "R1 项清理后可能需要重新下载/生成",
        "R2 项请确认保留位置（保留副本见说明）",
    ]
    assert all(i.risk in {"R0", "R1", "R2"} for i in bal.items)

    # Deep reaches the target before any R3 item is needed, so no R3 is included/copied.
    assert [i.id for i in deep.items] == ["r0a", "r0b", "r1b", "r1a", "r2a"]
    assert deep.feasible is True
    assert [i.id for i in deep.items] == [i.id for i in bal.items]
    assert deep.notes == [
        PROFILES["deep"]["desc"],
        "已选 5 项，可释放 3000 字节（目标 2600）",
        "R1 项清理后可能需要重新下载/生成",
        "R2 项请确认保留位置（保留副本见说明）",
    ]


def test_make_plans_reaches_target_exactly_without_extra_items():
    plans = make_plans(sample_candidates(), 700)
    cons = plans[0]
    assert cons.feasible is True
    assert cons.total_bytes == 700
    assert [i.id for i in cons.items] == ["r0a", "r0b"]


def test_make_plans_deep_marks_r3_copies_requires_review_without_mutating_inputs():
    cands = sample_candidates()
    before = copy.deepcopy(cands)
    original_by_id = {c.id: c for c in cands}

    plans = make_plans(cands, 5000)
    cons, bal, deep = plans

    assert cons.feasible is False and cons.total_bytes == 700
    assert bal.feasible is False
    assert bal.total_bytes == 3000
    assert [i.id for i in bal.items] == ["r0a", "r0b", "r1b", "r1a", "r2a"]
    assert bal.notes == [
        PROFILES["balanced"]["desc"],
        "可选资源不足：该方案全部可选合计 3000 字节，未达目标 5000 字节",
        "R1 项清理后可能需要重新下载/生成",
        "R2 项请确认保留位置（保留副本见说明）",
    ]

    assert deep.id == "deep-5000"
    assert deep.label == "深度方案"
    assert deep.feasible is True
    assert [i.id for i in deep.items] == ["r0a", "r0b", "r1b", "r1a", "r2a", "r3a"]
    assert deep.total_bytes == 5000
    assert deep.notes == [
        "再加入需要逐项审核的超大/闲置/疑似残留资源（R3）",
        "已选 6 项，可释放 5000 字节（目标 5000）",
        "R1 项清理后可能需要重新下载/生成",
        "R2 项请确认保留位置（保留副本见说明）",
        "R3 项须逐项人工审核后才可执行",
    ]
    r3_items = [i for i in deep.items if i.risk == "R3"]
    assert [i.id for i in r3_items] == ["r3a"]
    r3_item = r3_items[0]
    assert r3_item.meta.get("requires_review") is True
    assert r3_item is not original_by_id["r3a"]
    assert r3_item.paths == original_by_id["r3a"].paths
    # Non-R3 items are not rewritten.
    assert all(i.meta == {} for i in deep.items if i.risk != "R3")
    # Original candidates (including R3 meta) are untouched.
    assert "requires_review" not in original_by_id["r3a"].meta
    assert "requires_review" not in original_by_id["r3b"].meta
    assert cands == before


def test_make_plans_infeasible_when_target_exceeds_total_everything():
    cands = sample_candidates()
    before = copy.deepcopy(cands)
    plans = make_plans(cands, 1_000_000_000)
    cons, bal, deep = plans

    assert all(p.feasible is False for p in plans)
    assert all(p.target_bytes == 1_000_000_000 for p in plans)
    assert all(p.id.endswith("-1000000000") for p in plans)

    assert cons.total_bytes == 700
    assert cons.notes == [
        PROFILES["conservative"]["desc"],
        "可选资源不足：该方案全部可选合计 700 字节，未达目标 1000000000 字节",
    ]

    assert bal.total_bytes == 3000
    assert [i.id for i in bal.items] == ["r0a", "r0b", "r1b", "r1a", "r2a"]
    assert bal.notes[1] == "可选资源不足：该方案全部可选合计 3000 字节，未达目标 1000000000 字节"

    assert deep.total_bytes == 5500
    assert [i.id for i in deep.items] == ["r0a", "r0b", "r1b", "r1a", "r2a", "r3a", "r3b"]
    assert deep.notes == [
        PROFILES["deep"]["desc"],
        "可选资源不足：该方案全部可选合计 5500 字节，未达目标 1000000000 字节",
        "R1 项清理后可能需要重新下载/生成",
        "R2 项请确认保留位置（保留副本见说明）",
        "R3 项须逐项人工审核后才可执行",
    ]
    # Both R3 items are copies flagged for review; the originals are not mutated.
    for item_id in ("r3a", "r3b"):
        item = next(i for i in deep.items if i.id == item_id)
        assert item.meta["requires_review"] is True
        assert item is not next(c for c in before if c.id == item_id)
    assert all("requires_review" not in c.meta for c in before if c.risk == "R3")
    assert cands == before

    # R4, R5, unknown risk and non-positive bytes are never included anywhere.
    forbidden = {"r4", "r5", "weird", "zero", "neg"}
    for plan in plans:
        assert forbidden.isdisjoint({i.id for i in plan.items})
        assert all(i.risk in {"R0", "R1", "R2", "R3"} for i in plan.items)
        assert all(i.bytes > 0 for i in plan.items)


def test_make_plans_no_cleanable_candidates_yields_empty_infeasible_plans():
    cands = [make_candidate("docs", "R4", 10_000), make_candidate("sys", "R5", 20_000)]
    plans = make_plans(cands, 100)
    for plan in plans:
        assert plan.items == []
        assert plan.total_bytes == 0
        assert plan.feasible is False
        assert plan.notes == [
            PROFILES[plan.profile]["desc"],
            "可选资源不足：该方案全部可选合计 0 字节，未达目标 100 字节",
        ]
    for plan in make_plans([], 100):
        assert plan.items == [] and plan.feasible is False


def test_make_plans_prefers_larger_items_within_same_risk_and_breaks_ties_by_id():
    larger_first = [
        make_candidate("a_small", "R0", 100),
        make_candidate("z_large", "R0", 250),
    ]
    plans = make_plans(larger_first, 200)
    assert [i.id for i in plans[0].items] == ["z_large"]

    tie = [
        make_candidate("b", "R0", 100),
        make_candidate("a", "R0", 100),
        make_candidate("c", "R0", 100),
    ]
    plans = make_plans(tie, 150)
    # All weights and sizes equal -> id ascending: a, b (then target met, c omitted).
    assert [i.id for i in plans[0].items] == ["a", "b"]
    assert plans[0].total_bytes == 200
