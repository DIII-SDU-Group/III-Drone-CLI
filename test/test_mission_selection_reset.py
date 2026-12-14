"""`iii deploy dev` and `iii host provision` reset the mission selection stored
on the Pi to the profile default (docs/mission-and-behavior-layer.md,
"Mission selection"). SSH is mocked; the reset script itself runs against a
fake Pi (a temporary home and runtime.env, fake getent and id)."""

from __future__ import annotations

from io import StringIO
import json
import os
from pathlib import Path
import subprocess

from iii import developer_deploy, host, mission_selection_reset
from iii.__main__ import main

# The real step, captured before conftest's autouse stub replaces it.
_HOST_RESET = host._reset_mission_selection

from test_developer_deploy import _allow_run, _args, _workspace
from test_host_direct import _ansible_through_run, _provision_workspace


def _is_reset(command) -> bool:
    return command[0] == "ssh" and "selection.json" in command[-1]


# -- iii deploy dev -----------------------------------------------------------------


def test_deploy_resets_the_stored_selection_before_the_restart(monkeypatch, tmp_path):
    workspace = _workspace(tmp_path / "workspace")
    monkeypatch.setattr(developer_deploy, "_workspace", lambda: workspace)
    calls = []
    _allow_run(monkeypatch, calls)

    result = developer_deploy.deploy(_args(workspace, tmp_path / "receipts"))

    assert result.code == "III_DEVELOPER_DEPLOY_COMPLETED"
    resets = [index for index, call in enumerate(calls) if _is_reset(call)]
    restarts = [index for index, call in enumerate(calls) if "systemctl restart iii-system-daemon" in call[-1]]
    assert len(resets) == 1 and len(restarts) == 1
    assert resets[0] < restarts[0]
    assert calls[resets[0]][-1] == mission_selection_reset.remote_command()
    receipt = json.loads(Path(result.payload["receipt"]).read_text(encoding="utf-8"))
    assert mission_selection_reset.STAGE in [entry.get("stage") for entry in receipt["commands"]]


def test_a_failed_reset_is_reported_and_the_deployment_still_restarts(monkeypatch, tmp_path):
    workspace = _workspace(tmp_path / "workspace")
    monkeypatch.setattr(developer_deploy, "_workspace", lambda: workspace)
    calls = []

    def fake_run(command, **_kwargs):
        calls.append(list(command))
        failed = _is_reset(command)
        return {"command": list(command), "returncode": 1 if failed else 0, "stdout": "",
                "stderr": "rm: cannot remove: Permission denied" if failed else "",
                "log": "fake.log", "interrupted": False}

    monkeypatch.setattr(developer_deploy, "_run", fake_run)

    result = developer_deploy.deploy(_args(workspace, tmp_path / "receipts"))

    assert result.code == "III_DEVELOPER_DEPLOY_FAILED"
    assert any("systemctl restart iii-system-daemon" in call[-1] for call in calls)


def test_a_deploy_preview_runs_no_reset(monkeypatch, tmp_path):
    workspace = _workspace(tmp_path / "workspace")
    monkeypatch.setattr(developer_deploy, "_workspace", lambda: workspace)
    ran = []
    monkeypatch.setattr(developer_deploy.subprocess, "Popen", lambda *a, **k: ran.append(a))

    result = developer_deploy.deploy(_args(workspace, tmp_path / "receipts", _iii_dry_run=True))

    assert ran == []
    assert any(_is_reset(entry["command"]) for entry in result.payload["commands"])


# -- iii host provision ---------------------------------------------------------------


def _real_reset(monkeypatch):
    """Undo conftest's stub: the real SSH step, with subprocess.run mocked."""
    monkeypatch.setattr(host, "_reset_mission_selection", _HOST_RESET)


def _provision(argv, monkeypatch, run):
    _real_reset(monkeypatch)
    monkeypatch.setattr("iii.host.shutil.which", lambda _: "/usr/bin/ansible-playbook")
    monkeypatch.setattr("iii.host.subprocess.run", run)
    _ansible_through_run(monkeypatch)
    from iii import stored_host

    stored_host.write("pi.local", set_by="test")
    output = StringIO()
    status = main(["host", "provision", "--host", "pi.local", *argv, "--json"], stdout=output)
    return status, json.loads(output.getvalue())


class _Completed:
    def __init__(self, returncode=0, stdout="ok", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def test_provision_resets_the_stored_selection_before_ansible(monkeypatch, tmp_path):
    _provision_workspace(monkeypatch, tmp_path)
    commands = []

    def run(command, **_kwargs):
        commands.append(list(command))
        if _is_reset(command):
            return _Completed(stdout="mission selection: reset to the profile default\n")
        return _Completed()

    status, result = _provision(["--profile", "hil"], monkeypatch, run)

    assert status == 0, result
    resets = [index for index, command in enumerate(commands) if _is_reset(command)]
    playbooks = [index for index, command in enumerate(commands) if command[0].endswith("ansible-playbook")]
    assert len(resets) == 1 and len(playbooks) == 1
    assert resets[0] < playbooks[0]
    assert commands[resets[0]][-2] == "iii@pi.local"
    assert "mission selection was reset to the profile default" in result["summary"]
    assert result["payload"]["mission_selection_reset"]["returncode"] == 0


def test_provision_stops_before_ansible_when_the_reset_fails(monkeypatch, tmp_path):
    _provision_workspace(monkeypatch, tmp_path)
    commands = []

    def run(command, **_kwargs):
        commands.append(list(command))
        if _is_reset(command):
            return _Completed(returncode=255, stdout="", stderr="ssh: connect to host pi.local port 22: timed out")
        return _Completed()

    status, result = _provision(["--profile", "hil"], monkeypatch, run)

    assert status != 0
    assert result["code"] == "III_DEVELOPER_HOST_FAILED"
    assert "could not be reset" in result["summary"]
    assert not any(command[0].endswith("ansible-playbook") for command in commands)


def test_a_provision_preview_runs_no_reset(monkeypatch, tmp_path):
    _provision_workspace(monkeypatch, tmp_path)
    _real_reset(monkeypatch)
    monkeypatch.setattr("iii.host.shutil.which", lambda _: None)
    ran = []
    monkeypatch.setattr("iii.host.subprocess.run", lambda *a, **k: ran.append(a))
    output = StringIO()
    status = main(["--dry-run", "host", "provision", "--host", "pi.local", "--profile", "hil", "--json"],
                  stdout=output)
    result = json.loads(output.getvalue())
    assert status == 0, result
    assert ran == []
    assert _is_reset(result["payload"]["mission_selection_reset"]["command"])


# -- the reset script on a fake Pi -------------------------------------------------------


def _fake_pi(tmp_path: Path, *, user: str = "iii", iii_exists: bool = True) -> tuple[Path, dict[str, str]]:
    home = tmp_path / "home-iii"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    passwd = f"iii:x:1000:1000::{home}:/bin/bash" if iii_exists else ""
    (bin_dir / "getent").write_text(f"#!/bin/sh\necho '{passwd}'\n", encoding="utf-8")
    (bin_dir / "id").write_text(f"#!/bin/sh\necho {user}\n", encoding="utf-8")
    # sudo -n -u iii CMD...: record and run the command.
    (bin_dir / "sudo").write_text(
        f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> {tmp_path}/sudo.log\nshift 3\nexec \"$@\"\n", encoding="utf-8"
    )
    for tool in ("getent", "id", "sudo"):
        (bin_dir / tool).chmod(0o755)
    environment = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    return home, environment


def _run_script(tmp_path: Path, environment: dict[str, str], runtime_env: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["sh", "-c", mission_selection_reset.remote_script(str(runtime_env))],
        env=environment, capture_output=True, text=True, check=False,
    )


def test_the_script_removes_the_selection_under_the_iii_users_home(tmp_path):
    home, environment = _fake_pi(tmp_path)
    stored = home / ".local/state/iii/mission/selection.json"
    stored.parent.mkdir(parents=True)
    stored.write_text("{}", encoding="utf-8")

    completed = _run_script(tmp_path, environment, tmp_path / "missing-runtime.env")

    assert completed.returncode == 0, completed.stderr
    assert not stored.exists()
    assert "reset to the profile default" in completed.stdout
    # Nothing stored any more: a second run is a no-op.
    again = _run_script(tmp_path, environment, tmp_path / "missing-runtime.env")
    assert again.returncode == 0 and "already the profile default" in again.stdout


def test_the_script_honours_the_state_directory_of_the_runtime_env(tmp_path):
    _home, environment = _fake_pi(tmp_path)
    state = tmp_path / "state"
    state.mkdir()
    (state / "selection.json").write_text("{}", encoding="utf-8")
    runtime_env = tmp_path / "runtime.env"
    runtime_env.write_text(f"III_SYSTEM_PROFILE=real\nIII_MISSION_STATE_DIR=\"{state}\"\n", encoding="utf-8")

    completed = _run_script(tmp_path, environment, runtime_env)

    assert completed.returncode == 0, completed.stderr
    assert not (state / "selection.json").exists()


def test_the_script_removes_as_the_iii_user_from_another_account(tmp_path):
    home, environment = _fake_pi(tmp_path, user="ubuntu")
    stored = home / ".local/state/iii/mission/selection.json"
    stored.parent.mkdir(parents=True)
    stored.write_text("{}", encoding="utf-8")

    completed = _run_script(tmp_path, environment, tmp_path / "missing-runtime.env")

    assert completed.returncode == 0, completed.stderr
    assert not stored.exists()
    assert (tmp_path / "sudo.log").read_text(encoding="utf-8").startswith("-n -u iii rm -f --")


def test_the_script_accepts_a_pi_without_the_iii_user(tmp_path):
    _home, environment = _fake_pi(tmp_path, iii_exists=False)
    completed = _run_script(tmp_path, environment, tmp_path / "missing-runtime.env")
    assert completed.returncode == 0, completed.stderr
    assert "nothing stored" in completed.stdout


def test_the_remote_command_is_one_quoted_sh_invocation():
    command = mission_selection_reset.remote_command()
    assert command.startswith("sh -c '")
    assert "selection.json" in command and "/etc/iii/runtime.env" in command
