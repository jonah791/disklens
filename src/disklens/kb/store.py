"""User rule-pack store (contract: docs/architecture.md §4.6).

Layout under ``app_dir/kb``::

    user-rules/<rule-id>.json     active user rules (override built-ins by id)
    backups/<version-id>.json     full snapshots of user rules (pre-import)
    history.jsonl                 append-only action log

Every ``import_pack`` first writes a backup of the *current* user rules
(including an empty baseline, so rolling back to "no user rules" is always
possible) and only then mutates ``user-rules``.  Invalid packs are rejected
wholesale before any file is touched.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from ..core.models import Rule
from . import loader, schema

RULEPACK_SCHEMA = "disklens.rulepack/v1"

_VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._-]*$")


class RulePackError(ValueError):
    """Raised when a rule pack / backup is invalid; ``errors`` holds all errors."""

    def __init__(self, errors: list[str]):
        self.errors = list(errors)
        super().__init__("invalid rule pack: " + "; ".join(self.errors))


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2) + "\n"


def _atomic_write_text(path: Path, text: str) -> None:
    """Write UTF-8 text atomically (tmp file in the same directory + replace)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _extract_pack_rules(data: Any) -> list[Any]:
    """Accept a single rule dict, a list of rules, or ``{"rules": [...]}``."""
    if isinstance(data, dict):
        if "rules" in data:
            rules = data["rules"]
            if not isinstance(rules, list):
                raise RulePackError(["pack field 'rules' must be a list of rule objects"])
            return rules
        return [data]
    if isinstance(data, list):
        return data
    raise RulePackError(
        ["rule pack must be a rule object, a list of rules, or {\"rules\": [...]}"]
    )


def _validate_rule_list(raw_rules: list[Any]) -> tuple[list[Rule], list[str]]:
    """Validate every rule; duplicate ids are errors. Returns (rules, errors)."""
    rules: list[Rule] = []
    errors: list[str] = []
    seen: dict[str, int] = {}
    for i, raw in enumerate(raw_rules):
        label = f"rules[{i}]"
        rid = raw.get("id") if isinstance(raw, dict) else None
        if isinstance(rid, str) and rid:
            label += f" (id={rid})"
        if isinstance(rid, str) and rid:
            if rid in seen:
                errors.append(
                    f"{label}: duplicate rule id {rid!r} (already at rules[{seen[rid]}])"
                )
                continue
            seen[rid] = i
        errs = schema.validate_rule(raw)
        if errs:
            errors.extend(f"{label}: {e}" for e in errs)
            continue
        try:
            rules.append(schema.rule_from_dict(raw))
        except ValueError as exc:  # defensive; validate_rule already ran
            errors.append(f"{label}: {exc}")
    return rules, errors


class RuleStore:
    """Rule-pack manager rooted at an application data directory."""

    def __init__(self, app_dir: str | Path):
        self.app_dir = Path(app_dir)

    # ------------------------------------------------------------------ paths
    @property
    def user_rules_dir(self) -> Path:
        return self.app_dir / "kb" / "user-rules"

    @property
    def backups_dir(self) -> Path:
        return self.app_dir / "kb" / "backups"

    @property
    def history_file(self) -> Path:
        return self.app_dir / "kb" / "history.jsonl"

    # ------------------------------------------------------------------ helpers
    def _append_history(self, entry: dict) -> None:
        self.history_file.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        with self.history_file.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(line)

    def _next_version_id(self) -> str:
        base = datetime.now().strftime("%Y%m%d-%H%M%S")
        counter = 1
        while True:
            version_id = f"{base}-{counter:03d}"
            if not (self.backups_dir / f"{version_id}.json").exists():
                return version_id
            counter += 1

    def _read_current_user_raw(self) -> list[dict]:
        """Raw rule dicts currently in user-rules (for backup), in filename order."""
        directory = self.user_rules_dir
        if not directory.is_dir():
            return []
        raw_rules: list[dict] = []
        for file in sorted(directory.glob("*.json"), key=lambda p: (p.name.lower(), p.name)):
            try:
                data = json.loads(file.read_text(encoding="utf-8-sig"))
            except (OSError, json.JSONDecodeError) as exc:
                raise RulePackError(
                    [f"cannot back up existing user rule file {file.name}: {exc}"]
                ) from exc
            if not isinstance(data, dict):
                raise RulePackError(
                    [f"cannot back up existing user rule file {file.name}: not a JSON object"]
                )
            raw_rules.append(data)
        return raw_rules

    def _write_user_rules(self, rules: list[Rule], *, clear_all: bool) -> None:
        """Write ``rules`` into user-rules.

        ``clear_all=True`` removes every ``*.json`` first (rollback: exact
        restore); otherwise files whose id (content id or filename stem) is in
        ``rules`` are removed before writing (import: replace by id).
        """
        directory = self.user_rules_dir
        directory.mkdir(parents=True, exist_ok=True)
        ids = {r.id for r in rules}
        if clear_all:
            for file in sorted(directory.glob("*.json")):
                file.unlink()
        else:
            for file in sorted(directory.glob("*.json")):
                file_id = None
                try:
                    existing = json.loads(file.read_text(encoding="utf-8-sig"))
                    if isinstance(existing, dict):
                        file_id = existing.get("id")
                except (OSError, json.JSONDecodeError):
                    file_id = None
                if file.stem in ids or (isinstance(file_id, str) and file_id in ids):
                    file.unlink()
        for rule in rules:
            _atomic_write_text(
                directory / f"{rule.id}.json", _dumps(schema.rule_to_dict(rule))
            )

    # ------------------------------------------------------------------ import / export
    def import_pack(self, path: str | Path) -> dict:
        """Import a rule pack (single rule / list / ``{"rules": [...]}``).

        Validates the whole pack first; any error raises :class:`RulePackError`
        (a :class:`ValueError`) listing every problem and nothing is written.
        On success the current user rules are backed up (even when empty),
        rules with matching ids are replaced, and history is appended.

        Returns ``{"imported": n, "ids": [...], "version_id": backup_version_id}``.
        """
        file = Path(path)
        try:
            text = file.read_text(encoding="utf-8-sig")
        except OSError as exc:
            raise RulePackError([f"{file}: cannot read rule pack: {exc}"]) from exc
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise RulePackError([f"{file}: invalid JSON: {exc}"]) from exc

        try:
            raw_rules = _extract_pack_rules(data)
        except RulePackError:
            raise
        if not raw_rules:
            raise RulePackError(["rule pack contains no rules"])

        rules, errors = _validate_rule_list(raw_rules)
        if errors:
            raise RulePackError(errors)

        ids = [r.id for r in rules]

        # 1) Back up the current state (before touching anything).
        current_raw = self._read_current_user_raw()
        version_id = self._next_version_id()
        backup = {
            "version_id": version_id,
            "created_at": _now(),
            "rules": current_raw,
        }
        _atomic_write_text(self.backups_dir / f"{version_id}.json", _dumps(backup))

        # 2) Apply: replace files whose id is imported, then write new files.
        self._write_user_rules(rules, clear_all=False)

        # 3) History (lead shape + architecture's `detail`).
        self._append_history(
            {
                "time": _now(),
                "action": "import",
                "rules": ids,
                "version_id": version_id,
                "detail": f"imported {len(ids)} rule(s); backup {version_id}",
            }
        )
        return {"imported": len(ids), "ids": ids, "version_id": version_id}

    def export_pack(self) -> dict:
        """Export the active rule set (built-in + user overrides) as a pack dict."""
        rules = loader.load_active_rules(self.app_dir)
        return {
            "schema": RULEPACK_SCHEMA,
            "rules": [schema.rule_to_dict(r) for r in rules],
        }

    # ------------------------------------------------------------------ versions
    def list_versions(self) -> list[dict]:
        """List backups newest first: ``[{version_id, created_at, rule_count}]``.

        Raises :class:`ValueError` on a corrupt backup file (loud, never hidden).
        """
        directory = self.backups_dir
        if not directory.is_dir():
            return []
        versions: list[dict] = []
        for file in sorted(directory.glob("*.json"), key=lambda p: p.name.lower()):
            try:
                data = json.loads(file.read_text(encoding="utf-8-sig"))
            except (OSError, json.JSONDecodeError) as exc:
                raise ValueError(f"corrupt backup {file.name}: {exc}") from exc
            if not isinstance(data, dict) or not isinstance(data.get("rules"), list):
                raise ValueError(f"corrupt backup {file.name}: missing 'rules' list")
            version_id = data.get("version_id") or file.stem
            versions.append(
                {
                    "version_id": str(version_id),
                    "created_at": str(data.get("created_at") or ""),
                    "rule_count": len(data["rules"]),
                }
            )
        versions.sort(key=lambda v: v["version_id"], reverse=True)
        return versions

    def rollback(self, version_id: str) -> dict:
        """Restore user rules to exactly the state saved in backup ``version_id``.

        The backup is fully re-validated before anything is touched.  All
        ``*.json`` files in ``user-rules`` are removed and the backup's rules
        rewritten as ``<id>.json``.  Appends a ``rollback`` history line and
        returns ``{"restored": n, "version_id": version_id}``.
        """
        if (
            not isinstance(version_id, str)
            or not _VERSION_RE.fullmatch(version_id)
            or ".." in version_id
        ):
            raise ValueError(f"invalid version id: {version_id!r}")
        path = self.backups_dir / f"{version_id}.json"
        if not path.is_file():
            raise ValueError(f"unknown rule version: {version_id}")
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"corrupt backup {version_id}: {exc}") from exc
        raw_rules = data.get("rules") if isinstance(data, dict) else None
        if not isinstance(raw_rules, list):
            raise ValueError(f"corrupt backup {version_id}: missing 'rules' list")

        rules, errors = _validate_rule_list(raw_rules)
        if errors:
            raise RulePackError(errors)

        self._write_user_rules(rules, clear_all=True)
        restored_ids = [r.id for r in rules]
        self._append_history(
            {
                "time": _now(),
                "action": "rollback",
                "version_id": version_id,
                "rules": restored_ids,
                "restored": len(rules),
                "detail": f"restored {len(rules)} rule(s) from {version_id}",
            }
        )
        return {"restored": len(rules), "version_id": version_id}

    # ------------------------------------------------------------------ helpers
    def list_user_rules(self) -> list[Rule]:
        """Valid user rules currently on disk (invalid files are skipped)."""
        rules, _errors = loader.load_rules_dir(self.user_rules_dir)
        return rules
