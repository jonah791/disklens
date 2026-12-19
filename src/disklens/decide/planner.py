"""Cleanup plan composition (contract: docs/architecture.md §4.7).

Pure functions over ``Candidate`` objects: no I/O, no mutation of the input
candidates.  Three profiles of growing aggressiveness are produced for the
same target; greedy selection orders by risk weight first, then by size
(larger first), then by candidate id so results are deterministic.
"""
from __future__ import annotations

from dataclasses import replace

from disklens.core.models import Candidate, CleanupPlan

from .risk import RISK_INFO, is_cleanable

PROFILES: dict[str, dict] = {
    "conservative": {
        "label": "保守方案",
        "allowed": {"R0"},
        "desc": "只清明确可再生的临时资源（R0）",
    },
    "balanced": {
        "label": "均衡方案",
        "allowed": {"R0", "R1", "R2"},
        "desc": "在保守方案上增加需重新下载的缓存（R1）与重复副本（R2）",
    },
    "deep": {
        "label": "深度方案",
        "allowed": {"R0", "R1", "R2", "R3"},
        "desc": "再加入需要逐项审核的超大/闲置/疑似残留资源（R3）",
    },
}

PROFILE_ORDER: tuple[str, ...] = ("conservative", "balanced", "deep")


def make_plans(candidates: list[Candidate], target_bytes: int) -> list[CleanupPlan]:
    """Build the conservative / balanced / deep plans for ``target_bytes``.

    Raises ``ValueError`` when ``target_bytes <= 0``.  Candidates with an
    un-cleanable risk (R4/R5 or unknown), an unknown risk, or non-positive
    bytes are ignored.  When even taking every eligible candidate does not
    reach the target the plan is returned with ``feasible=False`` and all
    eligible items (``total_bytes`` is then the full eligible sum).

    ``deep`` R3 items are copies with ``meta["requires_review"] = True``;
    input candidates are never mutated.
    """
    if target_bytes <= 0:
        raise ValueError("target_bytes must be positive")

    plans: list[CleanupPlan] = []
    for profile in PROFILE_ORDER:
        spec = PROFILES[profile]
        allowed: set[str] = spec["allowed"]
        eligible = [
            cand
            for cand in candidates
            if is_cleanable(cand.risk) and cand.risk in allowed and cand.bytes > 0
        ]
        eligible.sort(key=lambda c: (RISK_INFO[c.risk]["weight"], -c.bytes, c.id))

        items: list[Candidate] = []
        total_bytes = 0
        for cand in eligible:
            if total_bytes >= target_bytes:
                break
            if profile == "deep" and cand.risk == "R3":
                # Copy rather than mutate: input candidates stay untouched.
                cand = replace(cand, meta={**cand.meta, "requires_review": True})
            items.append(cand)
            total_bytes += cand.bytes

        feasible = total_bytes >= target_bytes
        notes: list[str] = [spec["desc"]]
        if feasible:
            notes.append(f"已选 {len(items)} 项，可释放 {total_bytes} 字节（目标 {target_bytes}）")
        else:
            notes.append(
                f"可选资源不足：该方案全部可选合计 {total_bytes} 字节，未达目标 {target_bytes} 字节"
            )
        if any(item.risk == "R1" for item in items):
            notes.append("R1 项清理后可能需要重新下载/生成")
        if any(item.risk == "R2" for item in items):
            notes.append("R2 项请确认保留位置（保留副本见说明）")
        if any(item.risk == "R3" for item in items):
            notes.append("R3 项须逐项人工审核后才可执行")

        plans.append(
            CleanupPlan(
                id=f"{profile}-{target_bytes}",
                profile=profile,
                label=spec["label"],
                target_bytes=target_bytes,
                total_bytes=total_bytes,
                items=items,
                notes=notes,
                feasible=feasible,
            )
        )
    return plans
