# watchglass

Poll conditions and run actions, from login onward.

watchglass runs *watches*: small directories holding a `config.toml` plus a check and some actions, written in Python, shell, Expect or anything executable. It polls each check on its own interval, remembers whether the condition is TRUE or FALSE, runs actions while it is TRUE or FALSE and when it changes, retries with backoff, takes failing watches offline, and logs everything as JSON lines, so any failure can be explained afterwards. A queue watch can quarantine one bad item and stay `degraded` until someone acknowledges it (`ctx.alert` / `watchglass ack`) instead of stopping every later item behind it. The command line and its reference are written for AI agents as much as for people.

Watches can also react to events instead of polling: observers keep commands, local directories or remote directories (over one ssh connection, with nothing installed remotely) under watch. Built-in recipes move files between machines with verified scp transfers, and `recipe = "mirror"` keeps a whole tree in sync in place, the way rsync would; `watchglass docs relay` walks through relaying files host A → this machine → host B.

`watchglass tui` watches all of it live in one screen: every watch and its state, the countdown to its next poll, and the actions it has taken with their results. Its writes are a poke request (`p`, or a double-click on a watch) and an acknowledgement (`x`, the same as `watchglass ack`), so it is safe to leave open beside the running service.

## Install

```sh
uv tool install watchglass
# (Windows installs get pywinpty automatically; `watchglass[conpty]` still works as an alias.)
watchglass init                 # config, watches directory, AGENTS.md
watchglass new hello            # a commented Python watch
watchglass validate hello
watchglass poll hello --dry-run
watchglass install              # start the service at login (systemd user service / Windows logon task)
```

On Linux without a systemd user session, use `watchglass start` to run in the background,
`watchglass restart` after upgrading, and `watchglass stop` to shut down. The start and restart
commands wait for the service to report ready.

Watchglass also supports Windows 10/11 with Task Scheduler and hooks in PowerShell, Python or any program.
On Windows, `watchglass new <name> --template powershell` starts a PowerShell watch, and `watchglass stop` stops the service.

## Upgrading from keepwatch

`watchglass` is the new name for this project; the PyPI name `keepwatch` was taken. Stop the old service before
installing the new one, or the first command will refuse to move its configuration:

```sh
keepwatch stop
systemctl --user disable --now keepwatch.service   # Linux; Windows: remove the old logon task/shortcut
uv tool uninstall keepwatch
uv tool install watchglass
```

The first `watchglass` command moves `~/.config/keepwatch` and `~/.local/state/keepwatch` (or their Windows
equivalents) to the `watchglass` paths once, renames the old logs so `watchglass logs` still shows them, and
then `watchglass install` registers the new service. Run-only data is not carried over. Environment variables
are renamed too: `KEEPWATCH_*` becomes `WATCHGLASS_*` in scripts and service environments. Watch code needs the
same change: `from keepwatch import ...` becomes `from watchglass import ...`, and hooks that run the old
command or read the old variables must use the new names. `watchglass init` does not overwrite the old
`AGENTS.md`/`CLAUDE.md` in the watches directory; delete them to have watchglass write the current ones.
See `watchglass docs storage` for the paths.

## Learn more

```sh
watchglass tui            # a live view of every watch (`p` pokes a watch)
watchglass docs           # list the reference topics
watchglass docs agent     # the contract for writing a watch (start here)
watchglass docs --all     # everything
```

## Rolling back

PyPI releases cannot be replaced, only yanked, so a bad release is rolled back by installing the previous
version and restarting the service:

```sh
watchglass stop
uv tool install watchglass==<previous version>   # for example watchglass==2026.11.17
watchglass start                                 # or: watchglass restart
```

Config and state written by the newer version are left in place. Watches are plain files, and the on-disk
formats (config keys, checkpoints, ledgers) have only ever been extended additively within a release line,
but a key the older version does not know is reported as a problem at load rather than silently dropped:
run `watchglass validate <watch>` after a rollback if anything looks wrong.

## Development

```sh
uv sync --frozen
uv run pytest -q
uv run ruff check src tests
uv run ty check src     # types; the tests are typed only as far as ruff and pytest require
```

The original design record is kept for context in `docs/superpowers/specs/` with its implementation plans in `docs/superpowers/plans/`; those documents are historical. The reference docs above are the current contract.

## License

MIT
