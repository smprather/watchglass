"""watchglass: poll conditions and run actions, from login onward."""

from __future__ import annotations

from typing import TYPE_CHECKING

from watchglass._version import __version__

if TYPE_CHECKING:
    from watchglass.ctx import (
        Checkpoint,
        CheckpointCorrupt,
        CheckpointReadOnly,
        CommandFailed,
        Ctx,
        Ledger,
        LedgerCorrupt,
        LedgerReadOnly,
        PermanentFailure,
        Unknown,
    )
    from watchglass.transfer import TransferFailed

_LAZY = {
    "Checkpoint": "watchglass.ctx",
    "CheckpointCorrupt": "watchglass.ctx",
    "CheckpointReadOnly": "watchglass.ctx",
    "CommandFailed": "watchglass.ctx",
    "Ctx": "watchglass.ctx",
    "Ledger": "watchglass.ctx",
    "LedgerCorrupt": "watchglass.ctx",
    "LedgerReadOnly": "watchglass.ctx",
    "PermanentFailure": "watchglass.ctx",
    "Unknown": "watchglass.ctx",
    "TransferFailed": "watchglass.transfer",
}

__all__ = [
    "Checkpoint",
    "CheckpointCorrupt",
    "CheckpointReadOnly",
    "CommandFailed",
    "Ctx",
    "Ledger",
    "LedgerCorrupt",
    "LedgerReadOnly",
    "PermanentFailure",
    "TransferFailed",
    "Unknown",
    "__version__",
]


def __getattr__(name: str) -> object:
    """Load a re-exported name on first use, so importing the package imports neither ctx nor transfer."""
    module_name = _LAZY.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    value = getattr(importlib.import_module(module_name), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY))
