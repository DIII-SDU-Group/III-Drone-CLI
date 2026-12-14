"""`iii system boot` and `status` against a daemon or Runtime API whose setup drifted (docs: "Setup drift").

Workstation, 2026-12-12: daemons started before the Python debugger ports
became opt-in kept handing *_DEBUG_PORT to every managed process (the
charger/gripper driver at 95 % CPU under debugpy) through every boot, shutdown
and start, until `iii system daemon restart`.
"""

from types import SimpleNamespace

import pytest

from iii import system

STALE = {
    "state": "changed",
    "started_at": "2026-12-11T20:40:00Z",
    "changed": ["setup/setup_dev.bash", "iii_drone_supervision.system_spec (code)"],
    "detail": "changed since ...",
    "environment": {"III_SYSTEM_PROFILE": "sim", "debug_ports": [f"P{i}_DEBUG_PORT" for i in range(6)]},
}
CURRENT = {"state": "current", "started_at": "2026-12-12T09:00:00Z", "changed": [],
           "environment": {"III_SYSTEM_PROFILE": "sim", "debug_ports": []}}


class _Daemon:
    """Answers ``ping`` from a script of answers; records the boot."""

    def __init__(self, pings):
        self.pings = list(pings)
        self.events = []

    def _request(self, payload, timeout_sec=None):
        assert payload == {"command": "ping"}
        answer = self.pings[0] if len(self.pings) == 1 else self.pings.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def boot(self, profile):
        self.events.append(("boot", profile))
        return {"booted": True, "boot_entities": [], "tmux": {"session_name": "iii_sim", "windows": []}}


class _Tmux:
    def session_running(self, name):
        return False

    def kill_session(self, name):
        return True

    def start(self, spec, attach=False):
        return True


@pytest.fixture
def boot_env(monkeypatch):
    monkeypatch.setenv("CLI_CONFIGURATION", "dev")
    monkeypatch.setattr(system, "_px4_baseline_gate", lambda profile: None)
    monkeypatch.setattr(system, "_sim_mission_catalog_preflight",
                        lambda: {"rebuilt": False, "catalog_hash": "sha256:x"})
    monkeypatch.setattr(system, "TmuxHandler", _Tmux)
    monkeypatch.setattr(system, "_daemon_stop_refusal", lambda operation, force: None)
    monkeypatch.setattr(system, "_runtime_api_health", lambda timeout=2.0: None)
    monkeypatch.setattr(system.time, "sleep", lambda seconds: None)
    restarts = []

    def fake_run(command, check=False, **kwargs):
        restarts.append(command[-1])
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(system.subprocess, "run", fake_run)
    return restarts


def _boot(monkeypatch, daemon) -> int:
    monkeypatch.setattr(system, "_ensure_local_daemon", lambda: daemon)
    with pytest.raises(SystemExit) as exc_info:
        system.boot(SimpleNamespace(attach=False, profile="sim"))
    return exc_info.value.code


def test_boot_restarts_an_idle_drifted_daemon_on_a_development_host(monkeypatch, capsys, boot_env):
    daemon = _Daemon([{"booted": False, "setup_drift": STALE},
                      ConnectionRefusedError(),  # restarting
                      {"booted": False, "setup_drift": CURRENT}])
    assert _boot(monkeypatch, daemon) == 0
    assert boot_env == ["iii-system-daemon.service"]
    assert daemon.events == [("boot", "sim")]
    out = capsys.readouterr().out
    assert ("System daemon setup: STALE - started 2026-12-11T20:40:00Z; changed since: setup/setup_dev.bash, "
            "iii_drone_supervision.system_spec (code)") in out
    assert "6 *_DEBUG_PORT variables" in out
    assert "System daemon restarted with the current setup." in out


def test_boot_leaves_a_current_daemon_alone(monkeypatch, boot_env):
    daemon = _Daemon([{"booted": False, "setup_drift": CURRENT}])
    assert _boot(monkeypatch, daemon) == 0
    assert boot_env == []
    assert daemon.events == [("boot", "sim")]


def test_a_daemon_from_before_the_check_is_restarted_once_on_a_development_host(monkeypatch, capsys, boot_env):
    """int1, 2026-12-12: a daemon from 12-11 20:40 still handed out 6 *_DEBUG_PORT variables."""
    daemon = _Daemon([{"booted": False}, {"booted": False, "setup_drift": CURRENT}])
    assert _boot(monkeypatch, daemon) == 0
    assert boot_env == ["iii-system-daemon.service"]
    out = capsys.readouterr().out
    assert "System daemon setup: STALE - it runs code from before the setup drift check" in out
    assert "System daemon restarted with the current setup." in out


def test_a_runtime_api_from_before_the_check_is_restarted_on_a_development_host(monkeypatch, capsys, boot_env):
    answers = [{"api": "up"}, {"api": "up", "setup_drift": CURRENT}]
    monkeypatch.setattr(system, "_runtime_api_health", lambda timeout=2.0: answers.pop(0))
    daemon = _Daemon([{"booted": False, "setup_drift": CURRENT}])
    assert _boot(monkeypatch, daemon) == 0
    assert boot_env == ["iii-runtime-api.service"]
    assert "Runtime API restarted with the current setup." in capsys.readouterr().out


def test_an_unknown_drift_is_not_a_reason_to_restart(monkeypatch, boot_env):
    daemon = _Daemon([{"booted": False, "setup_drift": {"state": "unknown", "detail": "fingerprint failed"}}])
    assert _boot(monkeypatch, daemon) == 0
    assert boot_env == []


def test_a_provisioned_pi_daemon_is_reported_never_restarted(monkeypatch, capsys, boot_env):
    daemon = _Daemon([{"booted": False, "setup_drift": STALE,
                       "autoboot": {"provisioned_profile": "real", "enabled": True}}])
    assert _boot(monkeypatch, daemon) == 0
    assert boot_env == []
    assert daemon.events == [("boot", "sim")]
    out = capsys.readouterr().out
    assert "System daemon setup: STALE" in out
    assert '"iii system daemon restart"' in out
    assert "disarmed on the ground" in out


def test_a_booted_drifted_daemon_is_not_restarted(monkeypatch, capsys, boot_env):
    daemon = _Daemon([{"booted": True, "setup_drift": STALE}])
    assert _boot(monkeypatch, daemon) == 0
    assert boot_env == []
    assert '"iii system shutdown", then "iii system boot" restarts the system daemon' in capsys.readouterr().out


def test_a_refused_restart_refuses_the_boot(monkeypatch, capsys, boot_env):
    monkeypatch.setattr(system, "_daemon_stop_refusal", lambda operation, force: "PX4 log download running")
    daemon = _Daemon([{"booted": False, "setup_drift": STALE}])
    assert _boot(monkeypatch, daemon) == 1
    assert boot_env == []
    assert daemon.events == []
    assert "PX4 log download running" in capsys.readouterr().out


def test_a_daemon_still_stale_after_its_restart_boots_without_a_loop(monkeypatch, capsys, boot_env):
    daemon = _Daemon([{"booted": False, "setup_drift": STALE}])
    assert _boot(monkeypatch, daemon) == 0
    assert boot_env == ["iii-system-daemon.service"]
    assert daemon.events == [("boot", "sim")]
    assert "Still stale after the restart" in capsys.readouterr().out


def test_a_daemon_that_does_not_come_back_fails_the_boot(monkeypatch, capsys, boot_env):
    monkeypatch.setattr(system, "SETUP_DRIFT_RESTART_TIMEOUT_S", 0.0)
    daemon = _Daemon([{"booted": False, "setup_drift": STALE}, ConnectionRefusedError()])
    assert _boot(monkeypatch, daemon) == 1
    assert daemon.events == []
    assert "did not answer within 0 s of its restart" in capsys.readouterr().out


def test_boot_restarts_a_drifted_runtime_api_on_a_development_host(monkeypatch, capsys, boot_env):
    answers = [{"api": "up", "setup_drift": STALE}, None, {"api": "up", "setup_drift": CURRENT}]
    monkeypatch.setattr(system, "_runtime_api_health", lambda timeout=2.0: answers.pop(0))
    monkeypatch.setenv("III_RUNTIME_API_SERVICE", "test-api.service")
    daemon = _Daemon([{"booted": False, "setup_drift": CURRENT}])
    assert _boot(monkeypatch, daemon) == 0
    assert boot_env == ["test-api.service"]
    out = capsys.readouterr().out
    assert "Runtime API setup: STALE" in out
    assert "Runtime API restarted with the current setup." in out


def test_a_provisioned_pi_runtime_api_is_reported_never_restarted(monkeypatch, capsys, boot_env):
    monkeypatch.setattr(system, "_runtime_api_health", lambda timeout=2.0: {"api": "up", "setup_drift": STALE})
    daemon = _Daemon([{"booted": False, "setup_drift": CURRENT, "autoboot": {"provisioned_profile": "hil"}}])
    assert _boot(monkeypatch, daemon) == 0
    assert boot_env == []
    assert '"iii api restart"' in capsys.readouterr().out


def test_status_reports_a_stale_daemon_and_runtime_api(capsys):
    result = {"booted": False, "profile": "sim", "managed_nodes": {}, "processes": {}, "services": {},
              "setup_drift": STALE}
    system._print_status_result(result, runtime_api={"api": "up", "setup_drift": STALE})
    out = capsys.readouterr().out
    assert "System daemon setup: STALE - started 2026-12-11T20:40:00Z" in out
    assert "and so does every process it starts" in out
    assert 'iii system boot" restarts the system daemon before booting.' in out
    assert "Runtime API setup: STALE" in out
    assert 'iii system boot" restarts the Runtime API before booting.' in out


def test_status_is_quiet_on_a_current_setup_and_names_debugger_listeners(capsys):
    result = {"booted": False, "profile": "sim", "managed_nodes": {}, "processes": {}, "services": {},
              "setup_drift": CURRENT}
    system._print_status_result(result)
    assert "setup:" not in capsys.readouterr().out
    debug = {**CURRENT, "environment": {"debug_ports": ["CHARGER_GRIPPER_DEBUG_PORT"]}}
    system._print_status_result({**result, "setup_drift": debug})
    assert "Python debugger listeners: on (1 *_DEBUG_PORT variables, III_PYTHON_DEBUG=1)." in capsys.readouterr().out


def test_start_warns_about_a_stale_daemon(monkeypatch, capsys):
    monkeypatch.setenv("CLI_CONFIGURATION", "dev")
    monkeypatch.setattr(system, "_px4_baseline_gate", lambda profile: None)

    class _Client(_Daemon):
        def ping(self):
            return True

        def start(self, **kwargs):
            return {"success": True, "managed_nodes": {}}

    monkeypatch.setattr(system, "_local_client", lambda: _Client([{"booted": True, "setup_drift": STALE}]))
    with pytest.raises(SystemExit):
        system.start(SimpleNamespace(skip_activate=False, select_nodes=[], include_dependencies=False))
    out = capsys.readouterr().out
    assert "System daemon setup: STALE" in out
    assert '"iii system shutdown", then "iii system boot"' in out
