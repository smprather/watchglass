
from click.testing import CliRunner

from watchglass.alertstore import read_alerts, record_alert
from watchglass.cli import cli
from watchglass.locks import hold_lock
from watchglass.offline import read_offline
from watchglass.paths import ensure_private_dir


def run(*args):
    return CliRunner().invoke(cli, list(args))


def test_disable_then_enable(xdg, make_watch):
    make_watch("a", config='[hooks]\ncheck = ["true"]\n')
    result = run("disable", "a")
    assert result.exit_code == 0 and "a disabled" in result.output
    marker = read_offline(xdg, "a")
    assert marker.by_user is True and marker.reason == "disabled by user"
    assert "already disabled" in run("disable", "a").output
    result = run("enable", "a")
    assert result.exit_code == 0 and "a enabled" in result.output
    assert read_offline(xdg, "a") is None
    result = run("enable", "a")
    assert result.exit_code == 0 and "was not offline" in result.output


def test_a_name_that_is_a_path_is_refused(xdg, make_watch):
    """A watch name reaches state/watches/<name>: `..` must not let enable/disable/status write outside it.

    `watch_state_dir("..")` is the state home itself, which is a directory - so the name passed the
    known-watch test and `disable` wrote `offline.json` there.
    """
    make_watch("a", config='[hooks]\ncheck = ["true"]\n')
    (xdg.state_home / "watches").mkdir(parents=True, exist_ok=True)
    for command in ("disable", "enable", "status"):
        result = run(command, "..")
        assert result.exit_code == 1, (command, result.output)
        assert "not a watch name" in result.output
    assert not (xdg.state_home / "offline.json").exists()


def test_poke_asks_a_running_service_to_poll_now(xdg, make_watch):
    make_watch("a", config='[hooks]\ncheck = ["true"]\n')
    ensure_private_dir(xdg.runtime)
    with hold_lock(xdg.service_lock):
        result = run("poke", "a")
    assert result.exit_code == 0, result.output
    assert "a poked" in result.output
    assert xdg.poke_request("a").is_file()


def test_poke_without_a_service_says_how_to_poll_once(xdg, make_watch):
    make_watch("a", config='[hooks]\ncheck = ["true"]\n')
    result = run("poke", "a")
    assert result.exit_code == 1
    assert "no watchglass service is running" in result.output
    assert "watchglass poll a" in result.output
    assert not xdg.poke_request("a").exists()


def test_poke_refuses_a_watch_the_user_disabled(xdg, make_watch):
    make_watch("a", config='[hooks]\ncheck = ["true"]\n')
    run("disable", "a")
    ensure_private_dir(xdg.runtime)
    with hold_lock(xdg.service_lock):
        result = run("poke", "a")
    assert result.exit_code == 1
    assert "disabled" in result.output
    assert not xdg.poke_request("a").exists()


def test_unknown_names(xdg, make_watch):
    make_watch("psg-export", config='[hooks]\ncheck = ["true"]\n')
    for command in ("enable", "disable", "poke"):
        result = run(command, "psg-exprot")
        assert result.exit_code == 1 and "did you mean 'psg-export'" in result.output


def test_rename_moves_the_watch_and_its_state(xdg, make_watch):
    old_dir = make_watch("old", config='[hooks]\ncheck = ["true"]\n')
    ledger = xdg.watch_data_dir("old") / "ledgers" / "sent.json"
    ledger.parent.mkdir(parents=True)
    ledger.write_text('{"version": 1, "entries": {}}')
    result = run("rename", "old", "new")
    assert result.exit_code == 0, result.output
    assert not old_dir.exists() and (old_dir.parent / "new" / "config.toml").exists()
    assert (xdg.watch_data_dir("new") / "ledgers" / "sent.json").exists()
    assert not xdg.watch_state_dir("old").exists()


def test_rename_refusals(xdg, make_watch):
    make_watch("a", config='[hooks]\ncheck = ["true"]\n')
    make_watch("b", config='[hooks]\ncheck = ["true"]\n')
    result = run("rename", "a", "b")
    assert result.exit_code == 1 and "already exists" in result.output
    result = run("rename", "a", "bad name")
    assert result.exit_code == 1 and "not a valid watch name" in result.output
    xdg.watch_state_dir("c").mkdir(parents=True)
    result = run("rename", "a", "c")
    assert result.exit_code == 1 and "state left by an earlier watch" in result.output
    ensure_private_dir(xdg.runtime)
    with hold_lock(xdg.watch_lock("a")):
        result = run("rename", "a", "d")
    assert result.exit_code == 1 and "being polled" in result.output


def test_help_shows_every_panel(xdg):
    output = run("--help").output
    for panel in ("Run", "Develop", "Inspect", "Control"):
        assert panel in output
    for command in ("run", "validate", "poll", "status", "logs", "enable", "disable", "poke", "rename"):
        assert f" {command} " in output


def test_ack_clears_alerts_and_reports_the_count(xdg, make_watch):
    make_watch("a", config='[hooks]\ncheck = ["true"]\n')
    record_alert(xdg, "a", "psg-env-1 failed SHA-256")
    record_alert(xdg, "a", "psg-env-2 failed SHA-256")
    result = run("ack", "a")
    assert result.exit_code == 0, result.output
    assert "a: acknowledged 2 alerts" in result.output
    assert read_alerts(xdg, "a") == []
    assert "no unacknowledged alerts" in run("ack", "a").output


def test_ack_needs_a_watch_or_all_and_refuses_both(xdg, make_watch):
    make_watch("a", config='[hooks]\ncheck = ["true"]\n')
    # usage errors are exit 2 like every other command's, not 1 (which means "the operation failed")
    neither = run("ack")
    assert neither.exit_code == 2 and "give a watch name or --all" in neither.output
    both = run("ack", "a", "--all")
    assert both.exit_code == 2 and "not both" in both.output
    unknown = run("ack", "nope")
    assert unknown.exit_code == 2 and "no watch named" in unknown.output.lower()


def test_ack_all_clears_every_watch_and_state_left_by_gone_watches(xdg, make_watch):
    make_watch("a", config='[hooks]\ncheck = ["true"]\n')
    make_watch("b", config='[hooks]\ncheck = ["true"]\n')
    record_alert(xdg, "a", "one failed")
    record_alert(xdg, "b", "two failed")
    xdg.watch_state_dir("gone").mkdir(parents=True)
    record_alert(xdg, "gone", "state of a deleted watch")
    result = run("ack", "--all")
    assert result.exit_code == 0, result.output
    assert "a: acknowledged 1 alert" in result.output
    assert "b: acknowledged 1 alert" in result.output
    assert "gone: acknowledged 1 alert" in result.output
    assert read_alerts(xdg, "a") == read_alerts(xdg, "b") == read_alerts(xdg, "gone") == []


def test_enable_acknowledges_alerts_too(xdg, make_watch):
    make_watch("a", config='[hooks]\ncheck = ["true"]\n')
    run("disable", "a")
    record_alert(xdg, "a", "one item failed")
    result = run("enable", "a")
    assert result.exit_code == 0, result.output
    assert "a: acknowledged 1 alert" in result.output
    assert read_alerts(xdg, "a") == []


def test_rename_refuses_a_watch_locked_from_another_runtime(xdg, make_watch, monkeypatch, tmp_path):
    make_watch("a", config='[hooks]\ncheck = ["true"]\n')
    with hold_lock(xdg.watch_lock("a")):
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "other-runtime"))
        result = run("rename", "a", "b")
    assert result.exit_code == 1 and "being polled" in result.output


def test_rename_refuses_a_legacy_runtime_watch_lock(xdg, make_watch):
    make_watch("a", config='[hooks]\ncheck = ["true"]\n')
    ensure_private_dir(xdg.runtime)
    with hold_lock(xdg.runtime / "locks" / "a.lock"):
        result = run("rename", "a", "b")
    assert result.exit_code == 1 and "being polled" in result.output
