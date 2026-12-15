"""Login-service installation helpers for the cli: systemd on POSIX, Task Scheduler on Windows.

The install/uninstall *commands* stay in cli.py (they are click surface); the machinery they
drive lives here. `fail` is output.fail, injected by import so there is no cli <-> install cycle.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

import rich_click as click

from watchglass import installcheck, platform, systemd, winsched
from watchglass.output import fail

if TYPE_CHECKING:
    from watchglass.cli import App


def _systemctl_or_fail(*args: str) -> None:
    try:
        completed = systemd.systemctl(*args)
    except OSError as exc:
        fail(f"cannot run systemctl: {exc}")
    if completed.returncode != 0:
        fail(f"systemctl --user {' '.join(args)} failed ({completed.returncode}): {completed.stderr.strip()}")


def _on_windows() -> bool:
    return platform.IS_WINDOWS


def _last_line(text: str) -> str:
    lines = [line for line in text.strip().splitlines() if line.strip()]
    return lines[-1] if lines else "no details"


def _shell_reason(result: subprocess.CompletedProcess[str]) -> str:
    """What PowerShell last said, preferring its error stream: never a bare `no details` (issue 32)."""
    for stream in (result.stderr, result.stdout):
        tail = _last_line(stream)
        if tail != "no details":
            return tail
    return f"exit code {result.returncode}"


def _install_windows(app: App, dry_run: bool) -> None:
    custom_config = app.config_path.resolve() if app.config_path != app.paths.config_file else None
    executable = winsched.pythonw()
    arguments = winsched.run_arguments(custom_config)
    register = winsched.register_script(executable, arguments)
    shortcut = winsched.shortcut_script(executable, arguments)
    if dry_run:
        click.echo("would run in PowerShell:\n")
        click.echo(register)
        click.echo("\nand, if Task Scheduler refuses and no task exists, create a Startup-folder shortcut:\n")
        click.echo(shortcut)
        return
    result = winsched.run_powershell(register)
    registered = result.returncode == 0
    recovered = False
    if not registered:
        state = winsched.run_powershell(winsched.task_state_script())
        answer = state.stdout.strip()
        if answer == "present":
            # The task is there even though the script reported a problem: keeping it is the only way to
            # avoid two autostart entries racing for the same state at logon (issue 32).
            registered = recovered = True
            winsched.run_powershell(winsched.remove_shortcut_script())
        elif answer != "absent":
            fail(
                f"Task Scheduler refused ({_shell_reason(result)}), and whether the task exists could not be "
                f"checked ({_shell_reason(state)}); not creating a Startup-folder shortcut, because two autostart "
                "entries would race. Remove or fix the task, then try again"
            )
    if registered:
        started = winsched.run_powershell(winsched.start_script())
        if started.returncode == 0:
            started_text = "started it"
        else:
            started_text = (
                f"could not start it now ({_shell_reason(started)}); it will start at the next logon"
            )
        if recovered:
            click.echo(
                f"Task Scheduler reported a problem ({_shell_reason(result)}), but the task "
                f"'{winsched.TASK_NAME}' is registered; {started_text}"
            )
        else:
            click.echo(
                f"registered Task Scheduler task '{winsched.TASK_NAME}' (at logon, restarted on failure); "
                f"{started_text}"
            )
    else:
        click.echo(f"Task Scheduler refused ({_shell_reason(result)}); using a Startup-folder shortcut instead")
        fallback = winsched.run_powershell(shortcut)
        if fallback.returncode != 0:
            fail(f"could not create the Startup-folder shortcut either: {_shell_reason(fallback)}")
        click.echo("created a Startup-folder shortcut (watchglass.lnk) and started watchglass")
    click.echo("check it with: watchglass status")


def _install_problem(force: bool) -> str | None:
    """Why the login service would break, or None (see watchglass.installcheck)."""
    argv = installcheck.service_check_argv()
    if not force:
        caches, temp = installcheck.uv_cache_dirs(os.environ), Path(tempfile.gettempdir())
        reason = installcheck.transient_reason(Path(sys.prefix), cache_dirs=caches, temp_dir=temp)
        reason = reason or installcheck.transient_reason(
            Path(argv[0]), cache_dirs=caches, temp_dir=temp, subject="the program the login service would run"
        )
        if reason is not None:
            return (
                f"{reason}, and the login service would stop working when it disappears. Install watchglass for good "
                "with `uv tool install watchglass` and run `watchglass install` from there (or pass --force)."
            )
    problem = installcheck.verify_command(argv, os.environ)
    if problem is not None:
        return f"the login service would run a command that does not work: {problem}"
    return None
