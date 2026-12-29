"""SimWorld pure-stdlib simulation data engine & MCP stdio server.

Strict separation of concerns:
- Storage, selective retrieval, technical integrity guardrails, snapshot/rollback, and Auto-GC.
- Zero external dependencies (Python 3.14 stdlib only).
- Zero model API calls, zero inference, zero narrative text generation.
"""

from .db import (
    DEFAULT_WORLDS_DIR,
    InvalidItemError,
    NotFoundError,
    PermissionDeniedError,
    RevisionConflictError,
    SimEngineDB,
    SimEngineError,
    T3GuardrailError,
    ValidationError,
)
from .gc import DEFAULT_BRAIN_DIRS, run_auto_gc

__all__ = [
    "DEFAULT_BRAIN_DIRS",
    "DEFAULT_WORLDS_DIR",
    "InvalidItemError",
    "NotFoundError",
    "PermissionDeniedError",
    "RevisionConflictError",
    "SimEngineDB",
    "SimEngineError",
    "T3GuardrailError",
    "ValidationError",
    "run_auto_gc",
]
