"""status.json's document shape: the one place its format version is defined.

The service writes it (service.write_status), statusview reads it, and the TUI goes through
statusview. Before this module the producers and consumers edited the raw dict shape in four
places with no shared type: a future format could be silently misread by an older binary.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

FORMAT = 1


@dataclass
class StatusDocument:
    service: dict[str, Any] = field(default_factory=dict)
    watches: dict[str, Any] = field(default_factory=dict)
    invalid_watches: dict[str, Any] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    format: int = FORMAT

    def to_dict(self) -> dict[str, Any]:
        return {
            "format": self.format,
            "service": self.service,
            "watches": self.watches,
            "invalid_watches": self.invalid_watches,
            "problems": self.problems,
        }

    @staticmethod
    def format_of(document: Any) -> int | None:
        """The document's format version, or None when it is not a status document at all."""
        if not isinstance(document, dict):
            return None
        version = document.get("format", 1)  # absent means the original format, written before the field existed
        return version if isinstance(version, int) and not isinstance(version, bool) else None

    @classmethod
    def from_dict(cls, document: Any) -> "StatusDocument | None":
        """The document, or None when this build cannot safely read it (a newer format, or not one)."""
        version = cls.format_of(document)
        if version is None or version > FORMAT:
            return None
        return cls(
            service=dict(document.get("service") or {}),
            watches=dict(document.get("watches") or {}),
            invalid_watches=dict(document.get("invalid_watches") or {}),
            problems=[str(problem) for problem in document.get("problems") or []],
            format=version,
        )
