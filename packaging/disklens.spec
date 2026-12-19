# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller onedir spec for DiskLens.

Builds one folder ``dist/DiskLens`` with two launchers sharing the same runtime:

* ``DiskLens.exe``       — windowed desktop GUI (PySide6)
* ``disklens-cli.exe``   — console CLI

Both bundle the built-in knowledge-base rules and the vendored Czkawka engine.
Run through ``scripts/build.ps1`` (it checks the toolchain and zips the folder).
"""
from pathlib import Path

ROOT = Path(SPECPATH).resolve().parent
SRC = ROOT / "src"
RULES = SRC / "disklens" / "kb" / "rules"
CZKAWKA = ROOT / "vendor" / "czkawka" / "czkawka_cli.exe"

if not CZKAWKA.is_file():
    raise SystemExit(
        "vendor/czkawka/czkawka_cli.exe is missing; run: python scripts/fetch_engines.py"
    )
rule_files = sorted(RULES.glob("*.json"))
if not rule_files:
    raise SystemExit("no built-in rules found under src/disklens/kb/rules")

datas = [
    (str(RULES), "disklens/kb/rules"),
    (str(CZKAWKA), "vendor/czkawka"),
]

COMMON = dict(
    pathex=[str(SRC)],
    datas=datas,
    hiddenimports=[],
    excludes=["tkinter", "unittest", "pydoc_data", "test", "lib2to3", "idlelib"],
    noarchive=False,
)

a_cli = Analysis([str(ROOT / "packaging" / "entry_cli.py")], **COMMON)
pyz_cli = PYZ(a_cli.pure)
exe_cli = EXE(
    pyz_cli,
    a_cli.scripts,
    [],
    exclude_binaries=True,
    name="disklens-cli",
    console=True,
    upx=False,
    debug=False,
)

a_gui = Analysis([str(ROOT / "packaging" / "entry_gui.py")], **COMMON)
pyz_gui = PYZ(a_gui.pure)
exe_gui = EXE(
    pyz_gui,
    a_gui.scripts,
    [],
    exclude_binaries=True,
    name="DiskLens",
    console=False,
    upx=False,
    debug=False,
)

coll = COLLECT(
    exe_cli,
    a_cli.binaries,
    a_cli.datas,
    exe_gui,
    a_gui.binaries,
    a_gui.datas,
    strip=False,
    upx=False,
    name="DiskLens",
)
