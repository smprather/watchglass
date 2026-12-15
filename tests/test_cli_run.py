import json
import os
import signal
import socket
import subprocess
import sys
import time

import pytest
from click.testing import CliRunner

from watchglass.cli import cli
from watchglass.locks import hold_lock

WATCHGLASS = [sys.executable, "-c", "from watchglass.cli import main; main()"]

COUNTER = '''
    def check(ctx):
        return True

    def on_true(ctx):
        path = ctx.watch_dir / "count"
        count = int(path.read_text()) if path.exists() else 0
        path.write_text(str(count + 1))
'''


def wait_for(predicate, timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.1)
    return False


@pytest.mark.posix_only
def test_run_refuses_a_watch_name_it_does_not_know(xdg, make_watch):
    """`--watch` with a typo used to filter every watch out and run a service that did nothing."""
    make_watch("w", config='[hooks]\ncheck = ["true"]\n')
    result = subprocess.run([*WATCHGLASS, "run", "--watch", "w-typo"], capture_output=True, text=True, timeout=60)
    assert result.returncode == 1
    assert "w-typo" in result.stdout + result.stderr


@pytest.mark.posix_only
def test_run_stops_on_sigterm(xdg, make_watch):
    watch_dir = make_watch("w", config='interval = "1s"\n', files={"watch.py": COUNTER})
    count = watch_dir / "count"
    proc = subprocess.Popen([*WATCHGLASS, "run"], env=dict(os.environ), stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)
    try:
        assert wait_for(lambda: count.exists() and int(count.read_text()) >= 2)
        second = subprocess.run([*WATCHGLASS, "run"], env=dict(os.environ), capture_output=True, text=True, timeout=30)
        assert second.returncode == 1
        assert "already running" in second.stdout + second.stderr
    finally:
        proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=30)
    assert proc.returncode == 0, out + err
    events = [json.loads(line)["event"] for line in xdg.log_file.read_text().splitlines()]
    assert "service.start" in events
    assert events[-1] == "service.stop"
    assert json.loads(xdg.status_file.read_text())["service"]["running"] is False


def test_run_refuses_a_broken_global_config(xdg):
    xdg.config_home.mkdir(parents=True)
    xdg.config_file.write_text("watch_dirs = 5\n")
    result = CliRunner().invoke(cli, ["run"])
    assert result.exit_code == 1
    assert "'watch_dirs' must be a non-empty list" in result.output


def test_help_lists_the_run_panel(xdg):
    output = CliRunner().invoke(cli, ["--help"]).output
    assert "Run" in output and "run " in output


def test_run_polls_and_stops_cleanly(xdg, make_watch):
    watch_dir = make_watch("w", config='interval = "1s"\n', files={"watch.py": COUNTER})
    count = watch_dir / "count"
    proc = subprocess.Popen([*WATCHGLASS, "run"], env=dict(os.environ), stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)
    try:
        assert wait_for(lambda: count.exists() and int(count.read_text()) >= 2)
        second = subprocess.run([*WATCHGLASS, "run"], env=dict(os.environ), capture_output=True, text=True, timeout=30)
        assert second.returncode == 1
        assert "already running" in second.stdout + second.stderr
        stopped = subprocess.run([*WATCHGLASS, "stop"], env=dict(os.environ), capture_output=True, text=True,
                                 timeout=60)
        assert stopped.returncode == 0, stopped.stdout + stopped.stderr
        assert "stopped" in stopped.stdout
        out, err = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert proc.returncode == 0, out + err
    events = [json.loads(line)["event"] for line in xdg.log_file.read_text().splitlines()]
    assert "service.stop_requested" in events
    assert events[-1] == "service.stop"


def test_stop_without_a_service(xdg):
    result = CliRunner().invoke(cli, ["stop"])
    assert result.exit_code == 1
    assert "no watchglass service is running" in result.output


def test_stop_timeout_takes_a_duration_like_every_other_timeout(xdg):
    """--timeout was raw float seconds while every other timeout in the CLI takes a duration
    (`30s`, `2m`): `stop --timeout 30s` used to be a usage error."""
    result = CliRunner().invoke(cli, ["stop", "--timeout", "30s"])
    assert result.exit_code == 1
    assert "no watchglass service is running" in result.output
    bad = CliRunner().invoke(cli, ["stop", "--timeout", "banana"])
    assert bad.exit_code == 2


def test_fail_without_a_console_writes_to_the_log(xdg, monkeypatch):
    from watchglass import cli as cli_module
    from watchglass import output as output_module

    monkeypatch.setattr(output_module, "_LOG_FILE", xdg.log_file)
    monkeypatch.setattr(sys, "stderr", None)
    with pytest.raises(SystemExit):
        cli_module._fail("broken config: line 3")
    record = json.loads(xdg.log_file.read_text().splitlines()[-1])
    assert (record["event"], record["level"], record["error"]) == ("cli.error", "CRITICAL", "broken config: line 3")


def test_run_refuses_a_shared_state_owner_with_a_different_runtime(xdg, make_watch, tmp_path):
    make_watch("w", files={"watch.py": COUNTER})
    owner = subprocess.Popen([*WATCHGLASS, "run"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    other_env = {**os.environ, "XDG_RUNTIME_DIR": str(tmp_path / "other-runtime")}
    try:
        assert wait_for(xdg.status_file.exists)
        owner_pid = json.loads(xdg.runtime_service_owner.read_text(encoding="utf-8"))["pid"]
        result = subprocess.run([*WATCHGLASS, "run"], env=other_env, capture_output=True, text=True, timeout=5)
        assert result.returncode == 1 and "already running" in result.stderr
        result = subprocess.run([*WATCHGLASS, "status", "--json"], env=other_env, capture_output=True, text=True,
                                check=True, timeout=20)
        service = json.loads(result.stdout)["service"]
        assert service["running"] and service["pid"] == owner_pid and service["host"] == socket.gethostname()
        result = subprocess.run([*WATCHGLASS, "status"], env=other_env, capture_output=True, text=True,
                                check=True, timeout=20)
        assert socket.gethostname() in result.stdout
        result = subprocess.run([*WATCHGLASS, "stop", "--timeout", "0.1"], env=other_env, capture_output=True,
                                text=True, timeout=20)
        assert result.returncode == 1 and "service's host and runtime" in result.stderr
        result = subprocess.run([*WATCHGLASS, "poke", "w"], env=other_env, capture_output=True, text=True, timeout=20)
        assert result.returncode == 1 and "service's host and runtime" in result.stderr
        assert owner.poll() is None
        assert not (tmp_path / "other-runtime" / "watchglass" / "stop.request").exists()
        assert not (tmp_path / "other-runtime" / "watchglass" / "poke" / "w").exists()
    finally:
        if owner.poll() is None:
            subprocess.run([*WATCHGLASS, "stop"], capture_output=True, timeout=40)
        try:
            owner.wait(timeout=10)
        except subprocess.TimeoutExpired:
            owner.kill()
            owner.wait(timeout=10)
    records = [json.loads(line) for line in xdg.log_file.read_text().splitlines()]
    start_record = next(record for record in records if record["event"] == "service.start")
    assert start_record["pid"] == owner_pid and start_record["host"] == socket.gethostname()



def test_stop_does_not_target_a_different_state_in_the_same_runtime(xdg, tmp_path):
    owner = subprocess.Popen([*WATCHGLASS, "run"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    other_env = {**os.environ, "XDG_STATE_HOME": str(tmp_path / "other-state")}
    try:
        assert wait_for(xdg.status_file.exists)
        result = subprocess.run([*WATCHGLASS, "status", "--json"], env=other_env, capture_output=True, text=True,
                                check=True, timeout=20)
        assert json.loads(result.stdout)["service"]["running"] is False
        result = subprocess.run([*WATCHGLASS, "stop"], env=other_env, capture_output=True, text=True, timeout=20)
        assert result.returncode == 1 and "no watchglass service is running" in result.stderr
        assert not xdg.stop_request.exists()
        assert owner.poll() is None
    finally:
        if owner.poll() is None:
            subprocess.run([*WATCHGLASS, "stop"], capture_output=True, timeout=40)
        try:
            owner.wait(timeout=10)
        except subprocess.TimeoutExpired:
            owner.kill()
            owner.wait(timeout=10)


@pytest.mark.posix_only
def test_start_detaches_and_restart_waits_for_a_new_service(xdg, make_watch, tmp_path):
    watch_config = make_watch("w", files={"watch.py": COUNTER}) / "config.toml"
    config = tmp_path / "custom.toml"
    config.write_text('reload_interval = "1s"\n', encoding="utf-8")
    command = [*WATCHGLASS, "--config", config.name]

    def invoke(*args):
        return subprocess.run([*command, *args], cwd=tmp_path, capture_output=True, text=True, timeout=60)

    def service():
        return json.loads(xdg.status_file.read_text(encoding="utf-8"))["service"]

    try:
        started = invoke("start")
        assert started.returncode == 0, started.stdout + started.stderr
        first = service()
        assert first["running"] and first["config"] == str(config)
        assert os.getsid(first["pid"]) == first["pid"]
        duplicate = invoke("start")
        assert duplicate.returncode == 1 and "already running" in duplicate.stderr
        invalid_timeout = invoke("restart", "--timeout", "0")
        assert invalid_timeout.returncode == 2 and "positive finite number" in invalid_timeout.stderr
        assert not xdg.stop_request.exists()
        config.write_text("watch_dirs = 5\n", encoding="utf-8")
        broken = invoke("restart")
        assert broken.returncode == 1 and "'watch_dirs'" in broken.stderr
        assert service()["running"] and service()["pid"] == first["pid"]
        config.write_text('reload_interval = "1s"\n', encoding="utf-8")
        watch_config.write_text('enabled = "invalid"\n', encoding="utf-8")
        broken_watch = invoke("restart")
        assert broken_watch.returncode == 1 and "'enabled'" in broken_watch.stderr
        assert service()["running"] and service()["pid"] == first["pid"]
        watch_config.write_text("", encoding="utf-8")
        restarted = subprocess.run([*WATCHGLASS, "restart"], cwd=tmp_path, capture_output=True, text=True, timeout=60)
        assert restarted.returncode == 0, restarted.stdout + restarted.stderr
        second = service()
        assert second["running"] and second["pid"] != first["pid"] and second["config"] == str(config)
        assert os.getsid(second["pid"]) == second["pid"]
    finally:
        if xdg.status_file.exists() and service()["running"]:
            stopped = invoke("stop")
            assert stopped.returncode == 0, stopped.stdout + stopped.stderr

    assert not service()["running"]


@pytest.mark.posix_only
def test_start_reports_when_the_child_cannot_acquire_the_state_lock(xdg):
    # The detached child must report the shared lock conflict to its caller.
    with hold_lock(xdg.state_home / "service.lock"):
        result = CliRunner().invoke(cli, ["start"])
    assert result.exit_code == 1 and "already running" in result.output
    assert not xdg.status_file.exists()
