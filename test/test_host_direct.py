from __future__ import annotations

from io import StringIO
import json
import os
from pathlib import Path
import stat
import subprocess
from types import SimpleNamespace

import pytest

from iii import vehicle_gate
from iii.__main__ import main
from iii.host import _developer_first_boot_network, _developer_first_boot_user_data
from iii import px4
from iii.result import Outcome


# Test-only Wi-Fi values; never a real network's secret.
TEST_SSID = "Example Lab 5G"
TEST_PASSPHRASE = 'not-a-real "secret" #1'


def _provision_workspace(monkeypatch, tmp_path: Path) -> Path:
    workspace = tmp_path / "workspace"
    (workspace / "deployment/ansible/playbooks").mkdir(parents=True)
    (workspace / "deployment/ansible/playbooks/aircraft-converge.yml").write_text(
        "---\n- hosts: all\n", encoding="utf-8"
    )
    (workspace / "deployment/ansible/ansible.cfg").write_text("[defaults]\n", encoding="utf-8")
    monkeypatch.chdir(workspace)
    return workspace


def _passphrase_file(directory: Path, text: str = TEST_PASSPHRASE + "\n", mode: int = 0o600) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "wifi.psk"
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


def _ansible_through_run(monkeypatch):
    """Route the streaming ansible runner through the test's subprocess.run fake."""
    import os
    from iii import host

    def run_ansible(command, *, environment, stream):
        env = {**os.environ, **environment}
        completed = host.subprocess.run(command, check=False, text=True, capture_output=True, env=env)
        return {"command": list(command), "returncode": completed.returncode,
                "stdout": completed.stdout, "stderr": completed.stderr}

    monkeypatch.setattr("iii.host._run_ansible", run_ansible)


def _provision(argv, monkeypatch, *, which="/usr/bin/ansible-playbook", run=None):
    monkeypatch.setattr("iii.host.shutil.which", lambda _: which)
    if run is not None:
        monkeypatch.setattr("iii.host.subprocess.run", run)
        _ansible_through_run(monkeypatch)
    from iii import stored_host

    # This computer already stores the host, so provisioning leaves it alone.
    stored_host.write("pi.local", set_by="test")
    output = StringIO()
    status = main(["host", "provision", "--host", "pi.local", *argv, "--json"], stdout=output)
    return status, json.loads(output.getvalue()), output.getvalue()


class _Completed:
    returncode = 0
    stdout = "ok"
    stderr = ""


def test_host_provision_dry_run_needs_no_local_ansible(monkeypatch, tmp_path):
    workspace = tmp_path / "workspace"
    (workspace / "deployment/ansible/playbooks").mkdir(parents=True)
    (workspace / "deployment/ansible/playbooks/aircraft-converge.yml").write_text(
        "---\n- hosts: all\n", encoding="utf-8"
    )
    (workspace / "deployment/ansible/ansible.cfg").write_text("[defaults]\n", encoding="utf-8")
    monkeypatch.chdir(workspace)
    monkeypatch.setattr("iii.host.shutil.which", lambda _: None)
    output = StringIO()
    assert main(["host", "provision", "--host", "pi.local", "--dry-run", "--json"], stdout=output) == 0
    result = json.loads(output.getvalue())
    assert result["code"] == "III_DEVELOPER_HOST_PREVIEW"
    assert result["payload"]["command"]["command"][0] == "ansible-playbook"


def test_host_provision_selects_the_stack_ros_domain(monkeypatch, tmp_path):
    _provision_workspace(monkeypatch, tmp_path)
    status, result, _ = _provision(["--profile", "opti_track", "--dry-run"], monkeypatch, which=None)
    assert status == 0
    command = result["payload"]["command"]["command"]
    assert command[-4:] == ["-e", "iii_profile=opti_track", "-e", "iii_ros_domain_id=42"]
    status, result, _ = _provision(
        ["--profile", "hil", "--ros-domain-id", "57", "--dry-run"], monkeypatch, which=None
    )
    assert status == 0
    assert "iii_ros_domain_id=57" in result["payload"]["command"]["command"]


def test_host_provision_is_convergent_by_default_and_full_on_request(monkeypatch, tmp_path):
    """Default runs let the playbook skip package work the Pi provably has;
    --full forces every package step (roles/apt_baseline, iii_provision_full)."""
    _provision_workspace(monkeypatch, tmp_path)
    status, result, _ = _provision(["--profile", "opti_track", "--dry-run"], monkeypatch, which=None)
    assert status == 0
    command = result["payload"]["command"]["command"]
    assert not any("iii_provision_full" in part for part in command)
    status, result, _ = _provision(["--profile", "opti_track", "--full", "--dry-run"], monkeypatch, which=None)
    assert status == 0
    command = result["payload"]["command"]["command"]
    assert command[-2:] == ["-e", "iii_provision_full=true"]
    assert command.count("iii_provision_full=true") == 1


def test_a_full_run_says_so_in_its_summary(monkeypatch, tmp_path):
    _provision_workspace(monkeypatch, tmp_path)
    monkeypatch.setattr(
        "iii.host.vehicle_gate.evaluate",
        lambda *_args, **_kwargs: vehicle_gate.RestartGate(True, "hil", "profile hil flies the simulated PX4"),
    )
    observed = {}

    def run(command, **_kwargs):
        observed["command"] = command
        return _Completed()

    status, result, _ = _provision(["--profile", "hil", "--full"], monkeypatch, run=run)
    assert status == 0
    assert "-e" in observed["command"] and "iii_provision_full=true" in observed["command"]
    assert "(full run)" in result["summary"]


@pytest.mark.parametrize("domain", ["102", "-1", "forty-two"])
def test_host_provision_rejects_an_unportable_ros_domain(monkeypatch, tmp_path, domain):
    _provision_workspace(monkeypatch, tmp_path)
    status, result, _ = _provision(["--ros-domain-id", domain, "--dry-run"], monkeypatch, which=None)
    assert status == 64
    assert result["code"] == "III_USAGE_ERROR"


def test_opti_track_stack_domain_must_differ_from_the_lab_domain(monkeypatch, tmp_path):
    _provision_workspace(monkeypatch, tmp_path)
    status, result, _ = _provision(
        ["--profile", "opti_track", "--ros-domain-id", "0", "--dry-run"], monkeypatch, which=None
    )
    assert status == 64
    assert result["code"] == "III_DEVELOPER_HOST_ROS_DOMAIN_INVALID"
    # HIL and real may use domain 0.
    status, _result, _ = _provision(
        ["--profile", "real", "--ros-domain-id", "0", "--dry-run"], monkeypatch, which=None
    )
    assert status == 0


def test_wifi_provisioning_passes_the_secret_only_through_a_private_file(monkeypatch, tmp_path):
    _provision_workspace(monkeypatch, tmp_path)
    psk_file = _passphrase_file(tmp_path / "private")
    observed = {}

    def fake_run(command, **kwargs):
        observed["command"] = list(command)
        variables = Path(command[-1].removeprefix("@"))
        observed["path"] = variables
        observed["mode"] = stat.S_IMODE(variables.stat().st_mode)
        observed["directory_mode"] = stat.S_IMODE(variables.parent.stat().st_mode)
        observed["variables"] = json.loads(variables.read_text(encoding="utf-8"))
        return _Completed()

    status, result, raw = _provision(
        [
            "--profile",
            "opti_track",
            "--wifi-ssid",
            TEST_SSID,
            "--wifi-psk-file",
            str(psk_file),
            "--wifi-country",
            "dk",
        ],
        monkeypatch,
        run=fake_run,
    )
    assert status == 0, raw
    assert observed["command"][-2] == "-e"
    assert observed["command"][-1].startswith("@")
    assert observed["mode"] == 0o600
    assert observed["directory_mode"] & 0o077 == 0
    assert observed["variables"] == {
        "iii_wifi_ssid": TEST_SSID,
        "iii_wifi_psk": TEST_PASSPHRASE,
        "iii_wifi_regulatory_domain": "DK",
        "iii_wifi_hidden": False,
    }
    # The file is gone after the run, and no output or argv carries the secret.
    assert not observed["path"].exists()
    assert TEST_PASSPHRASE not in raw
    assert all(TEST_PASSPHRASE not in part for part in observed["command"])


def test_wifi_provisioning_preview_never_reads_or_writes_a_prompted_secret(monkeypatch, tmp_path):
    _provision_workspace(monkeypatch, tmp_path)

    def no_prompt(*_args, **_kwargs):
        raise AssertionError("a preview must not prompt for the Wi-Fi passphrase")

    monkeypatch.setattr("iii.host.getpass.getpass", no_prompt)
    status, result, _ = _provision(
        ["--profile", "opti_track", "--wifi-ssid", TEST_SSID, "--dry-run"], monkeypatch, which=None
    )
    assert status == 0
    assert result["code"] == "III_DEVELOPER_HOST_PREVIEW"
    assert result["payload"]["command"]["command"][-2:] == [
        "-e",
        "@<private 0600 Wi-Fi variables file>",
    ]


def test_wifi_provisioning_prompts_for_the_passphrase_without_a_file(monkeypatch, tmp_path):
    _provision_workspace(monkeypatch, tmp_path)
    prompts = []

    def prompt(text):
        prompts.append(text)
        return TEST_PASSPHRASE

    observed = {}

    def fake_run(command, **kwargs):
        observed["variables"] = json.loads(Path(command[-1][1:]).read_text(encoding="utf-8"))
        return _Completed()

    monkeypatch.setattr("iii.host.getpass.getpass", prompt)
    status, _result, raw = _provision(["--wifi-ssid", TEST_SSID], monkeypatch, run=fake_run)
    assert status == 0, raw
    assert prompts == [f"Wi-Fi passphrase for {TEST_SSID!r}: "]
    assert observed["variables"]["iii_wifi_psk"] == TEST_PASSPHRASE
    assert observed["variables"]["iii_wifi_regulatory_domain"] == ""
    assert observed["variables"]["iii_wifi_hidden"] is False


def test_wifi_provisioning_marks_a_hidden_network(monkeypatch, tmp_path):
    _provision_workspace(monkeypatch, tmp_path)
    psk_file = _passphrase_file(tmp_path / "private")
    observed = {}

    def fake_run(command, **kwargs):
        observed["variables"] = json.loads(Path(command[-1][1:]).read_text(encoding="utf-8"))
        return _Completed()

    status, _result, raw = _provision(
        ["--wifi-ssid", TEST_SSID, "--wifi-psk-file", str(psk_file), "--wifi-hidden"],
        monkeypatch,
        run=fake_run,
    )
    assert status == 0, raw
    assert observed["variables"]["iii_wifi_ssid"] == TEST_SSID
    assert observed["variables"]["iii_wifi_hidden"] is True


def test_non_interactive_wifi_provisioning_requires_a_passphrase_file(monkeypatch, tmp_path):
    _provision_workspace(monkeypatch, tmp_path)

    def must_not_run(*_args, **_kwargs):
        raise AssertionError("provisioning must not start without the passphrase")

    status, result, _ = _provision(
        ["--wifi-ssid", TEST_SSID, "--non-interactive"], monkeypatch, run=must_not_run
    )
    assert status == 20
    assert result["code"] == "III_REQUIRED_INPUT"


@pytest.mark.parametrize(
    "case",
    [
        "inside-checkout", "group-readable", "short", "missing", "orphan-file", "orphan-country",
        "orphan-hidden", "bad-country",
    ],
)
def test_wifi_provisioning_rejects_unsafe_or_invalid_input(monkeypatch, tmp_path, case):
    workspace = _provision_workspace(monkeypatch, tmp_path)
    arguments = ["--wifi-ssid", TEST_SSID]
    if case == "inside-checkout":
        arguments += ["--wifi-psk-file", str(_passphrase_file(workspace / "secrets"))]
    elif case == "group-readable":
        arguments += ["--wifi-psk-file", str(_passphrase_file(tmp_path / "private", mode=0o640))]
    elif case == "short":
        arguments += ["--wifi-psk-file", str(_passphrase_file(tmp_path / "private", "short\n"))]
    elif case == "missing":
        arguments += ["--wifi-psk-file", str(tmp_path / "absent.psk")]
    elif case == "orphan-file":
        arguments = ["--wifi-psk-file", str(_passphrase_file(tmp_path / "private"))]
    elif case == "orphan-country":
        arguments = ["--wifi-country", "DK"]
    elif case == "orphan-hidden":
        arguments = ["--wifi-hidden"]
    else:
        arguments += ["--wifi-psk-file", str(_passphrase_file(tmp_path / "private")), "--wifi-country", "DNK"]

    def must_not_run(*_args, **_kwargs):
        raise AssertionError("invalid Wi-Fi input must stop before Ansible")

    status, result, raw = _provision(arguments, monkeypatch, run=must_not_run)
    assert status == 64
    assert result["code"] == "III_DEVELOPER_HOST_WIFI_INPUT_INVALID"
    assert TEST_PASSPHRASE not in raw


def test_wifi_provisioning_accepts_a_raw_hexadecimal_psk(monkeypatch, tmp_path):
    _provision_workspace(monkeypatch, tmp_path)
    raw_psk = "0123456789abcdef" * 4
    psk_file = _passphrase_file(tmp_path / "private", raw_psk + "\r\n")
    observed = {}

    def fake_run(command, **kwargs):
        observed["variables"] = json.loads(Path(command[-1][1:]).read_text(encoding="utf-8"))
        return _Completed()

    status, _result, raw = _provision(
        ["--wifi-ssid", TEST_SSID, "--wifi-psk-file", str(psk_file)], monkeypatch, run=fake_run
    )
    assert status == 0, raw
    assert observed["variables"]["iii_wifi_psk"] == raw_psk


def test_wifi_removal_is_explicit_and_exclusive(monkeypatch, tmp_path):
    _provision_workspace(monkeypatch, tmp_path)
    status, result, _ = _provision(
        ["--profile", "hil", "--remove-wifi", "--dry-run"], monkeypatch, which=None
    )
    assert status == 0
    assert result["payload"]["command"]["command"][-2:] == ["-e", "iii_wifi_remove=true"]
    status, result, _ = _provision(
        ["--remove-wifi", "--wifi-ssid", TEST_SSID, "--dry-run"], monkeypatch, which=None
    )
    assert status == 64
    assert result["code"] == "III_USAGE_ERROR"


@pytest.mark.parametrize("profile", ["real", "opti_track"])
def test_real_and_opti_track_cannot_drop_their_wifi_client(monkeypatch, tmp_path, profile):
    _provision_workspace(monkeypatch, tmp_path)
    status, result, _ = _provision(
        ["--profile", profile, "--remove-wifi", "--dry-run"], monkeypatch, which=None
    )
    assert status == 64
    assert result["code"] == "III_DEVELOPER_HOST_WIFI_INPUT_INVALID"


def _slot_probe_run(stdout: str, commands: list):
    class Probe:
        returncode = 0
        stderr = ""

    def fake_run(command, **_kwargs):
        commands.append(list(command))
        completed = Probe()
        completed.stdout = stdout if command[0] == "ssh" else "ok"
        return completed

    return fake_run


@pytest.mark.parametrize("profile", ["real", "opti_track"])
def test_slot_profile_without_a_stored_wifi_client_needs_an_ssid(monkeypatch, tmp_path, profile):
    _provision_workspace(monkeypatch, tmp_path)
    commands = []
    status, result, _ = _provision(
        ["--profile", profile], monkeypatch, run=_slot_probe_run("", commands)
    )
    assert status == 64
    assert result["code"] == "III_DEVELOPER_HOST_WIFI_REQUIRED"
    assert "--wifi-ssid" in result["findings"][0]["message"]
    # Only the read-only slot probe ran; Ansible did not.
    assert [command[0] for command in commands] == ["ssh"]
    assert f"/etc/iii/wifi/{profile}.yaml" in commands[0][-1]


def test_slot_profile_with_a_stored_wifi_client_provisions_without_wifi_options(monkeypatch, tmp_path):
    _provision_workspace(monkeypatch, tmp_path)
    commands = []
    status, result, _ = _provision(
        ["--profile", "opti_track"],
        monkeypatch,
        run=_slot_probe_run("III_WIFI_SLOT_PRESENT\n", commands),
    )
    assert status == 0, result
    # The slot probe, the announcement of the daemon restart (docs/flight-data.md
    # "Requests"), the playbook.
    assert [command[0] for command in commands] == ["ssh", "ssh", "/usr/bin/ansible-playbook"]
    assert '"announce": true' in commands[1][-1] and '"kind": "provision"' in commands[1][-1]
    assert not any("wifi" in argument for argument in commands[2])


def test_provisioning_is_refused_when_the_vehicle_gate_fails(monkeypatch, tmp_path):
    from iii import vehicle_gate

    _provision_workspace(monkeypatch, tmp_path)
    commands = []
    monkeypatch.setattr(
        vehicle_gate,
        "evaluate",
        lambda host, user, *, force, **_kwargs: vehicle_gate.RestartGate(
            False, "real", "vehicle state unknown"
        ),
    )
    status, result, _ = _provision(
        ["--profile", "hil"], monkeypatch, run=_slot_probe_run("", commands)
    )
    assert status != 0
    assert result["code"] == "III_VEHICLE_GATE_REJECTED"
    assert "--force" in result["findings"][0]["message"]
    assert commands == []


def test_host_provision_invokes_normal_inventory_and_uses_local_config(monkeypatch, tmp_path):
    workspace = tmp_path / "workspace"
    (workspace / "deployment/ansible/playbooks").mkdir(parents=True)
    (workspace / "deployment/ansible/playbooks/aircraft-converge.yml").write_text(
        "---\n- hosts: all\n", encoding="utf-8"
    )
    config = workspace / "deployment/ansible/ansible.cfg"
    config.write_text("[defaults]\n", encoding="utf-8")
    monkeypatch.chdir(workspace)
    monkeypatch.setattr("iii.host.shutil.which", lambda _: "/usr/bin/ansible-playbook")
    observed = {}

    class Completed:
        returncode = 0
        stdout = "ok"
        stderr = ""

    def fake_run(command, **kwargs):
        observed["command"] = command
        observed["environment"] = kwargs["env"]
        return Completed()

    monkeypatch.setattr("iii.host.subprocess.run", fake_run)
    _ansible_through_run(monkeypatch)
    output = StringIO()
    assert main(
        ["host", "provision", "--host", "pi.local", "--profile", "hil", "--json"], stdout=output
    ) == 0
    assert observed["command"][1:4] == ["-i", "pi.local,", "-u"]
    assert observed["environment"]["ANSIBLE_CONFIG"] == str(config)


def test_first_boot_seed_creates_the_online_developer_account(monkeypatch, tmp_path):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    (ssh / "id_ed25519.pub").write_text("ssh-ed25519 AAAA developer\n", encoding="utf-8")
    monkeypatch.setattr("iii.host.Path.home", lambda: tmp_path)

    user_data = _developer_first_boot_user_data()

    assert "name: iii" in user_data
    assert "NOPASSWD:ALL" in user_data
    assert "ssh-ed25519 AAAA developer" in user_data


def test_first_boot_gives_the_workstation_link_exactly_one_address():
    # Static plus DHCP gave the Pi two addresses on one cable (2026-12-09).
    import yaml

    network = yaml.safe_load(_developer_first_boot_network())
    assert network["version"] == 2
    link = network["ethernets"]["workstation-usb-ethernet"]
    # Any USB Ethernet adapter (Ubuntu names them enx<MAC>), never one MAC.
    assert link["match"] == {"name": "enx*"}
    assert link["addresses"] == ["10.42.0.15/24"]
    assert link["dhcp4"] is False
    assert "dhcp6" not in link
    assert link["link-local"] == []
    # The ground computer's shared connection stays the route and DNS server.
    assert link["routes"] == [{"to": "default", "via": "10.42.0.1", "metric": 100}]
    assert link["nameservers"] == {"addresses": ["10.42.0.1"]}
    assert link["optional"] is True


def test_hil_px4_inspection_requires_hil_ports_and_reports_them(monkeypatch):
    class Completed:
        returncode = 0
        stderr = ""
        stdout = """III_PX4_PROVISIONED_PROFILE=hil
eth0 UP 10.41.10.1/24
10.41.10.2 dev eth0 src 10.41.10.1
1 packets transmitted, 1 received, 0% packet loss
UNCONN 0 0 0.0.0.0:8889 0.0.0.0:*
UNCONN 0 0 0.0.0.0:14542 0.0.0.0:*
IP 10.41.10.2.40123 > 10.41.10.1.8889: UDP, length 64
III_HIL_DDS_SETPOINT_OBSERVED
"""

    observed = {}

    def fake_run(command, **kwargs):
        observed["command"] = command
        return Completed()

    monkeypatch.setattr(px4.subprocess, "run", fake_run)

    result = px4.inspect(SimpleNamespace(host="10.42.0.15", user="iii"))

    assert result.outcome is Outcome.SUCCESS
    assert result.code == "III_PX4_LINK_INSPECTED"
    assert result.payload["expected_ports"] == {"dds": 8889, "mavlink": 14542}
    assert "ros2 topic echo --once" in observed["command"][2]
    assert "grep" not in observed["command"][2]


def test_hil_px4_inspection_reports_missing_hil_listener(monkeypatch):
    class Completed:
        returncode = 0
        stderr = ""
        stdout = "III_PX4_PROVISIONED_PROFILE=hil\neth0 UP 10.41.10.1/24\\n10.41.10.2 dev eth0 src 10.41.10.1\\n"

    monkeypatch.setattr(px4.subprocess, "run", lambda *_args, **_kwargs: Completed())

    result = px4.inspect(SimpleNamespace(host="10.42.0.15", user="iii"))

    assert result.outcome is Outcome.WARNING
    assert result.code == "III_PX4_LINK_INCOMPLETE"
    assert {finding.code for finding in result.findings} == {
        "III_PX4_PEER_UNREACHABLE",
        "III_PX4_DDS_LISTENER_MISSING",
        "III_PX4_MAVLINK_LISTENER_MISSING",
        "III_PX4_TRAFFIC_MISSING",
        "III_HIL_DDS_SETPOINT_MISSING",
    }


def test_hil_px4_inspection_requires_the_dds_setpoint_message(monkeypatch):
    class Completed:
        returncode = 0
        stderr = ""
        stdout = """III_PX4_PROVISIONED_PROFILE=hil
eth0 UP 10.41.10.1/24
10.41.10.2 dev eth0 src 10.41.10.1
1 packets transmitted, 1 received, 0% packet loss
UNCONN 0 0 0.0.0.0:8889 0.0.0.0:*
UNCONN 0 0 0.0.0.0:14542 0.0.0.0:*
IP 10.41.10.2.40123 > 10.41.10.1.8889: UDP, length 64
III_HIL_DDS_SETPOINT_MISSING
"""

    monkeypatch.setattr(px4.subprocess, "run", lambda *_args, **_kwargs: Completed())

    result = px4.inspect(SimpleNamespace(host="10.42.0.15", user="iii"))

    assert result.outcome is Outcome.WARNING
    assert {finding.code for finding in result.findings} == {
        "III_HIL_DDS_SETPOINT_MISSING"
    }


OPTI_TRACK_LINK = """III_PX4_PROVISIONED_PROFILE=opti_track
III_PX4_INSPECTED_PROFILE=opti_track
eth0 UP 10.41.10.1/24
10.41.10.2 dev eth0 src 10.41.10.1
1 packets transmitted, 1 received, 0% packet loss
UNCONN 0 0 0.0.0.0:8888 0.0.0.0:*
UNCONN 0 0 0.0.0.0:14540 0.0.0.0:*
IP 10.41.10.2.40123 > 10.41.10.1.8888: UDP, length 64
III_PX4_DDS_DOMAIN=42
"""


def _inspect(monkeypatch, stdout):
    observed = {}

    class Completed:
        returncode = 0
        stderr = ""

    Completed.stdout = stdout

    def fake_run(command, **kwargs):
        observed["command"] = command
        return Completed()

    monkeypatch.setattr(px4.subprocess, "run", fake_run)
    result = px4.inspect(SimpleNamespace(host="iii.local", user="iii"))
    return result, observed["command"]


def test_px4_inspection_defaults_to_the_provisioned_opti_track_transport(monkeypatch):
    result, command = _inspect(monkeypatch, OPTI_TRACK_LINK + "III_PX4_DDS_STATUS_OBSERVED\n")
    assert result.outcome is Outcome.SUCCESS
    assert result.code == "III_PX4_LINK_INSPECTED"
    assert result.profile == "opti_track"
    assert result.payload["expected_ports"] == {"dds": 8888, "mavlink": 14540}
    assert result.payload["provisioned_profile"] == "opti_track"
    assert result.payload["dds_domain"] == "42"
    script = command[2]
    # The aircraft DDS proof runs in the provisioned stack domain.
    assert "/etc/iii/runtime.env" in script
    assert 'setup/setup_${profile}.bash' in script
    assert "ros2 topic echo --once /fmu/out/vehicle_status_v1 px4_msgs/msg/VehicleStatus" in script
    assert "grep" not in script


def test_opti_track_px4_inspection_requires_a_dds_status_sample(monkeypatch):
    result, _command = _inspect(monkeypatch, OPTI_TRACK_LINK + "III_PX4_DDS_STATUS_MISSING\n")
    assert result.outcome is Outcome.WARNING
    assert result.code == "III_PX4_LINK_INCOMPLETE"
    assert {finding.code for finding in result.findings} == {"III_PX4_DDS_STATUS_MISSING"}
    message = result.findings[0].message
    assert "ROS domain 42" in message and "UXRCE_DDS_DOM_ID" in message
    assert "HIL" not in result.summary
    assert "opti_track" in result.summary


def test_px4_inspection_takes_no_profile_option():
    # The profile is the one provisioned on the Pi; it is never chosen here.
    output = StringIO()
    assert main(["px4", "inspect", "--host", "iii.local", "--profile", "hil", "--json"], stdout=output) == 64


def test_px4_inspection_without_a_provisioned_profile_asks_for_one(monkeypatch):
    result, _command = _inspect(
        monkeypatch,
        "III_PX4_PROVISIONED_PROFILE=\nIII_PX4_INSPECTED_PROFILE=\nIII_PX4_PROFILE_UNKNOWN\n",
    )
    assert result.outcome is Outcome.WARNING
    assert {finding.code for finding in result.findings} == {"III_PX4_PROFILE_UNKNOWN"}
    assert "iii host provision --host iii.local" in result.findings[0].message
    assert result.payload["expected_ports"] is None


def test_px4_remote_script_runs_the_aircraft_proof_against_a_fake_pi(monkeypatch, tmp_path):
    """Execute the generated SSH script locally against stubbed Pi tools."""

    runtime_env = tmp_path / "runtime.env"
    runtime_env.write_text("III_SYSTEM_PROFILE=opti_track\nROS_DOMAIN_ID=57\n", encoding="utf-8")
    workspace = tmp_path / "ws"
    (workspace / "setup").mkdir(parents=True)
    (workspace / "setup/setup_opti_track.bash").write_text(
        "export ROS_DOMAIN_ID=57\n", encoding="utf-8"
    )
    tools = tmp_path / "bin"
    tools.mkdir()
    stubs = {
        "ip": 'case "$*" in *address*) echo "eth0 UP 10.41.10.1/24";; *) echo "10.41.10.2 dev eth0 src 10.41.10.1";; esac',
        "ping": 'echo "1 packets transmitted, 1 received, 0% packet loss"',
        "ss": 'printf "UNCONN 0 0 0.0.0.0:8888 0.0.0.0:*\\nUNCONN 0 0 0.0.0.0:14540 0.0.0.0:*\\n"',
        "sudo": 'echo "$*" > "$(dirname "$0")/tcpdump.args"; echo "IP 10.41.10.2.40123 > 10.41.10.1.8888: UDP, length 64"',
        "timeout": 'shift; exec "$@"',
        "ros2": 'echo "$ROS_DOMAIN_ID $*" > "$(dirname "$0")/ros2.args"; [ "$ROS_DOMAIN_ID" = 57 ]',
    }
    for name, body in stubs.items():
        path = tools / name
        path.write_text("#!/bin/bash\n" + body + "\n", encoding="utf-8")
        path.chmod(0o755)
    monkeypatch.setattr(px4, "_RUNTIME_ENV", str(runtime_env))
    monkeypatch.setattr(px4, "_WORKSPACE", str(workspace))
    environment = {"PATH": f"{tools}:{os.environ.get('PATH', '/usr/bin:/bin')}"}
    real_run = subprocess.run

    def run_locally(command, **kwargs):
        return real_run(
            ["bash", "-c", command[2]], env=environment, capture_output=True, text=True, check=False
        )

    monkeypatch.setattr(px4.subprocess, "run", run_locally)
    result = px4.inspect(SimpleNamespace(host="iii.local", user="iii", profile=None))
    assert result.outcome is Outcome.SUCCESS, result.payload["stdout"] + result.payload["stderr"]
    assert result.profile == "opti_track"
    assert result.payload["dds_domain"] == "57"
    assert "udp and (port 8888 or port 14540)" in (tools / "tcpdump.args").read_text(encoding="utf-8")
    assert (tools / "ros2.args").read_text(encoding="utf-8").split() == [
        "57", "topic", "echo", "--once", "/fmu/out/vehicle_status_v1", "px4_msgs/msg/VehicleStatus",
    ]


def test_host_provision_reaches_an_unresolved_name_at_its_last_known_address(
    monkeypatch, tmp_path
):
    from iii import host_resolution

    _provision_workspace(monkeypatch, tmp_path)
    host_resolution.remember("pi.local", "192.168.10.71")
    monkeypatch.setattr(host_resolution, "_lookup", lambda host: [])
    commands = []

    def run(command, **_kwargs):
        commands.append(list(command))
        return _Completed()

    status, result, _ = _provision(["--profile", "hil"], monkeypatch, run=run)
    assert status == 0, result
    ansible = commands[-1]
    assert ansible[1:3] == ["-i", "pi.local,"]
    extra = json.loads(ansible[ansible.index("-e", ansible.index("iii_ros_domain_id=42") ) + 1])
    assert extra == {
        "ansible_host": "192.168.10.71",
        "ansible_ssh_extra_args": "-o HostKeyAlias=pi.local",
    }


def _deferred_switch_output(*, wifi: bool, workstation: bool) -> str:
    return (
        "TASK [Report the deferred network switch] ****\n"
        'ok: [pi.local] => {\n    "msg": "III_NETWORK_SWITCH_DEFERRED delay_seconds=15 '
        f'wifi={str(wifi).lower()} workstation={str(workstation).lower()}"\n}}\n'
    )


_DEFERRED_SWITCH_OUTPUT = _deferred_switch_output(wifi=True, workstation=False)


def _ansible_output_run(stdout: str, probe: str = "III_WIFI_SLOT_PRESENT\n"):
    class Completed:
        returncode = 0
        stderr = ""

    def fake_run(command, **_kwargs):
        completed = Completed()
        completed.stdout = probe if command[0] == "ssh" else stdout
        return completed

    return fake_run


def test_a_deferred_wifi_switch_names_the_new_network(monkeypatch, tmp_path):
    _provision_workspace(monkeypatch, tmp_path)
    psk_file = _passphrase_file(tmp_path / "private")
    status, result, _ = _provision(
        ["--profile", "real", "--wifi-ssid", TEST_SSID, "--wifi-psk-file", str(psk_file)],
        monkeypatch,
        run=_ansible_output_run(_DEFERRED_SWITCH_OUTPUT),
    )
    assert status == 0, result
    assert result["outcome"] == "success"
    assert [(f["code"], f["severity"]) for f in result["findings"]] == [
        ("III_DEVELOPER_HOST_NETWORK_SWITCH_DEFERRED", "info")
    ]
    note = result["findings"][0]["message"]
    assert f"Wi-Fi network {TEST_SSID!r} about 15 s after this run" in note
    assert "USB Ethernet" not in note
    assert "connect this computer to that network" in note
    assert "pi.local" in note and "client list" in note
    assert "fallback address belongs to the old network" in note
    assert result["summary"].startswith("Developer host provisioning completed;")
    assert note in result["summary"]


def test_a_deferred_switch_to_the_stored_wifi_client_is_rendered_as_a_note(monkeypatch, tmp_path):
    _provision_workspace(monkeypatch, tmp_path)
    monkeypatch.setattr("iii.host.shutil.which", lambda _: "/usr/bin/ansible-playbook")
    monkeypatch.setattr("iii.host.subprocess.run", _ansible_output_run(_DEFERRED_SWITCH_OUTPUT))
    _ansible_through_run(monkeypatch)
    output = StringIO()
    assert main(["host", "provision", "--host", "pi.local", "--profile", "opti_track"], stdout=output) == 0
    text = output.getvalue()
    assert "Notes:" in text
    assert "this profile's stored Wi-Fi network about 15 s after this run" in text
    assert "[III_DEVELOPER_HOST_NETWORK_SWITCH_DEFERRED]" in text


def test_a_deferred_workstation_link_change_names_the_one_wired_address(monkeypatch, tmp_path):
    _provision_workspace(monkeypatch, tmp_path)
    status, result, _ = _provision(
        ["--profile", "hil"],
        monkeypatch,
        run=_ansible_output_run(_deferred_switch_output(wifi=False, workstation=True)),
    )
    assert status == 0, result
    assert [(f["code"], f["severity"]) for f in result["findings"]] == [
        ("III_DEVELOPER_HOST_NETWORK_SWITCH_DEFERRED", "info")
    ]
    note = result["findings"][0]["message"]
    assert "About 15 s after this run" in note
    assert "exactly one address, 10.42.0.15" in note
    assert "iii-wired.local" in note
    assert "Wi-Fi" not in note
    assert note in result["summary"]


def test_a_wifi_and_workstation_switch_deferred_together_name_both(monkeypatch, tmp_path):
    _provision_workspace(monkeypatch, tmp_path)
    status, result, _ = _provision(
        ["--profile", "opti_track"],
        monkeypatch,
        run=_ansible_output_run(_deferred_switch_output(wifi=True, workstation=True)),
    )
    assert status == 0, result
    (finding,) = result["findings"]
    assert "this profile's stored Wi-Fi network about 15 s after this run" in finding["message"]
    assert "exactly one address, 10.42.0.15" in finding["message"]



def test_provisioning_without_a_deferred_switch_is_unchanged(monkeypatch, tmp_path):
    _provision_workspace(monkeypatch, tmp_path)
    status, result, _ = _provision(
        ["--profile", "opti_track"], monkeypatch, run=_ansible_output_run("PLAY RECAP\nok\n")
    )
    assert status == 0, result
    assert result["findings"] == []
    assert result["summary"] == (
        "Developer host provisioning completed; the system daemon and the Runtime API were restarted "
        "and the mission selection was reset to the profile default."
    )


def test_a_failed_run_does_not_announce_a_wifi_switch(monkeypatch, tmp_path):
    _provision_workspace(monkeypatch, tmp_path)

    def run(command, **_kwargs):
        completed = _ansible_output_run(_DEFERRED_SWITCH_OUTPUT)(command)
        if command[0] != "ssh":
            completed.returncode = 2
        return completed

    status, result, _ = _provision(["--profile", "opti_track"], monkeypatch, run=run)
    assert status != 0
    assert [f["code"] for f in result["findings"]] == ["III_DEVELOPER_HOST_FAILED", "III_HOST_SOURCE"]
    assert result["findings"][1]["message"] == "Host pi.local came from --host."


def test_ansible_runs_never_reuse_another_runs_ssh_control_master(monkeypatch, tmp_path):
    """A ControlPersist master left by an interrupted run (or bound to the Pi's
    old network) must never carry a later run: every run gets its own socket
    directory, and its masters are closed and the directory removed after it."""
    import sys
    from iii import host

    stale = tmp_path / ".ansible/cp"
    stale.mkdir(parents=True)
    monkeypatch.setenv("ANSIBLE_SSH_CONTROL_PATH_DIR", str(stale))
    fake = tmp_path / "fake_ansible.py"
    fake.write_text(
        "import os, socket, sys\n"
        "directory = os.environ['ANSIBLE_SSH_CONTROL_PATH_DIR']\n"
        "print('CONTROL', directory)\n"
        "master = socket.socket(socket.AF_UNIX)\n"
        "master.bind(os.path.join(directory, '0123456789'))\n"
        "open(os.path.join(directory, 'not-a-socket'), 'w').close()\n",
        encoding="utf-8",
    )
    exits = []
    real_run = subprocess.run

    def run(command, **kwargs):
        if command[0] == "ssh":
            exits.append(list(command))
            return subprocess.CompletedProcess(command, 0, "", "")
        return real_run(command, **kwargs)

    monkeypatch.setattr("iii.host.subprocess.run", run)
    directories = []
    for _ in range(2):
        result = host._run_ansible([sys.executable, str(fake)], environment={}, stream=None)
        assert result["returncode"] == 0, result
        directories.append(Path(result["stdout"].split("CONTROL ", 1)[1].split()[0]))
    first, second = directories
    assert first != second and stale not in directories
    assert all(not directory.exists() for directory in directories)
    assert all(len(str(directory / "0123456789")) < 108 for directory in directories)
    assert exits == [
        ["ssh", "-o", f"ControlPath={directory / '0123456789'}", "-O", "exit", "iii-ansible-control"]
        for directory in directories
    ]


def _wifi_gate(*, force):
    link = vehicle_gate.SessionLink("wireless", "wlan0", "Wi-Fi", client="192.168.1.20")
    problem = vehicle_gate.link_problem(link)
    if force:
        return vehicle_gate.RestartGate(True, "real", f"{problem}; overridden by --force", forced=True,
                                        link=link, ethernet_required=True, problems=(problem,))
    return vehicle_gate.RestartGate(False, "real", problem, link=link, ethernet_required=True,
                                    problems=(problem,))


def test_provisioning_over_wifi_is_refused_and_names_the_link(monkeypatch, tmp_path):
    _provision_workspace(monkeypatch, tmp_path)
    commands = []
    monkeypatch.setattr(vehicle_gate, "evaluate", lambda *_a, force, **_k: _wifi_gate(force=force))
    status, result, _ = _provision(["--profile", "real"], monkeypatch, run=_slot_probe_run("", commands))
    assert status == 20 and result["code"] == "III_VEHICLE_GATE_REJECTED"
    assert "wlan0 (Wi-Fi), not Ethernet" in result["findings"][0]["message"]
    assert result["payload"]["link"]["kind"] == "wireless"
    assert commands == []


def test_forced_provisioning_over_wifi_warns_and_reports_the_link(monkeypatch, tmp_path):
    _provision_workspace(monkeypatch, tmp_path)
    observed = {}
    monkeypatch.setattr(vehicle_gate, "evaluate", lambda *_a, force, **_k: _wifi_gate(force=force))

    def run(command, **_kwargs):
        observed["command"] = command
        return _Completed()

    status, result, _ = _provision(["--profile", "hil", "--force"], monkeypatch, run=run)
    assert "command" in observed
    assert status == 10 and result["outcome"] == "warning"
    assert "overridden by --force" in result["summary"]
    codes = {finding["code"]: finding for finding in result["findings"]}
    assert codes[vehicle_gate.GATE_FORCED]["severity"] == "warning"
    assert "wlan0 (Wi-Fi)" in codes[vehicle_gate.GATE_FORCED]["message"]
    assert result["payload"]["vehicle_gate"]["link"]["interface"] == "wlan0"
    assert result["payload"]["vehicle_gate"]["forced"] is True


def test_provisioning_stores_the_provisioned_host(monkeypatch, tmp_path):
    from iii import stored_host

    _provision_workspace(monkeypatch, tmp_path)
    monkeypatch.setattr("iii.host.shutil.which", lambda _: "/usr/bin/ansible-playbook")
    monkeypatch.setattr("iii.host.subprocess.run", _ansible_output_run("PLAY RECAP\nok\n"))
    _ansible_through_run(monkeypatch)
    stored_host.write("old.local", set_by="test")
    output = StringIO()
    assert main(["host", "provision", "--host", "10.42.0.15", "--profile", "real", "--json"],
                stdout=output) == 0
    result = json.loads(output.getvalue())
    notes = [f["message"] for f in result["findings"] if f["code"] == "III_STORED_HOST_UPDATED"]
    assert notes == ["Stored 10.42.0.15 as this computer's host (was old.local); "
                     "commands without --host now act on it."]
    stored = stored_host.read()
    assert (stored.host, stored.set_by) == ("10.42.0.15", "iii host provision")


def test_a_failed_or_previewed_provision_leaves_the_stored_host(monkeypatch, tmp_path):
    from iii import stored_host

    _provision_workspace(monkeypatch, tmp_path)
    monkeypatch.setattr("iii.host.shutil.which", lambda _: None)
    output = StringIO()
    assert main(["host", "provision", "--host", "10.42.0.15", "--profile", "real", "--dry-run", "--json"],
                stdout=output) == 0
    assert stored_host.read() is None
    assert "Would store 10.42.0.15" in output.getvalue()


def test_host_commands_take_the_stored_host_and_refuse_without_one(monkeypatch):
    from iii import stored_host

    commands = []

    def run(command, **kwargs):
        commands.append(command)
        return _Completed()

    monkeypatch.setattr("iii.host.subprocess.run", run)
    output = StringIO()
    assert main(["host", "inspect", "--json"], stdout=output) == 20
    result = json.loads(output.getvalue())
    assert result["code"] == "III_HOST_NOT_SET" and commands == []
    assert "iii host set <host>" in result["findings"][0]["message"]

    stored_host.write("10.42.0.15", set_by="test")
    output = StringIO()
    assert main(["host", "inspect", "--json"], stdout=output) == 0
    assert "iii@10.42.0.15" in commands[-1]
    # --host overrides the stored host, after the command or before it.
    for argv in (["host", "inspect", "--host", "other.example"], ["--host", "other.example", "host", "inspect"]):
        assert main([*argv, "--json"], stdout=StringIO()) == 0
        assert "iii@other.example" in commands[-1]
    assert stored_host.read().host == "10.42.0.15"


def test_host_set_show_and_clear(monkeypatch):
    from iii import stored_host

    output = StringIO()
    assert main(["host", "show", "--json"], stdout=output) == 0
    assert json.loads(output.getvalue())["payload"]["host"] is None
    output = StringIO()
    assert main(["host", "set", "10.42.0.15", "--json"], stdout=output) == 0
    result = json.loads(output.getvalue())
    assert result["payload"]["host"] == "10.42.0.15" and result["payload"]["previous"] is None
    assert stored_host.read().set_by == "iii host set"
    output = StringIO()
    assert main(["host", "show"], stdout=output) == 0
    assert "This computer's host is 10.42.0.15." in output.getvalue()
    assert main(["host", "set", "bad host", "--json"], stdout=StringIO()) == 64
    assert stored_host.read().host == "10.42.0.15"
    output = StringIO()
    assert main(["host", "clear", "--json"], stdout=output) == 0
    assert json.loads(output.getvalue())["payload"]["previous"] == "10.42.0.15"
    assert stored_host.read() is None
    # A host command takes no --host of its own.
    assert main(["--host", "x.local", "host", "show", "--json"], stdout=StringIO()) == 64


class _Failed:
    returncode = 2
    stdout = ""
    stderr = "unreachable"


@pytest.mark.parametrize(("completed", "released"), [(_Completed, False), (_Failed, True)])
def test_provisioning_holds_arming_from_the_gate_until_its_restart(monkeypatch, tmp_path, arming_api, completed,
                                                                   released):
    """D4: held while the playbook converges; its restart ends the hold, a failed run releases it."""
    _provision_workspace(monkeypatch, tmp_path)
    held_during_run = []

    def run(command, **_kwargs):
        held_during_run.append([request["hold"] for request in arming_api.requests])
        return completed()

    _provision(["--profile", "hil"], monkeypatch, run=run)

    assert held_during_run and held_during_run[0] == [True]
    assert arming_api.requests[0]["name"] == "host_provision" and arming_api.requests[0]["lease_s"] == 900.0
    assert (arming_api.requests[-1] == {"hold": False, "owner": "runtime_api/cli/host_provision/1"}) is released


def test_a_provisioning_preview_holds_nothing(monkeypatch, tmp_path, arming_api):
    _provision_workspace(monkeypatch, tmp_path)
    _provision(["--profile", "opti_track", "--dry-run"], monkeypatch, which=None)
    assert arming_api.requests == []


def test_opti_track_provisioning_stores_the_rigid_body_id(monkeypatch, tmp_path):
    _provision_workspace(monkeypatch, tmp_path)
    status, result, _ = _provision(
        ["--profile", "opti_track", "--opti-track-rigid-body-id", "10", "--dry-run"], monkeypatch, which=None
    )
    assert status == 0, result
    command = result["payload"]["command"]["command"]
    assert command[command.index("iii_opti_track_rigid_body_id=10") - 1] == "-e"
    # Without the option, a later run keeps the Pi's stored ID (the playbook refuses none).
    status, result, _ = _provision(["--profile", "opti_track", "--dry-run"], monkeypatch, which=None)
    assert status == 0
    assert not any("iii_opti_track_rigid_body_id" in part for part in result["payload"]["command"]["command"])


def test_the_rigid_body_id_is_opti_track_only_and_a_non_negative_integer(monkeypatch, tmp_path):
    _provision_workspace(monkeypatch, tmp_path)
    status, result, _ = _provision(
        ["--profile", "hil", "--opti-track-rigid-body-id", "10", "--dry-run"], monkeypatch, which=None
    )
    assert status == 64
    assert result["code"] == "III_DEVELOPER_HOST_RIGID_BODY_INVALID"
    for value in ("-1", "ten"):
        status, result, _ = _provision(
            ["--profile", "opti_track", f"--opti-track-rigid-body-id={value}", "--dry-run"], monkeypatch, which=None
        )
        assert status == 64 and result["code"] == "III_USAGE_ERROR"
