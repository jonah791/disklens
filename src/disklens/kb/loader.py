"""Rule loaders for the DiskLens knowledge base (contract: docs/architecture.md §4.6).

Built-in rules live in ``disklens/kb/rules/*.json`` (shipped with the
package).  User rules live in ``<app_dir>/kb/user-rules/*.json`` (or
``paths.user_rules_dir()`` when no ``app_dir`` is given).  A user rule with
the same ``id`` as a built-in rule overrides it; other user rules are
appended.
"""
from __future__ import annotations

import json
from pathlib import Path

from .. import paths as _paths
from ..core.models import Rule
from . import schema


def builtin_rules_dir() -> Path:
    """Directory that ships the built-in rule JSON files."""
    return Path(__file__).resolve().parent / "rules"


def user_rules_dir(app_dir: str | Path | None = None) -> Path:
    """User rule directory for ``app_dir`` (defaults to ``paths.user_rules_dir()``)."""
    if app_dir is not None:
        return Path(app_dir) / "kb" / "user-rules"
    return _paths.user_rules_dir()


def _load_rule_file(path: Path) -> tuple[Rule | None, list[str]]:
    """Parse + validate one rule file. Errors always mention the filename."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        return None, [f"{path.name}: cannot read file: {exc}"]
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        return None, [f"{path.name}: invalid JSON: {exc}"]
    errors = schema.validate_rule(raw)
    if errors:
        return None, [f"{path.name}: {err}" for err in errors]
    try:
        return schema.rule_from_dict(raw), []
    except ValueError as exc:  # defensive: validate_rule already passed
        return None, [f"{path.name}: {exc}"]


def load_rules_dir(path: str | Path) -> tuple[list[Rule], list[str]]:
    """Load every ``*.json`` rule file in ``path``.

    Returns ``(rules, errors)``.  A missing directory is not an error (it just
    yields no rules); an invalid file is skipped and reported in ``errors``
    with its filename.  Files are processed in case-insensitive filename
    order; a duplicate rule ``id`` inside the same directory is reported as an
    error and the first occurrence wins.
    """
    directory = Path(path)
    rules: list[Rule] = []
    errors: list[str] = []
    if not directory.exists():
        return rules, errors
    if not directory.is_dir():
        return rules, [f"{directory}: not a directory"]

    seen: dict[str, str] = {}
    files = sorted(directory.glob("*.json"), key=lambda p: (p.name.lower(), p.name))
    for file in files:
        rule, errs = _load_rule_file(file)
        errors.extend(errs)
        if rule is None:
            continue
        if rule.id in seen:
            errors.append(
                f"{file.name}: duplicate rule id {rule.id!r} (already defined in {seen[rule.id]})"
            )
            continue
        seen[rule.id] = file.name
        rules.append(rule)
    return rules, errors


def all_builtin_rules() -> list[Rule]:
    """Return the shipped built-in rules.

    Raises :class:`RuntimeError` when the shipped rule set is missing, empty
    or contains any invalid / duplicate rule (fail loud: a broken built-in
    set must never silently shrink the knowledge base).
    """
    directory = builtin_rules_dir()
    rules, errors = load_rules_dir(directory)
    if errors:
        raise RuntimeError("built-in rule set is invalid: " + "; ".join(errors))
    if not rules:
        raise RuntimeError(f"no built-in rules found in {directory}")
    return rules


def load_active_rules_with_errors(app_dir: str | Path | None = None) -> tuple[list[Rule], list[str]]:
    """Compose built-in + user rules (user overrides same id).

    Returns ``(rules, user_errors)``.  Invalid user rule files are skipped and
    reported in ``user_errors`` (each mentioning the filename); the valid
    rules are still returned.  Built-in rules are validated by
    :func:`all_builtin_rules` and therefore raise on corruption.
    """
    merged = list(all_builtin_rules())
    index = {rule.id: i for i, rule in enumerate(merged)}

    user_rules, errors = load_rules_dir(user_rules_dir(app_dir))
    for rule in user_rules:
        existing = index.get(rule.id)
        if existing is not None:
            merged[existing] = rule
        else:
            index[rule.id] = len(merged)
            merged.append(rule)
    return merged, errors


def load_active_rules(app_dir: str | Path | None = None) -> list[Rule]:
    """Active rule set: built-in rules with user rules overriding same id."""
    rules, _errors = load_active_rules_with_errors(app_dir)
    return rules


def rules_by_id(rules: list[Rule]) -> dict[str, Rule]:
    """Convenience index ``{rule.id: rule}``."""
    return {rule.id: rule for rule in rules}
