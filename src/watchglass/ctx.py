"""The API a watch's Python hooks receive. Stdlib only: this runs inside plugin environments.

Every public member is documented here; `watchglass docs ctx` is generated from these docstrings.
"""

from __future__ import annotations

import contextlib
import glob as _glob
import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, cast

from watchglass import platform
from watchglass.alertstore import record_alert_file
from watchglass.durations import parse_duration
from watchglass.paths import quarantine
from watchglass.protocol import clip
from watchglass.rejections import rejection_reason

if TYPE_CHECKING:
    from watchglass.transfer import Transfer

Emit = Callable[[dict[str, Any]], None]
LEDGER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")  # ledger and checkpoint names (config.py validates skip_ledger with it)
_HEADLINE_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})


class Unknown(Exception):
    """Raise from check() to answer "unknown" with a reason that goes into the log."""

    def __init__(self, reason: str = "") -> None:
        super().__init__(reason)
        self.reason = reason


class PermanentFailure(Exception):
    """Raise from a hook to take the watch offline until an operator enables it."""


class CommandFailed(Exception):
    """Raised by Ctx.run() when a command exits nonzero and check=True.

    `permanent_reason` is set when stderr is an ssh/scp rejection (a wrong credential or host key): retrying
    cannot help, so the scheduler parks the watch at once instead of backing off (issue 24).
    """

    def __init__(self, argv: Sequence[str] | str, returncode: int, stderr: str) -> None:
        self.argv = argv
        self.returncode = returncode
        self.stderr = stderr
        self.permanent_reason = rejection_reason(stderr)
        shown = argv if isinstance(argv, str) else " ".join(argv)
        tail = stderr.strip().splitlines()[-5:]
        detail = f"; stderr: {' | '.join(tail)}" if tail else ""
        super().__init__(f"command exited {returncode}: {shown}{detail}")


class LedgerReadOnly(Exception):
    """Raised when a check tries to change a ledger. Checks must only observe."""


class LedgerCorrupt(Exception):
    """A ledger file exists but cannot be read. The message names the file to fix or delete."""


class CheckpointReadOnly(Exception):
    """Raised when a check tries to save or clear a checkpoint. Checks must only observe."""


class CheckpointCorrupt(Exception):
    """A checkpoint file exists but cannot be read. The message names the file to fix or delete."""


def ledger_file(data_dir: Path, name: str) -> Path:
    """Where ledger `name` of a watch is stored (data_dir is the watch's persistent data directory)."""
    return data_dir / "ledgers" / f"{name}.json"


def checkpoint_file(data_dir: Path, name: str) -> Path:
    """Where checkpoint `name` of a watch is stored (data_dir is the watch's persistent data directory)."""
    return data_dir / "checkpoints" / f"{name}.json"


def as_text(value: str | bytes | None) -> str:
    """Captured output as text (subprocess leaves bytes in TimeoutExpired even in text mode)."""
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _bak_path(path: Path) -> Path:
    return path.parent / (path.name + ".bak")


def _write_bak(path: Path) -> None:
    """Copy the current file to `<name>.bak` (the last good generation) before a save replaces it.

    Best effort: a failed backup never fails the save itself. A corrupt main file then recovers
    from the backup instead of raising forever, with the corrupt bytes quarantined beside it.
    """
    if not path.is_file():
        return
    bak = _bak_path(path)
    temp = path.parent / f".{bak.name}.tmp"
    try:
        temp.write_bytes(path.read_bytes())
        platform.replace(temp, bak)
    except OSError:
        with contextlib.suppress(FileNotFoundError):
            temp.unlink()


class Ledger:
    """A persistent set of string keys, each stamped with the time it was added.

    Stored as JSON and rewritten atomically on every add() and discard(), so a
    crash mid-loop keeps everything recorded so far. With `expire` (seconds),
    entries older than that are treated as absent and pruned on the next write.
    Beware: if the thing a key stands for can still be seen after its entry
    expires, the watch will act on it again. A long queue is written once
    instead of once per key by wrapping the loop in `with ledger.batch():`.
    """

    def __init__(self, path: Path, *, expire: float | None = None, writable: bool = True) -> None:
        self.path = path
        self.expire = expire
        self.writable = writable
        self._entries = self._load()
        self._deferred = 0
        self._dirty = False

    def _load(self) -> dict[str, float]:
        try:
            return self._read_entries(self.path)
        except LedgerCorrupt as first:
            # A corrupt main file recovers its last good generation when there is one; the corrupt
            # bytes are quarantined for manual recovery instead of raising on every poll forever.
            bak = _bak_path(self.path)
            if not bak.exists():
                raise first
            try:
                recovered = self._read_entries(bak)
            except LedgerCorrupt:
                raise first from None
            quarantine(self.path)
            return recovered

    def _read_entries(self, path: Path) -> dict[str, float]:
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except OSError as exc:  # permissions, a directory in its place, EIO: docs promise LedgerCorrupt
            raise LedgerCorrupt(
                f"ledger file {path} is unreadable ({exc.strerror or exc}); "
                "fix its permissions, or delete it to start with an empty ledger"
            ) from exc
        try:
            entries = json.loads(text)["entries"]
            return {str(key): float(stamp) for key, stamp in entries.items()}
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            raise LedgerCorrupt(
                f"ledger file {path} is unreadable ({type(exc).__name__}: {exc}); "
                "fix it, or delete it to start with an empty ledger"
            ) from exc

    def _fresh(self, stamp: float, now: float) -> bool:
        return self.expire is None or stamp >= now - self.expire

    def _live(self) -> dict[str, float]:
        if self.expire is None:
            return self._entries
        now = time.time()
        return {key: stamp for key, stamp in self._entries.items() if self._fresh(stamp, now)}

    def __contains__(self, key: object) -> bool:
        stamp = self._entries.get(key)  # type: ignore[call-overload]
        return stamp is not None and self._fresh(stamp, time.time())

    def __len__(self) -> int:
        return len(self._live())

    def __iter__(self) -> Iterator[str]:
        return iter(sorted(self._live()))

    def added_at(self, key: str) -> datetime | None:
        """When key was added (UTC), or None if it is absent or expired."""
        stamp = self._entries.get(key)
        if stamp is None or not self._fresh(stamp, time.time()):
            return None
        return datetime.fromtimestamp(stamp, tz=timezone.utc)

    def add(self, key: str) -> None:
        """Add key (or refresh its timestamp) and save immediately (unless a batch() is open)."""
        self._check_writable()
        if not isinstance(key, str):
            raise TypeError(f"ledger keys must be strings, got {type(key).__name__}")
        self._entries[key] = time.time()
        self._save_soon()

    def discard(self, key: str) -> None:
        """Remove key if present and save immediately (unless a batch() is open)."""
        self._check_writable()
        if self._entries.pop(key, None) is not None:
            self._save_soon()

    @contextlib.contextmanager
    def batch(self) -> Generator[None, None, None]:
        """Defer saving to the end of the block: one rewrite (and fsync) for a whole queue.

        A crash inside the block loses only what the block recorded, which the watch re-derives: a file that
        was already pulled and recorded again is verified and skipped. The block still saves when it raises,
        so what it finished before the error stays recorded. Nested blocks save at the outermost exit.
        """
        self._deferred += 1
        try:
            yield
        finally:
            self._deferred -= 1
            if self._deferred == 0 and self._dirty:
                self._dirty = False
                self._save()

    def _save_soon(self) -> None:
        if self._deferred:
            self._dirty = True
        else:
            self._save()

    def _check_writable(self) -> None:
        if not self.writable:
            raise LedgerReadOnly(f"{self.path.name}: a check must not change a ledger; do it in an action")

    def _save(self) -> None:
        self._entries = dict(self._live())
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        _write_bak(self.path)  # the generation being replaced becomes the recovery backup
        fd, temp = tempfile.mkstemp(dir=self.path.parent, prefix=f".{self.path.name}.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"version": 1, "entries": self._entries}, handle, indent=1, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            platform.replace(temp, self.path)
            platform.fsync_parent(self.path.parent)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temp)
            raise


class Checkpoint:
    """A persistent JSON document a check may read and only an action may replace.

    The whole document is rewritten by save() — right for a listing or a cursor, wrong for per-key churn
    (a ledger is for that). Values must be JSON: anything else raises TypeError and leaves the old document
    untouched. With `writable=False` (a check) save() and clear() raise CheckpointReadOnly. The usual
    pattern is *promote on success*: the check reads the document and proposes work, and the action saves it
    as each unit succeeds, so an interrupted action repeats nothing and a restart only retries what is left.
    """

    def __init__(self, path: Path, *, writable: bool = True) -> None:
        self.path = path
        self.writable = writable
        self.value: Any = self._load()

    def _load(self) -> Any:
        try:
            return self._read_value(self.path)
        except CheckpointCorrupt as first:
            bak = _bak_path(self.path)
            if not bak.exists():
                raise first
            try:
                recovered = self._read_value(bak)
            except CheckpointCorrupt:
                raise first from None
            quarantine(self.path)
            return recovered

    def _read_value(self, path: Path) -> Any:
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as exc:  # as for a ledger: docs promise CheckpointCorrupt, not a bare OSError
            raise CheckpointCorrupt(
                f"checkpoint file {path} is unreadable ({exc.strerror or exc}); "
                "fix its permissions, or delete it to start with no checkpoint"
            ) from exc
        try:
            return json.loads(text)
        except ValueError as exc:
            raise CheckpointCorrupt(
                f"checkpoint file {path} is unreadable ({type(exc).__name__}: {exc}); "
                "fix it, or delete it to start with no checkpoint"
            ) from exc

    def save(self, document: Any) -> None:
        """Replace the document and save it immediately (JSON; the whole file is rewritten)."""
        self._check_writable()
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        _write_bak(self.path)
        fd, temp = tempfile.mkstemp(dir=self.path.parent, prefix=f".{self.path.name}.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(document, handle, indent=1, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            platform.replace(temp, self.path)
            platform.fsync_parent(self.path.parent)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temp)
            raise
        self.value = document

    def clear(self) -> None:
        """Forget the checkpoint (delete its file and its recovery backup)."""
        self._check_writable()
        self.path.unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            _bak_path(self.path).unlink(missing_ok=True)
        self.value = None

    def _check_writable(self) -> None:
        if not self.writable:
            raise CheckpointReadOnly(f"{self.path.name}: a check must not change a checkpoint; do it in an action")


class Ctx:
    """Everything a hook receives. See `watchglass docs ctx`.

    Attributes: watch (name), hook (which hook is running), poll_id (on every
    log record of this poll), condition (before the answer in check, after it
    in actions), payload (what check returned with its answer; actions only), events (observer events delivered with this poll, oldest first; see watchglass docs observers),
    settings (the [settings] table), watch_dir (also the working directory),
    log (a logging.Logger whose records land in watchglass's log).
    """

    def __init__(
        self,
        *,
        watch: str,
        hook: str,
        poll_id: str,
        condition: bool,
        payload: Any,
        settings: Mapping[str, Any],
        watch_dir: Path,
        data_dir: Path,
        run_dir: Path,
        deadline: float,
        capture_bytes: int = 65_536,
        emit: Emit | None = None,
        shell: Sequence[str] | None = None,
        events: Sequence[Mapping[str, Any]] | None = None,
        alerts_file: Path | None = None,
    ) -> None:
        self.watch = watch
        self.hook = hook
        self.poll_id = poll_id
        self.condition = condition
        self.payload = payload
        self.events: list[dict[str, Any]] = [dict(event) for event in events or ()]
        self.settings = settings
        self.watch_dir = watch_dir
        self.log = logging.getLogger(f"watchglass.watch.{watch}")
        self._data_dir = data_dir
        self._run_dir = run_dir
        self._alerts_file = alerts_file if alerts_file is not None else Path(data_dir).parent / "alerts.json"
        self._deadline = deadline
        self._capture_bytes = capture_bytes
        self._emit = emit or (lambda message: None)
        self._shell = list(shell) if shell else None

    @property
    def data_dir(self) -> Path:
        """Persistent storage for this watch; created on first access."""
        self._data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        return self._data_dir

    @property
    def run_dir(self) -> Path:
        """Run-only scratch space, deleted when the watchglass process exits; created on first access."""
        self._run_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        return self._run_dir

    @property
    def remaining(self) -> float:
        """Seconds left before this hook's timeout (0 once the deadline has passed)."""
        return self._remaining()

    @property
    def transfer(self) -> Transfer:
        """scp transfers (copy, pull, push) and tcp_open, logged like ctx.run; see `watchglass docs transfers`."""
        from watchglass.transfer import Transfer

        return Transfer(
            base=self.watch_dir,
            report=self._report_transfer,
            remaining=self._remaining,
            writable=self.hook != "check",
            warn=self.log.warning,
        )

    def _report_transfer(
        self, argv: list[str], exit_code: int | None, timed_out: bool, duration: float, stdout: str, stderr: str
    ) -> None:
        self._report(argv, False, exit_code, timed_out, duration, stdout, stderr)

    def _remaining(self) -> float:
        return max(self._deadline - time.time(), 0.0)

    def run(
        self,
        argv: Sequence[str | os.PathLike[str]] | str,
        *,
        timeout: float | None = None,
        check: bool = True,
        input: str | None = None,
        env: Mapping[str, str] | None = None,
        cwd: str | os.PathLike[str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run a command and log it (command, exit code, duration, output).

        argv: a list runs directly (a relative program is resolved against the watch directory, and on
        Windows scripts get their interpreter, as for list hooks); a string runs through the watch's
        `shell`, or the platform shell. stdin is /dev/null unless `input` is given. `timeout` defaults to (and is capped
        at) the hook's remaining time; on expiry subprocess.TimeoutExpired is
        raised. With check=True a nonzero exit raises CommandFailed.
        """
        shell = isinstance(argv, str)
        args: str | list[str] = argv if isinstance(argv, str) else [os.fspath(item) for item in argv]
        remaining = self._remaining()
        limit = remaining if timeout is None else min(timeout, remaining)
        started = time.monotonic()
        full_argv = (
            platform.shell_argv(args, self._shell)
            if isinstance(args, str)
            else platform.command_argv(args, Path(cwd) if cwd is not None else self.watch_dir)
        )
        process = platform.start_process(
            full_argv,
            cwd=cwd if cwd is not None else self.watch_dir,
            env={**os.environ, **(env or {})},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        # Output streams through capped readers (never buffered whole in memory), stdin is written
        # on its own thread, and a timeout stops the whole process tree, not just the direct child.
        out = platform.CappedPipeReader(cast(IO[bytes], process.popen.stdout), self._capture_bytes)
        err = platform.CappedPipeReader(cast(IO[bytes], process.popen.stderr), self._capture_bytes)
        out.start()
        err.start()
        writer: threading.Thread | None = None
        if input is not None:
            payload = input.encode("utf-8") if isinstance(input, str) else input

            def feed() -> None:
                try:
                    cast(IO[bytes], process.popen.stdin).write(payload)
                except (BrokenPipeError, OSError):
                    pass
                finally:
                    with contextlib.suppress(OSError):
                        cast(IO[bytes], process.popen.stdin).close()

            writer = threading.Thread(target=feed, daemon=True)
            writer.start()
        else:
            with contextlib.suppress(OSError):
                cast(IO[bytes], process.popen.stdin).close()
        timed_out = False
        try:
            process.popen.wait(timeout=max(limit, 0.0))
        except subprocess.TimeoutExpired:
            timed_out = True
            process.terminate()
            try:
                process.popen.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                process.kill()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    process.popen.wait(timeout=2.0)
        for reader in (out, err):
            reader.join(timeout=2.0)
        if writer is not None:
            writer.join(timeout=2.0)
        stdout, _ = out.text()
        stderr, _ = err.text()
        returncode = process.popen.returncode
        if returncode is None:
            # Still alive after SIGKILL and a bounded wait (uninterruptible sleep): report a
            # synthetic timeout exit instead of hanging or fabricating a signal death.
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.popen.wait(timeout=10.0)
            returncode = process.popen.returncode
        self._report(args, shell, returncode, timed_out, time.monotonic() - started, stdout, stderr)
        if timed_out:
            raise subprocess.TimeoutExpired(args, limit, output=stdout, stderr=stderr)
        if returncode is None:
            raise CommandFailed(args, 124, stderr or "process did not exit after being killed")
        completed = subprocess.CompletedProcess(full_argv, returncode, stdout=stdout, stderr=stderr)
        if check and completed.returncode != 0:
            raise CommandFailed(args, completed.returncode, completed.stderr)
        return completed

    def _report(
        self,
        args: str | list[str],
        shell: bool,
        exit_code: int | None,
        timed_out: bool,
        duration: float,
        stdout: str,
        stderr: str,
    ) -> None:
        stdout_text, stdout_cut = clip(stdout, self._capture_bytes)
        stderr_text, stderr_cut = clip(stderr, self._capture_bytes)
        self._emit(
            {
                "type": "command",
                "argv": args,
                "shell": shell,
                "exit_code": exit_code,
                "timed_out": timed_out,
                "duration": round(duration, 3),
                "stdout": stdout_text,
                "stderr": stderr_text,
                "stdout_truncated": stdout_cut,
                "stderr_truncated": stderr_cut,
            }
        )

    def event(self, message: str, *, level: str = "INFO", **fields: Any) -> None:
        """Write a headline: one plain-language line about what happened.

        Unlike `ctx.log`, which is for detail, a headline is the story the operator should read at normal
        verbosity ("found export-1.tar.gz (4.1 GB) on relay1"). A headline at WARNING or above is shown even at
        the quiet level, so failures must use that level. `level` is case-insensitive and must be one of DEBUG,
        INFO, WARNING, ERROR or CRITICAL; anything else raises rather than being silently demoted. Keys become
        searchable JSON fields.
        """
        name = level.upper()
        if name not in _HEADLINE_LEVELS:
            raise ValueError(f"invalid headline level {level!r}: use {', '.join(sorted(_HEADLINE_LEVELS))}")
        self._emit({"type": "event", "level": name, "message": message, "fields": fields})

    def alert(self, message: str) -> None:
        """Record a persistent alert and keep polling: the watch row turns `degraded` until acknowledged.

        Use it for a failure that is quarantined rather than fatal - the watch has already decided what to do
        with the bad item, and stopping the schedule would let healthy items queue up behind it. The alert is
        appended to the watch's `alerts.json` (surviving restarts), logged as a `watch.alert` record at
        WARNING (so it shows at the quiet verbosity), and runs `alert_command` with
        `WATCHGLASS_ALERT_EVENT=degraded`. `watchglass ack <watch>` clears it. Not allowed in `check`: a
        check only observes, and `watchglass poll --dry-run` runs real checks.
        """
        text = message.strip()
        if not text:
            raise ValueError("ctx.alert needs a message")
        if self.hook == "check":
            raise RuntimeError("ctx.alert is not allowed in check: alert from an action (on_true, on_false, ...)")
        record_alert_file(self._alerts_file, text, hook=self.hook, poll_id=self.poll_id, watch=self.watch)
        self._emit({"type": "alert", "message": text})

    def ledger(self, name: str, expire: str | float | None = None) -> Ledger:
        """Open the persistent ledger `name` (letters, digits, '_', '.', '-').

        `expire` is a duration ("90d"); entries older than that are forgotten.
        Read-only inside check().
        """
        if not LEDGER_NAME.fullmatch(name):
            raise ValueError(f"invalid ledger name {name!r}: use letters, digits, '_', '.', '-'")
        seconds = None if expire is None else parse_duration(expire)
        # One live instance per name in this ctx: two handles with separate snapshots used to lose
        # each other's adds on the second save (the last wholesale overwrite wins).
        cache: dict[tuple[str, float | None], Ledger] = self.__dict__.setdefault("_ledgers", {})
        key = (name, seconds)
        if key not in cache:
            cache[key] = Ledger(ledger_file(self._data_dir, name), expire=seconds, writable=self.hook != "check")
        return cache[key]

    def checkpoint(self, name: str) -> Checkpoint:
        """Open the persistent checkpoint `name` (letters, digits, '_', '.', '-').

        A JSON document that survives the process: a check reads it, and only an action saves or clears it.
        Save it as each unit of work succeeds, so a killed poll retries only what is left. Read-only inside
        check().
        """
        if not LEDGER_NAME.fullmatch(name):
            raise ValueError(f"invalid checkpoint name {name!r}: use letters, digits, '_', '.', '-'")
        cache: dict[str, Checkpoint] = self.__dict__.setdefault("_checkpoints", {})
        if name not in cache:
            cache[name] = Checkpoint(checkpoint_file(self._data_dir, name), writable=self.hook != "check")
        return cache[name]

    def file_key(self, path: str | os.PathLike[str]) -> str:
        """"<absolute path>|<size>|<mtime_ns>": a new file reusing a name gets a new key."""
        resolved = Path(path).expanduser().resolve()
        info = resolved.stat()
        return f"{resolved}|{info.st_size}|{info.st_mtime_ns}"

    def glob(self, pattern: str) -> list[Path]:
        """Sorted glob matches; expands ~. Relative patterns are relative to watch_dir."""
        expanded = os.path.expanduser(pattern)
        if os.path.isabs(expanded):
            return sorted(Path(match) for match in _glob.glob(expanded))
        return sorted(self.watch_dir.glob(expanded))

    def unchanged_for(self, path: str | os.PathLike[str], duration: str | float) -> bool:
        """True when nothing has written to the file for `duration`; False if it does not exist."""
        try:
            mtime = Path(path).expanduser().stat().st_mtime
        except FileNotFoundError:
            return False
        return time.time() - mtime >= parse_duration(duration)
