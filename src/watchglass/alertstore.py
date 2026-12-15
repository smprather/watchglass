"""alerts.json: failures a hook reports with `ctx.alert` without parking the watch (issue 45).

The file sits beside offline.json in the watch's state directory, so an unacknowledged failure survives a
service restart and `watchglass status` can read it whether or not a service is running. `watchglass ack
<watch>` clears it. It never stops the scheduler: "should the watch keep polling?" and "has something failed
that the operator has not seen?" are separate questions.
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from watchglass.locks import hold_lock
from watchglass.offline import iso_time
from watchglass.paths import Paths, quarantine, write_json_atomic

MAX_ALERTS = 20  # the newest alerts are the ones an operator acts on; the file stays small


@dataclass(frozen=True)
class Alert:
    message: str
    since: str
    hook: str | None = None
    poll_id: str | None = None

    def since_epoch(self) -> float:
        try:
            return datetime.fromisoformat(self.since).timestamp()
        except ValueError:
            return 0.0


def _unreadable(path: Path, watch: str) -> list[Alert]:
    return [Alert(message=f"{path} is unreadable; run: watchglass ack {watch}", since=iso_time(time.time()))]


def read_alert_file(path: Path, watch: str) -> list[Alert]:
    """The alerts recorded for WATCH, oldest first. A file that cannot be read is one unreadable alert."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        return _unreadable(path, watch)
    entries = data.get("alerts") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return _unreadable(path, watch)
    alerts = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("message"), str):
            continue
        hook, poll_id = entry.get("hook"), entry.get("poll_id")
        alerts.append(
            Alert(
                message=entry["message"],
                since=str(entry.get("since") or ""),
                hook=hook if isinstance(hook, str) else None,
                poll_id=poll_id if isinstance(poll_id, str) else None,
            )
        )
    return alerts


def read_alerts(paths: Paths, watch: str) -> list[Alert]:
    return read_alert_file(paths.alert_file(watch), watch)


def _lock_path(path: Path) -> Path:
    return path.parent / f".{path.name}.lock"


def _read_document(path: Path) -> tuple[list[Alert], bool]:
    """(alerts, corrupt): a corrupt file reports no alerts and True, so the caller can quarantine
    it instead of overwriting the operator's only copy with the next record."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], path.exists()
    if not isinstance(raw, dict) or not isinstance(raw.get("alerts"), list):
        return [], True
    alerts: list[Alert] = []
    for item in raw["alerts"]:
        if not isinstance(item, dict) or not isinstance(item.get("message"), str):
            return [], True
        hook = item.get("hook")
        poll_id = item.get("poll_id")
        alerts.append(
            Alert(
                message=item["message"],
                since=str(item.get("since") or ""),
                hook=hook if isinstance(hook, str) else None,
                poll_id=poll_id if isinstance(poll_id, str) else None,
            )
        )
    return alerts, False


def _quarantine(path: Path) -> None:
    """Move a corrupt alerts file aside, keeping its bytes for manual recovery."""
    quarantine(path)


def record_alert_file(
    path: Path,
    message: str,
    *,
    hook: str | None = None,
    poll_id: str | None = None,
    watch: str = "watch",
    now: float | None = None,
) -> Alert:
    """Append one alert and keep the newest MAX_ALERTS.

    The read-modify-write holds the file's lock: polls are serialized per watch, but `watchglass ack`
    runs in its own process, and unlocked an interleaved read loses one side's update. A corrupt file
    is quarantined (kept for recovery) rather than overwritten with just this alert.
    """
    del watch  # the synthetic unreadable alert belonged to the old no-lock read; _read_document replaces it
    alert = Alert(message=message, since=iso_time(time.time() if now is None else now), hook=hook, poll_id=poll_id)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with hold_lock(_lock_path(path)):
        alerts, corrupt = _read_document(path)
        if corrupt:
            _quarantine(path)
            alerts = []
        alerts = [*alerts, alert][-MAX_ALERTS:]
        write_json_atomic(path, {"version": 1, "alerts": [asdict(item) for item in alerts]})
    return alert


def record_alert(
    paths: Paths, watch: str, message: str, *, hook: str | None = None, poll_id: str | None = None, now: float | None = None
) -> Alert:
    return record_alert_file(
        paths.alert_file(watch), message, hook=hook, poll_id=poll_id, watch=watch, now=now
    )


def clear_alerts(paths: Paths, watch: str) -> int:
    """Acknowledge every alert. Returns how many were cleared (a file that cannot be read counts as one)."""
    path = paths.alert_file(watch)
    if not path.exists():
        return 0
    with hold_lock(_lock_path(path)):
        alerts, corrupt = _read_document(path)
        if corrupt:
            _quarantine(path)
            return 1  # as documented: an unreadable file counts as one cleared alert
        try:
            path.unlink()
        except FileNotFoundError:
            return 0
        return len(alerts)


def alert_key(alerts: list[Alert]) -> str | None:
    """A value that changes when a new alert arrives: the newest one's time and message."""
    return None if not alerts else f"{alerts[-1].since}|{alerts[-1].message}"


def alert_summary(alerts: list[Alert]) -> dict[str, Any] | None:
    """The compact form status.json carries: how many, and the newest one."""
    if not alerts:
        return None
    latest = alerts[-1]
    return {
        "count": len(alerts),
        "message": latest.message,
        "since": latest.since,
        "hook": latest.hook,
    }
