import contextlib
import os
import time

import pytest

from portable import py
from watchglass import scheduler as scheduler_module
from watchglass.alertstore import clear_alerts, read_alerts, record_alert
from watchglass.config import load_global_config, load_watch_config
from watchglass.offline import OfflineMarker, clear_offline, iso_time, read_offline, write_offline
from watchglass.pollengine import PollEngine
from watchglass.runner import Runner
from watchglass.scheduler import WatchRunner
from watchglass.state import Outcome, WatchState
from watchglass.statusview import failure_kind


class Clock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


OK_FILE_CHECK = py('import os, sys; sys.exit(0 if os.path.exists("ok") else 9)')


@pytest.fixture
def runner_for(xdg):
    def make(watch_dir, records, alerts, clock):
        global_config = load_global_config(xdg.config_file, xdg)
        engine = PollEngine(runner=Runner(), paths=xdg, global_config=global_config, sink=records.append, pid=os.getpid())
        return WatchRunner(
            load_watch_config(watch_dir),
            engine=engine,
            paths=xdg,
            sink=records.append,
            alert=lambda event, watch, reason: alerts.append((event, watch, reason)),
            clock=clock,
        )

    return make


def events(records, name):
    return [r for r in records if r["event"] == name]


def test_polls_immediately_then_after_the_interval(make_watch, runner_for):
    watch_dir = make_watch("w", config='interval = "60s"\n[hooks]\ncheck = ["true"]\n')
    clock = Clock()
    runner = runner_for(watch_dir, [], [], clock)
    assert runner.poll_once(clock()) is not None
    clock.now += 59
    assert runner.poll_once(clock()) is None
    clock.now += 1
    report = runner.poll_once(clock())
    assert report is not None and report.before.condition is True


def test_watch_state_survives_a_restart_without_refiring_on_rise(make_watch, runner_for):
    """Condition, pending edge and failure counts were memory-only: every restart re-fired on_rise
    for an already-TRUE watch and reset failures toward max_failures."""
    watch_dir = make_watch(
        "w",
        config='initial_condition = true\ninterval = "60s"\n[hooks]\ncheck = ["true"]\non_rise = ["sh", "-c", "echo rise >> rises.txt"]\n',
    )
    clock = Clock()
    first = runner_for(watch_dir, [], [], clock)
    assert first.poll_once(clock()) is not None
    rises = watch_dir / "rises.txt"
    assert rises.read_text().splitlines() == ["rise"]
    second = runner_for(watch_dir, [], [], clock)
    assert second.state.condition is True
    assert second.state.pending_edge is None
    assert second.poll_once(clock()) is not None
    assert rises.read_text().splitlines() == ["rise"]  # not fired again


def test_failure_counts_survive_a_restart(make_watch, runner_for):
    watch_dir = make_watch("w", config='interval = "60s"\n[hooks]\ncheck = "exit 9"\n')
    clock = Clock()
    first = runner_for(watch_dir, [], [], clock)
    first.poll_once(clock())
    assert first.state.failures == 1
    second = runner_for(watch_dir, [], [], clock)
    assert second.state.failures == 1


def test_parking_never_overwrites_a_user_disable(make_watch, runner_for, xdg):
    """An operator's `disable` written while a poll ran used to be replaced wholesale by that
    poll's failure-limit marker, losing the by_user marker and its reason."""
    from watchglass.offline import OfflineMarker, read_offline, write_offline

    watch_dir = make_watch("w", config='interval = "60s"\n[hooks]\ncheck = ["true"]\n')
    runner = runner_for(watch_dir, [], [], Clock())
    write_offline(xdg, "w", OfflineMarker(reason="disabled by the operator", since="2026-01-01T00:00:00.000+00:00", by_user=True))
    runner._park(1_700_000_000.0, "boom")
    marker = read_offline(xdg, "w")
    assert marker is not None and marker.by_user and marker.reason == "disabled by the operator"


def test_a_poke_is_not_lost_when_the_watch_dir_vanishes_mid_poll(make_watch, runner_for):
    """poll_once cleared the poke flags before checking the watch still exists; a rename landing
    between the two silently ate the poke and the event waited for the interval."""
    import shutil

    watch_dir = make_watch("w", config='interval = "3600s"\n[hooks]\ncheck = ["true"]\n')
    clock = Clock()
    runner = runner_for(watch_dir, [], [], clock)
    assert runner.poll_once(clock()) is not None
    moved = watch_dir.with_name("w-moved")
    shutil.move(str(watch_dir), str(moved))
    try:
        runner._poke = True
        assert runner.poll_once(clock()) is None
        assert runner._poke is True
    finally:
        shutil.move(str(moved), str(watch_dir))
    assert runner.poll_once(clock()) is not None


def test_poke_polls_before_the_interval(make_watch, runner_for):
    watch_dir = make_watch("w", config='interval = "60s"\n[hooks]\ncheck = ["true"]\n')
    clock = Clock()
    runner = runner_for(watch_dir, [], [], clock)
    runner.poll_once(clock())
    assert runner.seconds_until_due(clock()) == 60
    assert runner.poke() is None
    assert runner.seconds_until_due(clock()) == 0
    assert runner.poll_once(clock()) is not None
    assert runner.seconds_until_due(clock()) == 60


def test_poke_turns_an_offline_watch_into_a_trial_poll(xdg, make_watch, runner_for):
    watch_dir = make_watch("w", config='max_failures = 1\n[hooks]\ncheck = "exit 9"\n')
    clock = Clock()
    runner = runner_for(watch_dir, [], [], clock)
    runner.poll_once(clock())
    assert read_offline(xdg, "w") is not None
    assert runner.seconds_until_due(clock()) is None
    assert runner.poke() is None
    report = runner.poll_once(clock())
    assert report is not None and report.trial is True


def test_poke_refuses_a_parked_watch(make_watch, runner_for):
    watch_dir = make_watch("w", config='enabled = false\n[hooks]\ncheck = ["true"]\n')
    clock = Clock()
    runner = runner_for(watch_dir, [], [], clock)
    assert "disabled" in runner.poke()
    assert runner.poll_once(clock()) is None


def test_poke_refuses_a_permanently_offline_watch(xdg, make_watch, runner_for):
    watch_dir = make_watch("w", config='[hooks]\ncheck = ["true"]\n')
    write_offline(xdg, "w", OfflineMarker(reason="authentication failed", since=iso_time(1_000_000.0), permanent=True))
    clock = Clock()
    runner = runner_for(watch_dir, [], [], clock)
    assert "authentication failed" in runner.poke()
    assert runner.poll_once(clock()) is None


def test_backoff_then_offline(xdg, make_watch, runner_for):
    watch_dir = make_watch("w", config='interval = "10s"\nmax_failures = 2\n[hooks]\ncheck = "exit 9"\n')
    clock, records, alerts = Clock(), [], []
    runner = runner_for(watch_dir, records, alerts, clock)
    runner.poll_once(clock())
    assert runner.state.failures == 1
    assert runner.seconds_until_due(clock()) == 60
    clock.now += 60
    runner.poll_once(clock())
    marker = read_offline(xdg, "w")
    assert marker.reason == "2 consecutive failed polls" and marker.by_user is False
    assert marker.last_failure.startswith("check error")
    (offline,) = events(records, "watch.offline")
    assert offline["level"] == "CRITICAL"
    assert alerts == [("offline", "w", f"2 consecutive failed polls; last: {marker.last_failure}")]
    clock.now += 100_000
    assert runner.poll_once(clock()) is None


def test_trial_poll_brings_the_watch_back(xdg, make_watch, runner_for):
    watch_dir = make_watch("w", config=f'max_failures = 1\nretry_after = "1h"\n[hooks]\ncheck = {OK_FILE_CHECK}\n')
    clock, records, alerts = Clock(), [], []
    runner = runner_for(watch_dir, records, alerts, clock)
    runner.poll_once(clock())
    assert read_offline(xdg, "w") is not None
    clock.now += 3599
    assert runner.poll_once(clock()) is None
    clock.now += 1
    failed_trial = runner.poll_once(clock())
    assert failed_trial.trial is True and read_offline(xdg, "w") is not None
    (watch_dir / "ok").write_text("")
    clock.now += 3600
    trial = runner.poll_once(clock())
    assert trial.trial is True and not trial.failed
    assert read_offline(xdg, "w") is None and runner.offline is None
    assert events(records, "watch.online")[0]["reason"] == "trial poll succeeded"
    assert alerts[-1] == ("online", "w", "trial poll succeeded")
    assert events(records, "poll.start")[-1]["trial"] is True


def test_disable_and_enable_through_marker_files(xdg, make_watch, runner_for):
    watch_dir = make_watch("w", config='retry_after = "1m"\n[hooks]\ncheck = ["true"]\n')
    clock, records, alerts = Clock(), [], []
    runner = runner_for(watch_dir, records, alerts, clock)
    runner.poll_once(clock())
    write_offline(xdg, "w", OfflineMarker(reason="disabled by user", since=iso_time(clock()), by_user=True))
    clock.now += 10_000
    assert runner.poll_once(clock()) is None
    assert events(records, "watch.offline")[0]["level"] == "WARNING"
    clear_offline(xdg, "w")
    assert runner.poll_once(clock()) is not None
    assert events(records, "watch.online")[0]["reason"] == "enabled by user"
    assert alerts == [("online", "w", "enabled by user")]


def test_a_rejected_credential_parks_at_once_and_makes_no_trial_polls(xdg, make_watch, runner_for):
    """Issue 24: a wrong password is permanent; retrying it burns lockout budget. One poll parks the watch."""
    rejected = py('import sys; sys.stderr.write("Permission denied (publickey,password).\\n"); sys.exit(255)')
    watch_dir = make_watch(
        "w",
        config=f'max_failures = 5\nretry_after = "10m"\n[hooks]\ncheck = ["true"]\non_true = {rejected}\n',
    )
    clock, records, alerts = Clock(), [], []
    runner = runner_for(watch_dir, records, alerts, clock)
    report = runner.poll_once(clock())
    assert report.failed and report.permanent_reason == "authentication failed"
    assert runner.state.rejections == 1 and runner.state.failures == 1
    marker = read_offline(xdg, "w")
    assert marker is not None and marker.permanent is True and marker.by_user is False
    assert marker.reason == "authentication failed; fix the credential, then: watchglass enable w"
    assert marker.last_failure is not None and "Permission denied" in marker.last_failure
    (offline,) = events(records, "watch.offline")
    assert offline["permanent"] is True and offline["level"] == "CRITICAL"
    assert alerts == [("offline", "w", f"{marker.reason}; last: {marker.last_failure}")]

    # No trial poll, ever, however long the watch waits: retrying cannot succeed.
    clock.now += 10_000_000
    assert runner.seconds_until_due(clock()) is None
    assert runner.poll_once(clock()) is None
    snap = runner.snapshot(clock())
    assert snap["next_poll"] is None and snap["offline"]["permanent"] is True

    # The permanent marker survives a restart: a fresh runner makes no trial polls either.
    restarted = runner_for(watch_dir, [], [], clock)
    assert restarted.offline is not None and restarted.offline.permanent is True
    assert restarted.seconds_until_due(clock()) is None
    assert restarted.poll_once(clock()) is None


def test_a_rejected_credential_can_be_tolerated_or_disabled(xdg, make_watch, runner_for):
    """max_auth_failures = 2 waits for the second rejection; 0 turns the immediate park off entirely."""
    rejected = py('import sys; sys.stderr.write("Permission denied (publickey,password).\\n"); sys.exit(255)')

    def make(limit):
        return load_watch_config(
            make_watch(
                f"w{limit}",
                config=(
                    f'max_auth_failures = {limit}\nmax_failures = 5\nretry_after = "10m"\n'
                    f'[hooks]\ncheck = ["true"]\non_true = {rejected}\n'
                ),
            )
        )

    clock = Clock()
    twice = runner_for(make(2).watch_dir, [], [], clock)
    twice.poll_once(clock())
    assert read_offline(xdg, "w2") is None and twice.state.rejections == 1
    clock.now += 60  # the ordinary backoff before the second poll
    twice.poll_once(clock())
    assert read_offline(xdg, "w2").permanent is True

    clock = Clock()
    off = runner_for(make(0).watch_dir, [], [], clock)
    off.poll_once(clock())
    assert read_offline(xdg, "w0") is None and off.state.rejections == 1


def test_a_permanent_hook_failure_parks_after_one_side_effect(xdg, make_watch, runner_for):
    watch_dir = make_watch(
        "w",
        config='max_failures = 5\nmax_auth_failures = 0\nretry_after = "10m"\n',
        files={"watch.py": '''
            from watchglass import PermanentFailure

            def check(ctx):
                return not (ctx.watch_dir / "fixed").exists()

            def on_true(ctx):
                with (ctx.data_dir / "attempts").open("a", encoding="utf-8") as output:
                    output.write("attempt\\n")
                raise PermanentFailure("bad bundle checksum")
        '''},
    )
    clock, records, alerts = Clock(), [], []
    runner = runner_for(watch_dir, records, alerts, clock)
    report = runner.poll_once(clock())
    marker = read_offline(xdg, "w")
    assert marker is not None and marker.permanent and not marker.by_user
    assert report.failed and report.permanent_failure == "bad bundle checksum"
    assert runner.state.failures == 1 and runner.state.rejections == 0
    assert "bad bundle checksum" in marker.reason and "watchglass enable w" in marker.reason
    assert marker.last_failure == "on_true failed: PermanentFailure: bad bundle checksum"
    assert events(records, "watch.offline")[0]["permanent"] is True
    assert [event for event, _, _ in alerts] == ["offline"]
    assert failure_kind(runner.snapshot(clock())) == "permanent hook failure"

    clock.now += 10_000
    assert runner.poke() == f"offline: {marker.reason}"
    assert runner.poll_once(clock()) is None
    restarted = runner_for(watch_dir, [], [], clock)
    assert restarted.seconds_until_due(clock()) is None
    assert restarted.poll_once(clock()) is None

    (watch_dir / "fixed").touch()
    clear_offline(xdg, "w")
    report = restarted.poll_once(clock())
    assert report.outcome is Outcome.FALSE and not report.failed
    assert (xdg.watch_data_dir("w") / "attempts").read_text(encoding="utf-8").splitlines() == ["attempt"]


def test_a_permanent_check_failure_ends_trial_polls(xdg, make_watch, runner_for):
    watch_dir = make_watch(
        "w",
        config='max_failures = 0\nmax_auth_failures = 9\nretry_after = "1m"\n',
        files={"watch.py": '''
            from watchglass import PermanentFailure

            def check(ctx):
                raise PermanentFailure("unsupported manifest")
        '''},
    )
    clock = Clock()
    write_offline(xdg, "w", OfflineMarker(reason="ordinary failure", since=iso_time(clock() - 60)))
    runner = runner_for(watch_dir, [], [], clock)
    report = runner.poll_once(clock())
    assert report.trial and report.outcome is Outcome.ERROR
    marker = read_offline(xdg, "w")
    assert marker is not None and marker.permanent and "unsupported manifest" in marker.reason
    assert runner.seconds_until_due(clock()) is None


def test_an_ordinary_failure_is_still_retried_normally(xdg, make_watch, runner_for):
    """The classifier must not turn an outage into a permanent park."""
    failing = py('import sys; sys.stderr.write("ssh: connect to host h port 22: Connection refused\\n"); sys.exit(255)')
    watch_dir = make_watch(
        "w",
        config=f'max_failures = 2\nretry_after = "10m"\n[hooks]\ncheck = ["true"]\non_true = {failing}\n',
    )
    clock = Clock()
    runner = runner_for(watch_dir, [], [], clock)
    runner.poll_once(clock())
    assert runner.state.rejections == 0 and read_offline(xdg, "w") is None
    clock.now += 60
    runner.poll_once(clock())
    marker = read_offline(xdg, "w")
    assert marker is not None and marker.permanent is False
    assert marker.reason == "2 consecutive failed polls"
    clock.now += 10 * 60
    assert runner.seconds_until_due(clock()) is not None  # trial polls continue


def test_offline_survives_restart(xdg, make_watch, runner_for):
    watch_dir = make_watch("w", config='[hooks]\ncheck = ["true"]\n')
    write_offline(xdg, "w", OfflineMarker(reason="5 consecutive failed polls", since=iso_time(1_000_000.0)))
    clock = Clock()
    runner = runner_for(watch_dir, [], [], clock)
    assert runner.offline is not None
    assert runner.poll_once(clock()) is None


def test_poll_interrupted_by_shutdown_does_not_go_offline(xdg, make_watch, runner_for):
    watch_dir = make_watch("w", config='max_failures = 1\n[hooks]\ncheck = "exit 9"\n')
    clock = Clock()
    runner = runner_for(watch_dir, [], [], clock)
    runner.stop()
    runner.poll_once(clock())
    assert read_offline(xdg, "w") is None


def test_config_update_applies_next_poll_and_keeps_state(make_watch, runner_for):
    watch_dir = make_watch("w", config='interval = "60s"\n[hooks]\ncheck = ["true"]\n')
    clock = Clock()
    runner = runner_for(watch_dir, [], [], clock)
    runner.poll_once(clock())
    (watch_dir / "config.toml").write_text('interval = "5m"\n[hooks]\ncheck = ["true"]\n')
    runner.update_config(load_watch_config(watch_dir))
    clock.now += 60
    report = runner.poll_once(clock())
    assert report.before.condition is True
    assert runner.config.interval == 300
    assert runner.seconds_until_due(clock()) == 300


def test_parked_watch_never_polls(make_watch, runner_for):
    watch_dir = make_watch("w", config='enabled = false\n[hooks]\ncheck = ["true"]\n')
    clock = Clock()
    runner = runner_for(watch_dir, [], [], clock)
    assert runner.poll_once(clock()) is None
    assert runner.snapshot(clock())["next_poll"] is None


def test_snapshot(make_watch, runner_for):
    watch_dir = make_watch("w", config='description = "d"\n[hooks]\ncheck = ["true"]\n')
    clock = Clock()
    runner = runner_for(watch_dir, [], [], clock)
    runner.poll_once(clock())
    snap = runner.snapshot(clock())
    assert snap["description"] == "d" and snap["condition"] is True and snap["failures"] == 0
    assert snap["last_poll"]["outcome"] == "true" and snap["offline"] is None
    assert snap["next_poll"] == iso_time(clock() + 60)


def test_thread_loop_polls_and_stops(make_watch, runner_for):
    check = py('with open("polls", "ab") as out: out.write(b"x")')
    watch_dir = make_watch("w", config=f'interval = "1s"\n[hooks]\ncheck = {check}\n')
    polls = watch_dir / "polls"
    runner = runner_for(watch_dir, [], [], time.time)
    runner.start()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if polls.exists() and polls.stat().st_size >= 2:
            break
        time.sleep(0.1)
    runner.stop()
    assert runner.join(10) is True
    assert polls.read_bytes().startswith(b"xx")


def test_missing_watch_dir_is_not_polled(xdg, make_watch, runner_for):
    watch_dir = make_watch("w", config='[hooks]\ncheck = ["true"]\n')
    clock, records = Clock(), []
    runner = runner_for(watch_dir, records, [], clock)
    watch_dir.rename(watch_dir.parent / "renamed")
    assert runner.poll_once(clock()) is None
    assert runner.state.failures == 0
    assert not xdg.watch_state_dir("w").exists()
    assert records == []


def disable_during_poll(runner, xdg):
    real_poll = runner._engine.poll

    def poll(*args, **kwargs):
        write_offline(xdg, runner.name, OfflineMarker(reason="disabled by user", since=iso_time(1_000_000.0), by_user=True))
        return real_poll(*args, **kwargs)

    runner._engine.poll = poll


def test_directory_renamed_while_waiting_for_the_lock(xdg, make_watch, runner_for, monkeypatch):
    watch_dir = make_watch("w", config='[hooks]\ncheck = ["true"]\n')
    clock, records = Clock(), []
    runner = runner_for(watch_dir, records, [], clock)
    real_hold_lock = scheduler_module.hold_state_locks

    @contextlib.contextmanager
    def renaming_lock(runtime, shared, **kwargs):
        watch_dir.rename(watch_dir.parent / "renamed")
        with real_hold_lock(runtime, shared, **kwargs):
            yield

    monkeypatch.setattr(scheduler_module, "hold_state_locks", renaming_lock)
    assert runner.poll_once(clock()) is None
    assert runner.state.failures == 0
    assert not xdg.watch_state_dir("w").exists()


def test_unknown_poll_never_takes_a_watch_offline(xdg, make_watch, runner_for):
    watch_dir = make_watch("w", config='max_failures = 2\n[hooks]\ncheck = "exit 3"\n[check_exit_codes]\nunknown = [3]\n')
    clock = Clock()
    runner = runner_for(watch_dir, [], [], clock)
    runner.state = WatchState(False, None, 3)
    report = runner.poll_once(clock())
    assert report.outcome is Outcome.UNKNOWN and not report.failed
    assert read_offline(xdg, "w") is None


def test_user_disable_during_a_poll_wins(xdg, make_watch, runner_for):
    # Going offline: the user's marker is not replaced by an automatic one.
    watch_dir = make_watch("a", config='max_failures = 1\n[hooks]\ncheck = "exit 9"\n')
    clock, records, alerts = Clock(), [], []
    runner = runner_for(watch_dir, records, alerts, clock)
    disable_during_poll(runner, xdg)
    runner.poll_once(clock())
    assert read_offline(xdg, "a").by_user is True
    assert alerts == []
    assert not [r for r in records if r["event"] == "watch.offline" and r["level"] == "CRITICAL"]

    # A successful trial poll does not clear a marker the user wrote during it.
    watch_dir = make_watch("b", config=f'max_failures = 1\nretry_after = "1m"\n[hooks]\ncheck = {OK_FILE_CHECK}\n')
    clock, records, alerts = Clock(), [], []
    runner = runner_for(watch_dir, records, alerts, clock)
    runner.poll_once(clock())
    assert read_offline(xdg, "b").by_user is False
    (watch_dir / "ok").write_text("")
    disable_during_poll(runner, xdg)
    clock.now += 60
    report = runner.poll_once(clock())
    assert report.trial is True and not report.failed
    assert read_offline(xdg, "b").by_user is True
    assert [event for event, _, _ in alerts] == ["offline"]
    assert not [r for r in records if r["event"] == "watch.online"]


QUEUE_WATCH = '''
import pathlib

def check(ctx):
    return True

def on_true(ctx):
    item = pathlib.Path("bad")
    if item.exists():
        ctx.alert(item.read_text())
        item.unlink()  # quarantine: one alert per bad item, and the poll still succeeds
'''


def test_an_alert_keeps_the_watch_polling_and_runs_alert_command_once(xdg, make_watch, runner_for):
    """A quarantined item must not park the queue, and the operator must still be told (issue 45)."""
    watch_dir = make_watch("w", config='interval = "60s"\n', files={"watch.py": QUEUE_WATCH})
    (watch_dir / "bad").write_text("psg-env-1 failed SHA-256 verification")
    records, alerts = [], []
    clock = Clock()
    runner = runner_for(watch_dir, records, alerts, clock)
    runner.poll_once(clock())
    assert [event for event, _, _ in alerts] == ["degraded"]
    assert alerts[0][1] == "w" and "psg-env-1 failed SHA-256 verification" in alerts[0][2]
    assert [r["message"] for r in events(records, "watch.alert")] == ["psg-env-1 failed SHA-256 verification"]
    assert events(records, "watch.alert")[0]["level"] == "WARNING"  # visible at the quiet verbosity
    snap = runner.snapshot(clock())
    assert snap["failures"] == 0 and snap["offline"] is None  # still polling, not parked
    assert snap["alerts"] == {
        "count": 1,
        "message": "psg-env-1 failed SHA-256 verification",
        "since": read_alerts(xdg, "w")[0].since,
        "hook": "on_true",
    }
    clock.now += 60
    runner.poll_once(clock())
    assert [event for event, _, _ in alerts] == ["degraded"]  # the same alert is not announced twice


def test_ack_then_a_new_alert_runs_alert_command_again(xdg, make_watch, runner_for):
    watch_dir = make_watch("w", config='interval = "60s"\n', files={"watch.py": QUEUE_WATCH})
    (watch_dir / "bad").write_text("first item failed")
    records, alerts = [], []
    clock = Clock()
    runner = runner_for(watch_dir, records, alerts, clock)
    runner.poll_once(clock())
    assert clear_alerts(xdg, "w") == 1
    assert runner.snapshot(clock())["alerts"] is None
    (watch_dir / "bad").write_text("second item failed")
    clock.now += 60
    runner.poll_once(clock())
    assert [event for event, _, _ in alerts] == ["degraded", "degraded"]
    assert "second item failed" in alerts[-1][2]


def test_a_restart_does_not_announce_an_alert_already_recorded(xdg, make_watch, runner_for):
    watch_dir = make_watch("w", config='interval = "60s"\n', files={"watch.py": QUEUE_WATCH})
    record_alert(xdg, "w", "recorded before this process started")
    records, alerts = [], []
    clock = Clock()
    runner = runner_for(watch_dir, records, alerts, clock)
    runner.poll_once(clock())
    assert alerts == []
    assert runner.snapshot(clock())["alerts"]["count"] == 1


def test_shutdown_preserves_a_completed_permanent_failure(xdg, make_watch, runner_for, monkeypatch):
    watch_dir = make_watch("w", files={"watch.py": '''
        from watchglass import PermanentFailure

        def check(ctx):
            return True

        def on_true(ctx):
            raise PermanentFailure("installer partly completed")
    '''})
    clock = Clock()
    runner = runner_for(watch_dir, [], [], clock)
    poll = runner._engine.poll

    def stop_after_result(*args, **kwargs):
        report = poll(*args, **kwargs)
        runner.stop()
        return report

    monkeypatch.setattr(runner._engine, "poll", stop_after_result)
    assert runner.poll_once(clock()).permanent_failure == "installer partly completed"
    marker = read_offline(xdg, "w")
    assert marker is not None and marker.permanent
