"""External engine adapters for DiskLens."""
from __future__ import annotations

from .base import EngineCancelled, EngineError, EngineStatus
from .czkawka import CzkawkaEngine

__all__ = ["EngineCancelled", "EngineError", "EngineStatus", "CzkawkaEngine"]
