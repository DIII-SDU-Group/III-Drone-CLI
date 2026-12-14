import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import pytest

from iii.__main__ import main
from iii import runtime_routing, stored_host


EXPECTED_HASH = "a" * 64
CHECKOUT = "/work/iii-checkout"


class _Output:
    def __init__(self):
        self.value = ""

    def write(self, value):
        self.value += value

    def flush(self):
        pass


class _TTYInput:
    def isatty(self):
        return True


def _native_install(tmp_path: Path, profile="dev", host=None, **environment):
    """A native GC install; ``host`` is stored on this computer (iii host set)."""
    root = tmp_path / "gc"
    root.mkdir()
    manifest = {
        "schema": "iii.gc-install/v1",
        "profile": profile,
        "checkout": {
            "checkout": CHECKOUT,
            "revision": "b" * 40,
            "content_sha256": {runtime_routing.CLI_TREE_RELATIVE: EXPECTED_HASH},
        },
    }
    (root / "install.json").write_text(json.dumps(manifest), encoding="utf-8")
    env = {
        "III_GC_INSTALL_ROOT": str(root),
        "III_GC_INSTALL_PROFILE": profile,
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        # The operation registry: never the real ~/.local/state/iii/operations.
        "XDG_STATE_HOME": str(tmp_path / "state"),
        **environment,
    }
    if host is not None:
        stored_host.write(host, set_by="test", environment=env)
    return root, env


def _identity(profile="hil", sha256=EXPECTED_HASH):
    """The runtime host's identity answer: its CLI hash and provisioned profile."""
    return json.dumps({"sha256": sha256, "profile": profile})


def _completed(command, *, code=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(command, code, stdout, stderr)


def _fake_docker_run(
    calls, *, container="dev-123", identity=EXPECTED_HASH, action=None
):
    def run(command, **kwargs):
        calls.append((command, kwargs))
        if command[:2] == ["docker", "ps"]:
            return _completed(command, stdout=f"{container}\n" if container else "")
        if "python3" in command and "-c" in command:
            return _completed(command, stdout=json.dumps({"sha256": identity}))
        if action is not None:
            return action(command, kwargs)
        return _completed(command, stdout='{"code":"III_RUNTIME_STATUS"}')

    return run


def test_without_a_host_the_native_cli_routes_to_the_checkout_devcontainer(
    monkeypatch, tmp_path
):
    argv = ["system", "status", "--json"]
    _root, environment = _native_install(tmp_path)
    calls = []
    monkeypatch.setattr(runtime_routing.subprocess, "run", _fake_docker_run(calls))
    stdout = _Output()
    assert (
        main(
            argv,
            stdout=stdout,
            environment=environment,
        )
        == 0
    )
    result = json.loads(stdout.value)
    assert result["context"]["target"] == "devcontainer:dev-123"
    assert result["context"]["profile"] == "sim"
    assert result["payload"]["runtime_result"]["code"] == "III_RUNTIME_STATUS"
    action = calls[-1][0]
    assert action[:12] == [
        "docker",
        "exec",
        "--user",
        "iii",
        "--workdir",
        "/home/iii/ws",
        "dev-123",
        "env",
        "-u",
        "III_GC_INSTALL_ROOT",
        "-u",
        "III_GC_INSTALL_PROFILE",
    ]
    assert action[12:14] == ["bash", "-lc"]
    assert "source /home/iii/ws/setup/setup_dev.bash" in action[14]
    assert "unset III_GC_INSTALL_ROOT III_GC_INSTALL_PROFILE" in action[14]
    assert action[14].endswith(
        "exec /home/iii/ws/tools/III-Drone-CLI/bin/iii system status --json"
    )


def test_a_deploy_install_without_a_host_refuses_before_any_lookup(monkeypatch, tmp_path):
    _root, environment = _native_install(tmp_path, "deploy")
    calls = []
    monkeypatch.setattr(
        runtime_routing.subprocess,
        "run",
        lambda command, **kwargs: calls.append((command, kwargs)),
    )
    stdout = _Output()
    assert (
        main(["system", "status", "--json"], stdout=stdout, environment=environment)
        == 20
    )
    result = json.loads(stdout.value)
    assert result["code"] == "III_HOST_NOT_SET"
    message = result["findings"][0]["message"]
    assert "no host is set (no --host and no stored host)" in message
    assert "iii host set <host>" in message
    assert ["iii", "host", "show"] in [action["command"] for action in result["next_actions"]]
    assert calls == []


def test_dry_run_exposes_target_profile_and_checkout_route(monkeypatch, tmp_path):
    _root, environment = _native_install(tmp_path)
    calls = []
    monkeypatch.setattr(runtime_routing.subprocess, "run", _fake_docker_run(calls))
    stdout = _Output()
    assert (
        main(
            ["system", "start", "--dry-run", "--json"],
            stdout=stdout,
            environment=environment,
        )
        == 0
    )
    result = json.loads(stdout.value)
    assert result["context"] == {
        "target": "devcontainer:dev-123",
        "profile": "sim",
    }
    preflight = result["payload"]["plan"]["preflight"]
    assert preflight["runtime_profile"] == "sim"
    assert preflight["profile_source"] == "devcontainer"
    assert preflight["host_source"] == "none"
    assert (
        result["payload"]["plan"]["preflight"]["observed_cli_sha256"] == EXPECTED_HASH
    )
    assert calls[0][0][:2] == ["docker", "ps"]
    assert len(calls) == 2


def test_a_provisioned_profile_outside_the_install_profile_fails_closed(monkeypatch, tmp_path):
    _root, environment = _native_install(tmp_path, "deploy", host="pi.example")
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return _completed(command, stdout=_identity("hil"))

    monkeypatch.setattr(runtime_routing.subprocess, "run", run)
    stdout = _Output()
    assert (
        main(["mission", "status", "--json"], stdout=stdout, environment=environment)
        == 20
    )
    result = json.loads(stdout.value)
    assert result["code"] == "III_RUNTIME_PROFILE_NOT_ALLOWED"
    message = result["findings"][0]["message"]
    assert "pi.example (stored host, " in message and "provisioned as hil" in message
    # Only the identity check ran; nothing was executed on the host.
    assert len(calls) == 1


@pytest.mark.parametrize("answer", [{"sha256": EXPECTED_HASH}, {"sha256": EXPECTED_HASH, "profile": None}])
def test_an_unprovisioned_host_is_refused_with_the_provisioning_command(monkeypatch, tmp_path, answer):
    _root, environment = _native_install(tmp_path, host="pi.example")
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        return _completed(command, stdout=json.dumps(answer))

    monkeypatch.setattr(runtime_routing.subprocess, "run", run)
    stdout = _Output()
    assert main(["system", "status", "--json"], stdout=stdout, environment=environment) == 20
    result = json.loads(stdout.value)
    assert result["code"] == "III_HOST_NOT_PROVISIONED"
    assert "iii host provision --host pi.example" in result["findings"][0]["message"]
    assert len(calls) == 1


def test_the_identity_check_reads_the_provisioned_profile(monkeypatch, tmp_path):
    _root, environment = _native_install(tmp_path, host="pi.example")
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        if len(calls) == 1:
            return _completed(command, stdout=_identity("hil"))
        return _completed(command, stdout='{"code":"III_RUNTIME_STATUS"}')

    monkeypatch.setattr(runtime_routing.subprocess, "run", run)
    assert main(["system", "status", "--json"], stdout=_Output(), environment=environment) == 0
    identity = shlex.split(calls[0][-1])
    assert identity[:2] == ["python3", "-c"]
    assert identity[-1] == "/etc/iii/runtime.env"
    # The identity script itself reads III_SYSTEM_PROFILE from that file.
    monkeypatch.undo()
    runtime_env = tmp_path / "runtime.env"
    runtime_env.write_text("ROS_DOMAIN_ID=42\nIII_SYSTEM_PROFILE=opti_track\n", encoding="utf-8")
    checkout = tmp_path / "cli"
    checkout.mkdir()
    answer = subprocess.run(
        [sys.executable, "-c", identity[2], str(checkout), str(runtime_env)],
        check=True, capture_output=True, text=True,
    )
    assert json.loads(answer.stdout)["profile"] == "opti_track"
    missing = subprocess.run(
        [sys.executable, "-c", identity[2], str(checkout), str(tmp_path / "missing.env")],
        check=True, capture_output=True, text=True,
    )
    assert json.loads(missing.stdout)["profile"] is None


def test_missing_checkout_devcontainer_has_no_local_fallback(monkeypatch, tmp_path):
    _root, environment = _native_install(tmp_path)
    calls = []
    monkeypatch.setattr(
        runtime_routing.subprocess,
        "run",
        _fake_docker_run(calls, container=None),
    )
    stdout = _Output()
    assert (
        main(["system", "status", "--json"], stdout=stdout, environment=environment)
        == 20
    )
    assert json.loads(stdout.value)["code"] == "III_RUNTIME_CONTAINER_UNAVAILABLE"
    assert len(calls) == 1


def test_ssh_checkout_mismatch_prevents_command_execution(monkeypatch, tmp_path):
    _root, environment = _native_install(
        tmp_path, host="pi.example"
    )
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return _completed(command, stdout=_identity(sha256="c" * 64))

    monkeypatch.setattr(runtime_routing.subprocess, "run", run)
    stdout = _Output()
    assert (
        main(["system", "status", "--json"], stdout=stdout, environment=environment)
        == 20
    )
    assert json.loads(stdout.value)["code"] == "III_RUNTIME_CHECKOUT_MISMATCH"
    assert len(calls) == 1 and calls[0][0][0] == "ssh"


def test_the_stored_host_is_the_runtime_host(monkeypatch, tmp_path):
    _root, environment = _native_install(tmp_path, host="iii.local")
    calls = []
    def run(command, **kwargs):
        calls.append((command, kwargs))
        if len(calls) == 1:
            return _completed(command, stdout=_identity())
        return _completed(command, stdout='{"code":"III_RUNTIME_STATUS"}')

    monkeypatch.setattr(runtime_routing.subprocess, "run", run)
    stdout = _Output()
    assert (
        main(["system", "status", "--json"], stdout=stdout, environment=environment)
        == 0
    )
    result = json.loads(stdout.value)
    assert result["context"] == {"target": "iii@iii.local", "profile": "hil"}
    assert result["payload"]["host_source"] == "stored"
    assert result["payload"]["profile_source"] == "provisioned"
    assert "iii@iii.local" in calls[0][0]


def test_shell_host_variables_no_longer_select_the_runtime_host(monkeypatch, tmp_path):
    # Only --host and the stored host select it; a sourced shell's aliases
    # (setup_field.bash, setup_hil.bash) do not.
    _root, environment = _native_install(
        tmp_path,
        III_SSH_HOST="pi-one.example",
        III_RUNTIME_HOST="pi-two.example",
        III_RUNTIME_API_URL="http://pi-three.example:8765",
    )
    calls = []
    monkeypatch.setattr(runtime_routing.subprocess, "run", _fake_docker_run(calls))
    stdout = _Output()
    assert main(["system", "status", "--json"], stdout=stdout, environment=environment) == 0
    assert json.loads(stdout.value)["context"]["target"] == "devcontainer:dev-123"


@pytest.mark.parametrize("argv", [
    ["--host", "alternate.local", "system", "status", "--json"],
    ["system", "status", "--host=alternate.local", "--json"],
    ["system", "status", "--ho", "alternate.local", "--json"],
])
def test_the_host_argument_overrides_the_stored_host(monkeypatch, tmp_path, argv):
    _root, environment = _native_install(
        tmp_path,
        host="old.local",
        III_RUNTIME_API_URL="http://old.local:8765",
        III_HIL_PI_ADDRESS="10.42.0.15",
    )
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        if len(calls) == 1:
            return _completed(command, stdout=_identity())
        return _completed(command, stdout='{"code":"III_RUNTIME_STATUS"}')

    monkeypatch.setattr(runtime_routing.subprocess, "run", run)
    output = _Output()
    assert main(argv, stdout=output, environment=environment) == 0
    result = json.loads(output.value)
    assert result["context"]["target"] == "iii@alternate.local"
    assert result["payload"]["host_source"] == "--host"
    assert "iii@alternate.local" in calls[0]
    assert "--host" not in calls[-1][-1] and "--ho " not in calls[-1][-1]
    # The stored host is unchanged by --host.
    assert stored_host.read(environment).host == "old.local"


def test_a_malformed_stored_host_file_is_reported_not_ignored(monkeypatch, tmp_path):
    _root, environment = _native_install(tmp_path)
    file = stored_host.path(environment)
    file.parent.mkdir(parents=True)
    file.write_text("not json", encoding="utf-8")
    calls = []
    monkeypatch.setattr(runtime_routing.subprocess, "run", lambda command, **kwargs: calls.append(command))
    stdout = _Output()
    assert main(["system", "status", "--json"], stdout=stdout, environment=environment) == 20
    result = json.loads(stdout.value)
    assert result["code"] == "III_HOST_INVALID"
    assert str(file) in result["findings"][0]["message"]
    assert calls == []


def test_a_nested_invocation_never_reads_the_stored_host(tmp_path):
    environment = {"XDG_CONFIG_HOME": str(tmp_path), "III_CLI_NESTED_OUTPUT": "1"}
    stored_host.write("pi.example", set_by="test", environment=environment)
    selection = stored_host.select(None, environment)
    assert selection.host is None and selection.source == stored_host.SOURCE_NONE
    assert stored_host.select("other.local", environment).host == "other.local"


def test_ssh_identity_failure_is_reported_without_remote_mutation(
    monkeypatch, tmp_path
):
    _root, environment = _native_install(
        tmp_path, profile="deploy", host="pi.example"
    )
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return _completed(command, code=255, stderr="connection refused")

    monkeypatch.setattr(runtime_routing.subprocess, "run", run)
    stdout = _Output()
    assert (
        main(["system", "start", "--json"], stdout=stdout, environment=environment)
        == 20
    )
    assert json.loads(stdout.value)["code"] == "III_RUNTIME_IDENTITY_UNVERIFIABLE"
    assert len(calls) == 1 and calls[0][0][0] == "ssh"


def _ssh_option_values(command):
    return {
        command[index + 1].split("=", 1)[0]: command[index + 1].split("=", 1)[1]
        for index, token in enumerate(command[:-1])
        if token == "-o"
    }


def test_ssh_route_is_non_interactive_and_bounded_by_default(monkeypatch, tmp_path):
    _root, environment = _native_install(
        tmp_path, host="pi.example"
    )
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        if len(calls) == 1:
            return _completed(command, stdout=_identity())
        return _completed(command, stdout='{"code":"III_RUNTIME_STATUS"}')

    monkeypatch.setattr(runtime_routing.subprocess, "run", run)
    assert main(["system", "status", "--json"], stdout=_Output(), environment=environment) == 0
    assert len(calls) == 2
    for command, options in calls:
        assert command[:2] in (["ssh", "-T"],)
        assert _ssh_option_values(command) == {
            "BatchMode": "yes",
            "ConnectTimeout": "10",
            "ServerAliveInterval": "5",
            "ServerAliveCountMax": "3",
        }
        # The destination and remote command stay last.
        assert command[-2] == "iii@pi.example"
    assert calls[0][1]["timeout"] == runtime_routing.DEFAULT_IDENTITY_TIMEOUT_SEC
    assert calls[1][1]["timeout"] == runtime_routing.DEFAULT_COMMAND_TIMEOUT_SEC


def test_ssh_route_timeouts_are_configurable(monkeypatch, tmp_path):
    _root, environment = _native_install(
        tmp_path,
        host="pi.example",
        III_SSH_CONNECT_TIMEOUT_SEC="3",
        III_SSH_SERVER_ALIVE_INTERVAL_SEC="2",
        III_SSH_SERVER_ALIVE_COUNT_MAX="4",
        III_RUNTIME_ROUTE_IDENTITY_TIMEOUT_SEC="7.5",
        III_RUNTIME_ROUTE_COMMAND_TIMEOUT_SEC="0",
    )
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        if len(calls) == 1:
            return _completed(command, stdout=_identity())
        return _completed(command, stdout='{"code":"III_RUNTIME_STATUS"}')

    monkeypatch.setattr(runtime_routing.subprocess, "run", run)
    assert main(["system", "status", "--json"], stdout=_Output(), environment=environment) == 0
    assert _ssh_option_values(calls[0][0])["ConnectTimeout"] == "3"
    assert _ssh_option_values(calls[1][0])["ServerAliveInterval"] == "2"
    assert _ssh_option_values(calls[1][0])["ServerAliveCountMax"] == "4"
    assert calls[0][1]["timeout"] == 7.5
    # Zero explicitly disables the end-to-end command bound.
    assert calls[1][1]["timeout"] is None


@pytest.mark.parametrize("value", ["soon", "-1", "0"])
def test_invalid_ssh_timeout_configuration_is_rejected_before_ssh(
    monkeypatch, tmp_path, value
):
    _root, environment = _native_install(
        tmp_path,
        host="pi.example",
        III_SSH_CONNECT_TIMEOUT_SEC=value,
    )
    calls = []
    monkeypatch.setattr(
        runtime_routing.subprocess, "run", lambda command, **kwargs: calls.append(command)
    )
    stdout = _Output()
    assert main(["system", "status", "--json"], stdout=stdout, environment=environment) == 20
    assert json.loads(stdout.value)["code"] == "III_RUNTIME_ROUTE_CONFIG_INVALID"
    assert calls == []


def test_ssh_identity_timeout_is_a_distinct_rejection(monkeypatch, tmp_path):
    _root, environment = _native_install(
        tmp_path, host="pi.example"
    )
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(runtime_routing.subprocess, "run", run)
    stdout = _Output()
    assert main(["system", "start", "--json"], stdout=stdout, environment=environment) == 20
    result = json.loads(stdout.value)
    assert result["code"] == "III_RUNTIME_ROUTE_TIMEOUT"
    message = result["findings"][0]["message"]
    assert "ssh to iii@pi.example did not complete within 30 s" in message
    assert len(calls) == 1


def test_ssh_command_timeout_is_a_distinct_failure_with_partial_output(
    monkeypatch, tmp_path
):
    _root, environment = _native_install(
        tmp_path, host="pi.example"
    )
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        if len(calls) == 1:
            return _completed(command, stdout=_identity())
        raise subprocess.TimeoutExpired(
            command, kwargs["timeout"], output=b"partial status output", stderr=None
        )

    monkeypatch.setattr(runtime_routing.subprocess, "run", run)
    stdout = _Output()
    assert main(["system", "status", "--json"], stdout=stdout, environment=environment) == 30
    result = json.loads(stdout.value)
    assert result["code"] == "III_RUNTIME_ROUTE_TIMEOUT"
    assert result["payload"]["exit_status"] is None
    assert result["payload"]["stdout"] == "partial status output"
    assert result["payload"]["timeout_seconds"] == runtime_routing.DEFAULT_COMMAND_TIMEOUT_SEC
    assert "remote command may still be running" in result["findings"][0]["message"]


def test_the_provisioned_profile_wins_over_a_sourced_field_shell(
    monkeypatch, tmp_path
):
    _root, environment = _native_install(
        tmp_path,
        profile="deploy",
        host="pi.example",
        III_SYSTEM_PROFILE="real",
    )
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        if len(calls) == 1:
            return _completed(command, stdout=_identity("opti_track"))
        return _completed(command, stdout='{"code":"III_SYSTEM_STATUS_COMPLETED"}')

    monkeypatch.setattr(runtime_routing.subprocess, "run", run)
    stdout = _Output()
    assert (
        main(
            ["system", "status", "--json"],
            stdout=stdout,
            environment=environment,
        )
        == 0
    )
    result = json.loads(stdout.value)
    assert result["context"]["profile"] == "opti_track"
    assert "source /home/iii/ws/setup/setup_opti_track.bash" in calls[-1][-1]
    assert "III_SYSTEM_PROFILE=opti_track" in calls[-1][-1]


def test_the_runtime_target_option_is_gone(monkeypatch, tmp_path):
    _root, environment = _native_install(tmp_path, host="pi.example")
    monkeypatch.setattr(runtime_routing.subprocess, "run", lambda command, **kwargs: pytest.fail("ran"))
    stdout = _Output()
    assert main(["--runtime-target", "hil", "system", "status", "--json"], stdout=stdout,
                environment=environment) == 64


def test_mutating_ssh_forwards_quoted_arguments_and_nested_result(
    monkeypatch, tmp_path
):
    _root, environment = _native_install(
        tmp_path, host="pi.example"
    )
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        if len(calls) == 1:
            return _completed(command, stdout=_identity())
        return _completed(
            command,
            stdout=json.dumps(
                {"schema": "iii.command-result/v1", "code": "III_MISSION_CATALOG_SHOW"}
            ),
        )

    monkeypatch.setattr(runtime_routing.subprocess, "run", run)
    stdout = _Output()
    assert (
        main(
            [
                "mission",
                "show",
                "catalog with spaces",
                "--host=pi.example",
                "--json",
            ],
            stdout=stdout,
            environment=environment,
        )
        == 0
    )
    remote_command = calls[1][0][-1]
    assert "'catalog with spaces'" in remote_command
    assert "CLI_CONFIGURATION=dev" in remote_command
    assert "III_SYSTEM_PROFILE=hil" in remote_command
    assert "--host" not in remote_command
    result = json.loads(stdout.value)
    assert result["payload"]["runtime_result"]["code"] == "III_MISSION_CATALOG_SHOW"


def test_routed_human_stdout_and_stderr_reach_caller_streams(monkeypatch, tmp_path):
    _root, environment = _native_install(
        tmp_path, host="pi.example"
    )
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        if len(calls) == 1:
            return _completed(command, stdout=_identity())
        return _completed(
            command, stdout="runtime status line\n", stderr="runtime diagnostic\n"
        )

    monkeypatch.setattr(runtime_routing.subprocess, "run", run)
    stdout, stderr = _Output(), _Output()
    assert (
        main(
            ["system", "status"],
            stdout=stdout,
            stderr=stderr,
            environment=environment,
        )
        == 0
    )
    assert "runtime status line" in stdout.value
    assert "Result: OK \u2014 iii system status on iii@pi.example (hil)" in stdout.value
    # The runtime host's output is the summary; it is not repeated.
    assert "completed on" not in stdout.value
    assert stderr.value == "runtime diagnostic\n"


def test_runtime_warning_exit_is_a_warning_not_a_failure(monkeypatch, tmp_path):
    # An experimental mission selection completes on the Pi with exit 10
    # (warning); the ground computer must report it as completed with a
    # warning, not as III_RUNTIME_ROUTE_FAILED (2026-12-08).
    _root, environment = _native_install(
        tmp_path, host="pi.example"
    )
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        if len(calls) == 1:
            return _completed(command, stdout=_identity())
        return _completed(command, code=10, stdout='{"detail":"selected"}', stderr="")

    monkeypatch.setattr(runtime_routing.subprocess, "run", run)
    stdout, stderr = _Output(), _Output()
    assert (
        main(["system", "status", "--json"], stdout=stdout, stderr=stderr, environment=environment)
        == 10
    )
    result = json.loads(stdout.value)
    assert result["exit_code"] == 10
    assert result["code"] == "III_RUNTIME_ROUTE_COMPLETED_WITH_WARNING"
    assert result["payload"]["exit_status"] == 10


def test_child_exit_status_is_retained_under_stable_universal_failure_code(
    monkeypatch, tmp_path
):
    _root, environment = _native_install(
        tmp_path, host="pi.example"
    )
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        if len(calls) == 1:
            return _completed(command, stdout=_identity())
        return _completed(
            command, code=17, stdout='{"detail":"failed"}', stderr="failed\n"
        )

    monkeypatch.setattr(runtime_routing.subprocess, "run", run)
    stdout, stderr = _Output(), _Output()
    assert (
        main(
            ["system", "status", "--json"],
            stdout=stdout,
            stderr=stderr,
            environment=environment,
        )
        == 30
    )
    result = json.loads(stdout.value)
    assert result["exit_code"] == 30
    assert result["payload"]["exit_status"] == 17
    assert result["payload"]["stderr"] == "failed\n"
    assert stderr.value == "failed\n"


def test_native_api_and_rosbag_commands_route_to_selected_runtime(
    monkeypatch, tmp_path
):
    _root, environment = _native_install(
        tmp_path, host="pi.example"
    )
    for command_args, expected_fragment in (
        (["api", "status", "--json"], "api status --json"),
    ):
        calls = []

        def run(command, **kwargs):
            calls.append((command, kwargs))
            if len(calls) == 1:
                return _completed(command, stdout=_identity())
            return _completed(command, stdout='{"code":"III_LOCAL_RESULT"}')

        monkeypatch.setattr(runtime_routing.subprocess, "run", run)
        stdout = _Output()
        assert main(command_args, stdout=stdout, environment=environment) == 0
        result = json.loads(stdout.value)
        assert result["payload"]["runtime_result"]["code"] == "III_LOCAL_RESULT"
        remote = calls[1][0][-1]
        assert "source /home/iii/ws/setup/setup_hil.bash" in remote
        assert f"/home/iii/ws/tools/III-Drone-CLI/bin/iii {expected_fragment}" in remote


def test_api_logs_follow_streams_over_ssh_with_tty_and_raw_status(
    monkeypatch, tmp_path
):
    _root, environment = _native_install(
        tmp_path, host="pi.example"
    )
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        if len(calls) == 1:
            return _completed(command, stdout=_identity())
        return _completed(command, code=7)

    monkeypatch.setattr(runtime_routing.subprocess, "run", run)
    assert (
        main(
            ["api", "logs", "--follow"],
            stdin=_TTYInput(),
            environment=environment,
        )
        == 7
    )
    command, options = calls[1]
    assert command[1] == "-tt"
    assert "capture_output" not in options
    assert "api logs --follow" in command[-1]


def test_api_logs_follow_streams_over_container_without_output_capture(
    monkeypatch, tmp_path
):
    _root, environment = _native_install(tmp_path)
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        if command[:2] == ["docker", "ps"]:
            return _completed(command, stdout="dev-123\n")
        if "python3" in command and "-c" in command:
            return _completed(command, stdout=_identity())
        return _completed(command, code=9)

    monkeypatch.setattr(runtime_routing.subprocess, "run", run)
    assert (
        main(
            ["api", "logs", "--follow"],
            stdin=_TTYInput(),
            environment=environment,
        )
        == 9
    )
    command, options = calls[-1]
    assert command[:4] == ["docker", "exec", "-i", "-t"]
    assert "capture_output" not in options
    assert "source /home/iii/ws/setup/setup_dev.bash" in command[-1]
    assert "api logs --follow" in command[-1]


def test_cli_path_keeps_gc_wrapper_on_host_and_checkout_on_pi(tmp_path):
    workspace = Path(__file__).resolve().parents[3]
    local_bin = tmp_path / ".local" / "bin"
    local_bin.mkdir(parents=True)
    cli = local_bin / "iii"
    cli.write_text("#!/bin/sh\n# managed by III GC installer\n", encoding="utf-8")
    cli.chmod(0o755)
    profile = workspace / "setup/setup_field.bash"
    command = f"source {shlex.quote(str(profile))}; command -v iii"
    environment = {
        **os.environ,
        "HOME": str(tmp_path),
        "PATH": f"{local_bin}:{os.environ['PATH']}",
    }
    native = subprocess.run(
        ["bash", "-c", command],
        check=True,
        capture_output=True,
        text=True,
        env=environment,
    )
    assert native.stdout.strip() == str(cli)

    cli.write_text(
        '#!/bin/sh\nexec /workspace/tools/III-Drone-CLI/bin/iii "$@"\n',
        encoding="utf-8",
    )
    pi = subprocess.run(
        ["bash", "-c", command],
        check=True,
        capture_output=True,
        text=True,
        env=environment,
    )
    assert pi.stdout.strip() == str(workspace / "tools/III-Drone-CLI/bin/iii")


def test_attach_uses_tty_route_and_propagates_exit_status(monkeypatch, tmp_path):
    _root, environment = _native_install(
        tmp_path, host="pi.example"
    )
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        if len(calls) == 1:
            return _completed(command, stdout=_identity())
        return _completed(command, code=7)

    monkeypatch.setattr(runtime_routing.subprocess, "run", run)
    assert (
        main(
            ["system", "attach"],
            stdin=_TTYInput(),
            environment=environment,
        )
        == 7
    )
    command, options = calls[1]
    assert command[1] == "-tt"
    assert "capture_output" not in options
    assert "timeout" not in options
    assert _ssh_option_values(command)["ConnectTimeout"] == "10"
    assert _ssh_option_values(command)["ServerAliveInterval"] == "5"


def test_onboard_profiles_select_supported_local_cli_mode(tmp_path):
    workspace = Path(__file__).resolve().parents[3]
    fake_ros = tmp_path / "ros"
    fake_ros.mkdir()
    (fake_ros / "setup.bash").write_text(":\n", encoding="utf-8")
    fake_hil_runtime_env = tmp_path / "hil-runtime.env"
    fake_hil_runtime_env.write_text("III_SYSTEM_PROFILE=hil\n", encoding="utf-8")

    cases = (
        (
            "setup_hil.bash",
            {
                "III_HIL_ONBOARD_RUNTIME_ENV": str(fake_hil_runtime_env),
                "III_ROS_PREFIX": str(fake_ros),
            },
            "dev|hil|hil|127.0.0.1",  # onboard: this host, never a built-in name
        ),
        (
            "setup_real.bash",
            {
                "III_ROS_PREFIX": str(fake_ros),
                "III_WORKSPACE_INSTALL": str(tmp_path / "missing-install"),
                "III_ONBOARD_RUNTIME_ENV": str(tmp_path / "missing-runtime.env"),
            },
            "dev|real|real|",
        ),
        (
            "setup_opti_track.bash",
            {
                "III_ROS_PREFIX": str(fake_ros),
                "III_WORKSPACE_INSTALL": str(tmp_path / "missing-install"),
                "III_ONBOARD_RUNTIME_ENV": str(tmp_path / "missing-runtime.env"),
            },
            "dev|opti_track|opti_track|",
        ),
    )
    for filename, extra_env, expected in cases:
        profile = workspace / "setup" / filename
        script = (
            f"source {shlex.quote(str(profile))}; "
            "printf '%s|%s|%s|%s' \"$CLI_CONFIGURATION\" "
            '"$III_SYSTEM_PROFILE" "$III_ENVIRONMENT_PROFILE" "${III_SSH_HOST:-}"'
        )
        shell_env = dict(os.environ)
        for key in (
            "III_SSH_HOST",
            "III_RUNTIME_HOST",
            "III_RUNTIME_API_HOST",
            "III_HIL_PI_ADDRESS",
            "III_RUNTIME_API_URL",
            "III_RUNTIME_TARGET",
            "III_SYSTEM_PROFILE",
            "III_ENVIRONMENT_PROFILE",
            "CLI_CONFIGURATION",
        ):
            shell_env.pop(key, None)
        completed = subprocess.run(
            ["bash", "-c", script],
            check=False,
            capture_output=True,
            text=True,
            env={**shell_env, **extra_env},
        )
        assert completed.returncode == 0, completed.stderr
        assert completed.stdout == expected


@pytest.mark.parametrize("target", ["real", "opti_track"])
def test_aircraft_route_setup_adopts_the_provisioned_runtime_contract(tmp_path, target):
    """Run the routed SSH setup locally against this checkout's setup profile.

    The Pi's daemon listens on the provisioned socket and the stack runs in
    the provisioned ROS domain; the routed CLI must use both, never the
    workspace defaults or the API listener alias.
    """

    workspace = Path(__file__).resolve().parents[3]
    fake_ros = tmp_path / "ros"
    fake_ros.mkdir()
    (fake_ros / "setup.bash").write_text(":\n", encoding="utf-8")
    runtime_env = tmp_path / "runtime.env"
    runtime_env.write_text(
        f"III_SYSTEM_PROFILE={target}\n"
        "ROS_DOMAIN_ID=57\n"
        "RMW_IMPLEMENTATION=rmw_fastrtps_cpp\n"
        "III_SYSTEM_RUNTIME_DIR=/run/iii\n"
        "III_SYSTEM_DAEMON_SOCKET=/run/iii/system_manager.sock\n"
        "CONFIG_BASE_DIR=/home/iii/.config/iii_drone\n"
        "III_RUNTIME_API_HOST=0.0.0.0\n",
        encoding="utf-8",
    )
    route = runtime_routing.RuntimeRoute(
        install_root=tmp_path,
        install_profile="deploy",
        profile=target,
        route="ssh",
        endpoint="pi.example",
        target_host="iii@pi.example",
        user="iii",
        checkout=str(workspace),
        expected_cli_hash=EXPECTED_HASH,
        observed_cli_hash=EXPECTED_HASH,
    )
    command = route._execution_command(["system", "status"], tty=False)
    remote = shlex.split(command[-1])
    assert remote[:2] == ["bash", "-lc"]
    setup, separator, cli = remote[2].rpartition("exec ")
    assert separator and cli.endswith("bin/iii system status")
    script = setup.replace(runtime_routing.REMOTE_WORKSPACE, str(workspace)) + (
        "printf '%s|%s|%s|%s|%s|%s' \"$CLI_CONFIGURATION\" \"$III_SYSTEM_PROFILE\" "
        "\"$III_SYSTEM_DAEMON_SOCKET\" \"$CONFIG_BASE_DIR\" \"$ROS_DOMAIN_ID\" "
        "\"${III_RUNTIME_API_HOST:-unset}\""
    )
    completed = subprocess.run(
        ["bash", "--noprofile", "--norc", "-c", script],
        check=False,
        capture_output=True,
        text=True,
        env={
            "HOME": str(tmp_path),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "III_ROS_PREFIX": str(fake_ros),
            "III_WORKSPACE_INSTALL": str(tmp_path / "missing-install"),
            "III_ONBOARD_RUNTIME_ENV": str(runtime_env),
            # A ground-computer shell's endpoint aliases must not leak in.
            "III_RUNTIME_API_HOST": "pi.example",
            "III_RUNTIME_API_URL": "http://pi.example:8765",
        },
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout == (
        f"dev|{target}|/run/iii/system_manager.sock|/home/iii/.config/iii_drone|57|unset"
    )


def test_local_cli_without_native_install_keeps_legacy_dispatch():
    assert (
        runtime_routing.prepare_route(
            ("system", "status"),
            argparse_namespace(runtime_host="pi.example"),
            {"CLI_CONFIGURATION": "remote"},
        )
        is None
    )


def argparse_namespace(**values):
    import argparse

    return argparse.Namespace(**values)


class _FakeProcess:
    """A routed lifecycle command on the runtime host: its live stderr, then its stdout."""

    def __init__(self, command, *, stderr_lines, stdout, code, line_delay=0.05, hang=False, **_kwargs):
        import io
        import threading as _threading

        self.args = command
        self.returncode = None
        self._code = code
        self._hang = hang
        self._done = _threading.Event()
        read_out, write_out = os.pipe()
        read_err, write_err = os.pipe()
        self.stdout = io.open(read_out, "r")
        self.stderr = io.open(read_err, "r")
        self.stdin = None

        def produce():
            import time as _time

            with io.open(write_err, "w") as err:
                for line in stderr_lines:
                    err.write(line)
                    err.flush()
                    _time.sleep(line_delay)
                if hang:
                    self._done.wait(10.0)
            with io.open(write_out, "w") as out:
                out.write(stdout)
            self._done.set()

        _threading.Thread(target=produce, daemon=True).start()

    def wait(self, timeout=None):
        if not self._done.wait(timeout):
            raise subprocess.TimeoutExpired(self.args, timeout)
        self.returncode = self._code if self.returncode is None else self.returncode
        return self.returncode

    def kill(self):
        self.returncode = -9
        self._done.set()


def _route_lifecycle(monkeypatch, calls, *, stderr_lines, stdout="System start complete.\n", code=0, hang=False):
    """Fake ssh: the identity check (run), then the lifecycle command (Popen, streamed)."""
    events = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return _completed(command, stdout=_identity("opti_track"))

    def popen(command, **kwargs):
        calls.append((command, kwargs))
        events.append("started")
        return _FakeProcess(command, stderr_lines=stderr_lines, stdout=stdout, code=code, hang=hang)

    monkeypatch.setattr(runtime_routing.subprocess, "run", run)
    monkeypatch.setattr(runtime_routing.subprocess, "Popen", popen)
    return events


STEP_LINES = [
    "Start (requested from cli):\n",
    "  [   0.1 s] Start: Configuration server - done: ready (0.0 s)\n",
    "  [   0.4 s] Start: DDS agent (micro_ros_agent) - running: waiting for topic(s): /fmu/out/vehicle_status (1 s of 60 s)\n",
    "  [   2.3 s] Start: DDS agent (micro_ros_agent) - done: ready (1.9 s)\n",
    "  [   5.0 s] Start: tf - done: active (0.8 s)\n",
    "Start succeeded in 9.2 s.\n",
]


def _start(environment, *extra):
    stdout, stderr = _Output(), _Output()
    code = main(
        ["system", "start", "--confirm", "--non-interactive", *extra],
        stdout=stdout,
        stderr=stderr,
        environment=environment,
    )
    return code, stdout.value, stderr.value


class _TimedOutput(_Output):
    """Records when each line arrived."""

    def __init__(self):
        super().__init__()
        self.lines = []

    def write(self, value):
        import time as _time

        super().write(value)
        self.lines.append((_time.monotonic(), value))


def test_routed_lifecycle_command_streams_the_runtime_hosts_steps_live(monkeypatch, tmp_path):
    import time as _time

    _root, environment = _native_install(tmp_path, profile="deploy", host="pi.example")
    calls = []
    _route_lifecycle(monkeypatch, calls, stderr_lines=[
        "bash: warning: setlocale: LC_ALL: cannot change locale (en_US.UTF-8)\n", *STEP_LINES,
    ])
    stdout, stderr = _Output(), _TimedOutput()
    started = _time.monotonic()
    code = main(["system", "start", "--confirm", "--non-interactive"], stdout=stdout, stderr=stderr,
                environment=environment)
    assert code == 0, stdout.value + stderr.value
    assert (
        "iii@pi.example (opti_track as provisioned there; stored host): start the runtime; "
        "its steps follow as they happen:" in stderr.value
    )
    for line in STEP_LINES:
        assert stderr.value.count(line) == 1, line  # live, and not again at the end
    assert "setlocale" not in stderr.value
    # Live: the first step arrived well before the command ended.
    first = next(at for at, value in stderr.lines if "Configuration server" in value)
    last = next(at for at, value in stderr.lines if "succeeded" in value)
    assert first - started < last - started
    assert last - first >= 0.15
    # No status polling over a second connection (its 2 s timeout printed
    # "runtime status unavailable" during every boot).
    assert all("runtime_status" not in " ".join(command) for command, _kwargs in calls)
    assert "runtime status unavailable" not in stderr.value
    assert "System start complete." in stdout.value
    assert stdout.value.rstrip().splitlines()[-1].startswith("Result: OK \u2014 iii system start")


def test_routed_lifecycle_json_output_does_not_stream(monkeypatch, tmp_path):
    _root, environment = _native_install(tmp_path, profile="deploy", host="pi.example")
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        if len(calls) == 1:
            return _completed(command, stdout=_identity("opti_track"))
        return _completed(command, stdout="{}")

    monkeypatch.setattr(runtime_routing.subprocess, "run", run)
    monkeypatch.setattr(runtime_routing.subprocess, "Popen", lambda *a, **k: pytest.fail("streamed with --json"))
    code, _stdout, stderr = _start(environment, "--json")
    assert code == 0
    assert "steps follow" not in stderr


def test_a_routed_lifecycle_failure_shows_its_steps_once_and_fails(monkeypatch, tmp_path):
    _root, environment = _native_install(tmp_path, profile="deploy", host="pi.example")
    calls = []
    failed = [
        "Start (requested from cli):\n",
        "  [  61.0 s] Start: tf - FAILED: activate failed: timed out\n",
        "Start FAILED after 61.0 s: System start failed before all managed nodes reached ACTIVE.\n",
    ]
    _route_lifecycle(monkeypatch, calls, stderr_lines=failed, stdout="System start failed.\n", code=1)
    code, stdout, stderr = _start(environment)
    assert code == 30
    for line in failed:
        assert stderr.count(line) == 1
    assert "III_RUNTIME_ROUTE_FAILED" in stdout
    assert stdout.rstrip().splitlines()[-1].startswith("Result: FAILED \u2014 iii system start")


def test_a_routed_lifecycle_command_is_still_bounded(monkeypatch, tmp_path):
    _root, environment = _native_install(
        tmp_path, profile="deploy", host="pi.example", III_RUNTIME_ROUTE_COMMAND_TIMEOUT_SEC="0.5"
    )
    calls = []
    _route_lifecycle(monkeypatch, calls, stderr_lines=STEP_LINES[:2], hang=True)
    code, stdout, stderr = _start(environment)
    assert code != 0
    assert "III_RUNTIME_ROUTE_TIMEOUT" in stdout
    assert STEP_LINES[1] in stderr


def test_routed_failure_without_output_names_the_reason_and_next_step(
    monkeypatch, tmp_path
):
    _root, environment = _native_install(
        tmp_path, host="pi.example"
    )
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        if len(calls) == 1:
            return _completed(command, stdout=_identity())
        return _completed(
            command,
            code=30,
            stderr=(
                "bash: warning: setlocale: LC_ALL: cannot change locale (en_US.UTF-8)\n"
                "System is not booted.\n"
            ),
        )

    monkeypatch.setattr(runtime_routing.subprocess, "run", run)
    stdout, stderr = _Output(), _Output()
    assert main(["system", "status"], stdout=stdout, stderr=stderr, environment=environment) == 30
    assert "setlocale" not in stderr.value
    assert "System is not booted." in stderr.value
    assert (
        "iii system status failed on iii@pi.example (hil as provisioned there; stored host)."
        in stdout.value
    )
    assert (
        "the command failed on iii@pi.example with exit status 30: System is not booted."
        in stdout.value
    )
    # The stored host is the runtime host: the next step needs no --host.
    assert "  iii system status\n" in stdout.value
    assert "Host pi.example is this computer's stored host" in stdout.value
    assert stdout.value.rstrip().splitlines()[-1] == (
        "Result: FAILED \u2014 iii system status on iii@pi.example (hil) \u00b7 exit 30"
    )


def test_routed_command_marks_the_remote_output_as_nested(monkeypatch, tmp_path):
    _root, environment = _native_install(
        tmp_path, host="pi.example"
    )
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        if len(calls) == 1:
            return _completed(command, stdout=_identity())
        return _completed(command, stdout="ok\n")

    monkeypatch.setattr(runtime_routing.subprocess, "run", run)
    assert main(["system", "status"], stdout=_Output(), stderr=_Output(), environment=environment) == 0
    assert "export III_CLI_NESTED_OUTPUT=1;" in calls[-1][0][-1]


def test_routed_output_reaches_a_real_terminal(tmp_path):
    """Regression: the runtime host's output was written into the stdout
    capture around the command and lost, so on a real terminal a routed
    failure showed only its exit status. Runs the CLI as its own process so
    stdout is a real file descriptor."""
    _root, environment = _native_install(
        tmp_path, host="pi.example"
    )
    script = tmp_path / "routed.py"
    script.write_text(
        "import json, subprocess, sys\n"
        "from iii import runtime_routing\n"
        "from iii.__main__ import main\n"
        "calls = []\n"
        "def run(command, **kwargs):\n"
        "    calls.append(command)\n"
        "    if len(calls) == 1:\n"
        f"        return subprocess.CompletedProcess(command, 0, json.dumps({{'sha256': {EXPECTED_HASH!r}, 'profile': 'hil'}}), '')\n"
        "    return subprocess.CompletedProcess(command, 30, "
        "'iii system start failed.\\n\\nSystem is not booted.\\n', '')\n"
        "runtime_routing.subprocess.run = run\n"
        "sys.exit(main(['system', 'status']))\n",
        encoding="utf-8",
    )
    completed = subprocess.run(
        [sys.executable, str(script)],
        cwd=Path(__file__).resolve().parents[1],
        env={
            **os.environ,
            **environment,
            # As bin/iii sets it: the CLI and the Contracts sources beside it.
            "PYTHONPATH": os.pathsep.join(
                (str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[3] / "src/III-Drone-Contracts"))
            ),
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert completed.returncode == 30, completed.stderr
    assert "System is not booted." in completed.stdout
    assert completed.stdout.rstrip().splitlines()[-1].startswith("Result: FAILED")
