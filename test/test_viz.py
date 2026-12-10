"""iii viz: routing, the runtime host's start/stop/status, RViz and bag playback."""

from __future__ import annotations

import argparse
import io
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import time

import pytest

from iii import runtime_routing, viz
from iii.__main__ import build_parser, main
from iii.result import Outcome


REAL_WORKSPACE = Path(__file__).resolve().parents[3]
SUPERVISION = REAL_WORKSPACE / "src/III-Drone-Supervision"
# The checkout as the devcontainer sees it (a worktree lies inside the main checkout).
CONTAINER_CHECKOUT = viz.container_path(viz.mount_root(REAL_WORKSPACE), REAL_WORKSPACE)


# --------------------------------------------------------------- routing


def test_start_stop_status_route_to_the_runtime_host_open_and_play_stay_here():
    for action in ("start", "stop", "status"):
        assert runtime_routing.is_runtime_path(("viz", action))
    for action in ("open", "play"):
        assert not runtime_routing.is_runtime_path(("viz", action))
        assert ("viz", action) in runtime_routing.LOCAL_RUNTIME_PATHS
    args = build_parser().parse_args(["--host", "iii.local", "viz", "start", "perception"])
    assert args.viz_profile == "perception" and args.runtime_host == "iii.local"
    assert not args._iii_command_spec.mutating  # no confirmation prompt
    args = build_parser().parse_args(["viz", "play", "latest", "--profile", "flight", "--rate", "2"])
    assert (args.flight, args.viz_profile, args.rate) == ("latest", "flight", 2.0)
    args = build_parser().parse_args(["viz", "open", "flight", "--host", "iii.local"])
    assert args.runtime_host == "iii.local"


def test_viz_play_streams_its_progress():
    from iii.__main__ import PROGRESS_STREAM_COMMANDS

    assert ("viz", "play") in PROGRESS_STREAM_COMMANDS


# ----------------------------------------------------- runtime host side


class _Refused(RuntimeError):
    def __init__(self, message, code):
        super().__init__(message)
        self.code = code


class _Client:
    def __init__(self, replies, up=True):
        self.replies, self.up, self.requests = replies, up, []

    def ping(self):
        return self.up

    def _request(self, request, timeout_sec=None):
        self.requests.append(request)
        reply = self.replies[request["command"]]
        if isinstance(reply, Exception):
            raise reply
        return reply


ON = {"forwarding": True, "profile": "perception", "stack_domain": 42, "viz_domain": 43,
      "since": "2026-12-04T09:00:00Z", "alive": True, "already_running": False,
      "topics": [{"name": "/tf", "max_rate_hz": None}, {"name": "/sensor/mmwave/points", "max_rate_hz": 10.0}],
      "available_profiles": ["flight", "perception", "powerline"]}
OFF = {"forwarding": False, "profile": None, "stack_domain": 42, "viz_domain": 43,
       "available_profiles": ["flight", "perception", "powerline"]}


def test_start_status_stop_through_the_daemon():
    client = _Client({"viz_start": ON, "viz_status": ON, "viz_stop": {**OFF, "stopped_profile": "perception"}})
    result = viz._daemon_call("start", {"command": "viz_start", "profile": "perception"}, lambda: client)
    assert result.outcome is Outcome.SUCCESS and result.code == "III_VIZ_STARTED"
    assert "ON, profile perception (domain 42 -> 43)" in result.payload["display"]
    assert "/sensor/mmwave/points  at most 10 Hz" in result.payload["display"]
    assert "Stop it before flight: iii viz stop" in result.payload["display"]
    assert client.requests == [{"command": "viz_start", "profile": "perception"}]
    stopped = viz._daemon_call("stop", {"command": "viz_stop"}, lambda: client)
    assert stopped.summary == "Stopped forwarding profile perception."
    assert "off (domain 42 -> 43; profiles: flight, perception, powerline)" in stopped.payload["display"]


def test_refusals_and_a_missing_daemon():
    client = _Client({"viz_start": _Refused("no visualization profile 'x' (profiles: flight)", "VIZ_PROFILE_INVALID")})
    result = viz._daemon_call("start", {"command": "viz_start", "profile": "x"}, lambda: client)
    assert result.outcome is Outcome.REJECTED and result.code == "III_VIZ_PROFILE_INVALID"
    assert "profiles: flight" in result.summary
    old = _Client({"viz_status": RuntimeError("Unknown command: viz_status")})
    assert viz._daemon_call("status", {"command": "viz_status"}, lambda: old).code == "III_VIZ_DAEMON_OUTDATED"
    down = viz._daemon_call("status", {"command": "viz_status"}, lambda: _Client({}, up=False))
    assert down.code == "III_VIZ_DAEMON_UNAVAILABLE"


def test_system_status_shows_forwarding(capsys):
    from iii import system

    base = {"booted": True, "profile": "real", "managed_nodes": {}, "services": {}, "processes": {}}
    system._print_status_result({**base, "visualization": ON})
    assert "Visualization forwarding: ON, profile perception to domain 43 - stop it before flight" in capsys.readouterr().out
    system._print_status_result({**base, "visualization": OFF})
    assert "Visualization forwarding: off" in capsys.readouterr().out
    system._print_status_result(base)  # an older daemon
    assert "Visualization" not in capsys.readouterr().out


# ------------------------------------------------------- ground computer


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    root = tmp_path / "ws"
    (root / "src").mkdir(parents=True)
    (root / "src/III-Drone-Supervision").symlink_to(SUPERVISION)
    monkeypatch.setattr(viz, "_workspace", lambda env: root)
    return root


DATA = {"discovered": ["/tf", "/tf_static"], "received": {"/tf_static": 1}, "unsubscribed": [], "waited_sec": 0.4}
NO_DATA = {"discovered": ["/tf", "/tf_static"], "received": {}, "unsubscribed": [], "waited_sec": 10.0}
NOTHING = {"discovered": [], "received": {}, "unsubscribed": [], "waited_sec": 10.0}
ROUTE = "192.0.2.10 via 192.168.0.1 dev wlp1s0 src 192.168.0.23 uid 1000 \\    cache \n"
ADDRESSES = "3: wlp1s0    inet 192.168.0.23/24 brd 192.168.0.255 scope global dynamic wlp1s0\\       valid_lft 3473sec\n"


class _Runner:
    def __init__(self, x_status=0, probe=DATA, ufw="active"):
        self.commands, self.x_status, self.probe, self.ufw = [], x_status, probe, ufw

    def __call__(self, command, **kwargs):
        import json

        self.commands.append(list(command))
        if command[:2] == ["docker", "ps"]:
            return subprocess.CompletedProcess(command, 0, "abc123\n", "")
        if "-d" not in command and "XOpenDisplay" in command[-1]:
            return subprocess.CompletedProcess(command, self.x_status, "", "")
        if command[0] == "docker" and "iii_viz_data_check" in command[-1]:
            assert kwargs.get("timeout")
            out = "" if self.probe is None else viz.PROBE_MARKER + json.dumps(self.probe) + "\n"
            return subprocess.CompletedProcess(command, 0 if out else 1, out, "" if out else "rclpy failed")
        if command[:4] == ["ip", "-o", "-4", "route"]:
            return subprocess.CompletedProcess(command, 0, ROUTE, "")
        if command[:4] == ["ip", "-o", "-4", "addr"]:
            return subprocess.CompletedProcess(command, 0, ADDRESSES, "")
        if command[0] == "ssh" and command[-1] == runtime_routing.PROVISIONED_PROFILE_SCRIPT:
            # The profile provisioned on the runtime host.
            return subprocess.CompletedProcess(command, 0, "real\n", "")
        if command[:2] == ["systemctl", "is-active"]:
            return subprocess.CompletedProcess(command, 0 if self.ufw == "active" else 3, self.ufw + "\n", "")
        return subprocess.CompletedProcess(command, 0, "", "")

    def launch(self):
        return [command for command in self.commands if command[:3] == ["docker", "exec", "-d"]][-1]

    def probes(self):
        return [command for command in self.commands
                if command[0] == "docker" and "iii_viz_data_check" in command[-1]]


def _args(**values):
    base = {"_iii_environment": {"DISPLAY": ":0"}, "runtime_host": "iii.local", "peer": None}
    base.update(values)
    return argparse.Namespace(**base)


def test_open_starts_rviz_detached_in_the_visualization_domain(workspace):
    runner = _Runner()
    result = viz.open_(_args(viz_profile="perception"), runner=runner)
    assert result.outcome is Outcome.SUCCESS, result
    launch = runner.launch()
    assert launch[:3] == ["docker", "exec", "-d"] and "abc123" in launch
    assert "DISPLAY=:0" in launch
    script = launch[-1]
    assert "ROS_DOMAIN_ID=43" in script and "ROS_AUTOMATIC_DISCOVERY_RANGE=SUBNET" in script
    # The runtime host's address (the test resolver) for unicast discovery.
    assert "ROS_STATIC_PEERS=192.0.2.10" in script
    assert "rviz2 -d /home/iii/ws/src/III-Drone-Supervision/config/visualization/rviz/perception.rviz" in script
    assert "use_sim_time" not in script
    assert result.payload["peer"] == "192.0.2.10"


def test_open_perception_starts_the_ground_layers_in_the_visualization_domain(workspace):
    site = workspace / "deployment/sites/hca/powerline_truth.yaml"
    site.parent.mkdir(parents=True)
    site.write_text("format: iii_powerline_truth\n")
    runner = _Runner()
    result = viz.open_(_args(viz_profile="perception", peer="192.0.2.10", no_check=True), runner=runner)
    assert result.outcome is Outcome.SUCCESS, result
    detached = [c for c in runner.commands if c[:3] == ["docker", "exec", "-d"]]
    assert len(detached) == 2  # the ground layers, then RViz
    script = detached[0][-1]
    assert "ground_layers_node.py" in script and "ROS_DOMAIN_ID=43" in script
    assert "ROS_STATIC_PEERS=192.0.2.10" in script and "profile:=real" in script and "datum_offset:=auto" in script
    assert "site_file:=/home/iii/ws/deployment/sites/hca/powerline_truth.yaml" in script
    assert "ground layers" in result.payload["display"]
    # The flight view shows no ground layer: nothing extra starts.
    runner = _Runner()
    viz.open_(_args(viz_profile="flight", peer="192.0.2.10", no_check=True), runner=runner)
    assert len([c for c in runner.commands if c[:3] == ["docker", "exec", "-d"]]) == 1


def test_the_ground_layers_use_the_profile_provisioned_on_the_host(workspace):
    site = workspace / "deployment/sites/hca/powerline_truth.yaml"
    site.parent.mkdir(parents=True)
    site.write_text("format: iii_powerline_truth\n")

    class Hil(_Runner):
        def __call__(self, command, **kwargs):
            if command[0] == "ssh" and command[-1] == runtime_routing.PROVISIONED_PROFILE_SCRIPT:
                self.commands.append(list(command))
                return subprocess.CompletedProcess(command, 0, self.answer, "")
            return super().__call__(command, **kwargs)

    runner = Hil()
    runner.answer = "hil\n"
    result = viz.open_(_args(viz_profile="perception", peer="192.0.2.10", no_check=True), runner=runner)
    assert result.outcome is Outcome.SUCCESS, result
    assert "iii@iii.local" in [c for c in runner.commands if c[0] == "ssh"][0]
    assert "profile:=hil" in [c for c in runner.commands if c[:3] == ["docker", "exec", "-d"]][0][-1]
    runner = Hil()
    runner.answer = ""
    refused = viz.open_(_args(viz_profile="perception", peer="192.0.2.10", no_check=True), runner=runner)
    assert refused.code == "III_VIZ_HOST_PROFILE_UNAVAILABLE"
    assert "iii host provision" in refused.findings[0].message
    # Without a host the runtime is the SIM devcontainer.
    runner = _Runner()
    viz.open_(_args(viz_profile="perception", peer="192.0.2.10", no_check=True, runtime_host=None), runner=runner)
    assert "profile:=sim" in [c for c in runner.commands if c[:3] == ["docker", "exec", "-d"]][0][-1]
    assert not [c for c in runner.commands if c[0] == "ssh"]


def test_open_with_an_explicit_peer_a_sim_target_and_refusals(workspace):
    runner = _Runner()
    viz.open_(_args(viz_profile="flight", peer="10.0.0.7"), runner=runner)
    assert "ROS_STATIC_PEERS=10.0.0.7" in runner.launch()[-1]
    runner = _Runner()
    # No --host and no stored host: SIM, the bridge runs in this devcontainer.
    viz.open_(_args(viz_profile="flight", runtime_host=None), runner=runner)
    assert "ROS_STATIC_PEERS=''" in runner.launch()[-1]

    no_display = viz.open_(_args(viz_profile="flight", _iii_environment={}), runner=_Runner())
    assert no_display.code == "III_VIZ_NO_DISPLAY"
    blind = viz.open_(_args(viz_profile="flight"), runner=_Runner(x_status=3))
    assert blind.code == "III_VIZ_DISPLAY_UNAVAILABLE"
    unknown = viz.open_(_args(viz_profile="nope"), runner=_Runner())
    assert unknown.code == "III_VIZ_PROFILE_INVALID" and "flight, perception, powerline" in unknown.summary

    def no_container(command, **kwargs):
        return subprocess.CompletedProcess(command, 0, "", "")

    missing = viz.open_(_args(viz_profile="flight"), runner=no_container)
    assert missing.code == "III_VIZ_CONTAINER_UNAVAILABLE"
    assert missing.next_actions[0].command == ("./iii-dev", "container", "up")

    def no_docker(command, **kwargs):
        raise FileNotFoundError(command[0])

    inside = viz.open_(_args(viz_profile="flight"), runner=no_docker)
    assert inside.outcome is Outcome.REJECTED
    assert inside.code == "III_VIZ_DOCKER_UNAVAILABLE"
    assert "not inside the devcontainer" in inside.findings[0].message


def test_open_passes_this_sessions_x_cookie(workspace, tmp_path):
    cookie = tmp_path / "cookie"
    cookie.write_bytes(b"MIT-MAGIC")
    runner = _Runner()
    viz.open_(_args(viz_profile="flight", runtime_host=None,
                    _iii_environment={"DISPLAY": ":1", "XAUTHORITY": str(cookie)}), runner=runner)
    copied = workspace / ".cache/iii/viz/Xauthority"
    assert copied.read_bytes() == b"MIT-MAGIC" and (copied.stat().st_mode & 0o777) == 0o600
    assert "XAUTHORITY=/home/iii/ws/.cache/iii/viz/Xauthority" in runner.launch()


# ------------------------------------------- data check after RViz starts


def test_fastdds_port_range_follows_the_rtps_port_mapping():
    assert viz.fastdds_port_range(0) == (7400, 7649)
    assert viz.fastdds_port_range(42) == (17900, 18149)
    assert viz.fastdds_port_range(43) == (18150, 18399)  # the ufw rule of 2026-12-03
    assert viz.fastdds_port_range(44) == (18400, 18649)
    with pytest.raises(ValueError):
        viz.fastdds_port_range(232)  # would end past UDP port 65535
    assert viz.fastdds_port_range(231)[1] <= 65535
    assert viz.firewall_command(43, "192.168.0.0/24") == (
        "sudo ufw allow proto udp from 192.168.0.0/24 to any port 18150:18399 comment 'iii viz domain 43'"
    )


def test_the_laptops_network_toward_the_pi():
    assert viz.parse_route_source(ROUTE) == ("192.168.0.23", "wlp1s0")
    assert viz.parse_route_source("10.0.0.7 dev eth0 src 10.0.0.2 uid 1000") == ("10.0.0.2", "eth0")
    assert viz.parse_route_source("") == (None, None)
    assert viz.network_of("192.168.0.23", ADDRESSES) == "192.168.0.0/24"
    assert viz.network_of("10.1.2.3", "2: eth0    inet 10.1.2.3/16 brd 10.1.255.255 scope global eth0") == "10.1.0.0/16"
    assert viz.network_of("192.168.7.9", "") == "192.168.7.0/24"  # not listed: assume /24
    assert viz.local_network("192.0.2.10", _Runner()) == ("192.168.0.23", "192.168.0.0/24")
    assert viz.local_network(None, _Runner()) == (None, None)


def test_ufw_counts_only_when_its_service_runs_and_it_is_enabled(tmp_path):
    enabled, disabled = tmp_path / "on.conf", tmp_path / "off.conf"
    enabled.write_text("# comment\nENABLED=yes\nLOGLEVEL=low\n")
    disabled.write_text("ENABLED=no\n")
    assert viz.ufw_enabled(_Runner(ufw="active"), enabled) is True
    assert viz.ufw_enabled(_Runner(ufw="active"), disabled) is False
    assert viz.ufw_enabled(_Runner(ufw="active"), tmp_path / "unreadable") is True
    assert viz.ufw_enabled(_Runner(ufw="inactive"), enabled) is False

    def no_systemctl(command, **kwargs):
        raise FileNotFoundError(command[0])

    assert viz.ufw_enabled(no_systemctl, enabled) is None


def _assess(report, **overrides):
    values = dict(profile_name="perception", domain=43, peer="192.168.0.10", network="192.168.0.0/24",
                  ufw=True, timeout=10.0)
    values.update(overrides)
    return viz.assess_data_check(report, **values)


def test_data_arriving_is_a_success():
    check = _assess(DATA)
    assert check["status"] == "data" and check["outcome"] is Outcome.SUCCESS and check["code"] == "III_VIZ_OPENED"
    assert not check["findings"] and "/tf_static" in check["line"] and check["firewall_command"] is None
    assert check["next_actions"][0].command == ("iii", "viz", "stop")


def test_discovered_without_data_points_at_inbound_udp_and_prints_the_ufw_rule():
    check = _assess(NO_DATA)
    assert check["status"] == "no_data" and check["outcome"] is Outcome.WARNING
    assert check["code"] == "III_VIZ_NO_DATA"
    (finding,) = check["findings"]
    assert finding.code == "III_VIZ_NO_DATA" and finding.severity == "warning"
    assert "inbound UDP from the Pi (192.168.0.10) is likely blocked" in finding.message
    assert "(ufw is active)" in finding.message and "UDP 18150-18399" in finding.message
    allow = check["next_actions"][0]
    assert allow.shell_command == (
        "sudo ufw allow proto udp from 192.168.0.0/24 to any port 18150:18399 comment 'iii viz domain 43'"
    )
    assert allow.mutating and allow.reason.startswith("Accept the Pi") and "run it yourself" in allow.reason
    assert check["firewall_command"] == allow.shell_command
    assert check["port_range"] == [18150, 18399] and check["discovered"] == ["/tf", "/tf_static"]
    # Another visualization domain, another port block.
    assert "port 18400:18649" in _assess(NO_DATA, domain=44)["firewall_command"]
    # Unknown ufw state: the same hint without the ufw claim; unknown network: a placeholder.
    unknown = _assess(NO_DATA, ufw=None, network=None)
    assert "(ufw is active)" not in unknown["findings"][0].message
    assert "'<network>/24'" in unknown["next_actions"][0].shell_command
    # ufw inactive: no ufw rule, look elsewhere.
    inactive = _assess(NO_DATA, ufw=False)
    assert inactive["code"] == "III_VIZ_NO_DATA" and "ufw is not active" in inactive["findings"][0].message
    assert all(action.command[0] != "sudo" for action in inactive["next_actions"])
    # SIM (no peer): no firewall involved.
    sim = _assess(NO_DATA, peer=None, network=None, ufw=None)
    assert sim["code"] == "III_VIZ_NO_DATA" and sim["firewall_command"] is None
    assert "stack publishes them" in sim["findings"][0].message


def test_nothing_discovered_names_forwarding_network_and_domain():
    check = _assess(NOTHING, ufw=False)
    assert check["status"] == "nothing_discovered" and check["code"] == "III_VIZ_NOTHING_DISCOVERED"
    assert check["outcome"] is Outcome.WARNING
    message = check["findings"][0].message
    assert "forwarding is off on the Pi" in message and "not on the Pi's network" in message
    assert "III_VIZ_DOMAIN_ID" in message and "likely blocked" not in message
    commands = [action.command for action in check["next_actions"]]
    assert ("iii", "viz", "status") in commands and ("iii", "viz", "start", "perception") in commands
    assert all(command[0] != "sudo" for command in commands)
    with_ufw = _assess(NOTHING)
    assert "ufw is active here" in with_ufw["findings"][0].message
    assert with_ufw["next_actions"][-1].command[:2] == ("sudo", "ufw")
    assert with_ufw["next_actions"][-1].reason.startswith("If forwarding is on: accept the Pi")


def test_a_failed_check_is_a_warning_not_a_refusal():
    check = _assess(None, failure="the check ended with status 1: rclpy failed")
    assert check["status"] == "check_failed" and check["code"] == "III_VIZ_CHECK_FAILED"
    assert check["outcome"] is Outcome.WARNING and "rclpy failed" in check["findings"][0].message


def test_probe_output_parsing():
    assert viz.parse_probe_output("noise\n" + viz.PROBE_MARKER + '{"discovered": [], "received": {}}\n') == {
        "discovered": [], "received": {}}
    assert viz.parse_probe_output("no report") is None
    assert viz.parse_probe_output(viz.PROBE_MARKER + "{broken") is None


def test_open_checks_that_data_arrives_in_the_visualization_domain(workspace):
    runner = _Runner(probe=DATA)
    result = viz.open_(_args(viz_profile="flight", check_timeout=7.0), runner=runner)
    assert result.outcome is Outcome.SUCCESS and result.code == "III_VIZ_OPENED", result
    (probe,) = runner.probes()
    script = probe[-1]
    # The same domain and discovery as RViz, after RViz started.
    assert runner.commands.index(probe) > runner.commands.index(runner.launch())
    assert "ROS_DOMAIN_ID=43" in script and "ROS_STATIC_PEERS=192.0.2.10" in script
    assert "ROS_AUTOMATIC_DISCOVERY_RANGE=SUBNET" in script and "-d" not in probe[:3]
    assert '"name": "/tf_static"' in script and '"durability": "transient_local"' in script
    assert script.rstrip().endswith(" 7")
    assert result.payload["data_check"]["status"] == "data"
    assert "Data check: messages arrive" in result.payload["display"]
    # Data arrived: neither the route nor ufw is looked at.
    assert not any(command[0] in {"ip", "systemctl"} for command in runner.commands)


def test_open_warns_when_topics_are_discovered_but_no_data_arrives(workspace, monkeypatch):
    monkeypatch.setattr(viz, "ufw_enabled", lambda runner: True)
    runner = _Runner(probe=NO_DATA)
    result = viz.open_(_args(viz_profile="perception"), runner=runner)
    assert result.outcome is Outcome.WARNING and result.code == "III_VIZ_NO_DATA"
    assert result.exit_code == 10
    check = result.payload["data_check"]
    assert check["network"] == "192.168.0.0/24" and check["ufw_enabled"] is True
    assert check["firewall_command"].endswith("port 18150:18399 comment 'iii viz domain 43'")
    human = result.render_human()
    assert "Warnings:" in human and "[III_VIZ_NO_DATA]" in human
    assert "  sudo ufw allow proto udp from 192.168.0.0/24 to any port 18150:18399" in human
    data = json.loads(result.render_json())
    assert data["code"] == "III_VIZ_NO_DATA" and data["payload"]["data_check"]["port_range"] == [18150, 18399]
    assert data["next_actions"][0]["command"][:2] == ["sudo", "ufw"]


def test_open_without_a_check_or_with_a_failing_one(workspace):
    runner = _Runner()
    result = viz.open_(_args(viz_profile="flight", no_check=True), runner=runner)
    assert result.outcome is Outcome.SUCCESS and not runner.probes()
    assert result.payload["data_check"] == {"status": "skipped"}
    failed = viz.open_(_args(viz_profile="flight"), runner=_Runner(probe=None))
    assert failed.outcome is Outcome.WARNING and failed.code == "III_VIZ_CHECK_FAILED"
    assert "rclpy failed" in failed.findings[0].message

    def hangs(command, **kwargs):
        if command[0] == "docker" and "iii_viz_data_check" in command[-1]:
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return _Runner()(command, **kwargs)

    assert viz.open_(_args(viz_profile="flight"), runner=hangs).code == "III_VIZ_CHECK_FAILED"


def test_open_parses_its_check_options():
    args = build_parser().parse_args(["viz", "open", "flight"])
    assert args.check_timeout == viz.DEFAULT_CHECK_TIMEOUT_SEC and not args.no_check
    args = build_parser().parse_args(["viz", "open", "flight", "--check-timeout", "4", "--no-check"])
    assert args.check_timeout == 4.0 and args.no_check



def _metadata(topics):
    lines = ["rosbag2_bagfile_information:", "  topics_with_message_count:"]
    for name, count in topics:
        lines += [f"    - topic_metadata:", f"        name: {name}", "        type: x/msg/Y",
                  f"      message_count: {count}"]
    return "\n".join(lines) + "\n"


def _flight(root: Path, profile: str, flight_id: str, *, flown=True, bags=("rosbag",), directories=None):
    folder = root / "flight-data" / profile / flight_id[:10] / flight_id
    folder.mkdir(parents=True)
    listed = f"rosbag: {{directories: [{', '.join(directories)}]}}\n" if directories else ""
    (folder / "flight.yaml").write_text(f"id: {flight_id}\nflown: {str(flown).lower()}\n{listed}")
    for name in bags:
        (folder / name).mkdir()
        (folder / name / "metadata.yaml").write_text(
            _metadata([("/tf", 100), ("/tf_static", 1), ("/not_in_any_profile", 5), ("/mission/status", 0)])
        )
    return folder


def test_flights_resolve_by_id_latest_and_path(workspace):
    first = _flight(workspace, "opti_track", "2026-12-03_14-00-00Z")
    _flight(workspace, "opti_track", "2026-12-03_15-00-00Z", flown=False)
    (workspace / "flight-data/opti_track/unknown/px4").mkdir(parents=True)
    assert viz.resolve_flight("2026-12-03_14-00-00Z", workspace) == first
    assert viz.resolve_flight("latest", workspace) == first  # the newest flown one
    assert viz.resolve_flight(str(first / "rosbag"), workspace) == first / "rosbag"
    with pytest.raises(viz.VizError, match="no flight"):
        viz.resolve_flight("2026-12-01_00-00-00Z", workspace)


def test_bag_folders_follow_the_record_and_skip_unindexed_ones(workspace):
    flight = _flight(workspace, "real", "2026-12-04_10-00-00Z", bags=("rosbag", "rosbag_2"),
                     directories=["rosbag", "rosbag_2", "rosbag_3"])
    (flight / "rosbag_10").mkdir()
    folders, notes = viz.bag_folders(flight)
    assert [f.name for f in folders] == ["rosbag", "rosbag_2"]
    assert notes == ["rosbag_3: missing"]
    (flight / "flight.yaml").write_text("id: x\n")
    folders, notes = viz.bag_folders(flight)
    assert [f.name for f in folders] == ["rosbag", "rosbag_2"]
    assert notes[0].startswith("rosbag_10: no metadata.yaml (ros2 bag reindex")
    assert viz.bag_topics(flight / "rosbag") == ["/tf", "/tf_static", "/not_in_any_profile"]


class _Process:
    def __init__(self, command, **kwargs):
        self.command = command
        self.stdin = io.StringIO()
        self.stdout = io.StringIO('Playing a\nSTATUS {"t": 1.0}\nPlayback finished.\n')
        self.returncode = 0

    def wait(self, timeout=None):
        return self.returncode


def test_play_replays_each_bag_folder_in_order_with_the_profile_topics(workspace):
    flight = _flight(workspace, "real", "2026-12-04_10-00-00Z", bags=("rosbag", "rosbag_2"),
                     directories=["rosbag", "rosbag_2"])
    (flight / "timeline.jsonl").write_text("")
    started = []

    def popen(command, **kwargs):
        started.append(_Process(command, **kwargs))
        return started[-1]

    runner = _Runner()
    progress = io.StringIO()
    args = _args(flight="2026-12-04_10-00-00Z", viz_profile="flight", rate=0.5, loop=False, bag=None, delay=3.0,
                 no_rviz=False, _iii_progress_stream=progress)
    result = viz.play(args, runner=runner, popen=popen, interactive=False)
    assert result.outcome is Outcome.SUCCESS, result
    # Headless: RViz first, detached (it stays open), in the local playback domain on sim time.
    rviz = runner.launch()
    assert "ROS_DOMAIN_ID=44" in rviz[-1] and "ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST" in rviz[-1]
    assert "use_sim_time:=true" in rviz[-1] and "rviz/flight.rviz" in rviz[-1]
    # One replay session per bag folder, in order.
    assert len(started) == 2
    first, second = (process.command for process in started)
    assert first[:3] == ["docker", "exec", "-i"]
    script = first[-1]
    assert "ROS_DOMAIN_ID=44" in script and "ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST" in script
    assert "replay_session.py" in script and "--interactive" not in script
    assert "--bag /home/iii/ws/flight-data/real/2026-12-04/2026-12-04_10-00-00Z/rosbag " in script
    assert "--bag /home/iii/ws/flight-data/real/2026-12-04/2026-12-04_10-00-00Z/rosbag_2 " in second[-1]
    assert "--topics /tf /tf_static" in script and "/not_in_any_profile" not in script
    assert "--rate 0.5" in script and "--profile real" in script
    assert "Replaying" in progress.getvalue() and "Playing a" in progress.getvalue()
    assert "STATUS" not in progress.getvalue()
    assert result.payload["bags"][0].endswith("/rosbag")
    # The shell script is valid bash.
    assert subprocess.run(["bash", "-n", "-c", script], capture_output=True).returncode == 0


def test_play_on_a_terminal_runs_one_folder_under_the_ui_with_rviz_in_the_session(workspace):
    flight = _flight(workspace, "real", "2026-12-04_10-00-00Z", bags=("rosbag", "rosbag_2"),
                     directories=["rosbag", "rosbag_2"])
    (flight / "rosbag/metadata.yaml").write_text(_metadata([("/tf", 100), ("/fmu/out/vehicle_local_position", 9)])
                                                 + "  starting_time: {nanoseconds_since_epoch: 1796740579910608195}\n"
                                                 "  duration: {nanoseconds: 100000000000}\n")
    (flight / "timeline.jsonl").write_text(
        '{"t": "2026-12-08T14:36:30.000Z", "event": "takeoff"}\n'
        '{"t": "2026-12-08T14:36:40.000Z", "event": "node_started", "node": "x"}\n'
        '{"t": "2026-12-08T14:37:00.000Z", "event": "mission_started", "mission_id": "approach"}\n')
    site = workspace / "deployment/sites/hca/powerline_truth.yaml"
    site.parent.mkdir(parents=True)
    site.write_text("format: iii_powerline_truth\n")
    overviews = workspace / "flight-data/real/overviews"
    overviews.mkdir(parents=True)
    (overviews / "pylon_overview.yaml").write_text("format: iii_drone_pylon_overview\n")
    started, driven = [], []

    def popen(command, **kwargs):
        started.append(_Process(command, **kwargs))
        return started[-1]

    def tui(process, ui):
        driven.append(ui)
        return 0

    runner = _Runner()
    args = _args(flight="2026-12-04_10-00-00Z", viz_profile=None, rate=1.0, loop=True, bag=None,
                 no_rviz=False, start=12.5, _iii_progress_stream=io.StringIO())
    result = viz.play(args, runner=runner, popen=popen, interactive=True, tui_runner=tui)
    assert result.outcome is Outcome.SUCCESS, result
    assert len(started) == 1 and driven  # one folder, driven by the UI
    script = started[0].command[-1]
    assert "--interactive" in script and "--loop" in script and "--start 12.5" in script
    assert "--rviz /home/iii/ws/src/III-Drone-Supervision/config/visualization/rviz/replay.rviz" in script
    assert "--site /home/iii/ws/deployment/sites/hca/powerline_truth.yaml" in script
    assert "--overview-dir /home/iii/ws/flight-data/real/overviews" in script
    assert "/fmu/out/vehicle_local_position" in script  # the ground layers' origin
    assert not [c for c in runner.commands if c[:3] == ["docker", "exec", "-d"]]  # RViz lives in the session
    assert "DISPLAY=:0" in started[0].command
    assert [e["name"] for e in result.payload["events"]] == ["takeoff", "mission_started"]
    assert result.payload["events"][1]["t"] == pytest.approx(40.1, abs=0.1)
    assert any("one bag folder per session" in note for note in result.payload["skipped"])


def test_the_main_checkout_is_the_mount_of_a_worktree(tmp_path):
    main = tmp_path / "ws"
    (main / ".git/worktrees/feature").mkdir(parents=True)
    tree = main / ".worktrees/feature"
    tree.mkdir(parents=True)
    (tree / ".git").write_text(f"gitdir: {main / '.git/worktrees/feature'}\n")
    assert viz.mount_root(tree) == main
    assert viz.mount_root(main) == main
    assert viz.container_path(main, tree / "src/x.py") == "/home/iii/ws/.worktrees/feature/src/x.py"


def test_play_parses_its_options():
    args = build_parser().parse_args(["viz", "play", "latest", "--start", "470", "--end", "577", "--no-tui",
                                      "--datum-offset", "-0.04", "--overviews", "/x", "--no-truth"])
    assert (args.start, args.end, args.no_tui, args.datum_offset, args.overviews, args.no_truth) == (
        470.0, 577.0, True, "-0.04", "/x", True)
    assert args.viz_profile is None


def test_play_refusals(workspace, tmp_path):
    _flight(workspace, "real", "2026-12-04_10-00-00Z")
    args = _args(flight="2026-12-04_10-00-00Z", viz_profile="perception", rate=1.0, loop=False, bag=None,
                 no_rviz=True)
    args.bag = "rosbag_9"
    assert viz.play(args, runner=_Runner(), popen=None).code == "III_VIZ_BAG_NOT_FOUND"
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "metadata.yaml").write_text(_metadata([("/tf", 3)]))
    args.flight, args.bag = str(outside), None
    assert viz.play(args, runner=_Runner(), popen=None).code == "III_VIZ_OUTSIDE_WORKSPACE"
    empty = workspace / "flight-data/real/2026-12-04/2026-12-04_11-00-00Z"
    (empty / "rosbag").mkdir(parents=True)
    (empty / "flight.yaml").write_text("flown: true\n")
    (empty / "rosbag/metadata.yaml").write_text(_metadata([("/other", 3)]))
    args.flight = "2026-12-04_11-00-00Z"
    assert viz.play(args, runner=_Runner(), popen=None).code == "III_VIZ_NOTHING_TO_PLAY"


# ---------------------------------------------- devcontainer integration


def _container() -> str | None:
    if shutil.which("docker") is None:
        return None
    completed = subprocess.run(
        ["docker", "ps", "--filter", f"label=devcontainer.local_folder={viz.mount_root(REAL_WORKSPACE)}",
         "--format", "{{.ID}}"],
        capture_output=True, text=True,
    )
    ids = completed.stdout.split()
    return ids[0] if completed.returncode == 0 and len(ids) == 1 else None


LISTENER = """
import time, rclpy
from rclpy.qos import QoSProfile, DurabilityPolicy, ReliabilityPolicy
from tf2_msgs.msg import TFMessage
from std_msgs.msg import String
rclpy.init(); node = rclpy.create_node("viz_play_test")
counts = {"tf": 0, "static": 0, "other": 0}
node.create_subscription(TFMessage, "/tf", lambda m: counts.__setitem__("tf", counts["tf"] + 1), 100)
node.create_subscription(TFMessage, "/tf_static", lambda m: counts.__setitem__("static", counts["static"] + 1),
    QoSProfile(depth=10, durability=DurabilityPolicy.TRANSIENT_LOCAL, reliability=ReliabilityPolicy.RELIABLE))
node.create_subscription(String, "/not_in_any_profile", lambda m: counts.__setitem__("other", counts["other"] + 1), 10)
end = time.monotonic() + 45
while time.monotonic() < end:
    rclpy.spin_once(node, timeout_sec=0.05)
print("COUNTS", counts["tf"], counts["static"], counts["other"], flush=True)
"""


def test_play_a_generated_mcap_flight_in_the_devcontainer(tmp_path, monkeypatch):
    """`iii viz play` without RViz on a generated two-folder MCAP flight: the
    profile's topics arrive in the local playback domain, others do not."""
    container = _container()
    if container is None:
        pytest.skip("the workspace devcontainer is not running")
    relative = Path(".cache/iii/viz-test") / f"flight-{os.getpid()}"
    flight = REAL_WORKSPACE / relative
    shutil.rmtree(flight, ignore_errors=True)
    exec_ = ["docker", "exec", "--user", "iii", container, "bash", "-lc"]
    made = subprocess.run(exec_ + [
        f"source /opt/ros/jazzy/setup.bash; python3 {CONTAINER_CHECKOUT}/tools/III-Drone-CLI/test/viz_make_bag.py "
        f"{CONTAINER_CHECKOUT}/{relative.as_posix()}"], capture_output=True, text=True)
    assert made.returncode == 0, made.stderr
    domain = 44
    listener = subprocess.Popen(exec_ + [
        f"source /opt/ros/jazzy/setup.bash; export ROS_DOMAIN_ID={domain} ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST "
        "RMW_IMPLEMENTATION=rmw_fastrtps_cpp; python3 -c " + subprocess.list2cmdline([LISTENER])],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        time.sleep(3)
        monkeypatch.setattr(viz, "_workspace", lambda env: REAL_WORKSPACE)
        args = argparse.Namespace(flight=str(flight), viz_profile="flight", rate=1.0, loop=False, bag=None,
                                  no_rviz=True, _iii_environment={}, _iii_progress_stream=None)
        result = viz.play(args)
        output, _ = listener.communicate(timeout=60)
    finally:
        if listener.poll() is None:
            listener.kill()
        shutil.rmtree(flight, ignore_errors=True)
    assert result.outcome is Outcome.SUCCESS, (result.summary, result.payload)
    assert len(result.payload["bags"]) == 2
    counts = [line for line in output.splitlines() if line.startswith("COUNTS")]
    assert counts, output
    tf, static, other = map(int, counts[-1].split()[1:])
    assert tf >= 150, output  # 2 x 100 recorded at 50 Hz
    assert static >= 1 and other == 0, output


REAL_FLIGHT = "2026-12-08_14-36-17Z"  # the P2 power-line approach flight


def test_play_a_real_pulled_flight_headless_in_the_devcontainer(monkeypatch):
    """`iii viz play <flight> --no-tui --no-rviz` on a real pulled flight: the session plays a window of the
    bag, the ground layers estimate the datum on the pre-takeoff segment, and nothing is left running."""
    container = _container()
    if container is None:
        pytest.skip("the workspace devcontainer is not running")
    mount = viz.mount_root(REAL_WORKSPACE)
    flight = next(iter(sorted((mount / "flight-data").glob(f"*/*/{REAL_FLIGHT}"))), None)
    if flight is None:
        pytest.skip(f"flight {REAL_FLIGHT} is not pulled here")
    monkeypatch.setattr(viz, "_workspace", lambda env: REAL_WORKSPACE)
    progress = io.StringIO()
    args = build_parser().parse_args(["viz", "play", str(flight), "--no-tui", "--no-rviz",
                                      "--start", "490", "--end", "505"])
    args._iii_environment, args._iii_progress_stream = {}, progress
    result = viz.play(args)
    assert result.outcome is Outcome.SUCCESS, (result.summary, progress.getvalue())
    text = progress.getvalue()
    assert "Playing" in text and "Playback finished." in text and "true structure" in text
    assert [e["name"] for e in result.payload["events"]][:2] == ["armed", "takeoff"]
    log = subprocess.run(["docker", "exec", "--user", "iii", container, "cat",
                          "/tmp/iii-viz/replay/logs/ground_layers.log"], capture_output=True, text=True).stdout
    assert "auto, " in log and "ground samples" in log, log  # the datum was estimated before takeoff
    left = subprocess.run(["docker", "exec", container, "bash", "-c",
                           "grep -lx III_VIZ_REPLAY_SESSION=1 /proc/[0-9]*/environ 2>/dev/null "
                           "--null-data --text | wc -l"], capture_output=True, text=True).stdout.strip()
    assert left == "0", "the replay session left processes running"


PUBLISHER = """
import sys, time, rclpy
from rclpy.qos import QoSProfile, DurabilityPolicy, ReliabilityPolicy
from tf2_msgs.msg import TFMessage
from geometry_msgs.msg import TransformStamped
rclpy.init(); node = rclpy.create_node("viz_check_test_publisher")
static = node.create_publisher(TFMessage, "/tf_static",
    QoSProfile(depth=10, durability=DurabilityPolicy.TRANSIENT_LOCAL, reliability=ReliabilityPolicy.RELIABLE))
silent = node.create_publisher(TFMessage, "/tf", 100)  # discovered, never publishes
if sys.argv[1] == "data":
    t = TransformStamped(); t.header.frame_id = "world"; t.child_frame_id = "drone"
    static.publish(TFMessage(transforms=[t]))
end = time.monotonic() + 30
while time.monotonic() < end:
    rclpy.spin_once(node, timeout_sec=0.1)
"""


@pytest.mark.parametrize("mode", ["data", "silent", "absent"])
def test_the_data_check_in_the_devcontainer(mode):
    """The real check in the devcontainer against a stand-in publisher in a spare
    domain: a latched /tf_static arrives; a publisher that never publishes is
    discovered without data; no publisher is nothing discovered."""
    container = _container()
    if container is None:
        pytest.skip("the workspace devcontainer is not running")
    domain = 46
    topics = [{"name": "/tf", "type": "tf2_msgs/msg/TFMessage", "reliability": "reliable",
               "durability": "volatile", "depth": 100},
              {"name": "/tf_static", "type": "tf2_msgs/msg/TFMessage", "reliability": "reliable",
               "durability": "transient_local", "depth": 10}]
    publisher = None
    if mode != "absent":
        publisher = subprocess.Popen(
            ["docker", "exec", "--user", "iii", container, "bash", "-lc",
             f"source /opt/ros/jazzy/setup.bash; export ROS_DOMAIN_ID={domain} ROS_AUTOMATIC_DISCOVERY_RANGE=SUBNET "
             "RMW_IMPLEMENTATION=rmw_fastrtps_cpp; exec python3 -c " + subprocess.list2cmdline([PUBLISHER]) + f" {mode}"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(2)
    try:
        report, failure = viz.run_probe(container, topics, domain=domain, peer=None, timeout=6.0)
    finally:
        if publisher is not None:
            subprocess.run(["docker", "exec", container, "pkill", "-f", "viz_check_test_publisher"],
                           capture_output=True)
            publisher.wait(timeout=10)
    assert report is not None, failure
    check = viz.assess_data_check(report, profile_name="flight", domain=domain, peer=None, network=None,
                                  ufw=None, timeout=6.0)
    expected = {"data": "data", "silent": "no_data", "absent": "nothing_discovered"}[mode]
    assert check["status"] == expected, report
    if mode == "data":
        assert report["received"] == {"/tf_static": 1}
    if mode == "silent":
        assert set(report["discovered"]) == {"/tf", "/tf_static"} and not report["received"]
