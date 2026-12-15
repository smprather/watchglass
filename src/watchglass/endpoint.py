"""Transfer endpoints and argv construction: parsing, escaping, and the scp/sftp command lines.

Split out of transfer.py so endpoint parsing and the OpenSSH string matching that turns an
endpoint into a command line live in one focused module. transfer.py imports all of this back
(plus re-exports it) and keeps the options dataclass, the askpass machinery, and execution.
The transfer exceptions live here too, because the argv builders raise them (an unnameable
remote path, an sftp version too old): one definition, re-exported by transfer.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from watchglass import platform

if TYPE_CHECKING:
    from watchglass.transfer import ScpOptions

SCP_DEFAULTS = (
    "-o",
    "StrictHostKeyChecking=yes",
    "-o",
    "ConnectTimeout=15",
    "-o",
    "ServerAliveInterval=15",
    "-o",
    "ServerAliveCountMax=3",
)

_DRIVE = re.compile(r"^[A-Za-z]:[\\/]")
_URI = re.compile(r"scp://(?:([^@/]+)@)?([^:/@]+)(?::(\d+))?/(.*)", re.S)
_VERSION = re.compile(r"OpenSSH_(?:for_Windows_)?(\d+)\.(\d+)")
_SAFE = re.compile(r"[A-Za-z0-9_./:@%+,=-]")


def escape_remote_path(path: str) -> str:
    """Backslash-escape a remote path for scp, whose classic protocol hands it to the remote shell.

    Backslashes are the one form that works in both protocols (spike 2026-10-02: single quotes fail in both).
    A leading `~/` (or a lone `~`) is kept so that it still means the remote home.
    """
    if path == "~":
        return path
    prefix = "~/" if path.startswith("~/") else ""
    rest = path[len(prefix) :]
    return prefix + "".join(char if _SAFE.fullmatch(char) else "\\" + char for char in rest)


def remote_path_arg(path: str, *, classic: bool, source: bool, windows: bool = platform.IS_WINDOWS) -> str:
    """A remote path as scp needs it on the command line.

    SFTP takes the plain path. The classic protocol hands it to the remote shell: on POSIX backslash escapes
    work both ways; Windows' scp turns backslashes into slashes, so a pull uses `?` for each special character
    (scp's own name check accepts glob matches; size and sha256 checks catch a wrong match) and a push quotes.
    """
    if not classic:
        return path
    if not windows:
        return escape_remote_path(path)
    prefix = "~/" if path.startswith("~/") else ""
    rest = path[len(prefix) :]
    if all(_SAFE.fullmatch(char) for char in rest):
        return path
    if source:
        return prefix + "".join(char if _SAFE.fullmatch(char) else "?" for char in rest)
    if "'" not in rest:
        return f"{prefix}'{rest}'"
    if not any(char in rest for char in '"$`\\'):
        return f'{prefix}"{rest}"'
    raise TransferFailed(
        f"cannot name {path!r} for scp's classic protocol on Windows (it holds both kinds of quotes or $ ` \\); "
        'rename the file or use protocol = "sftp"'
    )


def _local_arg(path: str) -> str:
    head = re.split(r"[\\/]", path, maxsplit=1)[0]
    if ":" in head and not _DRIVE.match(path):
        return "./" + path  # scp would read "name:with:colons" as host "name"
    return path


def _operand(end: Endpoint, *, classic: bool, source: bool) -> str:
    if not end.remote:
        return _local_arg(end.path)
    who = f"{end.user}@{end.host}" if end.user else str(end.host)
    return f"{who}:{remote_path_arg(end.path, classic=classic, source=source)}"


class TransferFailed(Exception):
    """A transfer could not be attempted or verified. (scp itself failing raises watchglass.CommandFailed.)"""


class TransferMismatch(TransferFailed):
    """A pulled file's size or sha256 differs from what was expected (usually: it changed after it was reported)."""


class TransferMissing(TransferFailed):
    """A pull's remote source is gone (withdrawn after it was listed or reported); retrying it cannot help."""


class TransferAuthFailed(TransferFailed):
    """The destination rejected this machine's credential or host key; retrying cannot help (issue 24).

    `permanent_reason` is `authentication failed` or `host key verification failed`. The hooks that run a
    recipe report it to the scheduler, which parks the watch at once and makes no trial polls; a human fixes
    the credential or known_hosts, then runs `watchglass enable`.
    """

    def __init__(
        self,
        argv: Sequence[str] | str,
        returncode: int,
        stderr: str,
        permanent_reason: str,
    ) -> None:
        self.argv = argv
        self.returncode = returncode
        self.stderr = stderr
        self.permanent_reason = permanent_reason
        shown = argv if isinstance(argv, str) else " ".join(argv)
        tail = stderr.strip().splitlines()[-5:]
        detail = f"; stderr: {' | '.join(tail)}" if tail else ""
        super().__init__(f"command exited {returncode}: {shown}{detail}")


@dataclass(frozen=True)
class Endpoint:
    """One side of a transfer: a local path, or a path on `host` (`user@host:path` or `scp://user@host:port/path`)."""

    path: str
    host: str | None = None
    user: str | None = None
    port: int | None = None
    uri: bool = False

    @property
    def remote(self) -> bool:
        return self.host is not None

    @property
    def name(self) -> str:
        return self.path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]

    def scp_arg(self) -> str:
        """The endpoint as people write it (in messages and results). scp_argv builds scp's own operands."""
        if not self.remote:
            return self.path
        who = f"{self.user}@{self.host}" if self.user else str(self.host)
        if self.uri:
            port = f":{self.port}" if self.port else ""
            return f"scp://{who}{port}/{self.path}"
        return f"{who}:{self.path}"

    def child(self, name: str) -> Endpoint:
        """This endpoint taken as a directory, with `name` inside it."""
        if not self.remote:
            return replace(self, path=str(Path(self.path) / name))
        if not self.path:
            return replace(self, path=name)
        return replace(self, path=self.path.rstrip("/") + "/" + name)


def parse_endpoint(text: str) -> Endpoint:
    """`scp://[user@]host[:port]/path`, `[user@]host:path` (a colon before any slash), or a local path."""
    if not text:
        raise ValueError("an endpoint must not be empty")
    if text.startswith("scp://"):
        match = _URI.fullmatch(text)
        if not match:
            raise ValueError(f"{text!r} is not scp://[user@]host[:port]/path")
        user, host, port, path = match.groups()
        return Endpoint(path=path, host=host, user=user, port=int(port) if port else None, uri=True)
    if _DRIVE.match(text):
        return Endpoint(path=text)  # C:\data or C:/data: a Windows drive, not host "C"
    before, colon, after = text.partition(":")
    user, _, host = before.rpartition("@")
    if colon and host and "/" not in before and "\\" not in host:  # DOMAIN\user@host:path is remote
        return Endpoint(path=after, host=host, user=user or None)
    return Endpoint(path=text)


def parse_openssh_version(text: str) -> tuple[int, int] | None:
    match = _VERSION.search(text)
    return (int(match.group(1)), int(match.group(2))) if match else None


_VERSIONS: dict[str, tuple[int, int]] = {}


def openssh_version(ssh: str = "ssh") -> tuple[int, int] | None:
    """The local OpenSSH version from `ssh -V` (cached per program once known), or None if it cannot be told."""
    if ssh in _VERSIONS:
        return _VERSIONS[ssh]
    try:
        completed = subprocess.run(
            [ssh, "-V"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=15,
            creationflags=platform.NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None  # not cached: a busy or briefly missing ssh is asked again next time
    version = parse_openssh_version(completed.stderr + completed.stdout)
    if version is not None:
        _VERSIONS[ssh] = version
    return version


def _ssh_beside(scp: str) -> str:
    """The ssh program that belongs to this scp (same directory when scp is a path)."""
    path = Path(scp)
    if not platform.has_path_separator(scp):
        return "ssh"
    return str(path.with_name("ssh" + path.suffix))


def _sftp_beside(scp: str) -> str:
    """The sftp program that belongs to this scp (scp itself cannot resume a partial file)."""
    path = Path(scp)
    if not platform.has_path_separator(scp):
        return "sftp"
    return str(path.with_name("sftp" + path.suffix))


def _quoted_for_sftp(path: str) -> str:
    """A path for sftp's batch parser, which splits on whitespace but honours double quotes and backslashes.

    A control character in the name is refused: sftp reads its batch one command per line, so a newline would
    smuggle in a second command, and nothing else in a name needs to reach that parser unescaped.
    """
    if any(ord(char) < 32 or ord(char) == 127 for char in path):
        raise TransferFailed(
            f"{path!r} cannot be transferred over sftp: its name holds a control character, which sftp's batch "
            "would read as another command; use protocol = \"scp\", or rename it"
        )
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _unescaped_for_sftp(path: str) -> str:
    """`path` as sftp may print it: a backslash escapes the character after it (so `\\"` is `"`)."""
    out: list[str] = []
    escaped = False
    for char in path:
        if escaped:
            out.append(char)
            escaped = False
        elif char == "\\":
            escaped = True
        else:
            out.append(char)
    return "".join(out)


def sftp_argv(host: Endpoint, options: ScpOptions, batch: Path | None = None) -> list[str]:
    """The sftp command line for one run (reget continues a pull, reput a push; scp does neither).

    sftp takes the scp options it shares (-o, -i, -P, -F is part of ssh_options) and reads its commands from
    `batch`. The program is the `sftp` beside `scp_command[0]`, so a watch that names its scp names its sftp.
    With `batch=None` sftp stays interactive: its batch mode suppresses the password prompt that
    `password_mode = "conpty"` has to answer, so that mode types the command at the `sftp>` prompt instead.
    """
    argv = [_sftp_beside(options.scp_command[0]), *options.ssh_options]
    argv += ["-o", "NumberOfPasswordPrompts=1"] if options.password_env else ["-o", "BatchMode=yes"]
    if options.known_hosts is not None:
        argv += known_hosts_option(options.known_hosts)
    if options.identity is not None:
        argv += ["-i", str(options.identity), "-o", "IdentitiesOnly=yes"]
    port = options.port if options.port is not None else host.port
    if port is not None:
        argv += ["-P", str(port)]
    if options.preserve_mtime:
        argv.append("-p")
    argv.append("-q")
    if batch is not None:
        argv += ["-b", str(batch)]
    name = f"{host.user}@{host.host}" if host.user else str(host.host)
    return [*argv, name]


def sftp_reget_batch(source: Endpoint, part: Path) -> str:
    """The sftp batch that continues `part` from the remote file (reget resumes from the local size)."""
    return f"reget {_quoted_for_sftp(source.path)} {_quoted_for_sftp(str(part))}\n"


def sftp_reput_batch(local: Path, target: Endpoint) -> str:
    """The sftp batch that continues `target` on the destination from `local` (reput resumes from its size)."""
    return f"reput {_quoted_for_sftp(str(local))} {_quoted_for_sftp(target.path)}\n"


def sftp_put_batch(local: Path, target: Endpoint) -> str:
    """The sftp batch that uploads `local` to `target`, replacing whatever is there."""
    return f"put {_quoted_for_sftp(str(local))} {_quoted_for_sftp(target.path)}\n"


def _shown(version: tuple[int, int] | None) -> str:
    return "of unknown version" if version is None else f"OpenSSH {version[0]}.{version[1]}"


def known_hosts_option(path: str | os.PathLike[str]) -> list[str]:
    """The ssh option that checks host keys against `path` (quoted: ssh splits option values at spaces)."""
    return ["-o", f'UserKnownHostsFile="{Path(path).as_posix()}"']


def with_known_hosts(ssh_options: Sequence[str], known_hosts: str | os.PathLike[str] | None) -> list[str]:
    """ssh_options plus the known_hosts check: what the remote_files observer and the pull recipe's deletes use."""
    return [*ssh_options, *(known_hosts_option(known_hosts) if known_hosts else [])]


def scp_argv(
    source: Endpoint,
    destination: Endpoint,
    options: ScpOptions,
    version: tuple[int, int] | None,
) -> list[str]:
    """The scp command line for one copy (see the module docs for every option)."""
    if not (source.remote or destination.remote):
        raise ValueError("a transfer needs at least one remote endpoint (user@host:path or scp://user@host/path)")
    both = source.remote and destination.remote
    if options.protocol == "sftp" and (version is None or version < (9, 0)):
        raise TransferFailed(f'protocol = "sftp" needs OpenSSH 9.0 or newer; this scp is {_shown(version)}')
    if both and options.protocol != "sftp":
        raise TransferFailed(
            'copying between two remote hosts needs protocol = "sftp": with the classic scp protocol, '
            "scp -3 reports success even when the destination host fails"
        )
    if both and options.password_env:
        raise TransferFailed(
            "copying between two remote hosts needs key authentication on both; password_env is not supported "
            "with two remote endpoints (copy through a local folder instead)"
        )
    argv = [*options.scp_command, *options.ssh_options, *SCP_DEFAULTS]
    argv += ["-o", "NumberOfPasswordPrompts=1"] if options.password_env else ["-o", "BatchMode=yes"]
    if options.known_hosts is not None:
        argv += known_hosts_option(options.known_hosts)
    if options.identity is not None:
        argv += ["-i", str(options.identity), "-o", "IdentitiesOnly=yes"]
    port = options.port
    if port is None:
        ports = {end.port for end in (source, destination) if end.remote and end.port}
        if len(ports) > 1:
            raise TransferFailed(f"the two hosts use different ports ({', '.join(map(str, sorted(ports)))}); scp takes one -P")
        port = ports.pop() if ports else None
    if port is not None:
        argv += ["-P", str(port)]
    if options.preserve_mtime:
        argv.append("-p")
    if options.protocol == "scp" and version is not None and version >= (9, 0):
        argv.append("-O")
    if both:
        argv.append("-3")
    classic = options.protocol == "scp"
    return [*argv, "--", _operand(source, classic=classic, source=True), _operand(destination, classic=classic, source=False)]
