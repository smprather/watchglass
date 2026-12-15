"""recipe = "push": upload settled files from a local folder when the destination is reachable.

check() probes the destination first: no answer means unknown (no failure, no backoff; files wait). Then
it answers TRUE with the settled files (rescanned here; the files observer only wakes the watch). on_true()
pushes each one with its .sha256 marker, then deletes, archives or keeps it (a ledger remembers kept files).
"""

from __future__ import annotations

import fnmatch
import os
import shutil
import stat
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from watchglass.ctx import CommandFailed, Ctx, Unknown
from watchglass.recipes import Failures, file_budget
from watchglass.transfer import TransferAuthFailed, TransferFailed, format_bytes, parse_endpoint

LEDGER = "pushed"


def transfer_options(settings: Mapping[str, Any]) -> dict[str, Any]:
    names = ("protocol", "password_env", "password_mode", "port", "identity", "known_hosts")
    options = {name: settings[name] for name in names if settings[name] is not None}
    return {**options, "ssh_options": list(settings["ssh_options"])}


def reachable(settings: Mapping[str, Any]) -> tuple[str, int]:
    """The host and port to probe: reachable_host/port, else dest's host and port (else `port`, else 22)."""
    dest = parse_endpoint(settings["dest"])
    host = settings["reachable_host"] or dest.host
    port = settings["reachable_port"] or settings["port"] or dest.port or 22
    return str(host), int(port)


def settled_files(settings: Mapping[str, Any]) -> list[Path]:
    """Regular files in local_dir matching pattern, not ignore, last modified at least `settle` ago."""
    directory = Path(settings["local_dir"])
    try:
        entries = sorted(directory.iterdir())
    except FileNotFoundError:
        return []
    now = time.time()
    found = []
    for path in entries:
        name = path.name
        if not fnmatch.fnmatch(name, settings["pattern"]):
            continue
        if any(fnmatch.fnmatch(name, pattern) for pattern in settings["ignore"]):
            continue
        try:
            info = path.lstat()  # never through a symlink: a staging tree may be producer-writable
            if stat.S_ISREG(info.st_mode) and now - info.st_mtime >= settings["settle"]:
                found.append(path)
        except OSError:
            continue
    return found


def check(ctx: Ctx) -> tuple[bool, list[str]]:
    settings = ctx.settings
    host, port = reachable(settings)
    if settings["reachable_probe"] == "banner":
        probe = ctx.transfer.ssh_probe(host, port, settings["reachable_timeout"])
        if not probe.connected:
            raise Unknown(f"{host}:{port} is not reachable; files wait in {settings['local_dir']}")
        if probe.banner is None:
            raise Unknown(
                f"{host}:{port} accepted a connection but sent no SSH banner; files wait in {settings['local_dir']}"
            )
    elif not ctx.transfer.tcp_open(host, port, settings["reachable_timeout"]):
        raise Unknown(f"{host}:{port} is not reachable; files wait in {settings['local_dir']}")
    pushed = ctx.ledger(LEDGER) if settings["after"] == "keep" else None
    files = []
    for path in settled_files(settings):
        try:
            if pushed is None or ctx.file_key(path) not in pushed:
                files.append(str(path))
        except OSError:
            continue  # removed since the scan
    if files:
        ctx.event(f"{len(files)} file(s) staged for {settings['dest']}", count=len(files), dest=settings["dest"])
    return bool(files), files


def _archive(path: Path, directory: Path, keep_for: float) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / path.name
    try:
        shutil.move(str(path), str(target))
    except OSError as exc:
        raise TransferFailed(f"cannot archive {path} to {target}: {exc}") from exc
    os.utime(target)  # the archive's own clock starts now
    cutoff = time.time() - keep_for
    for old in directory.iterdir():
        try:
            info = old.lstat()  # never through a symlink, and only regular files we could have archived here
            if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff:
                old.unlink()
        except OSError:
            continue


def on_true(ctx: Ctx) -> None:
    settings = ctx.settings
    options = transfer_options(settings)
    pushed = ctx.ledger(LEDGER)
    files = [Path(name) for name in ctx.payload]
    failures = Failures()
    try:
        if files:
            ctx.event(f"pushing {len(files)} file(s) to {settings['dest']}", count=len(files), dest=settings["dest"])
        for index, path in enumerate(files):
            if not path.is_file():
                continue  # moved or deleted since the check
            key = ctx.file_key(path)
            if settings["after"] == "keep" and key in pushed:
                continue
            if ctx.remaining <= 0:
                failures.note(TransferFailed("no time left for the rest of this queue (raise action_timeout)"))
                break
            # A fair share of what is left, so one slow upload cannot starve the rest of the queue
            # (`file_timeout` caps it harder). A file that fails or runs out of its share is logged, and the
            # queue carries on; the failure is raised at the end so the poll still reports it.
            budget = file_budget(ctx.remaining, len(files) - index, settings["file_timeout"])
            try:
                size = path.stat().st_size
                started = time.monotonic()
                remote = ctx.transfer.push(path, settings["dest"], marker=settings["marker"],
                                           resume=settings["resume"], deadline=time.time() + budget, **options)
            except TransferAuthFailed:
                # A wrong password or refused key is permanent; trying the rest of the queue would repeat the
                # same failed login (and burn lockout budget). Let the scheduler park the watch at once.
                raise
            except (TransferFailed, CommandFailed, OSError) as exc:
                failures.note(exc)
                ctx.event(f"pushing {path.name} failed ({exc}); the rest of the queue is still tried",
                          level="WARNING", name=path.name, dest=settings["dest"])
                continue
            duration = time.monotonic() - started
            marker = settings["marker"]
            verified = ", sha256 marker verified" if marker == "sha256" else (
                f", {marker} marker written" if marker != "none" else "")
            ctx.event(f"pushed {path.name} ({format_bytes(size)}) in {duration:.1f}s{verified}",
                      remote=remote, size=size, duration=round(duration, 3))
            if settings["after"] == "delete":
                path.unlink()
            elif settings["after"] == "archive":
                _archive(path, Path(settings["archive_dir"]), settings["keep_for"])
            else:
                pushed.add(key)
    except Exception as exc:
        failures.note(exc)
    failures.raise_if_any()
