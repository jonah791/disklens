"""Filesystem locations and app paths for DiskLens."""
from __future__ import annotations

import os
import sys
from pathlib import Path

from . import __version__


def app_data_dir() -> Path:
    """Writable data dir: %DISKLENS_DATA_DIR% or %LOCALAPPDATA%/DiskLens."""
    env = os.environ.get("DISKLENS_DATA_DIR")
    if env:
        p = Path(env)
    elif os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home())
        p = Path(base) / "DiskLens"
    else:
        p = Path.home() / ".disklens"
    p.mkdir(parents=True, exist_ok=True)
    return p


def default_db_path() -> Path:
    return app_data_dir() / "disklens.db"


def quarantine_dir() -> Path:
    return app_data_dir() / "quarantine"


def user_rules_dir() -> Path:
    return app_data_dir() / "kb" / "user-rules"


def vendor_dir() -> Path:
    """Directory that holds vendored engine binaries (czkawka_cli.exe)."""
    env = os.environ.get("DISKLENS_VENDOR_DIR")
    if env:
        return Path(env)
    here = Path(__file__).resolve()
    if len(here.parents) >= 3:
        cand = here.parents[2] / "vendor"
        if cand.exists():
            return cand
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        cand = Path(meipass) / "vendor"
        if cand.exists():
            return cand
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / "vendor"
    return here.parents[2] / "vendor"


def find_czkawka() -> str | None:
    """Locate czkawka_cli.exe: env override -> vendor dir -> PATH."""
    env = os.environ.get("DISKLENS_CZKAWKA")
    if env and Path(env).is_file():
        return str(env)
    for cand in (vendor_dir() / "czkawka" / "czkawka_cli.exe", vendor_dir() / "czkawka_cli.exe"):
        if cand.is_file():
            return str(cand)
    import shutil

    found = shutil.which("czkawka_cli") or shutil.which("czkawka_cli.exe")
    return found


def app_version() -> str:
    return __version__
