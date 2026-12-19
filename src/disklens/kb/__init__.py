"""Software resource knowledge base: schema, loader, matcher and user rule store.

Contract: docs/architecture.md §4.6.
"""
from __future__ import annotations

from .loader import (
    all_builtin_rules,
    builtin_rules_dir,
    load_active_rules,
    load_active_rules_with_errors,
    load_rules_dir,
    rules_by_id,
)
from .matcher import match_rules, software_summary
from .schema import (
    RULE_SCHEMA,
    rule_from_dict,
    rule_to_dict,
    validate_rule,
)
from .store import RulePackError, RuleStore

__all__ = [
    "RULE_SCHEMA",
    "RulePackError",
    "RuleStore",
    "all_builtin_rules",
    "builtin_rules_dir",
    "load_active_rules",
    "load_active_rules_with_errors",
    "load_rules_dir",
    "match_rules",
    "rule_from_dict",
    "rule_to_dict",
    "rules_by_id",
    "software_summary",
    "validate_rule",
]
