"""Safe execution layer for DiskLens (contract: docs/architecture.md §4.8).

Public surface:

* :mod:`guards` — protected-path and allowed-root checks
* :mod:`quarantine` / :class:`Quarantine` — reversible quarantine store
* :mod:`trash` — Windows recycle bin (``SHFileOperationW``)
* :mod:`native` — whitelisted native cache-cleanup adapters
* :mod:`executor` / :func:`execute` — the execution engine
* :mod:`ops` — operation log, restore and purge helpers
"""
from __future__ import annotations

from . import guards, native, ops, quarantine, trash
from .executor import execute, path_bytes
from .quarantine import Quarantine

__all__ = [
    "execute",
    "path_bytes",
    "Quarantine",
    "guards",
    "native",
    "ops",
    "quarantine",
    "trash",
]
