"""Whitelisted native cache-cleanup adapters (contract: docs/architecture.md §4.8).

Only four built-in adapters exist and they are keyed by rule id.  A rule's
``native_command`` field is never executed — the whitelist here is the single
source of truth for what native command may run.

Set the environment variable ``DISKLENS_NATIVE_DRYRUN=1`` to block all native
execution (returns ``ok=False`` without spawning anything); tests use it as a
safety belt.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from typing import Any

__all__ = [
    "NATIVE_ADAPTERS",
    "adapter_available",
    "build_command",
    "run_native",
    "resolve_executable",
]

# rule id -> (executable kind, argv after the executable)
NATIVE_ADAPTERS: dict[str, tuple[str, tuple[str, ...]]] = {
    "pip.cache": ("python", ("-m", "pip", "cache", "purge")),
    "uv.cache": ("uv", ("cache", "clean")),
    "npm.cache": ("npm", ("cache", "clean", "--force")),
    "pnpm.store": ("pnpm", ("store", "prune")),
}

TAIL_CHARS = 2000
TIMEOUT_SECONDS = 600


def _rule_id(rule_or_id: Any) -> str | None:
    if isinstance(rule_or_id, str):
        return rule_or_id
    rid = getattr(rule_or_id, "id", None)
    return rid if isinstance(rid, str) else None


def resolve_executable(kind: str) -> str | None:
    """Resolve the executable for an adapter kind, or None when unavailable."""
    if kind == "python":
        if not getattr(sys, "frozen", False):
            return sys.executable or shutil.which("python") or shutil.which("py")
        return shutil.which("python") or shutil.which("py")
    if kind == "uv":
        return shutil.which("uv")
    if kind == "npm":
        return shutil.which("npm") or shutil.which("npm.cmd")
    if kind == "pnpm":
        return shutil.which("pnpm") or shutil.which("pnpm.cmd")
    return None


def build_command(rule_or_id: Any) -> list[str] | None:
    """Build the whitelisted argv for a rule, or None if unsupported/unavailable."""
    rid = _rule_id(rule_or_id)
    if rid is None:
        return None
    spec = NATIVE_ADAPTERS.get(rid)
    if spec is None:
        return None
    kind, args = spec
    exe = resolve_executable(kind)
    if not exe:
        return None
    return [exe, *args]


def adapter_available(rule_or_id: Any) -> bool:
    """True iff the rule id is in the built-in whitelist and its executable resolves."""
    return build_command(rule_or_id) is not None


def _tail(text: Any) -> str:
    if text is None:
        return ""
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    return str(text)[-TAIL_CHARS:]


def run_native(rule_or_id: Any, progress: Any = None) -> dict[str, Any]:
    """Run the whitelisted native command for ``rule_or_id``.

    Returns ``{"ok", "exit_code", "stdout_tail", "stderr_tail", "command", "error"}``.
    ``progress`` is accepted for API compatibility and currently unused.
    Never raises for command failures / timeouts / missing executables.
    """
    rid = _rule_id(rule_or_id)
    command = build_command(rule_or_id)
    result: dict[str, Any] = {
        "ok": False,
        "exit_code": -1,
        "stdout_tail": "",
        "stderr_tail": "",
        "command": list(command) if command else [],
        "error": None,
    }
    if command is None:
        result["error"] = f"no native adapter available for rule {rid!r}"
        return result

    if os.environ.get("DISKLENS_NATIVE_DRYRUN"):
        result["error"] = "native command not executed: DISKLENS_NATIVE_DRYRUN is set"
        return result

    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "errors": "replace",
        "timeout": TIMEOUT_SECONDS,
        "stdin": subprocess.DEVNULL,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

    try:
        proc = subprocess.run(command, **kwargs)
    except subprocess.TimeoutExpired as exc:
        result["exit_code"] = -1
        result["stdout_tail"] = _tail(exc.stdout)
        result["stderr_tail"] = _tail(exc.stderr)
        result["error"] = f"timed out after {TIMEOUT_SECONDS}s"
        return result
    except OSError as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
        return result
    except Exception as exc:  # noqa: BLE001 - fail loud in the result, never crash caller
        result["error"] = f"{type(exc).__name__}: {exc}"
        return result

    result["exit_code"] = int(proc.returncode)
    result["stdout_tail"] = _tail(proc.stdout)
    result["stderr_tail"] = _tail(proc.stderr)
    if proc.returncode == 0:
        result["ok"] = True
        result["error"] = None
    else:
        result["error"] = f"command exited with code {proc.returncode}"
    return result
