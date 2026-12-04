"""The Pi-side cable hold check before `iii system daemon stop|restart` and
`iii api stop|restart`, and `iii px4 reboot` against a held aircraft."""

from __future__ import annotations

import argparse
import importlib
import json
import socketserver
import threading
from types import SimpleNamespace

import pytest

from iii import api, cable_hold_check, px4_reboot
from iii.__main__ import main

HOLD = {
    "code": "III_CABLE_HOLD", "held": True, "available": True, "gripper_known_open": False,
    "reason": "Cable hold: the gripper reports CLOSED (latched): the aircraft may be hanging on the cable; "
              "nothing that restarts or reboots onboard software runs now, and --force does not override this",
    "resolve": "leave the cable first",
}
CLEAR = {"code": "III_CABLE_HOLD", "held": False, "available": True, "reason": None, "gripper_known_open": True}


class Client:
    def __init__(self, tmp_path, *, status=None, raises=None, socket=True):
        self.socket_path = tmp_path / "system_manager.sock"
        if socket:
            self.socket_path.touch()
        self.status = status
        self.raises = raises

    def runtime_status(self):
        if self.raises is not None:
            raise self.raises
        return self.status


def _check(tmp_path, profile="real", **kwargs):
    return cable_hold_check.check("restart the system daemon", profile=profile,
                                  client_factory=lambda: Client(tmp_path, **kwargs))


def test_a_daemon_that_is_not_running_has_nothing_to_hold(tmp_path):
    assert _check(tmp_path, socket=False).allowed
    assert _check(tmp_path, raises=ConnectionRefusedError()).allowed
    assert _check(tmp_path, raises=FileNotFoundError()).allowed


@pytest.mark.parametrize("profile", ["real", "opti_track", "hil", "sim", ""])
def test_a_held_aircraft_is_refused_on_every_profile(tmp_path, profile):
    verdict = _check(tmp_path, profile, status={"booted": True, "cable_hold": HOLD})
    assert not verdict.allowed and verdict.code == "III_CABLE_HOLD"
    assert verdict.message.startswith("Refused to restart the system daemon. Cable hold: the gripper reports CLOSED")
    assert verdict.message.endswith("To resolve: leave the cable first")


def test_a_clear_hold_is_allowed(tmp_path):
    verdict = _check(tmp_path, status={"booted": True, "cable_hold": CLEAR})
    assert verdict.allowed and verdict.cable_hold == CLEAR


@pytest.mark.parametrize("case", ["older daemon", "inputs down", "no answer", "no client"])
@pytest.mark.parametrize("profile, allowed", [("real", False), ("opti_track", False), ("", False),
                                               ("hil", True), ("sim", True)])
def test_an_unreadable_hold_refuses_on_an_aircraft_and_not_on_a_virtual_profile(tmp_path, case, profile, allowed):
    if case == "no client":
        def broken():
            raise ImportError("no iii_drone_runtime")

        verdict = cable_hold_check.check("stop the Runtime API", profile=profile, client_factory=broken)
    else:
        kwargs = {
            "older daemon": {"status": {"booted": True}},
            "inputs down": {"status": {"cable_hold": {**CLEAR, "available": False, "held": False,
                                                      "error": "ROS inputs not running"}}},
            "no answer": {"raises": RuntimeError("Timed out waiting for system daemon response")},
        }[case]
        verdict = _check(tmp_path, profile, **kwargs)
    assert verdict.allowed is allowed
    if not allowed:
        assert verdict.code == "III_CABLE_HOLD_UNREADABLE" and "may be hanging on the cable unseen" in verdict.message


def test_the_profile_comes_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("III_SYSTEM_PROFILE", "sim")
    verdict = cable_hold_check.check("x", client_factory=lambda: Client(tmp_path, status={}))
    assert verdict.allowed
    monkeypatch.setenv("III_SYSTEM_PROFILE", "real")
    assert not cable_hold_check.check("x", client_factory=lambda: Client(tmp_path, status={})).allowed


# -- iii system daemon ----------------------------------------------------------------------


def _daemon_command(monkeypatch, tmp_path, action, status):
    monkeypatch.setenv("CLI_CONFIGURATION", "dev")
    monkeypatch.setenv("III_SYSTEM_PROFILE", "real")
    system = importlib.import_module("iii.system")
    calls = []
    monkeypatch.setattr(system.subprocess, "run", lambda cmd, **kwargs: calls.append(cmd) or SimpleNamespace(returncode=0))
    monkeypatch.setattr(cable_hold_check, "_daemon_client", lambda: Client(tmp_path, status=status))
    return system, calls


@pytest.mark.parametrize("action", ["stop", "restart"])
def test_the_daemon_unit_is_not_stopped_or_restarted_on_the_cable(monkeypatch, tmp_path, action):
    from iii.system_client import _runtime_client

    system, calls = _daemon_command(monkeypatch, tmp_path, action, {"cable_hold": HOLD})
    with pytest.raises(_runtime_client.DaemonCommandRefused) as refused:
        system.daemon(SimpleNamespace(daemon_action=action))
    assert refused.value.code == "III_CABLE_HOLD" and "Cable hold" in str(refused.value)
    assert calls == []


@pytest.mark.parametrize("action", ["start", "status", "stop", "restart"])
def test_the_daemon_unit_runs_when_not_held(monkeypatch, tmp_path, action):
    hold = HOLD if action in ("start", "status") else CLEAR
    system, calls = _daemon_command(monkeypatch, tmp_path, action, {"cable_hold": hold})
    with pytest.raises(SystemExit) as exited:
        system.daemon(SimpleNamespace(daemon_action=action))
    assert exited.value.code == 0 and calls and calls[-1][-2:] == [action, "iii-system-daemon.service"]


def test_the_daemon_refusal_reaches_the_operator_as_a_rejection(monkeypatch, tmp_path):
    system, calls = _daemon_command(monkeypatch, tmp_path, "restart", {"cable_hold": HOLD})
    environment = {"III_OPERATION_STATE_DIR": str(tmp_path / "operations"), "CLI_CONFIGURATION": "dev",
                   "III_SYSTEM_PROFILE": "real"}
    out = _Writer()
    status = main(["system", "daemon", "restart", "--confirm", "--non-interactive", "--json"], stdout=out,
                  environment=environment)
    result = json.loads(out.value)
    assert status == 20 and result["outcome"] == "rejected" and result["code"] == "III_CABLE_HOLD"
    assert "Cable hold" in result["summary"] and calls == []


# -- iii api ------------------------------------------------------------------------------------


class _Writer:
    def __init__(self):
        self.value = ""

    def write(self, value):
        self.value += value

    def flush(self):
        pass


@pytest.mark.parametrize("action", ["stop", "restart"])
def test_the_runtime_api_is_not_stopped_or_restarted_on_the_cable(monkeypatch, tmp_path, action):
    calls = []
    monkeypatch.setattr(api.subprocess, "run", lambda command, **kwargs: calls.append(command))
    monkeypatch.setattr(cable_hold_check, "_daemon_client", lambda: Client(tmp_path, status={"cable_hold": HOLD}))
    result = api._execute(argparse.Namespace(api_action=action, _iii_environment={"III_SYSTEM_PROFILE": "real"}))
    assert result.outcome.value == "rejected" and result.code == "III_CABLE_HOLD"
    assert "Cable hold" in result.findings[0].message and calls == []


def test_the_runtime_api_refusal_through_the_cli(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(api.subprocess, "run", lambda command, **kwargs: calls.append(command))
    monkeypatch.setattr(cable_hold_check, "_daemon_client",
                        lambda: Client(tmp_path, status={"cable_hold": {**CLEAR, "available": False}}))
    out = _Writer()
    status = main(["api", "restart", "--confirm", "--non-interactive", "--json"], stdout=out,
                  environment={"III_OPERATION_STATE_DIR": str(tmp_path / "ops"), "III_SYSTEM_PROFILE": "real"})
    result = json.loads(out.value)
    assert status == 20 and result["code"] == "III_CABLE_HOLD_UNREADABLE" and calls == []


def test_the_runtime_api_start_and_a_clear_restart_run(monkeypatch, tmp_path):
    import subprocess

    calls = []
    monkeypatch.setattr(api.subprocess, "run", lambda command, **kwargs: calls.append(command)
                        or subprocess.CompletedProcess(command, 0, "", ""))
    monkeypatch.setattr(cable_hold_check, "_daemon_client", lambda: Client(tmp_path, status={"cable_hold": HOLD}))
    started = api._execute(argparse.Namespace(api_action="start", _iii_environment={"III_SYSTEM_PROFILE": "real"}))
    assert started.code == "III_API_START_COMPLETED"
    monkeypatch.setattr(cable_hold_check, "_daemon_client", lambda: Client(tmp_path, status={"cable_hold": CLEAR}))
    restarted = api._execute(argparse.Namespace(api_action="restart", _iii_environment={"III_SYSTEM_PROFILE": "real"}))
    assert restarted.code == "III_API_RESTART_COMPLETED"
    assert calls[-1] == ["sudo", "-n", "systemctl", "restart", "iii-runtime-api.service"]


def test_the_check_reads_a_real_daemon_socket(monkeypatch, tmp_path):
    socket_path = tmp_path / "daemon.sock"

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            request = json.loads(self.rfile.readline().decode("utf-8"))
            assert request["command"] == "runtime_status"
            self.wfile.write((json.dumps({"ok": True, "result": {"cable_hold": HOLD}}) + "\n").encode("utf-8"))

    server = socketserver.ThreadingUnixStreamServer(str(socket_path), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("III_SYSTEM_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("III_SYSTEM_DAEMON_SOCKET", str(socket_path))
    try:
        from iii.system_client import DaemonClient

        verdict = cable_hold_check.check("restart the Runtime API", profile="real", client_factory=DaemonClient)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=1.0)
    assert not verdict.allowed and verdict.code == "III_CABLE_HOLD"
    # The socket is gone with the daemon: nothing to hold.
    socket_path.unlink(missing_ok=True)
    from iii.system_client import DaemonClient

    assert cable_hold_check.check("x", profile="real", client_factory=DaemonClient).allowed


# -- iii px4 reboot -----------------------------------------------------------------------------


CABLE = {"code": "III_CABLE_HOLD", "reason": HOLD["reason"], "resolve": "leave the cable first", "overridable": False}
III = {"code": "III_RUNNING", "reason": "III's flight stack is running", "resolve": "stop III", "overridable": False}


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("restart_iii", [False, True])
def test_px4_reboot_is_refused_on_the_cable_even_forced_and_iii_is_not_stopped(monkeypatch, force, restart_iii):
    calls = []

    class Api:
        def px4_reboot_state(self):
            calls.append("state")
            return {"allowed": False, "refusals": [CABLE, III], "blocking": ["III_CABLE_HOLD", "III_RUNNING"],
                    "iii_running": ["charger_gripper"]}

        def command(self, command_id, parameters):
            calls.append(command_id)
            return {"accepted": True}

        def px4_reboot(self, *, force=False):
            calls.append("reboot")
            return {"accepted": True}

    monkeypatch.setattr(px4_reboot, "_api", lambda args, timeout: Api())
    args = argparse.Namespace(host="pi.local", force=force, restart_iii=restart_iii, timeout=5.0,
                              _iii_progress_stream=_Writer())
    result = px4_reboot.reboot(args, clock=lambda: 0.0, sleep=lambda _s: None)
    assert result.outcome.value == "rejected" and result.code == px4_reboot.REFUSED
    assert "Cable hold" in result.summary
    assert any("To resolve: leave the cable first" in finding.message for finding in result.findings)
    assert calls == ["state"]  # III was not stopped and nothing was sent
