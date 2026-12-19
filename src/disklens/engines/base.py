"""Engine adapter primitives for DiskLens (contract: docs/architecture.md §4.5)."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class EngineStatus:
    """Result of probing an external engine binary."""

    name: str
    available: bool
    path: str | None
    version: str | None
    note: str = ""


class EngineError(Exception):
    """An external engine failed to start, exited abnormally, or produced invalid output."""


class EngineCancelled(EngineError):
    """A running external engine invocation was cancelled by the caller."""
