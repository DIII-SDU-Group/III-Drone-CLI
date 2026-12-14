"""`iii system` on the Pi and the daemon's in-flight refusal (arming audit D1).

The daemon decides; the CLI passes --force and prints the refusal. Its own
stop and restart run through systemd, so the CLI asks the daemon first.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from iii import system


class Refused(RuntimeError):
    def __init__(self, message, response):
        super().__init__(message)
        self.code = response["code"]
        self.response = response


ARMED = {"ok": False, "code": "LIFECYCLE_REFUSED_IN_FLIGHT",
         "error": "stop refused: PX4 reports the aircraft armed",
         "refusals": [{"code": "VEHICLE_ARMED", "reason": "PX4 reports the aircraft armed",
                       "resolve": "disarm and land first; --force never overrides an armed aircraft",
                       "overridable": False}],
         "blocking": ["VEHICLE_ARMED"], "overridable": False}
UNKNOWN = {**ARMED, "error": "stop refused: the Pi's PX4 link has no heartbeat from PX4",
           "refusals": [{"code": "VEHICLE_STATE_UNKNOWN", "reason": "no heartbeat", "resolve": "--force",
                         "overridable": True}],
           "blocking": ["VEHICLE_STATE_UNKNOWN"], "overridable": True}


class Client:
    def __init__(self, refusal=None, socket_exists=True):
        self.refusal = refusal
        self.calls = []
        self.socket_path = SimpleNamespace(exists=lambda: socket_exists)

    def ping(self):
        return True

    def _gate(self, force):
        if self.refusal is not None and not (force and self.refusal["overridable"]):
            raise Refused(self.refusal["error"], self.refusal)

    def stop(self, **kwargs):
        self.calls.append(("stop", kwargs))
        self._gate(kwargs.get("force", False))
        return {"success": True}

    def restart(self, **kwargs):
        self.calls.append(("restart", kwargs))
        self._gate(kwargs.get("force", False))
        return {"success": True}

    def shutdown(self, **kwargs):
        self.calls.append(("shutdown", kwargs))
        self._gate(kwargs.get("force", False))
        return {"success": True}

    def service_start(self, service_id):
        self.calls.append(("service_start", service_id))
        return {"success": True}

    def service_stop(self, service_id, **kwargs):
        self.calls.append(("service_stop", service_id, kwargs))
        self._gate(kwargs.get("force", False))
        return {"success": True}

    def service_restart(self, service_id, **kwargs):
        self.calls.append(("service_restart", service_id, kwargs))
        self._gate(kwargs.get("force", False))
        return {"success": True}

    def lifecycle_check(self, operation, force=False, **fields):
        self.calls.append(("lifecycle_check", operation, force))
        self._gate(force)
        return {"allowed": True}


@pytest.fixture
def local(monkeypatch):
    monkeypatch.setenv("CLI_CONFIGURATION", "dev")
    monkeypatch.setattr(system, "_print_result_summary", lambda *a, **k: None)
    monkeypatch.setattr(system, "_local_autoboot", lambda client: None)
    monkeypatch.setattr(system.TmuxHandler, "kill_session", lambda self, name: True, raising=False)

    def use(client):
        monkeypatch.setattr(system, "_local_client", lambda: client)
        return client

    return use


def _args(**values):
    base = {"skip_cleanup": False, "select_nodes": [], "include_dependencies": False, "cold": False,
            "keep_session": True, "force": False}
    base.update(values)
    return SimpleNamespace(**base)


COMMANDS = [
    (system.stop, {}),
    (system.restart, {"cold": True}),
    (system.shutdown, {}),
]


@pytest.mark.parametrize(("command", "extra"), COMMANDS)
def test_an_armed_aircraft_is_refused_and_force_never_overrides(local, capsys, command, extra):
    client = local(Client(ARMED))
    for force in (False, True):
        with pytest.raises(SystemExit) as exit_:
            command(_args(force=force, **extra))
        assert exit_.value.code == 1
    out = capsys.readouterr().out
    assert "PX4 reports the aircraft armed" in out and "Traceback" not in out
    assert "--force never overrides" in out
    assert client.calls[-1][1].get("force") is True


@pytest.mark.parametrize(("command", "extra"), COMMANDS)
def test_an_unknown_state_is_overridden_by_force(local, capsys, command, extra):
    local(Client(UNKNOWN))
    with pytest.raises(SystemExit) as refused:
        command(_args(**extra))
    assert refused.value.code == 1
    assert "Pass --force" in capsys.readouterr().out
    with pytest.raises(SystemExit) as forced:
        command(_args(force=True, **extra))
    assert forced.value.code == 0


@pytest.mark.parametrize("action", ["stop", "restart"])
def test_a_service_stop_or_restart_passes_force_and_prints_the_refusal(local, capsys, action):
    client = local(Client(ARMED))
    with pytest.raises(SystemExit) as refused:
        system.service(SimpleNamespace(service_action=action, service_id="micro_ros_agent", force=True))
    assert refused.value.code == 1
    name, service_id, kwargs = client.calls[-1]
    assert (name, service_id, kwargs["force"]) == (f"service_{action}", "micro_ros_agent", True)
    assert "PX4 reports the aircraft armed" in capsys.readouterr().out


@pytest.mark.parametrize("action", ["stop", "restart"])
def test_the_daemons_own_stop_asks_the_daemon_first(local, monkeypatch, capsys, action):
    ran = []
    monkeypatch.setattr(system.subprocess, "run", lambda command, check=False: ran.append(command) or
                        SimpleNamespace(returncode=0))
    client = local(Client(ARMED))
    with pytest.raises(SystemExit) as refused:
        system.daemon(SimpleNamespace(daemon_action=action, force=True))
    assert refused.value.code == 1 and ran == []
    assert ("lifecycle_check", f"daemon_{action}", True) in client.calls

    local(Client(UNKNOWN))
    with pytest.raises(SystemExit) as unknown:
        system.daemon(SimpleNamespace(daemon_action=action, force=False))
    assert unknown.value.code == 1 and ran == []
    with pytest.raises(SystemExit) as forced:
        system.daemon(SimpleNamespace(daemon_action=action, force=True))
    assert forced.value.code == 0 and len(ran) == 1


def test_a_daemon_that_is_not_running_is_stopped_or_restarted_without_a_check(local, monkeypatch):
    ran = []
    monkeypatch.setattr(system.subprocess, "run", lambda command, check=False: ran.append(command) or
                        SimpleNamespace(returncode=0))
    client = local(Client(ARMED, socket_exists=False))
    with pytest.raises(SystemExit) as restarted:
        system.daemon(SimpleNamespace(daemon_action="restart", force=False))
    assert restarted.value.code == 0 and len(ran) == 1
    assert client.calls == []


def test_a_daemon_start_is_never_checked(local, monkeypatch):
    ran = []
    monkeypatch.setattr(system.subprocess, "run", lambda command, check=False: ran.append(command) or
                        SimpleNamespace(returncode=0))
    client = local(Client(ARMED))
    with pytest.raises(SystemExit):
        system.daemon(SimpleNamespace(daemon_action="start"))
    assert client.calls == [] and len(ran) == 1


def test_the_parser_offers_force_only_where_the_daemon_refuses():
    import argparse

    parser = argparse.ArgumentParser()
    system.initialize(parser)
    for argv in (["stop", "--force"], ["restart", "--cold", "--force"], ["shutdown", "--force"],
                 ["service", "stop", "micro_ros_agent", "--force"], ["service", "restart", "x", "--force"],
                 ["daemon", "stop", "--force"], ["daemon", "restart", "--force"]):
        assert parser.parse_args(argv).force is True
    for argv in (["start", "--force"], ["boot", "--force"], ["service", "start", "x", "--force"],
                 ["daemon", "start", "--force"]):
        with pytest.raises(SystemExit):
            parser.parse_args(argv)
