"""Rule schema for the DiskLens software resource knowledge base.

Contract: docs/architecture.md §4.6 (schema ``disklens.rule/v1``).

The module is deliberately dependency-free (stdlib only) so it can be used by
the loader, the rule-pack store, the CLI and tests alike.  Besides plain
shape validation it enforces a small set of *safety* invariants that keep a
malformed or malicious rule from producing a catastrophic cleanup candidate
(drive roots, Windows directory, Program Files roots, user profile roots,
R4/R5 rules that claim to be cleanable).

``validate_rule`` returns a list of human readable error strings; an empty
list means the rule dict is valid and can be turned into a :class:`Rule`.
"""
from __future__ import annotations

import ntpath
import os
import re
from typing import Any

from ..core.models import Rule

RULE_SCHEMA = "disklens.rule/v1"

RISKS: tuple[str, ...] = ("R0", "R1", "R2", "R3", "R4", "R5")
CLEANUP_METHODS: tuple[str, ...] = ("quarantine", "trash", "delete", "native_cli", "informational")
CONFIDENCES: tuple[str, ...] = ("high", "medium", "low")

#: Fields that must be present as non-empty strings.
REQUIRED_TEXT_FIELDS: tuple[str, ...] = (
    "schema",
    "id",
    "software_id",
    "software_name",
    "title",
    "resource_type",
    "purpose",
    "regenerability",
    "cleanup_impact",
    "recommended_action",
    "risk",
    "confidence",
    "cleanup_method",
)

ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]*$")

#: User shell folders whose *root* must never be a rule pattern (architecture
#: §4.6: 禁止把整盘、用户目录根（Documents/Desktop/Pictures/Downloads 根）、
#: Windows 根写成 pattern).  Sub-folders such as Documents\\WeChat Files are
#: allowed (and are only ever R4 informational in the built-in set).
_SHELL_FOLDERS: tuple[str, ...] = (
    "Documents",
    "Desktop",
    "Pictures",
    "Videos",
    "Music",
    "Downloads",
)

_DRIVE_ROOT_RE = re.compile(r"^[a-z]:$")
_UNC_ROOT_RE = re.compile(r"^\\\\[^\\]+\\[^\\]+$")


# --------------------------------------------------------------------------- helpers
def _expand_vars(text: str) -> str:
    """Expand ``%VAR%`` (and ``$VAR``) the way Windows would.

    On Windows ``os.path.expandvars`` is ``ntpath.expandvars`` and handles
    ``%VAR%``.  On other platforms (tests running on POSIX) ``os.path`` does
    not know ``%VAR%``, so use ``ntpath.expandvars`` explicitly to keep the
    validator's safety checks platform independent.
    """
    expanded = os.path.expandvars(text)
    if os.name != "nt":
        expanded = ntpath.expandvars(expanded)
    return expanded


def _norm_windows_path(path: str) -> str:
    """Lower-cased, backslash-normalised, ``normpath``-ed Windows path."""
    candidate = path.replace("/", "\\")
    if candidate.startswith("\\\\?\\"):
        candidate = candidate[4:]
    return ntpath.normpath(candidate).lower()


def _strip_trailing_glob_segments(norm: str) -> str:
    """Drop trailing ``\\*`` / ``\\*.*`` / ``\\**`` segments from a pattern."""
    current = norm
    while True:
        head, tail = ntpath.split(current)
        if tail in ("*", "*.*", "**") and head:
            current = head.rstrip("\\") or "\\"
        else:
            break
    return current


def _trim_root(norm: str) -> str:
    """Strip trailing separators but keep drive roots as ``c:``."""
    if norm in ("\\", ""):
        return norm
    if re.fullmatch(r"[a-z]:\\+", norm):
        return norm[:2]
    return norm.rstrip("\\")


def _env_path(name: str) -> str:
    value = os.environ.get(name)
    return value or ""


def _forbidden_roots() -> tuple[dict[str, str], set[str]]:
    """Return (exact_roots, windows_roots) computed from the live environment.

    ``exact_roots`` maps a normalised root path to a human readable label.
    ``windows_roots`` is the subset where *everything underneath* is refused.
    """
    roots: dict[str, str] = {}
    windows: set[str] = set()

    def add(value: str, label: str, *, windows_dir: bool = False) -> None:
        if not value:
            return
        norm = _trim_root(_norm_windows_path(_expand_vars(value)))
        if not norm:
            return
        roots.setdefault(norm, label)
        if windows_dir:
            windows.add(norm)

    for var in ("WINDIR", "SystemRoot"):
        if _env_path(var):
            add(_env_path(var), f"%{var}%", windows_dir=True)
    add("C:\\Windows", "Windows 目录", windows_dir=True)

    for var in (
        "USERPROFILE",
        "LOCALAPPDATA",
        "APPDATA",
        "ProgramFiles",
        "ProgramFiles(x86)",
        "ProgramW6432",
        "ProgramData",
        "OneDrive",
        "OneDriveConsumer",
        "OneDriveCommercial",
    ):
        value = _env_path(var)
        if value:
            add(value, f"%{var}%")

    add("C:\\Program Files", "Program Files")
    add("C:\\Program Files (x86)", "Program Files (x86)")

    profile = _env_path("USERPROFILE")
    if profile:
        profile_norm = _trim_root(_norm_windows_path(profile))
        # Parent of the user profile (e.g. C:\Users) and of LocalAppData (AppData).
        parent = ntpath.dirname(profile_norm)
        if parent:
            add(parent, "用户目录父目录")
        local = _env_path("LOCALAPPDATA")
        if local:
            appdata = ntpath.dirname(_trim_root(_norm_windows_path(local)))
            if appdata:
                add(appdata, "AppData 目录")
        for folder in _SHELL_FOLDERS:
            add(ntpath.join(profile_norm, folder.lower()), f"%USERPROFILE%\\{folder}")
        one_drives = {_env_path("OneDrive"), _env_path("OneDriveConsumer"), _env_path("OneDriveCommercial")}
        one_drives.add(ntpath.join(profile_norm, "onedrive"))
        for one in one_drives:
            if not one:
                continue
            one_norm = _trim_root(_norm_windows_path(one))
            for folder in ("Documents", "Desktop", "Pictures", "Downloads"):
                add(ntpath.join(one_norm, folder.lower()), f"OneDrive\\{folder}")
    add("C:\\Users", "用户目录父目录")
    return roots, windows


def pattern_errors(pattern: str) -> list[str]:
    """Return safety errors for one pattern template (empty list = fine)."""
    errors: list[str] = []
    if not isinstance(pattern, str) or not pattern.strip():
        return ["pattern must be a non-empty string"]

    expanded = _expand_vars(pattern)
    if not ntpath.isabs(expanded.replace("/", "\\")):
        errors.append(
            f"pattern {pattern!r} must be an absolute path after environment expansion "
            f"(got {expanded!r})"
        )
        return errors

    raw = expanded.replace("/", "\\")
    if raw.startswith("\\\\?\\") or raw.startswith("\\\\.\\"):
        errors.append(f"pattern {pattern!r} uses a device/namespace path; refused")
        return errors

    norm = _norm_windows_path(raw)
    stem = _trim_root(_strip_trailing_glob_segments(norm))

    # ---- drive / filesystem roots -----------------------------------------
    if _DRIVE_ROOT_RE.fullmatch(stem) or stem in ("\\", ""):
        errors.append(f"pattern {pattern!r} targets a drive root; refused")
        return errors
    if _UNC_ROOT_RE.fullmatch(stem):
        errors.append(f"pattern {pattern!r} targets a network share root; refused")
        return errors

    roots, windows_roots = _forbidden_roots()

    # ---- anything under the Windows directory ------------------------------
    for win in windows_roots:
        if norm == win or norm.startswith(win + "\\") or re.match(re.escape(win) + r"[\\*?]", norm):
            errors.append(f"pattern {pattern!r} is inside the Windows directory ({win}); refused")
            return errors

    # ---- exact roots (profile / LocalAppData / AppData / Program Files / shell folders)
    for root, label in roots.items():
        if _DRIVE_ROOT_RE.fullmatch(root):
            # e.g. %SystemDrive% expands to "C:" -> already caught above, but
            # a pattern like "%SystemDrive%\*" is caught by the stem check.
            if norm == root or stem == root:
                errors.append(f"pattern {pattern!r} targets a drive root; refused")
                return errors
            continue
        if stem == root or norm == root:
            errors.append(f"pattern {pattern!r} targets the root of {label} ({root}); refused")
            return errors
        # Directly attached wildcard: "C:\Program Files*", "%LOCALAPPDATA%*".
        if norm.startswith(root):
            rest = norm[len(root):]
            if rest and rest[0] in "*?":
                errors.append(f"pattern {pattern!r} globs the root of {label} ({root}); refused")
                return errors
    return errors


# --------------------------------------------------------------------------- validation
def validate_rule(raw: Any) -> list[str]:
    """Validate one rule dict against schema ``disklens.rule/v1`` + safety guards.

    Returns a list of error strings (empty list == valid).
    """
    if not isinstance(raw, dict):
        return ["rule must be a JSON object (dict)"]

    errors: list[str] = []

    # ---- required non-empty strings ---------------------------------------
    for field in REQUIRED_TEXT_FIELDS:
        if field not in raw:
            errors.append(f"missing required field: {field}")
            continue
        value = raw[field]
        if not isinstance(value, str) or not value.strip():
            errors.append(f"field '{field}' must be a non-empty string")
            continue
        if field == "schema" and value != RULE_SCHEMA:
            errors.append(f"schema must be {RULE_SCHEMA!r}, got {value!r}")
        elif field == "id" and not ID_RE.fullmatch(value):
            errors.append(
                f"id {value!r} does not match {ID_RE.pattern} "
                "(lowercase letters, digits, '_', '.', '-'; must start alphanumeric)"
            )
        elif field == "risk" and value not in RISKS:
            errors.append(f"risk must be one of {'/'.join(RISKS)}, got {value!r}")
        elif field == "confidence" and value not in CONFIDENCES:
            errors.append(f"confidence must be one of {'/'.join(CONFIDENCES)}, got {value!r}")
        elif field == "cleanup_method" and value not in CLEANUP_METHODS:
            errors.append(
                f"cleanup_method must be one of {'|'.join(CLEANUP_METHODS)}, got {value!r}"
            )

    # ---- auto_clean --------------------------------------------------------
    if "auto_clean" not in raw:
        errors.append("missing required field: auto_clean")
    elif not isinstance(raw["auto_clean"], bool):
        errors.append("field 'auto_clean' must be a boolean")

    # ---- patterns ----------------------------------------------------------
    patterns = raw.get("patterns")
    if "patterns" not in raw:
        errors.append("missing required field: patterns")
    elif not isinstance(patterns, list) or not patterns:
        errors.append("field 'patterns' must be a non-empty list of strings")
    else:
        for index, pattern in enumerate(patterns):
            if not isinstance(pattern, str) or not pattern.strip():
                errors.append(f"patterns[{index}] must be a non-empty string")
                continue
            for err in pattern_errors(pattern):
                errors.append(f"patterns[{index}]: {err}")

    # ---- optional / typed fields ------------------------------------------
    native_command = raw.get("native_command")
    if native_command is not None:
        if not isinstance(native_command, list) or not all(isinstance(p, str) for p in native_command):
            errors.append("field 'native_command' must be null or a list of strings")

    references = raw.get("references", [])
    if not isinstance(references, list) or not all(isinstance(r, str) for r in references):
        errors.append("field 'references' must be a list of strings")

    for field in ("verify", "notes"):
        if field in raw and raw[field] is not None and not isinstance(raw[field], str):
            errors.append(f"field '{field}' must be a string")

    # ---- safety: R4/R5 are informational only ------------------------------
    risk = raw.get("risk")
    method = raw.get("cleanup_method")
    auto_clean = raw.get("auto_clean")
    if risk in ("R4", "R5"):
        if method != "informational":
            errors.append(
                f"risk {risk} rules must use cleanup_method 'informational' "
                f"(got {method!r}); R4/R5 data is never cleanable"
            )
        if auto_clean is True:
            errors.append(f"risk {risk} rules must have auto_clean=false")

    return errors


def rule_from_dict(raw: dict) -> Rule:
    """Validate ``raw`` and convert it to a :class:`Rule`.

    Raises :class:`ValueError` with every validation error joined when the
    rule is invalid.
    """
    if not isinstance(raw, dict):
        raise ValueError("invalid rule: rule must be a JSON object (dict)")
    errors = validate_rule(raw)
    if errors:
        raise ValueError("invalid rule: " + "; ".join(errors))
    native = raw.get("native_command")
    return Rule(
        schema=raw["schema"],
        id=raw["id"],
        software_id=raw["software_id"],
        software_name=raw["software_name"],
        title=raw["title"],
        resource_type=raw["resource_type"],
        purpose=raw["purpose"],
        regenerability=raw["regenerability"],
        cleanup_impact=raw["cleanup_impact"],
        recommended_action=raw["recommended_action"],
        risk=raw["risk"],
        auto_clean=raw["auto_clean"],
        confidence=raw["confidence"],
        patterns=list(raw["patterns"]),
        cleanup_method=raw["cleanup_method"],
        native_command=list(native) if native is not None else None,
        verify=raw.get("verify") or "",
        references=list(raw.get("references") or []),
        notes=raw.get("notes") or "",
    )


def rule_to_dict(rule: Rule) -> dict:
    """Serialise a :class:`Rule` to a plain JSON-compatible dict."""
    return {
        "schema": rule.schema,
        "id": rule.id,
        "software_id": rule.software_id,
        "software_name": rule.software_name,
        "title": rule.title,
        "resource_type": rule.resource_type,
        "purpose": rule.purpose,
        "regenerability": rule.regenerability,
        "cleanup_impact": rule.cleanup_impact,
        "recommended_action": rule.recommended_action,
        "risk": rule.risk,
        "auto_clean": rule.auto_clean,
        "confidence": rule.confidence,
        "patterns": list(rule.patterns),
        "cleanup_method": rule.cleanup_method,
        "native_command": list(rule.native_command) if rule.native_command is not None else None,
        "verify": rule.verify,
        "references": list(rule.references),
        "notes": rule.notes,
    }
