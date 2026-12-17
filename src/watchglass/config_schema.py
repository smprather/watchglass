"""Configuration schema: the Key tables every config file is validated against, and the
ObserverConfig they produce.

Pure data plus the Command value type, split out of config.py so the parsers there read as
parsing only. config.py imports these names back, so `watchglass.config.WATCH_KEYS` and friends
keep meaning the same objects.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from watchglass import platform
from watchglass.transfer import CONFLICTS, MARKERS, PROBES, PROTOCOLS


@dataclass(frozen=True)
class Command:
    """A command hook: argv runs directly; shell runs through the platform shell (or the watch's `shell`)."""

    argv: tuple[str, ...] | None = None
    shell: str | None = None

    def to_argv(self, shell: Sequence[str] | None = None) -> list[str]:
        if self.shell is not None:
            return platform.shell_argv(self.shell, shell)
        return list(self.argv or ())

    def display(self) -> str:
        return self.shell if self.shell is not None else shlex.join(self.argv or ())


@dataclass(frozen=True)
class ExitCodes:
    true: tuple[int, ...] = (0,)
    false: tuple[int, ...] = (1,)
    unknown: tuple[int, ...] = ()


@dataclass(frozen=True)
class Key:
    """One scalar config key. `doc` is the source for `watchglass docs config`."""

    name: str
    kind: str
    default: Any
    doc: str
    defaultable: bool = False


WATCH_KEYS = (
    Key("description", "str", "", "One line shown in `status` and logs."),
    Key("enabled", "bool", True, "`false` parks the watch: loaded and validated, never polled."),
    Key(
        "interval",
        "interval",
        60.0,
        "Wait between the end of one poll and the start of the next. Minimum 1s.",
        True,
    ),
    Key(
        "initial_condition",
        "bool",
        False,
        "The condition before the first answer after the service starts.",
        True,
    ),
    Key("check_timeout", "interval", 60.0, "Deadline for the check.", True),
    Key("action_timeout", "interval", 60.0, "Deadline for each action.", True),
    Key(
        "max_failures",
        "int",
        0,
        "Consecutive failed polls before the watch goes offline. 0 (the default) disables the limit, so a "
        "transient failure never takes the watch offline: it keeps polling with backoff. Set a positive value "
        "for a circuit-breaker.",
        True,
    ),
    Key(
        "max_auth_failures",
        "int",
        1,
        "Consecutive rejections of the credential or host key before the watch is parked offline at once "
        "(no trial polls: retrying cannot succeed and burns lockout budget). 0 disables the immediate park.",
        True,
    ),
    Key("retry_after", "interval", None, "While offline, make one trial poll this often.", True),
    Key(
        "retry_base",
        "interval",
        None,
        "While offline, the first trial poll waits this long and every failed trial doubles it, up to "
        "`retry_after`, which it never exceeds. Default: `retry_after` flat, the fixed cadence watchglass had.",
        True,
    ),
    Key("python_dependencies", "str_list", (), "PEP 508 requirements for watch.py, installed by uv."),
    Key(
        "shell",
        "argv",
        None,
        "Program and leading arguments that run string hooks, e.g. [\"pwsh\", \"-NoProfile\", \"-Command\"]. "
        "Default: /bin/sh -c on POSIX, Windows PowerShell on Windows.",
        True,
    ),
    Key(
        "recipe",
        "str",
        None,
        "Use a built-in recipe (`pull`, `push` or `mirror`) instead of hooks of your own; it is configured in "
        "[settings]. See `watchglass docs recipes`.",
    ),
)

WATCH_TABLES = {
    "hooks": "Hooks implemented as commands: hook name = string (run by the shell: /bin/sh -c, or Windows PowerShell) or list (run directly).",
    "check_exit_codes": "Exit-code mapping for a command check: true, false, unknown (lists of 0-255).",
    "environment": "Extra environment variables for this watch's hooks.",
    "settings": "Free-form plugin parameters: ctx.settings in Python, WATCHGLASS_SETTING_* for commands.",
    "observe": "Event sources the service keeps running for this watch, one [observe.<name>] table each; "
    "see `watchglass docs observers`.",
}

OBSERVER_KINDS = ("command", "files", "remote_files")
DEFAULT_IGNORE = (".*", "*.tmp", "*.part", "*~")

OBSERVER_KEYS = (
    Key(
        "kind",
        "str",
        None,
        "Required. `command`: a long-running program; each line it prints is an event. "
        "`files`: a local directory; each settled file is an event. "
        "`remote_files`: a directory on another host, watched over one ssh connection.",
    ),
    Key("wake", "bool", True, "Poll the watch as soon as an event arrives (unless it is backing off or offline)."),
    Key(
        "command",
        "command",
        None,
        "kind = command, required: the program. A list runs directly (a relative program is resolved against the "
        "watch directory); a string runs through the watch's `shell`.",
    ),
    Key("stdin", "str", None, "kind = command: text written to the program's standard input once at start; then stdin is closed."),
    Key(
        "heartbeat_timeout",
        "interval",
        None,
        "kind = command or remote_files: restart when no line (heartbeats included) arrives for this long. "
        "Default: none for command, 3 × `heartbeat` for remote_files.",
    ),
    Key(
        "path",
        "str",
        None,
        "kind = files, required: the directory to observe. Relative to the watch directory; `~` and environment "
        "variables are expanded.",
    ),
    Key("pattern", "str", "*", "kind = files or remote_files: report only file names matching this glob."),
    Key(
        "ignore",
        "str_list",
        DEFAULT_IGNORE,
        "kind = files or remote_files: never report file names matching any of these globs.",
    ),
    Key("recursive", "bool", False, "kind = files: also observe subdirectories."),
    Key(
        "settle",
        "duration",
        10.0,
        "kind = files or remote_files: report a file once its size and modification time have not changed for "
        "this long and it was last modified at least this long ago.",
    ),
    Key(
        "marker",
        "str",
        "none",
        "kind = files: `sha256` reports a file only once NAME.sha256 beside it (sha256sum format) matches it; the "
        "markers themselves are never reported. `none`: no markers.",
    ),
    Key("remote", "str", None, "kind = remote_files, required: `user@host`, or a Host alias from ~/.ssh/config."),
    Key(
        "dir",
        "str",
        None,
        "kind = remote_files, required: the remote directory (not recursive). `~` and relative paths are "
        "relative to the remote home directory.",
    ),
    Key("interval", "interval", 2.0, "kind = remote_files: rescan this often (at once on inotify, where the host has it)."),
    Key("checksum", "bool", True, "kind = remote_files: compute each file's sha256 on the remote host (event key `sha256`)."),
    Key("heartbeat", "interval", 30.0, "kind = remote_files: the remote watcher prints a heartbeat after this long without output."),
    Key(
        "remote_python",
        "str",
        "auto",
        "kind = remote_files: the remote Python 3.6+ that runs the watcher. `auto`: /usr/bin/python3 if it exists, "
        "else python3 from the remote PATH.",
    ),
    Key("port", "int", None, "kind = remote_files: the ssh port (default: ssh's own, normally 22)."),
    Key(
        "identity",
        "str",
        None,
        "kind = remote_files: a private key file for ssh -i; ssh then offers only this key (IdentitiesOnly=yes). "
        "Relative to the watch directory; `~` and environment variables are expanded.",
    ),
    Key(
        "ssh_options",
        "str_list",
        (),
        'kind = remote_files: extra ssh arguments, placed before watchglass\'s own, e.g. ["-o", "ProxyJump=bastion"].',
    ),
    Key(
        "ssh_command",
        "argv",
        None,
        'kind = remote_files: the ssh program and leading arguments. Default: ["ssh"].',
    ),
    Key(
        "skip_ledger",
        "str",
        None,
        "kind = remote_files: a ledger of this watch (ctx.ledger(name)) whose keys \"path|size|mtime\" are files "
        "already handled; they are neither hashed nor reported again, which keeps reconnects cheap.",
    ),
)
_OBSERVER_KIND_KEYS = {
    "command": ("command", "stdin", "heartbeat_timeout"),
    "files": ("path", "pattern", "ignore", "recursive", "settle", "marker"),
    "remote_files": (
        "remote",
        "dir",
        "pattern",
        "ignore",
        "settle",
        "interval",
        "checksum",
        "heartbeat",
        "heartbeat_timeout",
        "remote_python",
        "port",
        "identity",
        "ssh_options",
        "ssh_command",
        "skip_ledger",
    ),
}
_OBSERVER_REQUIRED = {"command": ("command",), "files": ("path",), "remote_files": ("remote", "dir")}
_OBSERVER_NON_EMPTY = ("path", "remote", "dir", "remote_python")
_OBSERVER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")


@dataclass(frozen=True)
class ObserverConfig:
    """One [observe.<name>] table. Only the keys of its kind are meaningful."""

    name: str
    kind: str
    wake: bool = True
    command: Command | None = None
    stdin: str | None = None
    heartbeat_timeout: float | None = None
    path: Path | None = None
    pattern: str = "*"
    ignore: tuple[str, ...] = DEFAULT_IGNORE
    recursive: bool = False
    settle: float = 10.0
    remote: str | None = None
    dir: str | None = None
    interval: float = 2.0
    checksum: bool = True
    heartbeat: float = 30.0
    remote_python: str = "auto"
    port: int | None = None
    identity: Path | None = None
    ssh_options: tuple[str, ...] = ()
    ssh_command: tuple[str, ...] | None = None
    skip_ledger: str | None = None
    skip_checkpoint: str | None = None  # kind = remote_tree: the checkpoint (ctx.checkpoint) holding its expected state
    marker: str = "none"


RECIPES = ("pull", "push", "mirror")
RECIPE_AFTER = ("delete", "archive", "keep")
DIRECTIONS = ("push", "pull")  # the mirror recipe: push = local_dir -> remote:remote_dir, pull = the reverse
ON_MISSING = ("skip", "fail")  # the pull recipe: what a reported file that is gone from the source gets
_SSH_SETTINGS = (
    Key("port", "int", None, "ssh port (default: ssh's own, normally 22)."),
    Key("identity", "str", None, "Private key file (ssh -i; only this key is offered). Relative to the watch directory."),
    Key("known_hosts", "str", None, "known_hosts file for host keys (default: ~/.ssh/known_hosts). Relative to the watch directory."),
    Key("ssh_options", "str_list", (), 'Extra ssh/scp arguments, e.g. ["-o", "ProxyJump=bastion"].'),
)
RECIPE_SETTINGS: dict[str, tuple[Key, ...]] = {
    "pull": (
        Key("remote", "str", None, "Required. The source host: `user@host` or a Host alias from ~/.ssh/config."),
        Key(
            "remote_dir",
            "str",
            None,
            "Required. The directory to watch on the source host (not recursive; `~` and relative paths start at "
            "the remote home).",
        ),
        Key(
            "local_dir",
            "str",
            None,
            "Required. Where pulled files go (the staging folder). Relative to the watch directory; `~` and "
            "environment variables are expanded.",
        ),
        Key("pattern", "str", "*", "Pull only file names matching this glob."),
        Key("ignore", "str_list", DEFAULT_IGNORE, "Never pull file names matching any of these globs."),
        Key("settle", "duration", 10.0, "A remote file must be unchanged this long before it is pulled."),
        Key("protocol", "str", "scp", "`scp` (classic; scp-only servers accept it) or `sftp` (needed for `resume`)."),
        Key("checksum", "bool", True, "Compute sha256 on the source host and verify every pull against it."),
        Key(
            "on_conflict",
            "str",
            "rename",
            "When local_dir already holds a different file of that name (a newer version arrived before the old "
            "one was pushed): `rename` the new one to NAME-1.ext, `overwrite` the old one, or `skip-identical` (fail).",
        ),
        Key(
            "on_missing",
            "str",
            "skip",
            "When a file the watcher reported is gone from the source by the time it is pulled (the producer "
            "moved, renamed or deleted it): `skip` logs a WARNING, records it in the ledger `skipped` and lets "
            "the poll succeed, so the event is acknowledged and the queue behind it keeps moving; `fail` keeps "
            "the strict behavior (the poll fails and the event is retried whenever the watch polls).",
        ),
        Key(
            "file_timeout",
            "duration",
            0.0,
            "Cap one file's transfer. 0 gives each file an equal share of what is left of `action_timeout`, so "
            "one slow file cannot starve the queue; a positive value caps every file harder.",
        ),
        Key(
            "resume",
            "bool",
            False,
            "Continue an unfinished `.NAME.part` from an earlier attempt instead of discarding it and starting "
            "over: needs `protocol = \"sftp\"` and `checksum = true` (scp itself cannot resume). A resumed file "
            "is verified like any other; if it does not verify, it is pulled again from the start.",
        ),
        Key(
            "part_max_age",
            "duration",
            7 * 86400.0,
            "Delete `.NAME.part` files older than this from `local_dir` after a successful pull (a killed "
            "transfer leaves one); 0 disables the cleanup.",
        ),
        Key(
            "delete_remote",
            "bool",
            False,
            "Delete each file from the source host once its copy in local_dir is verified (size and sha256) and "
            "recorded. Only an unchanged regular file directly in remote_dir is deleted. Needs checksum = true.",
        ),
        Key(
            "delete_retry",
            "duration",
            600.0,
            "With delete_remote: retry a delete that failed (permissions, host away) after this long.",
        ),
        Key("remote_python", "str", "auto", "The source host's Python 3.6+ (see `watchglass docs observers`)."),
        *_SSH_SETTINGS,
        Key("ssh_command", "argv", None, 'The ssh program for the observer. Default: ["ssh"].'),
    ),
    "push": (
        Key(
            "local_dir",
            "str",
            None,
            "Required. The folder whose files are pushed. Relative to the watch directory; `~` and environment "
            "variables are expanded.",
        ),
        Key("dest", "str", None, "Required. The destination directory: `user@host:dir` or `scp://user@host:port/dir`."),
        Key("pattern", "str", "*", "Push only file names matching this glob."),
        Key("ignore", "str_list", DEFAULT_IGNORE, "Never push file names matching any of these globs."),
        Key("settle", "duration", 10.0, "A file must be unchanged this long before it is pushed."),
        Key(
            "file_timeout",
            "duration",
            0.0,
            "Cap one file's upload (and its marker). 0 gives each file an equal share of what is left of "
            "`action_timeout`, so one slow file cannot starve the queue; a positive value caps every file harder.",
        ),
        Key("protocol", "str", "scp", "`scp` (classic; scp-only servers accept it) or `sftp`."),
        Key("password_env", "str", None, "Name of the environment variable holding the destination password."),
        Key(
            "password_mode",
            "str",
            "askpass",
            "`askpass` (the password goes through SSH_ASKPASS) or `conpty` (type it at a Windows pseudo-console, "
            "for servers that refuse askpass; needs `password_env` and Windows, where pywinpty is a default "
            "dependency (watchglass[conpty] is an alias).",
        ),
        Key(
            "resume",
            "bool",
            False,
            "Continue a partial file an earlier attempt left on the destination, with sftp's reput, when its "
            "server refuses to overwrite: needs `protocol = \"sftp\"` and `marker = \"sha256\"` (the marker is "
            "what verifies the finished file on the receiving side).",
        ),
        *_SSH_SETTINGS,
        Key("marker", "str", "sha256", "`sha256`: upload NAME.sha256 after each file as a completion marker; `none`."),
        Key("after", "str", "delete", "After a push: `delete` the local file, `archive` it, or `keep` it (a ledger remembers it)."),
        Key("archive_dir", "str", None, "With after = \"archive\": where pushed files go. Relative to the watch directory."),
        Key("keep_for", "duration", 7 * 86400.0, "With after = \"archive\": delete archived files after this long."),
        Key(
            "reachable_probe",
            "str",
            "tcp",
            "`tcp` (host:port accepts a TCP connection) or `banner` (it also sends an SSH banner within "
            "`reachable_timeout`: use it when a VPN or tunnel accepts TCP while the far side is not usable yet).",
        ),
        Key("reachable_host", "str", None, "Host to probe before pushing (default: the host in `dest`; set it when `dest` uses a Host alias)."),
        Key("reachable_port", "int", None, "Port to probe (default: `port`, else 22)."),
        Key("reachable_timeout", "duration", 5.0, "How long the probe waits. No answer means unknown: files wait, nothing fails."),
    ),
    "mirror": (
        Key("direction", "str", None, "Required. `push`: `local_dir` is the source and `remote:remote_dir` the destination; `pull`: the reverse."),
        Key("remote", "str", None, "Required. The other side's host: `user@host` or a Host alias from ~/.ssh/config."),
        Key("remote_dir", "str", None, "Required. The directory on `remote` (`~` and relative paths start at the remote home; a mirror pull must give it absolutely, because the watcher reports absolute paths the plan is matched against)."),
        Key(
            "local_dir",
            "str",
            None,
            "Required. The local directory. Relative to the watch directory; `~` and environment variables are expanded.",
        ),
        Key(
            "delete",
            "bool",
            False,
            "Propagate the source's deletions: a path the mirror synced that the source no longer has is removed "
            "from the destination. The destination is never scanned, so a file that pre-dated the mirror is never "
            "removed; and a walk that did not finish never deletes anything.",
        ),
        Key("ignore", "str_list", (), "Never mirror names matching any of these globs; a matching directory is pruned at the walk."),
        Key(
            "mtime_tolerance",
            "duration",
            2.0,
            "Two files whose sizes match and whose mtimes differ by no more than this are the same file "
            "(FAT and NTFS round mtimes to two seconds).",
        ),
        Key(
            "settle",
            "duration",
            0.0,
            "A file modified this recently is deferred: it is neither copied nor treated as deleted. `0` copies "
            "it even while it is still being written (a partial download is copied and then copied again as it "
            "grows); set a value longer than the pause between writes to mirror a live folder.",
        ),
        Key(
            "file_timeout",
            "duration",
            0.0,
            "Cap one file's transfer. 0 gives each file an equal share of what is left of `action_timeout`, so "
            "one slow file cannot starve the rest; a positive value caps every file harder.",
        ),
        Key("protocol", "str", "scp", "`scp` (classic; scp-only servers accept it) or `sftp`."),
        Key(
            "resume",
            "bool",
            False,
            "Continue an interrupted push instead of re-uploading from zero: needs `protocol = \"sftp\"` and "
            "`direction = \"push\"`. watchglass uploads to a hidden temp next to the target, verifies the temp's "
            "sha256 on the destination before continuing it, and renames it into place only when the whole file "
            "verifies. Needs Python 3.6+ and **key authentication** on the destination for watchglass's remote "
            "helper (`password_env`/`password_mode` are not used by that helper; on a password-only destination "
            "use `settle`); large files are hashed on both sides, so `action_timeout` may need raising.",
        ),
        Key("password_env", "str", None, "Name of the environment variable holding the destination password."),
        Key(
            "password_mode",
            "str",
            "askpass",
            "`askpass` (the password goes through SSH_ASKPASS) or `conpty` (type it at a Windows pseudo-console, "
            "for servers that refuse askpass; needs `password_env` and Windows, where pywinpty is a default "
            "dependency (watchglass[conpty] is an alias).",
        ),
        Key(
            "part_max_age",
            "duration",
            7 * 86400.0,
            "Delete `.NAME.part` files older than this from `local_dir` after a successful pull (a killed "
            "transfer leaves one); 0 disables the cleanup.",
        ),
        Key("remote_python", "str", "auto", "The remote host's Python 3.6+ (see `watchglass docs observers`)."),
        *_SSH_SETTINGS,
        Key("ssh_command", "argv", None, 'The ssh program for the remote watcher. Default: ["ssh"].'),
        Key("reachable_host", "str", None, "Host to probe (default: `remote`; set it when `remote` is a Host alias)."),
        Key("reachable_port", "int", None, "Port to probe (default: `port`, else 22)."),
        Key("reachable_timeout", "duration", 5.0, "How long the probe waits. No answer means unknown: files wait, nothing fails."),
    ),
}
_RECIPE_REQUIRED = {
    "pull": ("remote", "remote_dir", "local_dir"),
    "push": ("local_dir", "dest"),
    "mirror": ("direction", "remote", "remote_dir", "local_dir"),
}
_RECIPE_PATHS = ("local_dir", "identity", "known_hosts", "archive_dir")
_RECIPE_CHOICES = {"protocol": PROTOCOLS, "marker": MARKERS, "after": RECIPE_AFTER, "on_conflict": CONFLICTS, "on_missing": ON_MISSING, "direction": DIRECTIONS, "reachable_probe": PROBES}


GLOBAL_KEYS = (
    Key(
        "watch_dirs",
        "path_list",
        None,
        "Directories whose subdirectories are watches. Earlier entries win name clashes. "
        "Default: $XDG_CONFIG_HOME/watchglass/watches.",
    ),
    Key("reload_interval", "interval", 5.0, "Master tick: how often config changes are picked up."),
    Key(
        "environment_file",
        "str",
        None,
        "A dotenv file re-read before every hook, so a changed password or environment variable applies "
        "without a restart. Relative paths are relative to this config; `~` and environment variables expand. "
        "On Linux this is the hot source for `password_env`; on Windows `setx` values are also read from the "
        "registry.",
    ),
    Key("alert_command", "command", None, "Run when a watch goes offline, comes back online, or is degraded by repeated failures."),
)

GLOBAL_TABLES = {
    "defaults": "Default values for defaultable watch keys.",
    "environment": "Extra environment variables for every hook.",
    "log": "Log rotation and output capture limits.",
}

LOG_KEYS = (
    Key("max_bytes", "int", 10_000_000, "Rotate the log at this size."),
    Key("backups", "int", 10, "Rotated log files kept."),
    Key(
        "capture_bytes",
        "int",
        65_536,
        "Per stream (stdout, stderr) captured into a log record; longer output keeps head and tail.",
    ),
)
