"""Detached service control for the cli: asking a running service to stop, starting one detached.

Extracted from cli.py unchanged in behavior; the start/stop/restart *commands* stay in cli.py
and call these. `fail` is output.fail (no cli <-> service_control cycle).
"""

from __future__ import annotations

import socket
import subprocess
import sys
import tempfile
import time
from typing import TYPE_CHECKING, Any

import rich_click as click

from watchglass import platform
from watchglass.output import fail
from watchglass.paths import PathError, Paths, ensure_private_dir, write_json_atomic
from watchglass.runner import DRAIN_GRACE, KILL_GRACE
from watchglass.statusview import (
    local_service_problem,
    local_service_running,
    read_runtime_service_owner,
    read_service_status,
)

if TYPE_CHECKING:
    from watchglass.cli import App


def _request_stop(paths: Paths, timeout: float, *, owner: dict[str, Any] | None = None) -> bool:
    """Ask the current local service to stop and wait for it to release ownership."""
    if owner is None:
        owner = read_runtime_service_owner(paths)
    if owner:
        write_json_atomic(paths.stop_request, {"pid": owner["pid"], "locked_at": owner["locked_at"]})
    else:
        # Older services accept a request based on its file timestamp.
        paths.stop_request.write_text(str(time.time()), encoding="utf-8")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not local_service_running(paths):
            return True
        replacement = read_runtime_service_owner(paths)
        if replacement and replacement != owner:
            return True
        time.sleep(0.2)
    return False


def _stop_service(paths: Paths, timeout: float, *, owner: dict[str, Any] | None = None) -> None:
    if owner is None:
        owner = read_runtime_service_owner(paths)
    problem = local_service_problem(paths)
    if problem:
        fail(problem)
    if read_runtime_service_owner(paths) != owner:
        fail("the service changed while preparing to stop it; check watchglass status")
    try:
        stopped = _request_stop(paths, timeout, owner=owner)
    except OSError as exc:
        fail(f"could not request a service stop: {exc}")
    if not stopped:
        fail(f"the service did not stop within {timeout:g}s; see: watchglass logs --since 5m")


_DAEMON_START_TIMEOUT = 10.0


def _start_detached(app: App, only: tuple[str, ...] = ()) -> None:
    """Launch the current install and wait for this child's running status and service lock."""
    paths = app.paths
    previous = read_service_status(paths)
    host = socket.gethostname()
    command = [sys.executable, "-m", "watchglass", "--config", str(app.config_path.absolute()), "run"]
    for name in only:
        command.extend(("--watch", name))
    try:
        ensure_private_dir(paths.runtime)
        # A file preserves early CLI errors without leaving a pipe attached to the long-running service.
        with tempfile.TemporaryFile(dir=paths.runtime) as errors:
            child = subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=errors, start_new_session=True,
            )
            deadline = time.monotonic() + _DAEMON_START_TIMEOUT
            ready = False
            try:
                while time.monotonic() < deadline and child.poll() is None:
                    status = read_service_status(paths)
                    if (
                        status != previous
                        and status.get("running")
                        and status.get("pid") == child.pid
                        and status.get("host") == host
                        and local_service_running(paths)
                    ):
                        ready = True
                        click.echo(f"watchglass service started (pid {child.pid})")
                        return
                    time.sleep(0.1)
                exit_code = child.poll()
            finally:
                if not ready and child.poll() is None:
                    child.terminate()
                    try:
                        child.wait(timeout=KILL_GRACE + DRAIN_GRACE + 5.0)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait()
            errors.seek(0)
            detail = errors.read().decode("utf-8", errors="replace").strip()
    except (OSError, PathError) as exc:
        fail(f"could not start the watchglass service: {exc}")
    if detail:
        fail(detail)
    if exit_code is not None:
        fail(f"the service exited before startup (exit code {exit_code}); see: watchglass logs --since 5m")
    fail(f"the service did not start within {_DAEMON_START_TIMEOUT:g}s; see: watchglass logs --since 5m")


def _require_detached_support() -> None:
    if platform.IS_WINDOWS:
        fail("detached start and restart require POSIX; use watchglass install on Windows")
