"""Candidate builders for the decision layer (contract: docs/architecture.md §4.7).

Candidate kinds
---------------
* ``rule``      – one per knowledge-base claim (``R0``–``R3`` only; informational,
                  ``R4`` and ``R5`` claims never become candidates).
* ``duplicate`` – one per duplicate group with reclaimable bytes; one copy is kept
                  deterministically (oldest, then shorter path, then lexicographic),
                  the remaining copies are the removal paths.
* ``stat``      – statistical big-file candidates (``R3``, review required), only
                  included when explicitly requested.

Nothing here writes to the filesystem.  ``build_candidates`` delegates rule
matching to ``disklens.kb.matcher.match_rules`` (which persists the claims).
"""
from __future__ import annotations

import os
from datetime import datetime
from typing import Any

from disklens.core.models import Candidate, Claim, DupRun, Rule

from .risk import RISK_INFO

# ``disklens.kb.matcher`` is owned by another module of the project.  It is
# imported lazily-enough (module level, but tolerant of a missing sibling) so
# the decision layer stays importable/testable on its own.  If the import is
# unavailable, calling ``build_candidates`` without monkeypatching raises a
# clear RuntimeError.
_MATCHER_IMPORT_ERROR: Exception | None
try:  # pragma: no cover - the import path is trivial; behaviour is tested via monkeypatch
    from disklens.kb.matcher import match_rules
except Exception as exc:  # noqa: BLE001 - any import failure degrades to a clear error at call time
    _MATCHER_IMPORT_ERROR = exc

    def match_rules(store: Any, snapshot_id: int, rules: list[Rule]) -> list[Claim]:  # type: ignore[misc]
        raise RuntimeError(
            "disklens.kb.matcher is unavailable; cannot match rules"
        ) from _MATCHER_IMPORT_ERROR
else:
    _MATCHER_IMPORT_ERROR = None


# --------------------------------------------------------------------------- helpers
def _snapshot_root(store: Any, snapshot_id: int) -> str:
    snapshot = store.get_snapshot(snapshot_id)
    if snapshot is None:
        raise ValueError(f"snapshot not found: {snapshot_id}")
    return snapshot["root_path"]


def _abs_path(root: str, rel_path: str) -> str:
    """Absolute path per architecture §2.5: join(root, rel_path with native separators)."""
    return os.path.join(root, rel_path.replace("/", os.sep))


def _format_mtime_ns(mtime_ns: int | None) -> str:
    if mtime_ns is None:
        return "未知（快照未记录修改时间）"
    try:
        dt = datetime.fromtimestamp(mtime_ns / 1_000_000_000).astimezone()
    except (OverflowError, OSError, ValueError):
        return f"未知（时间戳不可读：mtime_ns={mtime_ns}）"
    return f"{dt.strftime('%Y-%m-%d %H:%M:%S')}（mtime_ns={mtime_ns}）"


def _resolve_rule_method(rule: Rule) -> tuple[str, list[str] | None]:
    """Return ``(method, native_command)`` for a rule candidate.

    Only ``cleanup_method == "native_cli"`` rules whose native adapter is really
    available leave the quarantine path.  Any import error, exception from the
    adapter, or a negative answer degrades safely to ``"quarantine"`` with no
    native command.
    """
    if rule.cleanup_method != "native_cli":
        return "quarantine", None
    try:
        from disklens.execute.native import adapter_available
    except Exception:  # noqa: BLE001 - ImportError or any adapter bootstrap failure
        return "quarantine", None
    try:
        available = bool(adapter_available(rule))
    except Exception:  # noqa: BLE001 - adapter probe failures must never break candidates
        return "quarantine", None
    if not available:
        return "quarantine", None
    native_command = list(rule.native_command) if rule.native_command else None
    return "native_cli", native_command


def _rule_explanation(rule: Rule, claim: Claim, method: str) -> str:
    info = RISK_INFO.get(rule.risk)
    label = info["label"] if info else "未知风险等级"
    default_action = info["default"] if info else "未知默认行为"
    if method == "native_cli":
        recovery = "由软件原生清理命令处理：不可直接恢复但可再生（见「可再生产性」）"
    else:
        recovery = "移入隔离区，可恢复（在操作记录中恢复原文件）"
    return (
        f"所属软件：{rule.software_name}\n"
        f"资源类型：{rule.resource_type}\n"
        f"用途：{rule.purpose}\n"
        f"可再生产性：{rule.regenerability}\n"
        f"清理影响：{rule.cleanup_impact}\n"
        f"推荐方式：{rule.recommended_action}\n"
        f"风险等级：{rule.risk}（{label}）——{default_action}\n"
        f"恢复方式：{recovery}\n"
        f"规则依据：{rule.id}（置信度 {claim.confidence}）"
    )


# --------------------------------------------------------------------------- rules
def candidates_from_claims(
    store: Any,
    snapshot_id: int,
    claims: list[Claim],
    rules_by_id: dict[str, Rule],
) -> list[Candidate]:
    """Turn rule claims into rule candidates (skips informational / R4 / R5 / empty)."""
    root = _snapshot_root(store, snapshot_id)
    out: list[Candidate] = []
    seen_ids: set[str] = set()
    for claim in claims:
        rule = rules_by_id.get(claim.rule_id)
        if rule is None:
            continue
        if rule.cleanup_method == "informational":
            continue
        if rule.risk in ("R4", "R5"):
            continue
        if claim.bytes <= 0:
            continue
        candidate_id = f"rule:{claim.rule_id}:{claim.root_rel_path}"
        if candidate_id in seen_ids:
            # The matcher already de-duplicates; guard against a duplicated claim
            # producing two candidates with the same id (UI/executor key on id).
            continue
        seen_ids.add(candidate_id)
        method, native_command = _resolve_rule_method(rule)
        out.append(
            Candidate(
                id=candidate_id,
                kind="rule",
                title=rule.title,
                detail=rule.resource_type,
                bytes=claim.bytes,
                risk=rule.risk,
                paths=[_abs_path(root, claim.root_rel_path)],
                file_count=claim.file_count,
                software_id=claim.software_id,
                software_name=claim.software_name,
                resource_type=claim.resource_type,
                rule_id=rule.id,
                method=method,
                native_command=native_command,
                reversible=True,
                auto_cleanable=(rule.risk == "R0" and bool(rule.auto_clean)),
                explanation=_rule_explanation(rule, claim, method),
                meta={
                    "root_rel_path": claim.root_rel_path,
                    "verify": rule.verify,
                    "rule_cleanup_method": rule.cleanup_method,
                },
            )
        )
    return out


# --------------------------------------------------------------------------- duplicates
def _dup_keeper(files: list[Any]) -> Any:
    """Deterministic keeper: oldest mtime, then shorter path, then lexicographic path."""
    return sorted(files, key=lambda f: (f.mtime_ns or 0, len(f.path), f.path))[0]


def candidates_from_dup_run(dup_run: DupRun) -> list[Candidate]:
    """One candidate per duplicate group: keep one copy, quarantine the others."""
    out: list[Candidate] = []
    for index, group in enumerate(dup_run.groups):
        files = list(group.files)
        if not files:
            continue
        keeper = _dup_keeper(files)
        remove = [f for f in files if f.path != keeper.path]
        if not remove or group.reclaimable_bytes <= 0:
            continue
        n = len(files)
        explanation = (
            f"内容相同的 {n} 份独立副本（每份 {group.size_bytes} 字节）。\n"
            f"建议保留：{keeper.path}\n"
            f"移除其余 {len(remove)} 份可释放 {group.reclaimable_bytes} 字节"
            "（硬链接共享同一物理数据时实际可释放量会更小，以可释放量为准）。\n"
            "清理后移入隔离区，可恢复；内容相同，保留任意一份即保留全部数据。"
        )
        out.append(
            Candidate(
                id=f"dup:{dup_run.run_id}:{group.digest}:{index}",
                kind="duplicate",
                title=f"重复文件 ×{n}（每份 {group.size_bytes} 字节）",
                detail=f"保留 {keeper.path}",
                bytes=group.reclaimable_bytes,
                risk="R2",
                paths=[f.path for f in remove],
                file_count=len(remove),
                method="quarantine",
                native_command=None,
                reversible=True,
                auto_cleanable=False,
                explanation=explanation,
                meta={
                    "run_id": dup_run.run_id,
                    "digest": group.digest,
                    "size_bytes": group.size_bytes,
                    "keep": keeper.path,
                    "group_size": n,
                },
            )
        )
    return out


# --------------------------------------------------------------------------- stat
def stat_candidates(
    store: Any,
    snapshot_id: int,
    min_bytes: int = 1_000_000_000,
    limit: int = 30,
) -> list[Candidate]:
    """Large-file statistical candidates (R3, review required), charge_bytes DESC."""
    root = _snapshot_root(store, snapshot_id)
    limit = int(limit)
    if limit <= 0:
        # SQLite treats a negative LIMIT as "no limit"; guard explicitly.
        return []
    rows = store.conn.execute(
        "SELECT rel_path, name, charge_bytes, mtime_ns FROM entries "
        "WHERE snapshot_id=? AND is_dir=0 AND charge_bytes >= ? "
        "ORDER BY charge_bytes DESC, rel_path ASC LIMIT ?",
        (snapshot_id, int(min_bytes), limit),
    ).fetchall()
    out: list[Candidate] = []
    for row in rows:
        data = dict(row)
        rel_path = data["rel_path"]
        charge_bytes = int(data["charge_bytes"] or 0)
        mtime_ns = data["mtime_ns"]
        explanation = (
            f"统计候选，不是清理建议：该文件在快照中计入 {charge_bytes} 字节，"
            "因占用较大被列出供审核，不代表它可以安全清理。\n"
            f"修改时间：{_format_mtime_ns(mtime_ns)}\n"
            "为什么大、是否还有用需要结合文件所属的软件或项目判断；"
            "请先人工审核文件用途与归属，确认可弃后再移入隔离区。移入隔离区后可恢复。"
        )
        out.append(
            Candidate(
                id=f"stat:{rel_path}",
                kind="stat",
                title=f"超大文件（需审核）：{data['name']}",
                detail=rel_path,
                bytes=charge_bytes,
                risk="R3",
                paths=[_abs_path(root, rel_path)],
                file_count=1,
                method="quarantine",
                native_command=None,
                reversible=True,
                auto_cleanable=False,
                explanation=explanation,
                meta={
                    "rel_path": rel_path,
                    "mtime_ns": mtime_ns,
                    "requires_review": True,
                },
            )
        )
    return out


# --------------------------------------------------------------------------- build
def _is_within(path: str, tree_root: str) -> bool:
    """Case-insensitive (normcase) containment check with path-boundary semantics."""
    p = os.path.normcase(os.path.abspath(path))
    r = os.path.normcase(os.path.abspath(tree_root))
    try:
        return os.path.commonpath([p, r]) == r
    except ValueError:
        # Different drives (Windows) or mixed absolute/relative paths.
        return False


def build_candidates(
    store: Any,
    snapshot_id: int,
    rules: list[Rule],
    dup_run: DupRun | None = None,
    include_stat: bool = False,
) -> list[Candidate]:
    """Build the full candidate list for a snapshot.

    * ``match_rules(store, snapshot_id, rules)`` is called first (it persists claims).
    * Rule candidates come from the claims.
    * Duplicate candidates whose *removal paths* overlap any rule candidate's
      path tree (case-insensitive) are dropped entirely: rule cleanup is the
      safer owner for files inside a software cache.  A note is kept in the
      covering rule candidate's ``meta["dropped_duplicate_overlaps"]`` and on
      the dropped candidate's meta (``overlaps_rule`` / ``overlap_paths``).
    * ``include_stat`` adds ``stat_candidates``.
    * Result is sorted by bytes descending (stable).
    """
    if store.get_snapshot(snapshot_id) is None:
        raise ValueError(f"snapshot not found: {snapshot_id}")

    claims = match_rules(store, snapshot_id, rules)
    rules_by_id = {rule.id: rule for rule in rules}
    rule_candidates = candidates_from_claims(store, snapshot_id, claims, rules_by_id)
    candidates: list[Candidate] = list(rule_candidates)

    if dup_run is not None:
        for dup in candidates_from_dup_run(dup_run):
            overlap_paths: set[str] = set()
            covering_ids: list[str] = []
            for rule_candidate in rule_candidates:
                for tree_root in rule_candidate.paths:
                    for remove_path in dup.paths:
                        if _is_within(remove_path, tree_root):
                            overlap_paths.add(remove_path)
                            if rule_candidate.id not in covering_ids:
                                covering_ids.append(rule_candidate.id)
            if not overlap_paths:
                candidates.append(dup)
                continue
            # Drop the duplicate candidate: at least one removal path lives inside
            # a rule candidate's tree, so the rule owns that cleanup.
            dup.meta["overlaps_rule"] = covering_ids[0]
            dup.meta["overlaps_rule_candidates"] = list(covering_ids)
            dup.meta["overlap_paths"] = sorted(overlap_paths)
            note = {
                "candidate_id": dup.id,
                "digest": dup.meta.get("digest"),
                "overlaps_rule": covering_ids[0],
                "overlap_paths": sorted(overlap_paths),
                "reason": "按规则清理更安全：重复副本位于规则子树内，交由规则候选处理",
            }
            for rule_candidate in rule_candidates:
                if rule_candidate.id in covering_ids:
                    rule_candidate.meta.setdefault("dropped_duplicate_overlaps", []).append(dict(note))

    if include_stat:
        candidates.extend(stat_candidates(store, snapshot_id))

    # Stable sort: equal byte sizes keep rule -> duplicate -> stat construction order.
    return sorted(candidates, key=lambda c: -c.bytes)
