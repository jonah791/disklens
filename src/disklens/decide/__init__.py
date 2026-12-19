"""Decision layer: risk model, candidate building and cleanup planning.

This package only *describes* what could be cleaned.  It never touches the
filesystem for writing; execution lives in ``disklens.execute``.
"""
from __future__ import annotations

from .candidates import (
    build_candidates,
    candidates_from_claims,
    candidates_from_dup_run,
    stat_candidates,
)
from .planner import PROFILES, make_plans
from .risk import RISK_INFO, is_cleanable

__all__ = [
    "PROFILES",
    "RISK_INFO",
    "build_candidates",
    "candidates_from_claims",
    "candidates_from_dup_run",
    "is_cleanable",
    "make_plans",
    "stat_candidates",
]
