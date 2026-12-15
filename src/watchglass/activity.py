"""Transfer activity: the per-run activity.json a transfer publishes for status and the TUI.

Split out of transfer.py, which imports this back: scheduler, statusview and the TUI read the
activity document through transfer's re-exports, and the schema lives in exactly one place.
"""

from __future__ import annotations

import contextlib
import json
import os
import time
from collections.abc import Generator
from pathlib import Path
from typing import Any

from watchglass.offline import iso_time
from watchglass.paths import write_json_atomic

ACTIVITY = "activity.json"


def format_bytes(count: int) -> str:
    """A size as text with binary units: 512 B, 1.5 KiB, 2.6 GiB."""
    for unit, step in (("GiB", 1024**3), ("MiB", 1024**2), ("KiB", 1024)):
        if count >= step:
            return f"{count / step:.1f}".rstrip("0").rstrip(".") + f" {unit}"
    return f"{count} B"


def _activity_file() -> Path | None:
    """Where a transfer publishes what it is doing: the hook's run dir, when there is one."""
    run_dir = os.environ.get("WATCHGLASS_RUN_DIR")
    return Path(run_dir) / ACTIVITY if run_dir and os.path.isdir(run_dir) else None


def update_activity(**fields: Any) -> None:
    """Merge fields into the running transfer's activity file (best effort: progress never fails a transfer)."""
    path = _activity_file()
    if path is None:
        return
    try:
        activity = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(activity, dict):
            return
        activity.update(fields)
        write_json_atomic(path, activity)
    except (OSError, ValueError):
        pass


@contextlib.contextmanager
def _activity(**fields: Any) -> Generator[None]:
    """Publish what this transfer is doing (best effort: a status line never fails a transfer)."""
    path = _activity_file()
    if path is not None:
        try:
            write_json_atomic(path, {"started_at": iso_time(time.time()), **fields})
        except OSError:
            path = None
    try:
        yield
    finally:
        if path is not None:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass


def read_activity(run_dir: Path) -> dict[str, Any] | None:
    """What a hook in this run dir is transferring, with the current transferred size; None when nothing is."""
    try:
        activity = json.loads((run_dir / ACTIVITY).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(activity, dict):
        return None
    part = activity.get("part")
    if isinstance(part, str):
        try:
            activity["part_size"] = Path(part).stat().st_size
        except OSError:
            pass
    return activity


def transfer_progress(activity: dict[str, Any]) -> float | None:
    """How much of a transfer has arrived (part_size / size), or None when that cannot be told."""
    size, part_size = activity.get("size"), activity.get("part_size")
    if not isinstance(size, int) or not isinstance(part_size, int) or size <= 0:
        return None
    return min(max(part_size / size, 0.0), 1.0)


def activity_text(activity: dict[str, Any]) -> str:
    """One line for `status` and the TUI: `pulling psg-export.gz 74% (2.6 GiB/3.7 GiB)`; a push says pushing."""
    name = str(activity.get("name") or "?")
    size = activity.get("size")
    verb = "pulling" if isinstance(activity.get("part"), str) else "pushing"
    progress = transfer_progress(activity)
    if progress is None:
        return f"{verb} {name}" + (f" ({format_bytes(size)})" if isinstance(size, int) else "")
    if isinstance(size, int) and isinstance(activity.get("part_size"), int):
        return (f"{verb} {name} {progress * 100:.0f}% "
                f"({format_bytes(activity['part_size'])}/{format_bytes(size)})")
    return f"{verb} {name} {progress * 100:.0f}%"


def activity_path(activity: dict[str, Any]) -> str | None:
    """Where this transfer's bytes are going: a pull's `part` file, or a push's `source -> dest` (issue 31)."""
    part = activity.get("part")
    if isinstance(part, str):
        return part  # a pull accumulates here; the final name is only a rename away
    source, dest = activity.get("source"), activity.get("dest")
    if isinstance(source, str) and isinstance(dest, str):
        return f"{source} -> {dest}"
    return dest if isinstance(dest, str) else None
