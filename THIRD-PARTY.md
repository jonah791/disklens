# Third-party notices

DiskLens bundles or integrates the following third-party components:

| Component | Version | License | Use |
|---|---|---|---|
| Czkawka CLI (`czkawka_cli.exe`, qarmin/czkawka) | 12.0.2 | MIT | Duplicate detection engine (invoked as an external process; results only, never its delete mode) |
| PySide6-Essentials (Qt for Python) | 6.12.x | LGPL-3.0 (Qt) / LGPL-3.0 (PySide6) | Desktop user interface |
| Python runtime | 3.12 | PSF License | Runtime |
| SQLite | bundled with Python | Public Domain | Local storage |

Notes:

- Czkawka 12.0 is the last binary release of that project (its README suggests the
  Krokiet frontend for new users). DiskLens pins 12.0.2 and invokes `czkawka_cli.exe dup`
  with `-D NONE` only; all deletion/moval is done by DiskLens's own guarded executor.
- Everything (voidtools) is **not** bundled. An optional adapter may be added later.
- BleachBit is **not** bundled (GPL; rules are not reused).
