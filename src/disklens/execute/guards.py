"""Path safety guards for DiskLens (contract: docs/architecture.md §4.8).

Two layers, both fail-closed:

* :func:`is_protected_path` — is this path inside a system / user-important
  location that generic cleanup must never touch?
* :func:`check_allowed` — protected check **plus** optional ``allowed_roots``
  containment (a path must live under at least one caller-supplied root).

Everything is decided on ``os.path.abspath(os.path.normpath(path))`` and
compared case-insensitively (Windows semantics). Protected roots are rebuilt
from environment variables on every call, so tests (or a moved profile) can
monkeypatch ``WINDIR`` / ``USERPROFILE`` / ``OneDrive`` without reimporting.
"""
from __future__ import annotations

import os
import re

__all__ = ["is_protected_path", "check_allowed"]

# Protected path segments anywhere in the path (case-insensitive).
_PROTECTED_SEGMENTS = ("$recycle.bin", "system volume information")

# Shell folders under %USERPROFILE% and under OneDrive that hold user data.
_USER_SHELL_FOLDERS = ("Documents", "Desktop", "Pictures", "Videos", "Music")

_DRIVE_ROOT_RE = re.compile(r"^[a-z]:[\\/]?$")
_UNC_ROOT_RE = re.compile(r"^\\\\[^\\/]+\\[^\\/]+\\?$")
_SEGMENT_SPLIT_RE = re.compile(r"[\\/]+")


def _normalize(path: str) -> str:
    """Absolute, normalized, with extended-length prefixes stripped."""
    p = os.path.abspath(os.path.normpath(os.fspath(path)))
    if os.name == "nt":
        if p.startswith("\\\\?\\UNC\\"):
            p = "\\\\" + p[8:]
            p = os.path.abspath(os.path.normpath(p))
        elif p.startswith("\\\\?\\") or p.startswith("\\\\.\\"):
            candidate = p[4:]
            # Only strip when what remains still looks like a full path.
            if candidate:
                p = os.path.abspath(os.path.normpath(candidate))
    return p


def _under(path: str, root: str) -> bool:
    """True when normalized ``path`` equals ``root`` or lives below it (case-insensitive)."""
    p = _compare_form(_normalize(path)).lower()
    r = _compare_form(_normalize(root)).lower()
    if not r:
        return False
    if p == r:
        return True
    prefix = r if r.endswith(os.sep) else r + os.sep
    return p.startswith(prefix)


def _compare_form(norm: str) -> str:
    """Windows comparison form: strip trailing spaces/dots per component.

    Win32 resolves ``C:\\Windows \\System32`` to ``C:\\Windows\\System32``; the
    comparison form must do the same or protection checks are bypassable.
    """
    if os.name != "nt":
        return norm
    return os.sep.join(
        seg if seg in ("", ".", "..") else (seg.rstrip(" .") or seg)
        for seg in norm.split(os.sep)
    )


def _unverifiable_namespace(raw: str) -> bool:
    """True for NT namespace paths we cannot map to a drive/UNC location."""
    p = raw.replace("/", "\\")
    for prefix in ("\\\\?\\", "\\\\.\\", "\\??\\"):
        if p.startswith(prefix):
            rest = p[len(prefix):]
            if re.match(r"^[A-Za-z]:\\", rest) or rest.upper().startswith("UNC\\"):
                return False
            return True
    return False


def _is_junction(path: str) -> bool:
    isjunction = getattr(os.path, "isjunction", None)
    if isjunction is None:
        return False
    try:
        return bool(isjunction(path))
    except OSError:
        return False


def _is_reparse_point(path: str) -> bool:
    """Existing symlink/junction, or a dangling one (lstat-style, target need not exist)."""
    try:
        if os.path.islink(path):
            return True
    except OSError:
        pass
    return _is_junction(path)


def _env_dir(*names: str, fallback: str | None = None) -> str | None:
    for name in names:
        value = os.environ.get(name)
        if value:
            return value
    return fallback


def _system_roots() -> list[tuple[str, str]]:
    """(root, label) pairs for system locations; rebuilt from env at call time."""
    roots: list[tuple[str, str]] = []
    nt = os.name == "nt"

    pf = _env_dir("ProgramFiles", fallback=r"C:\Program Files" if nt else None)
    if pf:
        roots.append((pf, "Program Files"))
    pf86 = _env_dir("ProgramFiles(x86)", fallback=r"C:\Program Files (x86)" if nt else None)
    if pf86:
        roots.append((pf86, "Program Files (x86)"))

    programdata = _env_dir("ProgramData", fallback=r"C:\ProgramData" if nt else None)
    if programdata:
        roots.append(
            (os.path.join(programdata, "Microsoft", "Windows", "Start Menu"),
             "Start Menu (ProgramData)")
        )
    return roots


def _user_roots() -> list[tuple[str, str]]:
    roots: list[tuple[str, str]] = []
    userprofile = _env_dir("USERPROFILE", fallback=os.path.expanduser("~") if os.name == "nt" else None)
    if userprofile:
        for name in _USER_SHELL_FOLDERS:
            roots.append((os.path.join(userprofile, name), f"user folder (%USERPROFILE%\\{name})"))

    seen: set[str] = set()
    for var in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        base = os.environ.get(var)
        if not base:
            continue
        key = os.path.normcase(_normalize(base))
        if key in seen:
            continue
        seen.add(key)
        for name in _USER_SHELL_FOLDERS:
            roots.append((os.path.join(base, name), f"OneDrive folder ({var}\\{name})"))
    return roots


def _is_drive_or_share_root(norm: str) -> bool:
    low = norm.lower()
    if _DRIVE_ROOT_RE.match(low):
        return True
    if _UNC_ROOT_RE.match(low):
        return True
    return False


def is_protected_path(path: str) -> tuple[bool, str]:
    """Return ``(protected, reason)`` for ``path``.

    Protected (fail-closed):
      * reparse points themselves (existing or dangling symlink / junction);
      * drive roots (``E:\\``) and UNC share roots (``\\\\server\\share\\``);
      * anything containing a ``$RECYCLE.BIN`` or ``System Volume Information`` segment;
      * ``%WINDIR%`` and everything below it, **except** the ``%WINDIR%\\Temp`` subtree;
      * Program Files / Program Files (x86);
      * ``%ProgramData%\\Microsoft\\Windows\\Start Menu``;
      * ``%USERPROFILE%\\Documents|Desktop|Pictures|Videos|Music`` and the OneDrive
        equivalents when ``OneDrive`` / ``OneDriveConsumer`` / ``OneDriveCommercial`` is set.
    """
    if path is None:
        return True, "empty path"
    try:
        raw = os.fspath(path)
    except TypeError:
        return True, "invalid path"
    if not raw:
        return True, "empty path"
    if _unverifiable_namespace(raw):
        return True, "path uses an unverifiable NT namespace (device / volume GUID)"

    norm = _normalize(raw)
    cmp_form = _compare_form(norm)

    # 1) reparse points themselves: never act on a symlink/junction (even dangling).
    if _is_reparse_point(norm):
        return True, "path is a reparse point (symlink or junction)"

    # 2) volume roots themselves.
    if _is_drive_or_share_root(cmp_form):
        return True, "drive or share root is protected"

    # 3) reserved recycle-bin / system-volume segments anywhere in the path.
    segments = [seg.lower() for seg in _SEGMENT_SPLIT_RE.split(cmp_form) if seg]
    for seg in _PROTECTED_SEGMENTS:
        if seg in segments:
            return True, f"path contains protected segment '{seg}'"

    # 4) Windows directory, with the %WINDIR%\Temp subtree explicitly allowed.
    windir = _env_dir("WINDIR", "SystemRoot", fallback=r"C:\Windows" if os.name == "nt" else None)
    if windir and _under(norm, windir):
        temp_root = os.path.join(windir, "Temp")
        if not _under(norm, temp_root):
            return True, f"path is inside protected Windows directory ({windir})"
        # Inside %WINDIR%\Temp: allowed by this rule; fall through to the others.

    # 5) Program Files, Start Menu, user shell folders.
    for root, label in _system_roots() + _user_roots():
        if _under(norm, root):
            return True, f"path is inside protected location: {label}"

    return False, ""


def check_allowed(path: str, allowed_roots: list[str] | None = None) -> tuple[bool, str]:
    """Return ``(allowed, reason)``.

    ``allowed_roots is None`` → no containment restriction beyond protection.
    ``allowed_roots`` provided (even an empty list) → ``path`` must be under at
    least one root; otherwise ``(False, "path is outside allowed roots")``.
    """
    protected, reason = is_protected_path(path)
    if protected:
        return False, reason
    if allowed_roots is not None:
        norm = _normalize(path)
        if not any(_under(norm, root) for root in allowed_roots if root):
            return False, "path is outside allowed roots"
    return True, ""
