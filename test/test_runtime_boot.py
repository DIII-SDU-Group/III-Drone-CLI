"""Auto-boot after a restart, and the deploy's parameter sync behind a fresh vehicle reading."""

from __future__ import annotations

from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from iii import developer_deploy, host, runtime_boot, system, vehicle_gate
from iii.runtime_api_client import RuntimeApiError


# -- vehicle readings -----------------------------------------------------------------


def _vehicle(armed, in_air=False, *, fresh=True):
    def evidence(value):
        return {"value": value, "freshness": "fresh" if fresh else "stale", "source_availability": "available"}

    return {"telemetry_fields": {"armed": evidence(armed), "in_air": evidence(in_air)}}


def _status(ready, alive=True):
    agent = {"alive": alive, "ready": ready, "reason": "ready" if ready else "waiting for /fmu/out topics"}
    return {"accepted": True, "result": {"daemon": {"booted": True, "services": {"micro_ros_agent": agent}}}}


class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(seconds, 0.5)


class _Api:
    """A Runtime API whose answers follow a script indexed by poll."""

    def __init__(self, vehicles, statuses=None):
        self.vehicles = list(vehicles)
        self.statuses = list(statuses or [_status(True)])
        self.polls = 0

    def _at(self, items):
        item = items[min(self.polls, len(items) - 1)]
        if isinstance(item, Exception):
            raise item
        return item

    def vehicle_status(self):
        value = self._at(self.vehicles)
        return value

    def command(self, command_id, parameters):
        assert command_id == "runtime.status"
        value = self._at(self.statuses)
        self.polls += 1
        return value


def _wait(api, *, booted=True, timeout=45.0):
    clock = _Clock()
    progress = StringIO()
    gate = runtime_boot.wait_for_parameter_gate(
        api, booted=booted, timeout_seconds=timeout, clock=clock, sleep=clock.sleep, progress=progress
    )
    return gate, clock, progress.getvalue()


def test_a_fresh_disarmed_reading_syncs_without_force():
    gate, clock, _ = _wait(_Api([_vehicle(False)]))
    assert gate.decision == runtime_boot.SYNC and gate.force is False
    assert clock.now == 0.0
    assert "armed=False (fresh)" in gate.reading


def test_a_fresh_armed_reading_blocks_the_sync():
    gate, _, _ = _wait(_Api([_vehicle(True)]))
    assert gate.decision == runtime_boot.BLOCK
    assert gate.reason == "vehicle is armed"
    gate, _, _ = _wait(_Api([_vehicle(False, in_air=True)]))
    assert gate.decision == runtime_boot.BLOCK and gate.reason == "vehicle is in flight"


def test_no_fresh_reading_by_the_timeout_syncs_with_force():
    unreadable = RuntimeApiError("connection refused")
    gate, clock, progress = _wait(_Api([unreadable]), timeout=45.0)
    assert gate.decision == runtime_boot.FORCE and gate.force is True
    assert gate.reason.startswith("no fresh vehicle reading within 45 s")
    assert "connection refused" in gate.reason
    assert 45.0 <= clock.now < 47.0
    assert "[wait] parameter sync: waiting for" in progress
    # A stale armed report is not fresh: it does not block, the sync's own
    # --force gate refuses it.
    gate, _, _ = _wait(_Api([_vehicle(True, fresh=False)]))
    assert gate.decision == runtime_boot.FORCE


def test_an_agent_that_comes_up_late_within_the_bound_is_waited_for():
    statuses = [_status(False, alive=False)] * 3 + [_status(False)] * 5 + [_status(True)]
    gate, clock, progress = _wait(_Api([_vehicle(False)], statuses))
    assert gate.decision == runtime_boot.SYNC
    assert 0.0 < clock.now < 45.0
    # Coming up is reported as such, never as an error (item 9).
    assert "micro_ros_agent stopped" in progress
    assert "micro_ros_agent starting" in progress
    assert "not running" not in progress


def test_a_reading_that_turns_armed_during_the_wait_blocks():
    vehicles = [_vehicle(None, fresh=False)] * 4 + [_vehicle(True)]
    gate, clock, _ = _wait(_Api(vehicles, [_status(False)]))
    assert gate.decision == runtime_boot.BLOCK
    assert 0.0 < clock.now < 45.0


def test_without_a_booted_runtime_only_the_reading_counts():
    gate, _, _ = _wait(_Api([_vehicle(False)], [_status(False, alive=False)]), booted=False)
    assert gate.decision == runtime_boot.SYNC


# -- the auto-boot wait on the Pi ---------------------------------------------------------


def _serve_socket(tmp_path, replies):
    """A fake daemon socket answering pings with ``replies`` in turn."""
    import socket
    import threading

    path = tmp_path / "daemon.sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    server.listen(8)

    def serve():
        for reply in replies:
            connection, _ = server.accept()
            with connection:
                connection.recv(4096)
                connection.sendall((json.dumps(reply) + "\n").encode())
        server.close()

    threading.Thread(target=serve, daemon=True).start()
    return path


def _run_wait_script(tmp_path, socket_path, timeout="5"):
    script = runtime_boot._WAIT_SCRIPT
    env_file = tmp_path / "runtime.env"
    env_file.write_text(f"III_SYSTEM_DAEMON_SOCKET={socket_path}\n", encoding="utf-8")
    workspace = tmp_path / "ws"
    for item in ("install/setup.bash", ".venv/bin/python"):
        (workspace / item).parent.mkdir(parents=True, exist_ok=True)
        (workspace / item).write_text("", encoding="utf-8")
    script = script.replace("/etc/iii/runtime.env", str(env_file)).replace("/home/iii/ws", str(workspace))
    return subprocess.run([sys.executable, "-c", script, timeout], capture_output=True, text=True, timeout=30)


def test_the_wait_script_waits_until_the_autoboot_settles(tmp_path):
    pending = {"ok": True, "result": {"booted": False, "autoboot": {"state": "booting", "settled": False}}}
    booted = {"ok": True, "result": {"booted": True, "autoboot": {
        "state": "booted", "settled": True, "provisioned_profile": "hil", "detail": "booted profile hil"}}}
    completed = _run_wait_script(tmp_path, _serve_socket(tmp_path, [pending, booted]))
    assert completed.returncode == 0, completed.stderr
    report = runtime_boot.parse(completed.stdout)
    assert report.booted is True and report.state == "booted" and report.profile == "hil"


def test_the_wait_script_fails_when_every_attempt_failed(tmp_path):
    failed = {"ok": True, "result": {"booted": False, "autoboot": {
        "state": "failed", "settled": True, "detail": "III did not boot: all 3 attempts failed"}}}
    completed = _run_wait_script(tmp_path, _serve_socket(tmp_path, [failed]))
    assert completed.returncode == runtime_boot.NOT_BOOTED_EXIT
    assert "all 3 attempts failed" in completed.stderr
    assert runtime_boot.parse(completed.stdout).state == "failed"


def test_the_wait_script_accepts_an_operator_hold(tmp_path):
    held = {"ok": True, "result": {"booted": False, "autoboot": {
        "state": "held", "settled": True, "detail": "III was shut down by the operator"}}}
    completed = _run_wait_script(tmp_path, _serve_socket(tmp_path, [held]))
    assert completed.returncode == 0
    report = runtime_boot.parse(completed.stdout)
    assert report.state == "held"
    assert runtime_boot.findings(report)[0].code == "III_RUNTIME_HELD_DOWN"
    assert runtime_boot.next_actions(report, "iii.local")[-1].command[:3] == ("iii", "system", "boot")


def test_the_wait_script_times_out_without_a_daemon(tmp_path):
    completed = _run_wait_script(tmp_path, tmp_path / "missing.sock", timeout="1")
    assert completed.returncode == runtime_boot.NOT_BOOTED_EXIT
    assert runtime_boot.parse(completed.stdout).state == "timed_out"


# -- iii deploy dev ----------------------------------------------------------------------


def _deploy_workspace(tmp_path: Path) -> Path:
    for relative in ("deployment", "scripts", "src/pkg", "setup", "tools", developer_deploy.PARAMETER_SETS_SOURCE):
        (tmp_path / relative).mkdir(parents=True, exist_ok=True)
    cli = tmp_path / "tools/III-Drone-CLI/bin/iii"
    cli.parent.mkdir(parents=True)
    cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    cli.chmod(0o755)
    return tmp_path


BOOTED = json.dumps({"booted": True, "autoboot": {
    "state": "booted", "settled": True, "provisioned_profile": "real", "detail": "booted"}})


def _deploy(monkeypatch, tmp_path, *, profile="real", gate=None, boot_stdout=BOOTED, boot_code=0, **overrides):
    workspace = _deploy_workspace(tmp_path / "workspace")
    monkeypatch.setattr(developer_deploy, "_workspace", lambda: workspace)
    monkeypatch.setattr(
        vehicle_gate, "evaluate",
        lambda *_a, **_k: vehicle_gate.RestartGate(True, profile, "the aircraft is disarmed and landed"),
    )
    calls = []

    def fake_run(command, *, stage=None, **_kwargs):
        calls.append((stage, list(command)))
        if stage == "boot":
            return {"command": list(command), "returncode": boot_code, "stdout": boot_stdout,
                    "stderr": "" if not boot_code else "III did not boot after the restart: all 3 attempts failed",
                    "log": "fake.log", "interrupted": False}
        return {"command": list(command), "returncode": 0, "stdout": "", "stderr": "", "log": "fake.log",
                "interrupted": False}

    monkeypatch.setattr(developer_deploy, "_run", fake_run)
    waited = []

    def fake_gate(client, *, booted, progress=None, **_kwargs):
        waited.append(booted)
        return gate

    monkeypatch.setattr(runtime_boot, "wait_for_parameter_gate", fake_gate)
    values = {
        "host": "10.42.0.14", "user": "iii", "remote_workspace": "/home/iii/ws", "path": ["setup"],
        "mirror": False, "build": False, "restart": False, "_iii_dry_run": False,
        "_iii_environment": {"III_DEVELOPER_DEPLOY_RECEIPTS": str(tmp_path / "receipts")},
    }
    values.update(overrides)
    result = developer_deploy.deploy(SimpleNamespace(**values))
    return result, calls, waited


def _stages(calls):
    return [stage for stage, _ in calls]


def test_a_deployment_waits_for_the_autoboot_and_reports_it(monkeypatch, tmp_path):
    result, calls, waited = _deploy(monkeypatch, tmp_path)

    assert result.code == "III_DEVELOPER_DEPLOY_COMPLETED"
    stages = _stages(calls)
    assert stages.index("restart") + 1 == stages.index("boot")
    assert "python3 -c" in calls[stages.index("boot")][1][-1]
    assert "III is booted with the stack stopped" in result.summary
    assert result.payload["boot"]["booted"] is True
    assert any(finding.code == "III_RUNTIME_BOOTED" for finding in result.findings)
    assert result.next_actions[0].command[:3] == ("iii", "system", "start")
    receipt = json.loads(Path(result.payload["receipt"]).read_text(encoding="utf-8"))
    assert receipt["boot"]["state"] == "booted"
    # Without --parameters defaults there is no vehicle wait.
    assert waited == []


def test_a_deployment_whose_runtime_does_not_boot_fails_with_the_reason(monkeypatch, tmp_path):
    failed = json.dumps({"booted": False, "autoboot": {"state": "failed", "settled": True,
                                                       "detail": "all 3 attempts failed"}})
    result, calls, _ = _deploy(monkeypatch, tmp_path, boot_stdout=failed, boot_code=3, parameters="defaults",
                               gate=runtime_boot.ParameterGate(runtime_boot.SYNC, "disarmed"))

    assert result.code == "III_DEVELOPER_DEPLOY_FAILED"
    assert "all 3 attempts failed" in result.findings[0].message
    assert "parameter sync" not in _stages(calls)


def test_a_held_runtime_is_reported_not_failed(monkeypatch, tmp_path):
    held = json.dumps({"booted": False, "autoboot": {"state": "held", "settled": True,
                                                     "detail": "III was shut down by the operator at X"}})
    result, _, _ = _deploy(monkeypatch, tmp_path, boot_stdout=held)

    assert result.code == "III_DEVELOPER_DEPLOY_COMPLETED"
    assert "III stays shut down" in result.summary
    assert any(finding.code == "III_RUNTIME_HELD_DOWN" for finding in result.findings)
    assert any(action.command[:3] == ("iii", "system", "boot") for action in result.next_actions)


def _sync_command(calls):
    return next(command[-1] for stage, command in calls if stage == "parameter sync")


def test_parameters_defaults_with_a_fresh_disarmed_reading_sync_without_force(monkeypatch, tmp_path):
    gate = runtime_boot.ParameterGate(runtime_boot.SYNC, "PX4 reports the aircraft disarmed and landed",
                                      3.0, "armed=False (fresh), in_air=False (fresh)")
    result, calls, waited = _deploy(monkeypatch, tmp_path, gate=gate, parameters="defaults")

    assert result.code == "III_DEVELOPER_DEPLOY_COMPLETED"
    assert waited == [True]
    stages = _stages(calls)
    assert stages.index("boot") < stages.index("parameter sync")
    sync = _sync_command(calls)
    assert "--mode defaults --confirm --non-interactive" in sync and "--force" not in sync
    assert result.payload["parameter_gate"]["decision"] == "sync"
    assert any(finding.code == "III_DEVELOPER_DEPLOY_PARAMETERS_CHECKED" for finding in result.findings)


def test_parameters_defaults_with_a_fresh_armed_reading_are_blocked(monkeypatch, tmp_path):
    gate = runtime_boot.ParameterGate(runtime_boot.BLOCK, "vehicle is armed", 2.0,
                                      "armed=True (fresh), in_air=False (fresh)")
    result, calls, _ = _deploy(monkeypatch, tmp_path, gate=gate, parameters="defaults", force=True)

    assert "parameter sync" not in _stages(calls)
    assert result.outcome.value == "warning"
    assert "parameter sync was blocked" in result.summary
    blocked = next(f for f in result.findings if f.code == "III_DEVELOPER_DEPLOY_PARAMETERS_BLOCKED")
    assert "vehicle is armed" in blocked.message and "armed=True (fresh)" in blocked.message
    assert result.next_actions[0].command[:3] == ("iii", "config", "sync")


def test_parameters_defaults_without_a_fresh_reading_sync_with_force_and_say_so(monkeypatch, tmp_path):
    gate = runtime_boot.ParameterGate(runtime_boot.FORCE, "no fresh vehicle reading within 45 s (PX4 silent)", 45.0)
    result, calls, _ = _deploy(monkeypatch, tmp_path, gate=gate, parameters="defaults")

    assert "--force --confirm" in _sync_command(calls)
    forced = next(f for f in result.findings if f.code == "III_DEVELOPER_DEPLOY_PARAMETERS_FORCED")
    assert "no fresh vehicle reading within 45 s" in forced.message
    assert "the deploy's own disarmed-and-landed check from" in forced.message


def test_parameters_defaults_on_hil_need_no_reading(monkeypatch, tmp_path):
    result, calls, waited = _deploy(monkeypatch, tmp_path, profile="hil", parameters="defaults")

    assert waited == []
    assert "--force" not in _sync_command(calls)
    assert result.code == "III_DEVELOPER_DEPLOY_COMPLETED"


# -- iii host provision ----------------------------------------------------------------------


def test_provisioning_waits_for_the_autoboot(monkeypatch, tmp_path):
    workspace = tmp_path / "workspace"
    (workspace / "deployment/ansible/playbooks").mkdir(parents=True)
    (workspace / "deployment/ansible/playbooks/aircraft-converge.yml").write_text("---\n", encoding="utf-8")
    (workspace / "deployment/ansible/ansible.cfg").write_text("[defaults]\n", encoding="utf-8")
    monkeypatch.chdir(workspace)
    monkeypatch.setattr("iii.host.shutil.which", lambda _: "/usr/bin/ansible-playbook")
    monkeypatch.setattr(
        "iii.host._run_ansible",
        lambda command, **_k: {"command": list(command), "returncode": 0, "stdout": "", "stderr": ""},
    )
    waits = []

    def boot_wait(args, target):
        waits.append(target)
        return runtime_boot.BootReport("failed", False, "III did not boot: all 3 attempts failed"), True

    monkeypatch.setattr(host, "_boot_wait", boot_wait)
    from iii.__main__ import main

    output = StringIO()
    status = main(["host", "provision", "--host", "pi.local", "--profile", "hil", "--json"], stdout=output)
    result = json.loads(output.getvalue())

    assert waits == ["iii@pi.local"]
    assert result["outcome"] == "warning", result
    assert result["payload"]["boot"]["state"] == "failed"
    assert any(f["code"] == "III_RUNTIME_NOT_BOOTED" for f in result["findings"])
    assert status != 0


# -- iii system status / autoboot --------------------------------------------------------


def test_status_shows_the_autoboot_state(capsys):
    system._print_status_result({
        "booted": True, "profile": "hil", "managed_nodes": {}, "services": {}, "processes": {},
        "autoboot": {"enabled": True, "state": "booted", "detail": "booted profile hil at daemon start (attempt 1)"},
    })
    assert "Auto-boot: on - booted profile hil at daemon start (attempt 1)" in capsys.readouterr().out
    system._print_status_result({"booted": False, "profile": None, "managed_nodes": {}, "services": {},
                                 "processes": {}, "autoboot": {"enabled": False, "state": "off", "detail": "off"}})
    assert "Auto-boot: off - off" in capsys.readouterr().out


class _Client:
    def __init__(self):
        self.requests = []
        self.enabled = True

    def ping(self):
        return True

    def _request(self, payload, timeout_sec=None):
        self.requests.append(payload)
        if "enabled" in payload:
            self.enabled = payload["enabled"]
        return {"autoboot": {"enabled": self.enabled, "state": "booted", "detail": "booted profile hil",
                             "provisioned_profile": "hil", "operator_shutdown": None}}


@pytest.mark.parametrize("action, expected", [("status", None), ("off", False), ("on", True)])
def test_the_autoboot_command_reads_and_switches_the_daemon(monkeypatch, capsys, action, expected):
    client = _Client()
    monkeypatch.setattr(system, "_local_client", lambda: client)
    monkeypatch.setattr(system, "_configuration", lambda: "dev")
    with pytest.raises(SystemExit) as exited:
        system.autoboot(SimpleNamespace(autoboot_action=action))
    assert exited.value.code == 0
    request = client.requests[-1]
    assert request["command"] == "autoboot"
    assert request.get("enabled") is expected
    out = capsys.readouterr().out
    assert f"Auto-boot: {'off' if expected is False else 'on'}" in out


def test_the_status_line_shows_a_hold_cleared_by_a_power_cycle():
    detail = ("booted profile real at daemon start (attempt 1); shutdown hold from an earlier "
              "power cycle cleared (shut down at 2026-12-08T10:00:00Z, iii system shutdown)")
    line = system._autoboot_line({"enabled": True, "state": "booted", "detail": detail,
                                  "cleared_shutdown": {"reason": "iii system shutdown"}})
    assert line == f"Auto-boot: on - {detail}"


def test_the_autoboot_command_says_a_power_cycle_clears_a_hold(monkeypatch, capsys):
    client = _Client()
    held = {"enabled": True, "state": "held", "detail": "III was shut down by the operator",
            "provisioned_profile": "real", "operator_shutdown": {"reason": "bench work"}}
    client._request = lambda payload, timeout_sec=None: {"autoboot": held}
    monkeypatch.setattr(system, "_local_client", lambda: client)
    monkeypatch.setattr(system, "_configuration", lambda: "dev")
    with pytest.raises(SystemExit):
        system.autoboot(SimpleNamespace(autoboot_action="status"))
    assert 'holds III down until "iii system boot" or a power cycle' in capsys.readouterr().out


def test_the_autoboot_command_is_parsed():
    from iii.__main__ import build_parser

    args = build_parser().parse_args(["system", "autoboot", "off"])
    assert args.func is system.autoboot and args.autoboot_action == "off"
    assert build_parser().parse_args(["system", "autoboot"]).autoboot_action == "status"


# -- iii config sync on a booted runtime with the stack stopped ---------------------------
#
# The configuration server is always on while III is booted (a boot-level
# entity): after an auto-boot, with the stack stopped, the sync goes through it.


@pytest.mark.parametrize(
    "booted, expected",
    [
        ((False, None), "file"),  # III shut down: no server
        ((True, "opti_track"), "server"),  # booted (auto-boot), stack stopped or started
        ((True, "real"), "file"),  # booted with another profile
        ((True, None), "server"),  # no daemon to ask but a server process: asked
    ],
)
def test_config_sync_writes_through_the_server_whenever_iii_is_booted(monkeypatch, booted, expected):
    from iii import config_sync

    monkeypatch.setattr(config_sync, "booted_profile", lambda: booted)
    api = type("Api", (), {"configuration_state": lambda self: {"manifest": {"status": {
        "tuning_runtime_profile": "opti_track", "tuning_revision": 1}}}})()
    monkeypatch.setattr(config_sync, "runtime_api", lambda environment: api)
    assert config_sync.write_path({}, "opti_track")[0] == expected


def test_config_sync_waits_for_the_server_of_a_fresh_boot(monkeypatch):
    from iii import config_sync
    from iii.runtime_api_client import RuntimeApiError

    answers = iter([
        RuntimeApiError("Runtime API request failed with HTTP 503: unavailable"),
        RuntimeApiError("Runtime API request failed with HTTP 503: unavailable"),
        {"manifest": {"status": {"tuning_runtime_profile": "opti_track", "tuning_revision": 0}}},
    ])

    class _Api:
        def configuration_state(self):
            answer = next(answers)
            if isinstance(answer, Exception):
                raise answer
            return answer

    clock = _Clock()
    monkeypatch.setattr(config_sync, "booted_profile", lambda: (True, "opti_track"))
    monkeypatch.setattr(config_sync, "runtime_api", lambda environment: _Api())
    assert config_sync.write_path({}, "opti_track", clock=clock, sleep=clock.sleep)[0] == "server"
    assert clock.now == 4.0


def test_config_sync_never_writes_the_files_under_a_booted_iii(monkeypatch):
    from iii import config_sync
    from iii.runtime_api_client import RuntimeApiError

    class _Api:
        def configuration_state(self):
            raise RuntimeApiError("Runtime API request failed with HTTP 503: unavailable")

    clock = _Clock()
    monkeypatch.setattr(config_sync, "booted_profile", lambda: (True, "opti_track"))
    monkeypatch.setattr(config_sync, "runtime_api", lambda environment: _Api())
    with pytest.raises(config_sync.SyncError, match="could not reach the server within 60 s"):
        config_sync.write_path({}, "opti_track", clock=clock, sleep=clock.sleep)
