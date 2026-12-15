"""`watchglass kit`: the transfer tools for command hooks, as their own click group.

cli.py registers this group with `cli.add_command(kit)`; the commands themselves moved here
verbatim (modulo _fail -> output.fail).
"""

from __future__ import annotations

import os

import rich_click as click

from watchglass import transfer
from watchglass.clitypes import DURATION
from watchglass.ctx import CommandFailed
from watchglass.output import fail


def _scp_options(function):
    """The scp options every `watchglass kit` transfer accepts."""
    decorators = [
        click.option("--protocol", type=click.Choice(transfer.PROTOCOLS), default="scp", show_default=True,
                     help="scp: the classic protocol, which scp-only servers accept (adds -O on OpenSSH 9+). "
                     "sftp: needs OpenSSH 9+, and is required for two remote endpoints."),
        click.option("--password-env", metavar="VAR",
                     help="Name of the environment variable holding the password (given to scp through SSH_ASKPASS; "
                     "never pass the password itself). Default: key authentication only (BatchMode)."),
        click.option("--password-mode", type=click.Choice(transfer.PASSWORD_MODES), default="askpass", show_default=True,
                     help="askpass: the password goes through SSH_ASKPASS. conpty: type it at a Windows "
                     "pseudo-console instead, for servers that refuse askpass (needs password_env and Windows, "
                     "where pywinpty installs by default; watchglass[conpty] still works as an alias)."),
        click.option("--identity", type=click.Path(dir_okay=False), help="Private key file for ssh -i (only this key is offered)."),
        click.option("--known-hosts", type=click.Path(dir_okay=False),
                     help="known_hosts file to check the host key against. Unknown host keys are always refused."),
        click.option("--port", type=click.IntRange(1, 65535), help="ssh port for user@host:path endpoints (scp -P)."),
        click.option("--preserve-mtime", is_flag=True,
                     help="scp -p: the destination carries the source's modification and access times, and its "
                          "mode bits. Needed by anything that diffs two trees by mtime; a destination that refuses "
                          "the times only warns. Default: the destination gets the transfer time."),
        click.option("--ssh-option", "ssh_options", multiple=True, metavar="OPTION",
                     help='An ssh option passed as -o OPTION, e.g. "ProxyJump=bastion" (repeatable).'),
        click.option("--timeout", type=DURATION, metavar="DURATION", help='Give up after this long, e.g. "10m". Default: no limit (a command hook\'s own timeout still stops it).'),
    ]
    for decorator in reversed(decorators):
        function = decorator(function)
    return function


def _scp(protocol, password_env, password_mode, identity, known_hosts, port, ssh_options, preserve_mtime, timeout) -> transfer.ScpOptions:
    extra = tuple(item for option in ssh_options for item in ("-o", option))
    try:
        return transfer.ScpOptions(
            protocol=protocol,
            password_env=password_env,
            password_mode=password_mode,
            identity=identity,
            known_hosts=known_hosts,
            port=port,
            ssh_options=extra,
            preserve_mtime=preserve_mtime,
            timeout=timeout,
        )
    except ValueError as exc:
        raise click.UsageError(str(exc)) from None


def _kit_run(action) -> None:
    if os.environ.get("WATCHGLASS_HOOK") == "check":
        fail("a check must not transfer files; do it in an action (watchglass kit tcp-open is fine in a check)")
    try:
        result = action()
    except ValueError as exc:
        raise click.UsageError(str(exc)) from None
    except (CommandFailed, transfer.TransferFailed) as exc:
        fail(str(exc))
    except OSError as exc:
        fail(f"{exc.strerror or exc}: {exc.filename}" if exc.filename else str(exc))
    if result is not None:
        click.echo(str(result))


@click.group()
def kit() -> None:
    """Tools for command hooks: scp transfers and reachability checks (what Python hooks get as ctx.transfer).

    Each subcommand prints its result on stdout and, on failure, the reason on stderr. Endpoints are local
    paths, user@host:path or scp://user@host:port/path; host keys must already be known. Exit status: 0 on
    success, 1 on failure, 2 for bad usage. See: watchglass docs transfers.
    """


@kit.command(name="copy")
@click.argument("source")
@click.argument("destination")
@_scp_options
def kit_copy(source: str, destination: str, **scp) -> None:
    """Copy one file from SOURCE to DESTINATION with scp (at least one of them remote). Prints nothing.

    Exit status: 0, 1 if scp failed, 2 for bad usage.
    """
    options = _scp(**scp)
    _kit_run(lambda: transfer.copy(source, destination, options=options))


@kit.command(name="pull")
@click.argument("remote")
@click.argument("local_dir", type=click.Path(file_okay=False))
@click.option("--size", type=click.IntRange(0), help="Fail unless the pulled file has exactly this many bytes.")
@click.option("--sha256", metavar="HEX", help="Fail unless the pulled file has this sha256; also lets an identical existing file count as done.")
@click.option("--on-conflict", type=click.Choice(transfer.CONFLICTS), default="skip-identical", show_default=True,
              help="When LOCAL_DIR already has the name: skip-identical (no-op if --sha256 matches, else fail), "
              "rename (NAME-1.ext), overwrite.")
@click.option("--resume", is_flag=True,
              help="Continue an unfinished .NAME.part from an earlier attempt (needs protocol=sftp), instead of "
              "discarding it.")
@_scp_options
def kit_pull(remote: str, local_dir: str, size: int | None, sha256: str | None, on_conflict: str, resume: bool,
             **scp) -> None:
    """Copy REMOTE into LOCAL_DIR through a hidden .NAME.part file, verify it, then rename it. Prints the final path.

    Exit status: 0, 1 if the copy or a check failed (nothing is left behind), 2 for bad usage.
    """
    options = _scp(**scp)
    _kit_run(lambda: transfer.pull(remote, local_dir, size=size, sha256=sha256, on_conflict=on_conflict,
                                  resume=resume, options=options))


@kit.command(name="push")
@click.argument("path", type=click.Path(dir_okay=False))
@click.argument("remote_dir")
@click.option("--marker", type=click.Choice(transfer.MARKERS), default="sha256", show_default=True,
              help="After the file, upload NAME.sha256 (sha256sum format) as a completion marker, or none.")
@click.option("--resume", is_flag=True,
              help="Continue a partial file an earlier attempt left on the destination (needs protocol=sftp), "
              "for a server that refuses to overwrite it.")
@_scp_options
def kit_push(path: str, remote_dir: str, marker: str, resume: bool, **scp) -> None:
    """Upload PATH into REMOTE_DIR (user@host:dir), then its .sha256 marker. Prints the remote path.

    Exit status: 0, 1 if scp failed, 2 for bad usage.
    """
    options = _scp(**scp)
    # `push` here is the transfer function, not a method on some other language's object
    _kit_run(lambda: transfer.push(path, remote_dir, marker=marker, resume=resume, options=options))  # pi-lens-ignore: python-cross-language-method


@kit.command(name="tcp-open")
@click.argument("host")
@click.option("--port", type=click.IntRange(1, 65535), default=22, show_default=True, help="TCP port to try.")
@click.option("--timeout", type=DURATION, default="5s", show_default=True, metavar="DURATION", help="How long to wait for the connection.")
def kit_tcp_open(host: str, port: int, timeout: float) -> None:
    """Check whether HOST accepts TCP connections on --port. Prints open or closed.

    Exit status: 0 if open, 1 if closed or unreachable, 2 for bad usage.
    """
    opened = transfer.tcp_open(host, port, timeout)
    click.echo("open" if opened else "closed")
    raise SystemExit(0 if opened else 1)
