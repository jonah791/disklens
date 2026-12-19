"""Risk levels for DiskLens (contract: docs/architecture.md §4.7).

Risk tiers are the single vocabulary shared by candidates, plans and the UI:

* ``R0`` – clearly regenerable temporary resources (auto-clean may be configured)
* ``R1`` – re-download / regeneration cost exists
* ``R2`` – independent copies with identical content were found
* ``R3`` – idle, suspected leftover or unknown-dependency resource
* ``R4`` – user's important data (protected by default)
* ``R5`` – system critical resource (never cleaned by generic rules)

Only ``R0``–``R3`` are cleanable at all; ``R4``/``R5`` never become candidates.
"""
from __future__ import annotations

from disklens.core.models import RISK_DEFAULT_ACTION, RISK_LABELS

RISK_ORDER: tuple[str, ...] = ("R0", "R1", "R2", "R3", "R4", "R5")

# Greedy planning weight: lower risk first; larger numbers mean "only after everything safer".
_RISK_WEIGHTS: dict[str, int] = {
    "R0": 0,
    "R1": 1,
    "R2": 2,
    "R3": 5,
    "R4": 50,
    "R5": 99,
}

RISK_INFO: dict[str, dict] = {
    risk: {
        "label": RISK_LABELS[risk],
        "default": RISK_DEFAULT_ACTION[risk],
        "weight": _RISK_WEIGHTS[risk],
    }
    for risk in RISK_ORDER
}

CLEANABLE_RISKS: frozenset[str] = frozenset({"R0", "R1", "R2", "R3"})


def is_cleanable(risk: str) -> bool:
    """Return True only for risk levels a cleanup plan may ever include (R0–R3)."""
    return risk in CLEANABLE_RISKS
