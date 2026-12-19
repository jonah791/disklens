"""Shared data models for DiskLens (contract: docs/architecture.md §4.1)."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


RISK_LABELS: dict[str, str] = {
    "R0": "明确可再生的临时资源",
    "R1": "存在重新下载或生成成本",
    "R2": "已找到相同内容的独立副本",
    "R3": "闲置、疑似残留或依赖不明",
    "R4": "用户重要数据",
    "R5": "系统关键资源",
}

RISK_DEFAULT_ACTION: dict[str, str] = {
    "R0": "允许配置自动清理",
    "R1": "批量确认",
    "R2": "确认保留位置",
    "R3": "逐项审核",
    "R4": "默认保护",
    "R5": "禁止通用规则清理",
}


@dataclass
class Rule:
    """One declarative knowledge-base rule (schema: disklens.rule/v1)."""

    schema: str
    id: str
    software_id: str
    software_name: str
    title: str
    resource_type: str
    purpose: str
    regenerability: str
    cleanup_impact: str
    recommended_action: str
    risk: str
    auto_clean: bool
    confidence: str
    patterns: list[str]
    cleanup_method: str
    native_command: list[str] | None = None
    verify: str = ""
    references: list[str] = field(default_factory=list)
    notes: str = ""


@dataclass
class Claim:
    """A rule's claim over a snapshot subtree."""

    rule_id: str
    title: str
    software_id: str
    software_name: str
    resource_type: str
    root_rel_path: str
    bytes: int
    file_count: int
    risk: str
    confidence: str = "high"


@dataclass
class DuplicateFile:
    path: str
    size: int
    mtime_ns: int | None = None


@dataclass
class DuplicateGroup:
    digest: str
    size_bytes: int
    files: list[DuplicateFile]
    reclaimable_bytes: int
    id: int | None = None


@dataclass
class DupRun:
    run_id: str
    scope: list[str]
    groups: list[DuplicateGroup]
    created_at: str
    engine: str = "czkawka"
    total_reclaimable: int = 0

    def __post_init__(self) -> None:
        if not self.total_reclaimable:
            self.total_reclaimable = sum(g.reclaimable_bytes for g in self.groups)


@dataclass
class Candidate:
    """A cleanable (or reviewable) resource offered by the decision layer."""

    id: str
    kind: str  # rule | duplicate | stat
    title: str
    detail: str
    bytes: int
    risk: str
    paths: list[str]
    file_count: int = 0
    software_id: str | None = None
    software_name: str | None = None
    resource_type: str | None = None
    rule_id: str | None = None
    method: str = "quarantine"  # quarantine | trash | delete | native_cli
    native_command: list[str] | None = None
    reversible: bool = True
    auto_cleanable: bool = False
    explanation: str = ""
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class CleanupPlan:
    id: str
    profile: str  # conservative | balanced | deep
    label: str
    target_bytes: int
    total_bytes: int
    items: list[Candidate]
    notes: list[str] = field(default_factory=list)
    feasible: bool = True
