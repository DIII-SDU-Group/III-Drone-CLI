"""iii viz: routing, the runtime host's start/stop/status, RViz and bag playback."""

from __future__ import annotations

import argparse
import io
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


# --------------------------------------------------------------- routing


def test_start_stop_status_route_to_the_runtime_host_open_and_play_stay_here():
    for action in ("start", "stop", "status"):
        assert runtime_routing.is_runtime_path(("viz", action))
    for action in ("open", "play"):
        assert not runtime_routing.is_runtime_path(("viz", action))
        assert ("viz", action) in runtime_routing.LOCAL_RUNTIME_PATHS
    args = build_parser().parse_args(["--runtime-target", "real", "viz", "start", "perception"])
    assert args.viz_profile == "perception" and args.runtime_target == "real"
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


class _Runner:
    def __init__(self, x_status=0):
        self.commands, self.x_status = [], x_status

    def __call__(self, command, **kwargs):
        self.commands.append(list(command))
        if command[:2] == ["docker", "ps"]:
            return subprocess.CompletedProcess(command, 0, "abc123\n", "")
        if "-d" not in command and "XOpenDisplay" in command[-1]:
            return subprocess.CompletedProcess(command, self.x_status, "", "")
        return subprocess.CompletedProcess(command, 0, "", "")


def _args(**values):
    base = {"_iii_environment": {"DISPLAY": ":0", "III_RUNTIME_TARGET": "real", "III_RUNTIME_HOST": "iii.local"},
            "runtime_target": None, "peer": None}
    base.update(values)
    return argparse.Namespace(**base)


def test_open_starts_rviz_detached_in_the_visualization_domain(workspace):
    runner = _Runner()
    result = viz.open_(_args(viz_profile="perception"), runner=runner)
    assert result.outcome is Outcome.SUCCESS, result
    launch = runner.commands[-1]
    assert launch[:3] == ["docker", "exec", "-d"] and "abc123" in launch
    assert "DISPLAY=:0" in launch
    script = launch[-1]
    assert "ROS_DOMAIN_ID=43" in script and "ROS_AUTOMATIC_DISCOVERY_RANGE=SUBNET" in script
    # The runtime host's address (the test resolver) for unicast discovery.
    assert "ROS_STATIC_PEERS=192.0.2.10" in script
    assert "rviz2 -d /home/iii/ws/src/III-Drone-Supervision/config/visualization/rviz/perception.rviz" in script
    assert "use_sim_time" not in script
    assert result.payload["peer"] == "192.0.2.10"


def test_open_with_an_explicit_peer_a_sim_target_and_refusals(workspace):
    runner = _Runner()
    viz.open_(_args(viz_profile="flight", peer="10.0.0.7"), runner=runner)
    assert "ROS_STATIC_PEERS=10.0.0.7" in runner.commands[-1][-1]
    runner = _Runner()
    viz.open_(_args(viz_profile="flight", runtime_target="sim"), runner=runner)
    assert "ROS_STATIC_PEERS=''" in runner.commands[-1][-1]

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


def test_open_passes_this_sessions_x_cookie(workspace, tmp_path):
    cookie = tmp_path / "cookie"
    cookie.write_bytes(b"MIT-MAGIC")
    runner = _Runner()
    viz.open_(_args(viz_profile="flight", _iii_environment={"DISPLAY": ":1", "XAUTHORITY": str(cookie),
                                                             "III_RUNTIME_TARGET": "sim"}), runner=runner)
    copied = workspace / ".cache/iii/viz/Xauthority"
    assert copied.read_bytes() == b"MIT-MAGIC" and (copied.stat().st_mode & 0o777) == 0o600
    assert "XAUTHORITY=/home/iii/ws/.cache/iii/viz/Xauthority" in runner.commands[-1]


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
        self.stdout = io.StringIO("Playing a\nPlaying b\n")
        self.returncode = 0

    def wait(self, timeout=None):
        return self.returncode


def test_play_replays_each_bag_folder_in_order_with_the_profile_topics(workspace):
    flight = _flight(workspace, "real", "2026-12-04_10-00-00Z", bags=("rosbag", "rosbag_2"),
                     directories=["rosbag", "rosbag_2"])
    started = []

    def popen(command, **kwargs):
        started.append(_Process(command, **kwargs))
        return started[-1]

    runner = _Runner()
    progress = io.StringIO()
    args = _args(flight="2026-12-04_10-00-00Z", viz_profile="flight", rate=0.5, loop=False, bag=None, delay=3.0,
                 no_rviz=False, _iii_progress_stream=progress)
    result = viz.play(args, runner=runner, popen=popen)
    assert result.outcome is Outcome.SUCCESS, result
    # RViz first, detached, in the local playback domain on sim time.
    rviz = runner.commands[-1]
    assert rviz[:3] == ["docker", "exec", "-d"]
    assert "ROS_DOMAIN_ID=44" in rviz[-1] and "ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST" in rviz[-1]
    assert "use_sim_time:=true" in rviz[-1] and "rviz/flight.rviz" in rviz[-1]
    command = started[0].command
    assert command[:3] == ["docker", "exec", "-i"]
    script = command[-1]
    assert "ROS_DOMAIN_ID=44" in script and "ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST" in script
    first = script.index("/home/iii/ws/flight-data/real/2026-12-04/2026-12-04_10-00-00Z/rosbag ")
    second = script.index("/home/iii/ws/flight-data/real/2026-12-04/2026-12-04_10-00-00Z/rosbag_2 ")
    assert first < second
    assert "--topics /tf /tf_static" in script and "/not_in_any_profile" not in script
    assert "--clock" in script and "--rate 0.5" in script and "--delay 3" in script
    assert "Replaying" in progress.getvalue() and "Playing b" in progress.getvalue()
    assert result.payload["bags"][0].endswith("/rosbag")
    # The shell script is valid bash.
    assert subprocess.run(["bash", "-n", "-c", script], capture_output=True).returncode == 0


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
        ["docker", "ps", "--filter", f"label=devcontainer.local_folder={REAL_WORKSPACE}", "--format", "{{.ID}}"],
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
end = time.monotonic() + 25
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
        "source /opt/ros/jazzy/setup.bash; python3 /home/iii/ws/tools/III-Drone-CLI/test/viz_make_bag.py "
        f"/home/iii/ws/{relative.as_posix()}"], capture_output=True, text=True)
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
        output, _ = listener.communicate(timeout=30)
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
