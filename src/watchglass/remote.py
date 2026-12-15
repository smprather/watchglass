"""Running watchglass's remote helper on another host over ssh. Stdlib only.

The `remote_files` observer and the `pull` recipe (which runs in the Python worker, where watchdog is not
available) both build their ssh command lines here.
"""

from __future__ import annotations

import json
import os
import shlex
from collections.abc import Mapping, Sequence
from importlib import resources
from typing import Any

AUTO_PYTHON = (
    "sh -c 'if [ -x /usr/bin/python3 ]; then exec /usr/bin/python3 \"$@\"; else exec python3 \"$@\"; fi' sh -u -"
)
SSH_DEFAULTS = (
    "-T",
    "-o",
    "BatchMode=yes",
    "-o",
    "ConnectTimeout=15",
    "-o",
    "ServerAliveInterval=15",
    "-o",
    "ServerAliveCountMax=3",
    # No connection sharing: a ControlPersist master would outlive the ssh watchglass stops and hold its pipes.
    "-o",
    "ControlMaster=no",
    "-o",
    "ControlPath=none",
    # Host-key checking stays strict even if the user's own ssh config says otherwise: under
    # BatchMode=yes an `ask` policy could never answer anyway, and user ssh_options cannot weaken
    # this (ssh_option_problem rejects a non-yes StrictHostKeyChecking there).
    "-o",
    "StrictHostKeyChecking=yes",
)

# Options a watch config may not smuggle into ssh_options: ssh keeps the first value and user options
# come before SSH_DEFAULTS, so these could silently disable host-key checking or execute a local
# command at poll time. Deliberately allowed: ProxyJump (the documented bastion path; the jump host's
# and target's keys are still verified) and -F (ssh reads the user's own config by default anyway).
_FORBIDDEN_SSH_OPTIONS = {
    "userknownhostsfile": "redirects where host keys are trusted from (use known_hosts = ... instead)",
    "globalknownhostsfile": "redirects where host keys are trusted from (use known_hosts = ... instead)",
    "proxycommand": "runs a local command at poll time (use ProxyJump for a bastion)",
    "localcommand": "runs a local command at poll time",
    "securitykeyprovider": "loads a helper program ssh executes",
    "pkcs11provider": "loads a shared library into ssh",
}


def ssh_option_problem(options: Sequence[str]) -> str | None:
    """Why these user ssh_options are refused, or None when they are safe to pass to ssh/scp."""
    index = 0
    while index < len(options):
        token = options[index]
        if token == "-E":
            return "-E (ssh's own log file) grows without bound behind a wedged connection; watchglass logs ssh failures itself"
        pair = None
        if token == "-o" and index + 1 < len(options):
            pair = options[index + 1]
            index += 1
        elif token.startswith("-o") and len(token) > 2:
            pair = token[2:]
        if pair:
            key, _, value = pair.partition("=")
            lowered = key.strip().lower()
            if lowered in _FORBIDDEN_SSH_OPTIONS:
                return f"{key} {_FORBIDDEN_SSH_OPTIONS[lowered]}"
            if lowered == "stricthostkeychecking" and value.strip().lower() not in ("yes", "true", "on", "1", ""):
                return f"{key}={value} disables host-key checking (that is what known_hosts = ... is for)"
            if lowered == "permitlocalcommand" and value.strip().lower() not in ("no", "false", "off", "0", ""):
                return f"{key}={value} allows LocalCommand execution"
            if lowered == "updatehostkeys" and value.strip().lower() not in ("no", "false", "off", "0", ""):
                return f"{key}={value} rewrites the user's known_hosts with unverified keys"
        index += 1
    return None


def _ssh_base(
    *,
    port: int | None,
    identity: str | os.PathLike[str] | None,
    ssh_options: Sequence[str],
    ssh_command: Sequence[str] | None,
) -> list[str]:
    """The ssh options every remote call shares (the helper launcher and a batched command alike)."""
    argv = [*(ssh_command or ("ssh",)), *ssh_options, *SSH_DEFAULTS]
    if port is not None:
        argv += ["-p", str(port)]
    if identity is not None:
        argv += ["-i", str(identity), "-o", "IdentitiesOnly=yes"]
    return argv


def ssh_argv(
    remote: str,
    *,
    port: int | None = None,
    identity: str | os.PathLike[str] | None = None,
    ssh_options: Sequence[str] = (),
    ssh_command: Sequence[str] | None = None,
    remote_python: str = "auto",
) -> list[str]:
    """The ssh command line that runs the remote helper (its source comes on stdin). User ssh_options come first."""
    python = AUTO_PYTHON if remote_python == "auto" else f"{shlex.quote(remote_python)} -u -"
    base = _ssh_base(port=port, identity=identity, ssh_options=ssh_options, ssh_command=ssh_command)
    return [*base, "--", remote, python]


def ssh_run_argv(
    remote: str,
    command: str,
    *,
    port: int | None = None,
    identity: str | os.PathLike[str] | None = None,
    ssh_options: Sequence[str] = (),
    ssh_command: Sequence[str] | None = None,
) -> list[str]:
    """The ssh command line that runs `command` in the remote login shell: batched remote work, no helper.

    Keep `command` short: one ssh argument carries it, and Windows caps a command line near 32k characters.
    """
    base = _ssh_base(port=port, identity=identity, ssh_options=ssh_options, ssh_command=ssh_command)
    return [*base, "--", remote, command]


def watcher_source(options: Mapping[str, Any]) -> str:
    """The remote helper's source with its options prepended as an assignment (ASCII: json escapes the rest)."""
    source = resources.files("watchglass").joinpath("remote_watcher.py").read_text(encoding="utf-8")
    return f"WATCHGLASS_REMOTE_ARGS = {json.dumps(json.dumps(options))}\n{source}"
